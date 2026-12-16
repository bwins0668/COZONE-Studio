"""COZONE v1.1.7 R20 regression suite: Universal HiFi Prefs Aliases, Multi-Encoding CUE & Scanner Resilience."""
from __future__ import annotations

from dataclasses import replace as dc_replace
import json
from pathlib import Path
import struct
import zipfile

import pytest

from cozone.core import config_backup, diagnostics
from cozone.core import cue_sheet as CS
from cozone.core import music_local_hifi_scanner as MLS
from cozone.core import music_playback as MP
from cozone.core.music_playback import (
    HIFI_DSP_PRESET_ALIASES,
    HIFI_DSP_PRESET_IDS,
    HIFI_EARPAD_MODES,
    HIFI_HD490_PAD_MODES,
    HIFI_PREFS_FILENAME,
    HiFiAudioPrefs,
    load_hifi_audio_prefs,
    normalize_hifi_dsp_preset_id,
    normalize_hifi_earpad_mode,
    save_hifi_audio_prefs,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# Minimal pure-Python binary audio header builders (100% offline, zero FFmpeg)
# ---------------------------------------------------------------------------


def _build_flac_bytes(
    *,
    sample_rate: int = 96000,
    channels: int = 2,
    bit_depth: int = 24,
    duration_s: int = 240,
) -> bytes:
    total_samples = sample_rate * duration_s
    packed = (
        ((sample_rate & 0xFFFFF) << 44)
        | (((channels - 1) & 0x7) << 41)
        | (((bit_depth - 1) & 0x1F) << 36)
        | (total_samples & 0xFFFFFFFFF)
    )
    streaminfo = struct.pack(">HH", 4096, 4096) + b"\x00" * 6 + packed.to_bytes(8, "big") + b"\x11" * 16
    return b"fLaC" + bytes([0x80, 0x00, 0x00, 34]) + streaminfo + b"\x00" * 64


def _build_wav_bytes(
    *,
    sample_rate: int = 48000,
    channels: int = 2,
    bit_depth: int = 24,
    duration_s: int = 180,
) -> bytes:
    block_align = channels * (bit_depth // 8)
    byte_rate = sample_rate * block_align
    data_size = byte_rate * duration_s
    fmt_body = struct.pack("<HHIIHH", 1, channels, sample_rate, byte_rate, block_align, bit_depth)
    payload = b"fmt " + struct.pack("<I", len(fmt_body)) + fmt_body + b"data" + struct.pack("<I", data_size) + b"\x00" * 64
    return b"RIFF" + struct.pack("<I", 4 + len(payload)) + b"WAVE" + payload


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


def _build_wavpack_bytes(
    *,
    sample_rate: int = 96000,
    channels: int = 2,
    bit_depth: int = 24,
    duration_s: int = 240,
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


# ---------------------------------------------------------------------------
# 1. Universal HiFi Prefs Aliases (earpad_mode + DSP preset IDs + backup compat)
# ---------------------------------------------------------------------------


def test_hifi_prefs_earpad_mode_alias_property_and_constructor() -> None:
    assert HIFI_EARPAD_MODES == HIFI_HD490_PAD_MODES == ("producing", "mixing")

    default_prefs = HiFiAudioPrefs()
    assert default_prefs.earpad_mode == "producing"
    assert default_prefs.hd490_pad_mode == "producing"

    # Constructor accepts earpad_mode kwarg and aliases cleanly with hd490_pad_mode
    p_mix = HiFiAudioPrefs(earpad_mode="mixing")
    assert p_mix.earpad_mode == "mixing"
    assert p_mix.hd490_pad_mode == "mixing"
    assert p_mix == HiFiAudioPrefs(hd490_pad_mode="mixing")

    # Universal material synonyms normalize deterministically
    assert normalize_hifi_earpad_mode("velour") == "producing"
    assert normalize_hifi_earpad_mode("producing_velour") == "producing"
    assert normalize_hifi_earpad_mode("fabric") == "mixing"
    assert normalize_hifi_earpad_mode("mixing_fabric") == "mixing"
    assert normalize_hifi_earpad_mode("invalid_pad") == "producing"
    assert normalize_hifi_earpad_mode(None) == "producing"

    p_fab = HiFiAudioPrefs(earpad_mode="FABRIC")
    assert p_fab.earpad_mode == "mixing"
    assert p_fab.hd490_pad_mode == "mixing"

    # Setter updates hd490_pad_mode and coerces invalid values safely
    p_fab.earpad_mode = "velour"
    assert p_fab.hd490_pad_mode == "producing"
    assert p_fab.earpad_mode == "producing"

    p_fab.earpad_mode = "mixing_fabric"
    assert p_fab.hd490_pad_mode == "mixing"
    p_fab.earpad_mode = "bogus_mode"
    assert p_fab.hd490_pad_mode == "producing"

    # Dataclass replace remains 100% compatible
    replaced = dc_replace(p_fab, hd490_pad_mode="mixing", dsp_preset_id="open_velour_ref")
    assert replaced.earpad_mode == "mixing"
    assert replaced.dsp_preset_id == "hd490_producing_ref"


@pytest.mark.parametrize(
    "input_id,expected_canonical",
    [
        ("hd490_producing_ref", "hd490_producing_ref"),
        ("hd490_mixing_pleasure", "hd490_mixing_pleasure"),
        ("hd490_ta22_tube_synergy", "hd490_ta22_tube_synergy"),
        ("open_velour_ref", "hd490_producing_ref"),
        ("OPEN_VELOUR_REF", "hd490_producing_ref"),
        (" open_fabric_studio ", "hd490_mixing_pleasure"),
        ("tube_hybrid_synergy", "hd490_ta22_tube_synergy"),
        ("TUBE_HYBRID_SYNERGY", "hd490_ta22_tube_synergy"),
        ("bit_perfect_bypass", "bit_perfect_bypass"),
        ("classical_wide_stage", "classical_wide_stage"),
        ("audiophile_vocal_intimate", "audiophile_vocal_intimate"),
        ("custom_peq", "custom_peq"),
        ("nonexistent_preset", "bit_perfect_bypass"),
        ("", "bit_perfect_bypass"),
        (None, "bit_perfect_bypass"),
    ],
)
def test_hifi_dsp_preset_alias_normalization(input_id: object, expected_canonical: str) -> None:
    assert normalize_hifi_dsp_preset_id(input_id) == expected_canonical
    prefs = HiFiAudioPrefs(dsp_preset_id=input_id)  # type: ignore[arg-type]
    assert prefs.dsp_preset_id == expected_canonical
    assert prefs.dsp_preset_id in HIFI_DSP_PRESET_IDS

    # from_dict roundtrip accepts both legacy and clean aliases
    from_d = HiFiAudioPrefs.from_dict({"schema_version": 1, "dsp_preset_id": input_id})
    assert from_d.dsp_preset_id == expected_canonical
    assert from_d.to_dict()["dsp_preset_id"] == expected_canonical


def test_hifi_prefs_alias_disk_roundtrip_and_config_backup_compat(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert HIFI_DSP_PRESET_ALIASES == {
        "open_velour_ref": "hd490_producing_ref",
        "open_fabric_studio": "hd490_mixing_pleasure",
        "tube_hybrid_synergy": "hd490_ta22_tube_synergy",
    }

    monkeypatch.setattr(config_backup.time, "time", lambda: 1_800_777_000.0)

    src_universal = tmp_path / "src_universal"
    src_legacy = tmp_path / "src_legacy"
    dst_restore = tmp_path / "dst_restore"
    for d in (src_universal, src_legacy, dst_restore):
        d.mkdir()

    # Keep settings.json present in both profiles to verify 100% compatibility
    settings_payload = {"theme": "obsidian", "max_tasks": 4}
    (src_universal / "settings.json").write_text(json.dumps(settings_payload), encoding="utf-8")
    (src_legacy / "settings.json").write_text(json.dumps(settings_payload), encoding="utf-8")

    # Universal alias JSON on disk
    (src_universal / HIFI_PREFS_FILENAME).write_text(
        json.dumps(
            {
                "schema_version": 1,
                "transport_mode": "wasapi_exclusive",
                "preferred_device_id": "{0.0.0.00000000}.{machine-u}",
                "dsp_preset_id": "tube_hybrid_synergy",
                "earpad_mode": "fabric",
                "crossfeed_enabled": True,
                "crossfeed_strength": 0.22,
                "preferred_quality": "hires",
            }
        ),
        encoding="utf-8",
    )

    # Legacy JSON on disk representing the exact same logical preferences
    (src_legacy / HIFI_PREFS_FILENAME).write_text(
        json.dumps(
            {
                "schema_version": 1,
                "transport_mode": "wasapi_exclusive",
                "preferred_device_id": "{0.0.0.00000000}.{machine-l}",
                "dsp_preset_id": "hd490_ta22_tube_synergy",
                "hd490_pad_mode": "mixing",
                "crossfeed_enabled": True,
                "crossfeed_strength": 0.22,
                "preferred_quality": "hires",
            }
        ),
        encoding="utf-8",
    )

    loaded_u = load_hifi_audio_prefs(src_universal / HIFI_PREFS_FILENAME)
    loaded_l = load_hifi_audio_prefs(src_legacy / HIFI_PREFS_FILENAME)
    assert loaded_u.dsp_preset_id == loaded_l.dsp_preset_id == "hd490_ta22_tube_synergy"
    assert loaded_u.earpad_mode == loaded_l.earpad_mode == "mixing"
    assert loaded_u.hd490_pad_mode == loaded_l.hd490_pad_mode == "mixing"
    assert loaded_u.is_bit_perfect_configured() is False

    # Saving back normalizes cleanly and round-trips losslessly
    roundtrip_file = tmp_path / "saved_alias.json"
    save_hifi_audio_prefs(
        HiFiAudioPrefs(dsp_preset_id="open_velour_ref", earpad_mode="velour", preferred_quality="lossless"),
        roundtrip_file,
    )
    reloaded = load_hifi_audio_prefs(roundtrip_file)
    assert reloaded.dsp_preset_id == "hd490_producing_ref"
    assert reloaded.earpad_mode == "producing"
    assert reloaded.preferred_quality == "lossless"

    # Both universal and legacy profiles produce byte-identical anonymized migration capsules
    zip_u = tmp_path / "cap_u.zip"
    zip_l = tmp_path / "cap_l.zip"
    config_backup.export_migration_capsule(zip_u, base_dir=src_universal, include_sensitive=False)
    config_backup.export_migration_capsule(zip_l, base_dir=src_legacy, include_sensitive=False)
    with zipfile.ZipFile(zip_u, "r") as zu, zipfile.ZipFile(zip_l, "r") as zl:
        assert zu.read("bundle.json") == zl.read("bundle.json")
        assert zu.read("manifest.json") == zl.read("manifest.json")

    # Restore onto machine with existing local device ID preserves local device ID & restores settings + prefs
    keep_local = "{0.0.0.00000000}.{target-dac-local}"
    save_hifi_audio_prefs(HiFiAudioPrefs(preferred_device_id=keep_local), dst_restore / HIFI_PREFS_FILENAME)
    config_backup.restore_backup(zip_u, base_dir=dst_restore)

    restored = load_hifi_audio_prefs(dst_restore / HIFI_PREFS_FILENAME)
    assert restored.preferred_device_id == keep_local
    assert restored.dsp_preset_id == "hd490_ta22_tube_synergy"
    assert restored.earpad_mode == "mixing"
    assert json.loads((dst_restore / "settings.json").read_text(encoding="utf-8")) == settings_payload

    diag = diagnostics.collect_hifi_audio_summary(dst_restore, endpoints=[])
    assert diag["dsp_preset_id"] == "hd490_ta22_tube_synergy"
    assert keep_local not in json.dumps(diag, ensure_ascii=False)


# ---------------------------------------------------------------------------
# 2. Multi-Encoding CUE Parsing (UTF-8-SIG, GB18030, Big5, Shift-JIS + corrupt byte resilience)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "enc_label,codec,performer,album,track_title",
    [
        ("utf-8-sig", "utf-8-sig", "蔡琴", "民歌蔡琴母带版", "被遗忘的时光"),
        ("gb18030", "gb18030", "周杰伦", "叶惠美无损原盘", "晴天"),
        ("gb18030", "gb18030", "邓丽君", "淡淡幽情发烧精选", "但愿人长久"),
        ("big5", "big5", "張學友", "臺灣發燒原盤典藏專輯", "一路上有你"),
        ("big5", "big5", "陳百強", "一生何求典藏版", "偏偏喜歡你"),
        ("shift_jis", "cp932", "宇多田ヒカル", "ファーストラヴ・リマスター", "オートマティック"),
        ("shift_jis", "cp932", "久石譲", "天空の城ラピュタ", "君をのせて"),
    ],
)
def test_cue_multi_encoding_clean_and_stray_byte_recovery(
    tmp_path: Path,
    enc_label: str,
    codec: str,
    performer: str,
    album: str,
    track_title: str,
) -> None:
    cue_text = (
        f'PERFORMER "{performer}"\n'
        f'TITLE "{album}"\n'
        'FILE "CDImage.WAV" WAVE\n'
        '  TRACK 01 AUDIO\n'
        f'    TITLE "{track_title}"\n'
        '    INDEX 01 00:00:00\n'
    )
    raw = cue_text.encode(codec)
    decoded, detected = CS.decode_cue_bytes_with_encoding(raw)
    assert detected == enc_label
    sheet = CS.parse_cue_text(decoded)
    assert sheet.performer == performer
    assert sheet.title == album
    assert len(sheet.tracks) == 1
    assert sheet.tracks[0].title == track_title

    # Also test stray invalid byte in REM comment for legacy CJK encodings (common in Baidu Netdisk rips)
    if enc_label in ("gb18030", "big5", "shift_jis"):
        raw_corrupt = b'REM COMMENT "rip\x81"\n' + raw
        dec_c, det_c = CS.decode_cue_bytes_with_encoding(raw_corrupt)
        assert det_c == enc_label
        sheet_c = CS.parse_cue_text(dec_c)
        assert sheet_c.performer == performer
        assert sheet_c.title == album
        assert sheet_c.tracks[0].title == track_title

    # Direct UTF-8-SIG BOM string passed straight to parse_cue_text must NOT drop first directive
    sheet_bom = CS.parse_cue_text("\ufeff" + cue_text)
    assert sheet_bom.performer == performer
    assert sheet_bom.title == album


# ---------------------------------------------------------------------------
# 3. Case-Insensitive .flac/.wav/.ape/.wv & Baidu Netdisk Archive Matching
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "disk_filename,file_line",
    [
        ("ALBUM_MASTER.FLAC", 'FILE "album_master.wav" WAVE'),
        ("ALBUM_MASTER.WAV", 'FILE "Album_Master.WAV"'),
        ("CDImage.APE", "FILE 'cdimage.wav' BINARY"),
        ("Concert_Live.WV", 'FILE "E:\\EAC_Rips\\Concert\\CONCERT_LIVE.WAV" WAVE'),
        ("My Favorite Album.FLAC", "FILE My Favorite Album.WAV WAVE"),
        ("蔡琴　民歌蔡琴（CD1）.FLAC", 'FILE "蔡琴 - 民歌蔡琴 (CD1).wav" WAVE'),
    ],
)
def test_cue_case_insensitive_and_baidu_netdisk_file_directive_matching(
    tmp_path: Path,
    disk_filename: str,
    file_line: str,
) -> None:
    album_dir = tmp_path / "case_dir"
    album_dir.mkdir(exist_ok=True)
    # Clean folder per parametrized case via unique subdir
    sub = album_dir / f"case_{abs(hash((disk_filename, file_line))) % 100000}"
    sub.mkdir()

    audio_p = sub / disk_filename
    audio_p.write_bytes(_build_flac_bytes(duration_s=240))
    # Distractor audio file guarantees matching is NOT single-file fallback
    (sub / "distractor_other.mp3").write_bytes(b"ID3" + b"\x00" * 64)

    cue_p = sub / "DISC_SHEET.CUE"
    cue_p.write_text(
        f'TITLE "Archive Test"\n{file_line}\n  TRACK 01 AUDIO\n    TITLE "Track One"\n    INDEX 01 00:00:00\n',
        encoding="utf-8",
    )

    sheet = CS.parse_cue_file(cue_p)
    assert sheet.audio_path == audio_p.resolve()
    assert len(sheet.tracks) == 1
    assert sheet.tracks[0].audio_path == audio_p.resolve()

    discovered = CS.discover_cue_sheets(sub)
    assert len(discovered) == 1
    assert discovered[0].audio_path == audio_p.resolve()


def test_cue_relative_subfolder_case_insensitive_and_strict_traversal_rejection(tmp_path: Path) -> None:
    outside = tmp_path / "outside_secret.flac"
    outside.write_bytes(_build_flac_bytes())

    album = tmp_path / "multi_disc"
    sub = album / "cd1"
    sub.mkdir(parents=True)
    img = sub / "DISC1.FLAC"
    img.write_bytes(_build_flac_bytes())

    cue_ok = album / "disc1.CUE"
    cue_ok.write_text('FILE "CD1\\disc1.WAV" WAVE\n  TRACK 01 AUDIO\n    INDEX 01 00:00:00\n', encoding="utf-8")
    assert CS.parse_cue_file(cue_ok).audio_path == img.resolve()

    # Traversal attempt MUST return None even when parent has a single audio sibling
    single_dir = tmp_path / "single_guard"
    single_dir.mkdir()
    (single_dir / "only_one.flac").write_bytes(_build_flac_bytes())
    cue_evil = single_dir / "evil.cue"
    assert CS.resolve_cue_audio_file(cue_evil, "../outside_secret.flac") is None
    assert CS.resolve_cue_audio_file(cue_evil, "..\\outside_secret.flac") is None


# ---------------------------------------------------------------------------
# 4. Out-of-Range & Corrupt Track Boundary Clamping
# ---------------------------------------------------------------------------


def test_cue_out_of_range_and_non_monotonic_timestamp_clamping() -> None:
    # Audio duration is 300s (5:00), but CUE tracks extend out to 06:00:00 and 09:00:00
    cue_oor = (
        'TITLE "Truncated Image"\n'
        'FILE "disc.flac" WAVE\n'
        '  TRACK 01 AUDIO\n'
        '    TITLE "T1"\n'
        '    INDEX 01 00:00:00\n'
        '  TRACK 02 AUDIO\n'
        '    TITLE "T2"\n'
        '    INDEX 01 03:00:00\n'
        '  TRACK 03 AUDIO\n'
        '    TITLE "T3 Beyond EOF"\n'
        '    INDEX 01 06:00:00\n'
        '  TRACK 04 AUDIO\n'
        '    TITLE "T4 Way Beyond EOF"\n'
        '    INDEX 01 09:00:00\n'
    )
    sheet = CS.parse_cue_text(cue_oor, total_duration_ms=300_000)
    assert [(t.start_ms, t.end_ms, t.duration_ms) for t in sheet.tracks] == [
        (0, 180_000, 180_000),
        (180_000, 300_000, 120_000),
        (300_000, 300_000, 0),
        (300_000, 300_000, 0),
    ]

    # compute_cue_track_windows on un-clamped CueSheet also clamps ms AND sample frames cleanly
    unclamped_sheet = CS.parse_cue_text(cue_oor)
    windows = CS.compute_cue_track_windows(unclamped_sheet, total_duration_ms=300_000, sample_rate=44100)
    max_frame = 300 * 44100
    assert [(w["start_ms"], w["end_ms"], w["duration_ms"]) for w in windows] == [
        (0, 180_000, 180_000),
        (180_000, 300_000, 120_000),
        (300_000, 300_000, 0),
        (300_000, 300_000, 0),
    ]
    for w in windows:
        assert 0 <= w["start_frame"] <= w["end_frame"] <= max_frame
        assert w["frame_count"] == w["end_frame"] - w["start_frame"]

    # Negative, reversed INDEX 00 > INDEX 01, and non-monotonic tracks clamp cleanly without crashing
    cue_corrupt = (
        'TITLE "Corrupt Bounds"\n'
        'FILE "disc.flac" WAVE\n'
        '  TRACK 01 AUDIO\n'
        '    TITLE "Neg Start"\n'
        '    INDEX 01 -00:05:00\n'
        '  TRACK 02 AUDIO\n'
        '    TITLE "Reversed Pregap"\n'
        '    INDEX 00 03:25:00\n'
        '    INDEX 01 03:20:00\n'
        '  TRACK 03 AUDIO\n'
        '    TITLE "Backwards Jump"\n'
        '    INDEX 01 02:00:00\n'
        '  TRACK 04 AUDIO\n'
        '    TITLE "Huge Minutes"\n'
        '    INDEX 01 999999:99:99\n'
    )
    sheet_bad = CS.parse_cue_text(cue_corrupt, total_duration_ms=300_000)
    assert len(sheet_bad.tracks) == 4
    assert sheet_bad.tracks[0].start_ms == 0
    assert sheet_bad.tracks[0].end_ms == 200_000  # Not 205_000!
    assert sheet_bad.tracks[1].start_ms == 200_000
    assert sheet_bad.tracks[1].end_ms == 200_000  # Clamped on backwards jump
    assert sheet_bad.tracks[1].pregap_ms == 0
    assert sheet_bad.tracks[3].start_ms == 300_000
    assert sheet_bad.tracks[3].end_ms == 300_000

    # Dict inputs with malformed strings / negatives never crash compute_cue_track_windows
    bad_dicts = [
        {"index": 1, "title": "A", "index_01": "bad:timecode", "end_ms": -50},
        {"index": 2, "title": "B", "start_ms": -100, "end_ms": 999_999},
    ]
    w_bad = CS.compute_cue_track_windows(bad_dicts, total_duration_ms=120_000, sample_rate=48000)
    assert len(w_bad) == 2
    assert all(0 <= w["start_ms"] <= w["end_ms"] <= 120_000 for w in w_bad)


# ---------------------------------------------------------------------------
# 5. Local HiFi Folder Scan Resilience (Baidu Netdisk CNHiFi Archive Mix)
# ---------------------------------------------------------------------------


def test_scan_hifi_folders_cnhifi_multi_encoding_case_and_clamped_boundaries(tmp_path: Path) -> None:
    root = tmp_path / "BaiduNetdisk_CNHiFi"
    d_flac = root / "01_GB18030_FLAC_Truncated"
    d_ape = root / "02_SJIS_APE"
    d_wv = root / "03_Big5_WV_Hybrid"
    d_wav = root / "04_Standalone_WAV_And_Garbage"
    for d in (d_flac, d_ape, d_wv, d_wav):
        d.mkdir(parents=True)

    # 1. GB18030 uppercase .CUE + uppercase .FLAC (240s) with out-of-range Track 3 (06:30:00)
    flac_img = d_flac / "CAIQIN_MASTER.FLAC"
    flac_img.write_bytes(_build_flac_bytes(sample_rate=96000, bit_depth=24, duration_s=240))
    (d_flac / "CAIQIN_MASTER.CUE").write_bytes(
        (
            'PERFORMER "蔡琴"\n'
            'TITLE "民歌蔡琴"\n'
            'FILE "caiqin_master.wav" WAVE\n'
            '  TRACK 01 AUDIO\n'
            '    TITLE "被遗忘的时光"\n'
            '    INDEX 01 00:00:00\n'
            '  TRACK 02 AUDIO\n'
            '    TITLE "渡口"\n'
            '    INDEX 01 03:00:00\n'
            '  TRACK 03 AUDIO\n'
            '    TITLE "超界尾曲"\n'
            '    INDEX 01 06:30:00\n'
        ).encode("gb18030")
    )

    # 2. Shift-JIS .cue + uppercase .APE (300s) with stray corrupt byte in REM comment
    ape_img = d_ape / "FIRST_LOVE.APE"
    ape_img.write_bytes(_build_ape_bytes(sample_rate=44100, bit_depth=16, duration_s=300))
    (d_ape / "first_love.cue").write_bytes(
        b'REM COMMENT "rip\x81"\n'
        + (
            'PERFORMER "宇多田ヒカル"\n'
            'TITLE "ファーストラヴ"\n'
            'FILE "D:\\EAC\\first_love.WAV" WAVE\n'
            '  TRACK 01 AUDIO\n'
            '    TITLE "オートマティック"\n'
            '    INDEX 01 00:00:00\n'
            '  TRACK 02 AUDIO\n'
            '    TITLE "ファーストラヴ"\n'
            '    INDEX 01 02:30:00\n'
        ).encode("cp932")
    )

    # 3. Big5 .cue + hybrid .WV with uppercase .WVC correction file -> lossless=True
    wv_img = d_wv / "TAIWAN_MASTER.WV"
    wv_img.write_bytes(_build_wavpack_bytes(sample_rate=96000, bit_depth=24, duration_s=240, hybrid=True))
    (d_wv / "TAIWAN_MASTER.WVC").write_bytes(b"wvpk" + b"\x00" * 64)
    (d_wv / "taiwan.CUE").write_bytes(
        (
            'PERFORMER "張學友"\n'
            'TITLE "臺灣發燒原盤典藏專輯"\n'
            'FILE "taiwan_master.WAV"\n'
            '  TRACK 01 AUDIO\n'
            '    TITLE "一路上有你"\n'
            '    INDEX 01 00:00:00\n'
        ).encode("big5")
    )

    # 4. Standalone uppercase .WAV + corrupt/zero/orphan files (must never crash scanner)
    wav_solo = d_wav / "01 - Reference Ensemble - Studio Solo.WAV"
    wav_solo.write_bytes(_build_wav_bytes(sample_rate=48000, bit_depth=24, duration_s=180))
    (d_wav / "empty.flac").write_bytes(b"")
    (d_wav / "corrupt.CUE").write_bytes(b"\xff\xfe\x00\x00not_a_cue")
    (d_wav / "orphan.cue").write_text('FILE "missing.flac" WAVE\n  TRACK 01 AUDIO\n    INDEX 01 00:00:00\n', encoding="utf-8")

    tracks = MLS.scan_hifi_folders([root])

    # Expect 3 FLAC CUE chapters + 2 APE CUE chapters + 1 WV CUE chapter + 1 standalone WAV = 7 tracks
    # (backing .FLAC, .APE, .WV images must NOT be double-listed!)
    assert len(tracks) == 7

    flac_chapters = [t for t in tracks if Path(t.path).resolve() == flac_img.resolve()]
    assert len(flac_chapters) == 3
    assert [t.title for t in flac_chapters] == ["被遗忘的时光", "渡口", "超界尾曲"]
    assert (flac_chapters[0].start_ms, flac_chapters[0].end_ms, flac_chapters[0].duration_ms) == (0, 180_000, 180_000)
    assert (flac_chapters[1].start_ms, flac_chapters[1].end_ms, flac_chapters[1].duration_ms) == (180_000, 240_000, 60_000)
    assert (flac_chapters[2].start_ms, flac_chapters[2].end_ms, flac_chapters[2].duration_ms) == (240_000, 240_000, 0)

    ape_chapters = [t for t in tracks if Path(t.path).resolve() == ape_img.resolve()]
    assert len(ape_chapters) == 2
    assert [t.title for t in ape_chapters] == ["オートマティック", "ファーストラヴ"]
    assert ape_chapters[1].end_ms == 300_000

    wv_chapters = [t for t in tracks if Path(t.path).resolve() == wv_img.resolve()]
    assert len(wv_chapters) == 1
    assert wv_chapters[0].title == "一路上有你"
    assert wv_chapters[0].is_lossless is True
    assert wv_chapters[0].is_hires is True

    standalone = [t for t in tracks if not t.cue_path]
    assert len(standalone) == 1
    assert Path(standalone[0].path).resolve() == wav_solo.resolve()
    assert standalone[0].codec == "wav"
    assert standalone[0].duration_ms == 180_000


def test_r20_touched_files_utf8_lf_zero_bom_and_zero_privacy_hits() -> None:
    from tools import privacy_gate

    needles = privacy_gate.words()
    files = [
        REPO_ROOT / "cozone" / "core" / "music_playback.py",
        REPO_ROOT / "cozone" / "core" / "cue_sheet.py",
        REPO_ROOT / "cozone" / "core" / "music_local_hifi_scanner.py",
        REPO_ROOT / "tests" / "test_v116_m27_backup_diagnostics.py",
        Path(__file__).resolve(),
    ]
    for fp in files:
        raw = fp.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM forbidden in {fp.name}"
        assert b"\r\n" not in raw and b"\r" not in raw, f"CR/CRLF forbidden in {fp.name}"
        raw.decode("utf-8")
        if needles:
            assert not privacy_gate.hit(fp.name.encode("utf-8") + b"\n" + raw, needles), f"Privacy hit in {fp.name}"
