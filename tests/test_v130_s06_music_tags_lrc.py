"""v1.3.0 S06 tests: Music Downloader Core — LRC Tagging, Naming Templates & Audio Duration Integrity.

100% offline unit & integration tests covering:
1. Naming templates (`artist_title`, `title_artist`, `album_numbered`), Windows-safe path
   sanitization (reserved device names, illegal chars, traversal, MAX_PATH clamping), and
   filename conflict avoidance.
2. Pure-Python FLAC Vorbis Comment (`LYRICS`, `TRACKNUMBER`, `DATE`) + `PICTURE` roundtrip
   (including re-tagging while preserving existing artwork & vendor comments).
3. Pure-Python MP3 ID3v2.3 (`USLT`, `TRCK`, `TYER`) + `APIC` roundtrip (including UTF-16 CJK
   synced LRC verification and preserving existing `APIC` on re-tag).
4. Atomic `.lrc` sidecar writing (`write_lrc_sidecar`), compatibility with
   `music_library_store.load_lrc_for_track`, and ENOSPC rollback preserving prior sidecars.
5. Audio container integrity verification (`verify_downloaded_audio_integrity`): FLAC `STREAMINFO`
   exact duration, MP3 `Xing`/`Info`/`VBRI` & raw MPEG frame duration, disguised <45s (30s) VIP
   trial rejection, truncated CDN stream rejection, and short interlude acceptance.
6. Pre-commit `.part` rejection & automatic tier/cross-source fallback in `download_aggregated_track`,
   plus full ENOSPC rollback with zero leftover `.part` / `.tag.tmp` files.
7. `music_artwork` helpers (`inspect_image_info`, `normalize_lrc_lyrics`, mocked `fetch_track_lrc`).
"""
from __future__ import annotations

import base64
import errno
import http.server
import os
from pathlib import Path
import socketserver
import struct
import threading
import zlib

import pytest

from cozone.core import music_artwork as MA
from cozone.core import music_downloader as MD
from cozone.core.free_music_hub import FreeMusicTrack, ResolvedStream
from cozone.core.music_library_store import load_lrc_for_track, parse_lrc_text


SAMPLE_SYNCED_LRC = (
    "[00:00.00]渡口 - 蔡琴\n"
    "[00:12.34]让我与你握别\n"
    "[00:16.80]再轻轻抽出我的手\n"
    "[00:22.15]知道思念从此生根\n"
)


class _ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


def _tiny_png_bytes(width: int = 24, height: int = 24) -> bytes:
    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    rows = b"".join(b"\x00" + (b"\x22\x66\xaa" * width) for _ in range(height))
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(rows))
        + _chunk(b"IEND", b"")
    )


def _tiny_jpeg_sof0_bytes(width: int = 32, height: int = 32) -> bytes:
    # Minimal syntactically valid JPEG header containing SOI + SOF0 + EOI
    sof0_payload = struct.pack(">BHHB", 8, height, width, 3) + b"\x01\x11\x00\x02\x11\x01\x03\x11\x01"
    sof0 = b"\xff\xc0" + struct.pack(">H", len(sof0_payload) + 2) + sof0_payload
    return b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00" + sof0 + b"\xff\xd9"


def _make_flac_bytes(
    *,
    duration_s: float = 240.0,
    sample_rate: int = 44100,
    channels: int = 2,
    bits_per_sample: int = 16,
    audio_payload_len: int = 48 * 1024,
    extra_vorbis_comments: list[tuple[str, str]] | None = None,
) -> bytes:
    """Build a spec-compliant synthetic FLAC container with exact STREAMINFO duration."""
    total_samples = max(0, int(round(duration_s * sample_rate)))
    packed_meta = (
        ((sample_rate & 0xFFFFF) << 44)
        | (((channels - 1) & 0x07) << 41)
        | (((bits_per_sample - 1) & 0x1F) << 36)
        | (total_samples & 0xFFFFFFFFF)
    )
    streaminfo = (
        struct.pack(">HH", 4096, 4096)
        + b"\x00\x00\x10"
        + b"\x00\x10\x00"
        + packed_meta.to_bytes(8, "big")
        + (b"\xab" * 16)
    )
    assert len(streaminfo) == 34

    blocks: list[tuple[int, bytes]] = [(0, streaminfo)]
    if extra_vorbis_comments:
        vendor = b"UnitTestFLAC"
        vc = bytearray(struct.pack("<I", len(vendor)) + vendor)
        vc += struct.pack("<I", len(extra_vorbis_comments))
        for k, v in extra_vorbis_comments:
            enc = f"{k}={v}".encode("utf-8")
            vc += struct.pack("<I", len(enc)) + enc
        blocks.append((4, bytes(vc)))

    out = bytearray(b"fLaC")
    for idx, (btype, payload) in enumerate(blocks):
        flag = (0x80 if idx == len(blocks) - 1 else 0x00) | (btype & 0x7F)
        out += bytes((flag, (len(payload) >> 16) & 0xFF, (len(payload) >> 8) & 0xFF, len(payload) & 0xFF))
        out += payload
    out += b"\xff\xf8\x69\x02" * max(1, audio_payload_len // 4)
    return bytes(out)


def _mpeg1_l3_frame_header(bitrate_kbps: int = 128, sample_rate: int = 44100) -> tuple[bytes, int]:
    br_map = {32: 1, 40: 2, 48: 3, 56: 4, 64: 5, 80: 6, 96: 7, 112: 8, 128: 9, 160: 10, 192: 11, 224: 12, 256: 13, 320: 14}
    sr_map = {44100: 0, 48000: 1, 32000: 2}
    b2 = (br_map[bitrate_kbps] << 4) | (sr_map[sample_rate] << 2)
    hdr = bytes((0xFF, 0xFB, b2, 0x00))  # MPEG1, Layer III, no CRC, stereo
    flen = (144 * bitrate_kbps * 1000 // sample_rate)
    return hdr, flen


def _make_mp3_with_xing(
    *,
    duration_s: float = 210.0,
    bitrate_kbps: int = 320,
    sample_rate: int = 44100,
    audio_payload_len: int = 48 * 1024,
    marker: bytes = b"Xing",
    declared_bytes: int | None = None,
) -> bytes:
    """Build a synthetic MP3 with an authoritative Xing/Info header in frame 0."""
    hdr, flen = _mpeg1_l3_frame_header(bitrate_kbps, sample_rate)
    total_frames = max(1, int(round(duration_s * sample_rate / 1152.0)))
    # Frame 0: 4-byte header + 32-byte stereo side info + Xing/Info + flags(frames|bytes) + values
    flags = 0x0003 if declared_bytes is not None else 0x0001
    xing = marker + struct.pack(">II", flags, total_frames)
    if declared_bytes is not None:
        xing += struct.pack(">I", declared_bytes)
    frame0 = hdr + (b"\x00" * 32) + xing
    frame0 = frame0.ljust(flen, b"\x00")
    data_frame = hdr + (b"\x22" * (flen - 4))
    extra_frames = max(2, audio_payload_len // flen)
    return frame0 + (data_frame * extra_frames)


def _make_raw_cbr_mp3(*, duration_s: float = 30.0, bitrate_kbps: int = 320, sample_rate: int = 44100) -> bytes:
    """Build a raw headerless CBR MP3 whose exact frame count yields *duration_s*."""
    hdr, flen = _mpeg1_l3_frame_header(bitrate_kbps, sample_rate)
    frame = hdr + (b"\x33" * (flen - 4))
    n_frames = max(2, int(round(duration_s * sample_rate / 1152.0)))
    return frame * n_frames


# ---------------------------------------------------------------------------
# 1. Naming Templates, Windows Sanitization & Conflict Avoidance
# ---------------------------------------------------------------------------


def test_render_music_output_path_all_three_templates_and_conflict_avoidance(tmp_path: Path) -> None:
    track = FreeMusicTrack(
        track_id="qq:1001",
        source="qq",
        rid="1001",
        title="渡口",
        artist="蔡琴",
        album="民歌蔡琴",
        duration_s=248,
    )

    p_at = MD.render_music_output_path(tmp_path, track, "flac", naming_template="artist_title")
    assert p_at == tmp_path / "蔡琴 - 渡口.flac"

    p_ta = MD.render_music_output_path(tmp_path, track, ".mp3", naming_template="title_artist")
    assert p_ta == tmp_path / "渡口 - 蔡琴.mp3"

    p_an = MD.render_music_output_path(
        tmp_path,
        track,
        "flac",
        naming_template="album_numbered",
        track_number=3,
    )
    assert p_an == tmp_path / "蔡琴" / "民歌蔡琴" / "03 - 渡口.flac"

    p_an_zero = MD.render_music_output_path(
        tmp_path,
        track,
        "flac",
        naming_template="album_numbered",
        track_number=0,
    )
    assert p_an_zero == tmp_path / "蔡琴" / "民歌蔡琴" / "渡口.flac"

    # Unknown template falls back safely to artist_title
    p_default = MD.render_music_output_path(tmp_path, track, "flac", naming_template="unknown_tpl")
    assert p_default == tmp_path / "蔡琴 - 渡口.flac"

    # Conflict avoidance: stem.flac -> stem (2).flac -> stem (3).flac
    p_at.write_bytes(b"first")
    p_at_2 = MD.render_music_output_path(tmp_path, track, "flac", naming_template="artist_title")
    assert p_at_2 == tmp_path / "蔡琴 - 渡口 (2).flac"
    p_at_2.write_bytes(b"second")
    p_at_3 = MD.render_music_output_path(tmp_path, track, "flac", naming_template="artist_title")
    assert p_at_3 == tmp_path / "蔡琴 - 渡口 (3).flac"


def test_windows_safe_sanitization_reserved_names_traversal_and_long_paths(tmp_path: Path) -> None:
    assert MD.sanitize_filename("CON") == "_CON"
    assert MD.sanitize_filename("prn.flac").startswith("_")
    assert MD.sanitize_filename("AUX") == "_AUX"
    assert MD.sanitize_filename("nul.txt").startswith("_")
    assert MD.sanitize_filename("COM1") == "_COM1"
    assert MD.sanitize_filename("LPT9") == "_LPT9"
    assert MD.sanitize_filename("..") == "audio"
    assert MD.sanitize_filename("...") == "audio"

    unsafe_track = FreeMusicTrack(
        track_id="wy:unsafe",
        source="wy",
        rid="unsafe",
        title='a<b>c:d"e/f\\g|h?i*j\x01...',
        artist="CON",
        album="../../LPT1.",
        duration_s=200,
    )
    p = MD.render_music_output_path(
        tmp_path,
        unsafe_track,
        "flac",
        naming_template="album_numbered",
        track_number=1,
    )
    # Must stay strictly inside tmp_path with no reserved Windows segments or illegal chars
    rel = p.relative_to(tmp_path)
    assert len(rel.parts) == 3
    assert rel.parts[0] == "_CON"
    assert not any(ch in p.name for ch in '<>:"/\\|?*')
    assert ".." not in rel.parts

    # Overlong title is clamped cleanly within Windows path safety margin
    long_track = FreeMusicTrack(
        track_id="qq:long",
        source="qq",
        rid="long",
        title="超长曲目名称" * 50,
        artist="歌手甲" * 25,
        album="专辑乙" * 25,
        duration_s=200,
    )
    p_long = MD.render_music_output_path(
        tmp_path,
        long_track,
        "flac",
        naming_template="album_numbered",
        track_number=12,
    )
    assert len(str(p_long)) <= 240
    assert p_long.suffix == ".flac"


# ---------------------------------------------------------------------------
# 2. Pure-Python FLAC Vorbis Comment (LYRICS/TRACKNUMBER/DATE) & PICTURE Roundtrip
# ---------------------------------------------------------------------------


def test_flac_embed_lyrics_tags_and_cover_roundtrip_preserves_audio_and_existing_blocks(
    tmp_path: Path,
) -> None:
    flac_path = tmp_path / "dukou.flac"
    raw_flac = _make_flac_bytes(
        duration_s=248.0,
        sample_rate=44100,
        audio_payload_len=64 * 1024,
        extra_vorbis_comments=[("ENCODER", "CustomStudioEncoder")],
    )
    flac_path.write_bytes(raw_flac)
    audio_tail_before = raw_flac[-1024:]

    track = FreeMusicTrack(
        track_id="qq:dukou",
        source="qq",
        rid="dukou",
        title="渡口",
        artist="蔡琴",
        album="民歌蔡琴",
        duration_s=248,
    )
    png_cover = _tiny_png_bytes(24, 24)

    ok = MD.embed_lyrics_and_tags(
        flac_path,
        track,
        lyrics_lrc=SAMPLE_SYNCED_LRC,
        cover_bytes=png_cover,
        track_number=1,
        date="1982-09-01",
    )
    assert ok is True

    # Integrity & STREAMINFO exact duration must remain valid after tagging
    report = MD.verify_downloaded_audio_integrity(flac_path, expected_duration_s=248)
    assert report.ok is True
    assert report.codec == "flac"
    assert report.duration_source == "flac_streaminfo"
    assert report.duration_s == pytest.approx(248.0, abs=0.01)
    assert report.sample_rate == 44100

    # Audio frame tail must be byte-for-byte identical
    assert flac_path.read_bytes()[-1024:] == audio_tail_before

    # Full roundtrip check of all Vorbis comments + PICTURE + preserved custom comment
    tags = MD.read_embedded_tags(flac_path)
    assert tags["format"] == "flac"
    assert tags["title"] == "渡口"
    assert tags["artist"] == "蔡琴"
    assert tags["album"] == "民歌蔡琴"
    assert tags["track_number"] == "1"
    assert tags["date"] == "1982-09-01"
    assert tags["has_picture"] is True
    assert tags["picture_mime"] == "image/png"
    assert tags["comments"]["ENCODER"] == "CustomStudioEncoder"
    assert "[00:12.34]让我与你握别" in tags["lyrics"]
    parsed = parse_lrc_text(str(tags["lyrics"]))
    assert len(parsed) == 4
    assert parsed[1].time_ms == 12340
    assert parsed[1].text == "让我与你握别"

    # Re-tagging with updated lyrics & track_number preserves existing PICTURE block
    updated_lrc = "[00:05.00]更新后的同步歌词\n"
    ok2 = MD.embed_lyrics_and_tags(
        flac_path,
        track,
        lyrics_lrc=updated_lrc,
        track_number=2,
        date="1983",
    )
    assert ok2 is True
    tags2 = MD.read_embedded_tags(flac_path)
    assert tags2["has_picture"] is True
    assert tags2["track_number"] == "2"
    assert tags2["date"] == "1983"
    assert tags2["lyrics"] == "[00:05.00]更新后的同步歌词"


# ---------------------------------------------------------------------------
# 3. Pure-Python MP3 ID3v2.3 (USLT/TRCK/TYER) & APIC Roundtrip
# ---------------------------------------------------------------------------


def test_mp3_embed_uslt_trck_tyer_and_apic_roundtrip_and_retag_preserves_cover(
    tmp_path: Path,
) -> None:
    mp3_path = tmp_path / "qingtian.mp3"
    raw_mp3 = _make_mp3_with_xing(duration_s=269.0, bitrate_kbps=320, audio_payload_len=48 * 1024)
    mp3_path.write_bytes(raw_mp3)

    track = FreeMusicTrack(
        track_id="wy:qingtian",
        source="wy",
        rid="qingtian",
        title="晴天",
        artist="周杰伦",
        album="叶惠美",
        duration_s=269,
    )
    jpg_cover = _tiny_jpeg_sof0_bytes(32, 32)
    lrc = "[00:01.20]故事的小黄花\r\n[00:04.50]从出生那年就飘着\r\n"

    ok = MD.embed_lyrics_and_tags(
        mp3_path,
        track,
        lyrics_lrc=lrc,
        cover_bytes=jpg_cover,
        track_number=3,
        date="2003-07-31",
    )
    assert ok is True

    raw_tagged = mp3_path.read_bytes()
    assert raw_tagged.startswith(b"ID3\x03\x00\x00")
    # Original MPEG stream bytes remain intact right after ID3v2.3 header+frames
    id3_size = MD._from_syncsafe_u32(raw_tagged[6:10])
    assert raw_tagged[10 + id3_size :] == raw_mp3

    # Integrity & Xing duration remain valid even with ID3v2.3 prepended
    rep = MD.verify_downloaded_audio_integrity(mp3_path, expected_duration_s=269)
    assert rep.ok is True
    assert rep.codec == "mp3"
    assert rep.duration_source == "mp3_xing"
    assert rep.duration_s == pytest.approx(269.0, abs=0.2)

    tags = MD.read_embedded_tags(mp3_path)
    assert tags["format"] == "mp3"
    assert tags["title"] == "晴天"
    assert tags["artist"] == "周杰伦"
    assert tags["album"] == "叶惠美"
    assert tags["track_number"] == "3"
    assert tags["date"] == "2003"
    assert tags["has_picture"] is True
    assert tags["picture_mime"] == "image/jpeg"
    assert tags["lyrics"] == "[00:01.20]故事的小黄花\n[00:04.50]从出生那年就飘着"
    assert set(tags["frame_ids"]) >= {"TIT2", "TPE1", "TALB", "TRCK", "TYER", "USLT", "APIC"}

    # Re-tagging lyrics without passing cover_bytes must preserve existing APIC cover
    ok2 = MD.embed_lyrics_and_tags(
        mp3_path,
        track,
        lyrics_lrc="[00:10.00]刮风这天我试过握着你手",
        track_number=4,
        date="2004",
    )
    assert ok2 is True
    tags2 = MD.read_embedded_tags(mp3_path)
    assert tags2["has_picture"] is True
    assert tags2["picture_mime"] == "image/jpeg"
    assert tags2["track_number"] == "4"
    assert tags2["date"] == "2004"
    assert tags2["lyrics"] == "[00:10.00]刮风这天我试过握着你手"


# ---------------------------------------------------------------------------
# 4. Atomic .lrc Sidecar Writing & ENOSPC Rollback
# ---------------------------------------------------------------------------


def test_write_lrc_sidecar_atomic_and_enospc_rollback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    audio_path = tmp_path / "蔡琴 - 渡口.flac"
    audio_path.write_bytes(_make_flac_bytes(duration_s=248.0))
    track = FreeMusicTrack("qq:1", "qq", "1", "渡口", "蔡琴", "民歌蔡琴", duration_s=248)

    # Empty lyrics writes nothing
    assert MD.write_lrc_sidecar(audio_path, "   \r\n  ") is None
    assert not audio_path.with_suffix(".lrc").exists()

    # Valid synced lyrics writes atomic UTF-8 .lrc compatible with music_library_store
    lrc_path = MD.write_lrc_sidecar(audio_path, "\ufeff" + SAMPLE_SYNCED_LRC.replace("\n", "\r\n"), track=track, include_headers=True)
    assert lrc_path == audio_path.with_suffix(".lrc")
    assert lrc_path.is_file()
    text = lrc_path.read_text(encoding="utf-8")
    assert text.startswith("[ti:渡口]\n[ar:蔡琴]\n[al:民歌蔡琴]\n")
    assert "[00:16.80]再轻轻抽出我的手" in text
    assert not list(tmp_path.glob("*.part"))

    parsed_lines = load_lrc_for_track(audio_path)
    assert len(parsed_lines) == 4
    assert parsed_lines[2].text == "再轻轻抽出我的手"

    # Simulated ENOSPC during os.replace preserves old .lrc and cleans up .part temp file
    original_content = lrc_path.read_text(encoding="utf-8")

    def _boom_replace(_src, _dst):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "replace", _boom_replace)
    with pytest.raises(OSError) as exc_info:
        MD.write_lrc_sidecar(audio_path, "[00:01.00]新歌词")
    assert exc_info.value.errno == errno.ENOSPC
    assert lrc_path.read_text(encoding="utf-8") == original_content
    assert not list(tmp_path.glob("*.part"))
    assert not list(tmp_path.glob(".*.part"))


# ---------------------------------------------------------------------------
# 5. Audio Frame & Header Duration Integrity Verification
# ---------------------------------------------------------------------------


def test_verify_downloaded_audio_integrity_flac_and_mp3_vip_trial_rejection(tmp_path: Path) -> None:
    # 5a. Valid 240s FLAC -> accepted
    good_flac = tmp_path / "good.flac"
    good_flac.write_bytes(_make_flac_bytes(duration_s=240.0, sample_rate=48000, audio_payload_len=64 * 1024))
    rep_good = MD.verify_downloaded_audio_integrity(good_flac, expected_duration_s=240, actual_quality="hires")
    assert bool(rep_good) is True
    assert rep_good.ok is True
    assert rep_good.duration_s == pytest.approx(240.0, abs=0.01)
    assert rep_good.sample_rate == 48000

    # 5b. Disguised 30s VIP FLAC (even > 1.5 MB size!) on 240s track -> REJECTED!
    vip_flac = tmp_path / "vip30.flac"
    vip_flac.write_bytes(_make_flac_bytes(duration_s=30.0, sample_rate=44100, audio_payload_len=1600 * 1024))
    rep_vip_flac = MD.verify_downloaded_audio_integrity(vip_flac, expected_duration_s=240, actual_quality="lossless")
    assert bool(rep_vip_flac) is False
    assert rep_vip_flac.is_vip_preview is True
    assert rep_vip_flac.duration_s == pytest.approx(30.0, abs=0.05)

    # 5c. Disguised 42s VIP FLAC (< 45s) on 180s track -> REJECTED!
    vip42_flac = tmp_path / "vip42.flac"
    vip42_flac.write_bytes(_make_flac_bytes(duration_s=42.0, sample_rate=44100, audio_payload_len=1800 * 1024))
    rep_vip42 = MD.verify_downloaded_audio_integrity(vip42_flac, expected_duration_s=180)
    assert rep_vip42.ok is False and rep_vip42.is_vip_preview is True

    # 5d. Genuine short track (35s interlude, expected < 90s) -> ACCEPTED!
    short_interlude = tmp_path / "interlude.flac"
    short_interlude.write_bytes(_make_flac_bytes(duration_s=30.0, sample_rate=44100, audio_payload_len=48 * 1024))
    assert MD.verify_downloaded_audio_integrity(short_interlude, expected_duration_s=35).ok is True

    # 5e. Disguised 30s MP3 with Xing header (1.2 MB @ 320 kbps) on 210s track -> REJECTED!
    vip_xing = tmp_path / "vip30_xing.mp3"
    vip_xing.write_bytes(_make_mp3_with_xing(duration_s=30.0, bitrate_kbps=320, audio_payload_len=1200 * 1024))
    rep_xing = MD.verify_downloaded_audio_integrity(vip_xing, expected_duration_s=210, actual_quality="exhigh")
    assert rep_xing.ok is False
    assert rep_xing.is_vip_preview is True
    assert rep_xing.duration_source == "mp3_xing"
    assert rep_xing.duration_s == pytest.approx(30.0, abs=0.2)

    # 5f. Disguised 30s raw headerless 320 kbps CBR MP3 (1.2 MB!) on 210s track -> REJECTED!
    vip_cbr = tmp_path / "vip30_cbr.mp3"
    vip_cbr.write_bytes(_make_raw_cbr_mp3(duration_s=30.0, bitrate_kbps=320))
    rep_cbr = MD.verify_downloaded_audio_integrity(vip_cbr, expected_duration_s=210, actual_quality="exhigh")
    assert rep_cbr.ok is False
    assert rep_cbr.is_vip_preview is True
    assert rep_cbr.duration_source == "mp3_frames"
    assert rep_cbr.duration_s == pytest.approx(30.0, abs=0.3)

    # 5g. Truncated CDN stream where Xing header declares 4 MB but only 64 KB arrived -> REJECTED!
    trunc_xing = tmp_path / "trunc_xing.mp3"
    trunc_xing.write_bytes(
        _make_mp3_with_xing(duration_s=210.0, bitrate_kbps=320, audio_payload_len=64 * 1024, declared_bytes=4_000_000)
    )
    rep_trunc = MD.verify_downloaded_audio_integrity(trunc_xing, expected_duration_s=210)
    assert rep_trunc.ok is False
    assert "截断" in rep_trunc.reason

    # 5h. Declared Content-Length mismatch -> REJECTED!
    rep_cl = MD.verify_downloaded_audio_integrity(good_flac, expected_duration_s=240, declared_content_length=10_000_000)
    assert rep_cl.ok is False

    # 5i. Truncated FLAC with header only (zero audio frames) -> REJECTED!
    no_audio_flac = tmp_path / "no_audio.flac"
    no_audio_flac.write_bytes(_make_flac_bytes(duration_s=240.0, audio_payload_len=0)[:42] + b"")
    assert MD.verify_downloaded_audio_integrity(no_audio_flac, min_bytes=16).ok is False


# ---------------------------------------------------------------------------
# 6. Pre-Commit VIP Rejection, Candidate Fallback, Naming Template & LRC E2E
# ---------------------------------------------------------------------------


def test_download_rejects_vip_preview_before_rename_falls_back_to_candidate_and_writes_lrc(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vip_flac = _make_flac_bytes(duration_s=30.0, sample_rate=44100, audio_payload_len=1200 * 1024)
    vip_mp3 = _make_mp3_with_xing(duration_s=30.0, bitrate_kbps=320, audio_payload_len=1200 * 1024)
    trunc_mp3 = _make_mp3_with_xing(duration_s=220.0, bitrate_kbps=128, audio_payload_len=40 * 1024)
    full_flac = _make_flac_bytes(duration_s=248.0, sample_rate=44100, audio_payload_len=900 * 1024)
    png_cover = _tiny_png_bytes(24, 24)
    monkeypatch.setattr(MD.music_artwork, "fetch_cover_bytes", lambda _u, **_kw: png_cover)

    replace_targets: list[Path] = []
    real_replace = os.replace

    def _spy_replace(src, dst):
        dst_p = Path(dst)
        if not dst_p.name.endswith(".lrc"):
            replace_targets.append(dst_p)
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", _spy_replace)

    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return None

        def do_GET(self):
            if self.path == "/vip30.flac":
                self.send_response(200)
                self.send_header("Content-Type", "audio/flac")
                self.send_header("Content-Length", str(len(vip_flac)))
                self.end_headers()
                self.wfile.write(vip_flac)
            elif self.path == "/vip30.mp3":
                self.send_response(200)
                self.send_header("Content-Type", "audio/mpeg")
                self.send_header("Content-Length", str(len(vip_mp3)))
                self.end_headers()
                self.wfile.write(vip_mp3)
            elif self.path == "/truncated.mp3":
                # Declares 500 KB Content-Length but drops after 40 KB every time
                self.send_response(200)
                self.send_header("Content-Type", "audio/mpeg")
                self.send_header("Content-Length", "500000")
                self.end_headers()
                self.wfile.write(trunc_mp3)
            elif self.path == "/mirror_full.flac":
                self.send_response(200)
                self.send_header("Content-Type", "audio/flac")
                self.send_header("Content-Length", str(len(full_flac)))
                self.end_headers()
                self.wfile.write(full_flac)
            else:
                self.send_response(404)
                self.end_headers()

    srv = _ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        primary = FreeMusicTrack(
            track_id="qq:dukou_vip",
            source="qq",
            rid="dukou_vip",
            title="渡口",
            artist="蔡琴",
            album="民歌蔡琴",
            duration_s=248,
            cover_url=f"http://127.0.0.1:{port}/cover.png",
            source_label="QQ音乐",
        )
        mirror = FreeMusicTrack(
            track_id="wy:dukou_full",
            source="wy",
            rid="dukou_full",
            title="渡口",
            artist="蔡琴",
            album="民歌蔡琴",
            duration_s=248,
            cover_url=f"http://127.0.0.1:{port}/cover.png",
            source_label="网易云",
        )
        attempts: list[tuple[str, str]] = []

        class _Hub:
            def resolve_stream(self, tr, *, quality="lossless", **_kw):
                attempts.append((tr.track_id, quality))
                if tr.track_id == primary.track_id:
                    if quality == "lossless":
                        return ResolvedStream(
                            url=f"http://127.0.0.1:{port}/vip30.flac",
                            actual_quality="lossless",
                            badge_text="FLAC",
                            codec="flac",
                            source="qq",
                            source_label="QQ音乐",
                        )
                    if quality == "exhigh":
                        return ResolvedStream(
                            url=f"http://127.0.0.1:{port}/vip30.mp3",
                            actual_quality="exhigh",
                            badge_text="320k",
                            codec="mp3",
                            source="qq",
                            source_label="QQ音乐",
                        )
                    return ResolvedStream(
                        url=f"http://127.0.0.1:{port}/truncated.mp3",
                        actual_quality="standard",
                        badge_text="128k",
                        codec="mp3",
                        source="qq",
                        source_label="QQ音乐",
                    )
                return ResolvedStream(
                    url=f"http://127.0.0.1:{port}/mirror_full.flac",
                    actual_quality="lossless",
                    badge_text="FLAC",
                    codec="flac",
                    source="wy",
                    source_label="网易云",
                )

            def search_tracks(self, _query, **_kw):
                return [mirror]

        res = MD.download_aggregated_track(
            primary,
            dest_dir=tmp_path,
            quality="lossless",
            hub=_Hub(),
            naming_template="album_numbered",
            track_number=2,
            date="1982",
            lyrics_lrc=SAMPLE_SYNCED_LRC,
            embed_metadata=True,
            embed_lyrics=True,
            lrc_sidecar=True,
            fetch_cover=True,
        )
        assert res.ok is True, res.error
        assert attempts == [
            ("qq:dukou_vip", "lossless"),
            ("qq:dukou_vip", "exhigh"),
            ("qq:dukou_vip", "standard"),
            ("wy:dukou_full", "lossless"),
        ]
        saved = res.saved_paths[0]
        assert saved == tmp_path / "蔡琴" / "民歌蔡琴" / "02 - 渡口 [FLAC].flac"
        assert res.duration_s == pytest.approx(248.0, abs=0.05)
        assert res.tagged is True
        assert res.lyrics_embedded is True
        assert res.lrc_path == saved.with_suffix(".lrc")
        assert res.lrc_path.is_file()

        # Verify VIP clips & truncated MP3 were NEVER renamed onto final target paths!
        assert all(p.suffix == ".flac" for p in replace_targets)
        # Zero leftover .part or .tmp files anywhere
        assert not list(tmp_path.rglob("*.part"))
        assert not list(tmp_path.rglob("*.tmp"))

        # Verify embedded Vorbis LYRICS + TRACKNUMBER + DATE + PICTURE + sidecar LRC
        tags = MD.read_embedded_tags(saved)
        assert tags["track_number"] == "2"
        assert tags["date"] == "1982"
        assert tags["has_picture"] is True
        assert "[00:12.34]让我与你握别" in tags["lyrics"]
        assert "[00:22.15]知道思念从此生根" in res.lrc_path.read_text(encoding="utf-8")
    finally:
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------------------
# 7. ENOSPC Rollback Across Download Stream & Metadata Tagging
# ---------------------------------------------------------------------------


def test_download_enospc_rollback_cleans_part_and_stops_immediately(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    full_flac = _make_flac_bytes(duration_s=240.0, audio_payload_len=128 * 1024)

    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return None

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "audio/flac")
            self.send_header("Content-Length", str(len(full_flac)))
            self.end_headers()
            self.wfile.write(full_flac)

    srv = _ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        resolve_calls = 0

        class _Hub:
            def resolve_stream(self, _tr, *, quality="lossless", **_kw):
                nonlocal resolve_calls
                resolve_calls += 1
                return ResolvedStream(
                    url=f"http://127.0.0.1:{port}/track_{quality}.flac",
                    actual_quality=quality,
                    badge_text="FLAC",
                    codec="flac",
                    source="qq",
                    source_label="QQ音乐",
                )

            def search_tracks(self, *_a, **_kw):
                raise AssertionError("ENOSPC must abort immediately without cross-source search")

        def _enospc_replace(_src, _dst):
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(os, "replace", _enospc_replace)

        track = FreeMusicTrack("qq:enospc", "qq", "enospc", "测试曲目", "测试歌手", "测试专辑", duration_s=240)
        res = MD.download_aggregated_track(track, dest_dir=tmp_path, quality="lossless", hub=_Hub())
        assert res.ok is False
        assert "ENOSPC" in res.error or "磁盘空间不足" in res.error
        assert resolve_calls == 1, "ENOSPC must abort immediately instead of retrying lower tiers"
        assert not list(tmp_path.rglob("*.flac"))
        assert not list(tmp_path.rglob("*.part"))
    finally:
        srv.shutdown()
        srv.server_close()


def test_tag_enospc_rollback_leaves_original_flac_and_mp3_intact(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    track = FreeMusicTrack("qq:t", "qq", "t", "歌名", "歌手", "专辑", duration_s=200)
    flac_file = tmp_path / "safe.flac"
    orig_flac = _make_flac_bytes(duration_s=200.0, audio_payload_len=32 * 1024)
    flac_file.write_bytes(orig_flac)

    mp3_file = tmp_path / "safe.mp3"
    orig_mp3 = _make_mp3_with_xing(duration_s=200.0, audio_payload_len=32 * 1024)
    mp3_file.write_bytes(orig_mp3)

    def _enospc_replace(_src, _dst):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "replace", _enospc_replace)

    with pytest.raises(OSError) as e1:
        MD.embed_lyrics_and_tags(flac_file, track, lyrics_lrc=SAMPLE_SYNCED_LRC, track_number=1, date="2025")
    assert e1.value.errno == errno.ENOSPC
    assert flac_file.read_bytes() == orig_flac
    assert not list(tmp_path.glob("*.tmp"))
    assert not list(tmp_path.glob(".*.tmp"))

    with pytest.raises(OSError) as e2:
        MD.embed_lyrics_and_tags(mp3_file, track, lyrics_lrc=SAMPLE_SYNCED_LRC, track_number=1, date="2025")
    assert e2.value.errno == errno.ENOSPC
    assert mp3_file.read_bytes() == orig_mp3
    assert not list(tmp_path.glob("*.tmp"))
    assert not list(tmp_path.glob(".*.tmp"))


# ---------------------------------------------------------------------------
# 8. music_artwork Helpers: Image Inspection & LRC Normalization / Mocked Fetch
# ---------------------------------------------------------------------------


def test_music_artwork_image_info_and_lrc_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    assert MA.inspect_image_info(_tiny_png_bytes(18, 22)) == ("image/png", 18, 22)
    assert MA.inspect_image_info(_tiny_jpeg_sof0_bytes(64, 48)) == ("image/jpeg", 64, 48)
    gif = b"GIF89a" + struct.pack("<HH", 40, 30) + b"\x00\x00\x00"
    assert MA.inspect_image_info(gif) == ("image/gif", 40, 30)
    assert MA.inspect_image_info(b"not-an-image") == ("", 0, 0)

    assert MA.normalize_lrc_lyrics("\ufeff[00:01.00]Rock &amp; Roll\r\n[00:03.00]It&apos;s fine  \r\n\r\n") == (
        "[00:01.00]Rock & Roll\n[00:03.00]It's fine"
    )

    MA.clear_cover_cache()
    calls: list[str] = []

    def _fake_fetch_json(url: str, **_kw):
        calls.append(url)
        if "music.163.com/api/song/lyric" in url:
            return {"lrc": {"lyric": "[00:02.00]网易云测试歌词\r\n"}}
        if "c.y.qq.com/lyric/" in url:
            b64 = base64.b64encode("[00:04.00]QQ音乐测试歌词".encode("utf-8")).decode("ascii")
            return {"lyric": b64}
        return None

    monkeypatch.setattr(MA, "_fetch_json_pinned", _fake_fetch_json)
    wy_lrc = MA.fetch_track_lrc(source="wy", rid="186016")
    assert wy_lrc == "[00:02.00]网易云测试歌词"
    # Second call served from RAM cache
    assert MA.fetch_track_lrc(source="wy", rid="186016") == wy_lrc
    assert len(calls) == 1

    qq_lrc = MA.fetch_track_lrc(source="qq", rid="0039MnYb0qxYhV")
    assert qq_lrc == "[00:04.00]QQ音乐测试歌词"
    assert len(calls) == 2

    # Invalid rid/source cleanly returns empty without network call
    assert MA.fetch_track_lrc(source="wy", rid="not_numeric") == ""
    assert MA.fetch_track_lrc(source="qq", rid="bad") == ""
    assert len(calls) == 2


def test_mp3_vbri_and_vbr_unindexed_duration_and_attached_candidates_fallback(
    tmp_path: Path,
) -> None:
    # VBRI 30s VIP preview MP3 -> rejected on 200s track
    hdr, flen = _mpeg1_l3_frame_header(320, 44100)
    vbri_frames = int(round(30.0 * 44100 / 1152.0))
    vbri = b"VBRI" + struct.pack(">HHHII", 1, 0, 100, 1_200_000, vbri_frames)
    frame0 = (hdr + (b"\x00" * 32) + vbri).ljust(flen, b"\x00")
    data_frame = hdr + (b"\x44" * (flen - 4))
    vbri_mp3 = tmp_path / "vip_vbri.mp3"
    vbri_mp3.write_bytes(frame0 + data_frame * 1150)
    rep_vbri = MD.verify_downloaded_audio_integrity(vbri_mp3, expected_duration_s=200)
    assert rep_vbri.ok is False
    assert rep_vbri.is_vip_preview is True
    assert rep_vbri.duration_source == "mp3_vbri"
    assert rep_vbri.duration_s == pytest.approx(30.0, abs=0.2)

    # Unindexed VBR MP3 (mixed 128k / 192k frames, no Xing header) -> frame-walked exact duration
    hdr128, flen128 = _mpeg1_l3_frame_header(128, 44100)
    hdr192, flen192 = _mpeg1_l3_frame_header(192, 44100)
    f128 = hdr128 + (b"\x55" * (flen128 - 4))
    f192 = hdr192 + (b"\x66" * (flen192 - 4))
    # 574 pairs = 1148 frames ~= 30.0s -> rejected on 200s track
    vbr_vip = tmp_path / "vip_vbr.mp3"
    vbr_vip.write_bytes((f128 + f192) * 574)
    rep_vbr = MD.verify_downloaded_audio_integrity(vbr_vip, expected_duration_s=200)
    assert rep_vbr.ok is False
    assert rep_vbr.is_vip_preview is True
    assert rep_vbr.duration_source == "mp3_frames"
    assert rep_vbr.frame_count == 1148
    assert rep_vbr.duration_s == pytest.approx(30.0, abs=0.1)


def test_stream_mid_write_enospc_cleans_part_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    payload = _make_flac_bytes(duration_s=240.0, audio_payload_len=128 * 1024)

    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return None

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "audio/flac")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    srv = _ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        real_open = open

        class _EnospcWriter:
            def __init__(self, inner):
                self._inner = inner
                self._writes = 0

            def write(self, data):
                self._writes += 1
                if self._writes >= 2:
                    raise OSError(errno.ENOSPC, "No space left on device")
                return self._inner.write(data)

            def flush(self):
                return self._inner.flush()

            def fileno(self):
                return self._inner.fileno()

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return self._inner.__exit__(*args)

        def _patched_open(file, mode="r", *args, **kwargs):
            fh = real_open(file, mode, *args, **kwargs)
            if "w" in str(mode) and str(file).endswith(".part"):
                return _EnospcWriter(fh)
            return fh

        monkeypatch.setattr("builtins.open", _patched_open)
        dest = tmp_path / "enospc_mid.flac"
        with pytest.raises(OSError) as exc_info:
            MD._stream_url_to_file(f"http://127.0.0.1:{port}/audio.flac", dest)
        assert exc_info.value.errno == errno.ENOSPC
        assert not dest.exists()
        assert not list(tmp_path.glob("*.part"))
        assert not list(tmp_path.glob(".*.part"))
    finally:
        srv.shutdown()
        srv.server_close()

