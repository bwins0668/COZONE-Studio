"""Unit and real-FFmpeg synthesis tests for M05 audio authenticity, ReplayGain & remote header probe."""
from __future__ import annotations

import math
from pathlib import Path
import struct
import subprocess
import time

import pytest

from cozone.core import alac_quality as AL
from cozone.core import audio_authenticity as AA
from cozone.core import audio_quality as AQ
from cozone.core.events import StopRequested
from cozone.core.live_catalog import PublicHTTPURLError


def _ffmpeg_exe() -> str:
    import imageio_ffmpeg

    exe = Path(imageio_ffmpeg.get_ffmpeg_exe()).resolve()
    assert exe.is_file()
    return str(exe)


def _run_ffmpeg(*args: str) -> None:
    cmd = [_ffmpeg_exe(), "-y", "-hide_banner", "-nostdin", "-v", "error", *args]
    res = subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert res.returncode == 0, res.stderr.decode("utf-8", "replace")


def _build_dsf(
    *,
    sample_rate: int = 2_822_400,
    channels: int = 2,
    duration_s: int = 180,
    payload_bytes: int = 256,
) -> bytes:
    sample_count = sample_rate * duration_s
    data_chunk = b"data" + struct.pack("<Q", 12 + payload_bytes) + (b"\x55" * payload_bytes)
    fmt_chunk = b"fmt " + struct.pack(
        "<QIIIIIIQII", 52, 1, 0, 2, channels, sample_rate, 1, sample_count, 4096, 0
    )
    total_size = 28 + len(fmt_chunk) + len(data_chunk)
    dsd_chunk = b"DSD " + struct.pack("<QQQ", 28, total_size, 0)
    assert len(dsd_chunk) == 28 and len(fmt_chunk) == 52
    return dsd_chunk + fmt_chunk + data_chunk


def _build_dff_full(
    *,
    sample_rate: int = 5_644_800,
    channels: int = 2,
    payload_bytes: int = 256,
) -> bytes:
    fver = b"FVER" + struct.pack(">QI", 4, 0x01050000)
    fs = b"FS  " + struct.pack(">QI", 4, sample_rate)
    chnl_payload = struct.pack(">H", channels) + (b"SLFT" + b"SRGT" if channels == 2 else b"MONO" * channels)
    chnl = b"CHNL" + struct.pack(">Q", len(chnl_payload)) + chnl_payload
    cmpr_payload = b"DSD \x0enot compressed\x00"
    cmpr = b"CMPR" + struct.pack(">Q", len(cmpr_payload)) + cmpr_payload + (b"\x00" if len(cmpr_payload) & 1 else b"")
    prop_body = b"SND " + fs + chnl + cmpr
    prop = b"PROP" + struct.pack(">Q", len(prop_body)) + prop_body
    dsd = b"DSD " + struct.pack(">Q", payload_bytes) + (b"\xAA" * payload_bytes)
    form_body = b"DSD " + fver + prop + dsd
    return b"FRM8" + struct.pack(">Q", len(form_body)) + form_body


def _build_dff_compact(*, sample_rate: int = 2_822_400) -> bytes:
    fs = b"FS  " + struct.pack(">QI", 4, sample_rate)
    return b"FRM8" + struct.pack(">Q", 4 + len(fs)) + b"DSD " + fs + (b"\x00" * 64)


@pytest.fixture(scope="module")
def synth_audio_suite(tmp_path_factory) -> dict[str, Path]:
    root = tmp_path_factory.mktemp("v116-m05-audio")
    files: dict[str, Path] = {}

    # 1. CD lossless: 44.1 kHz / 16-bit stereo broadband pink noise
    cd_flac = root / "cd_44k_16b.flac"
    _run_ffmpeg(
        "-f", "lavfi", "-i", "anoisesrc=d=3:c=pink:r=44100:a=0.35",
        "-ac", "2", "-c:a", "flac", "-sample_fmt", "s16", str(cd_flac),
    )
    files["cd_flac"] = cd_flac

    # 2. True Hi-Res master: 96 kHz / 24-bit stereo broadband pink noise + 28 kHz ultrasonic tone
    hires_flac = root / "hires_96k_24b.flac"
    _run_ffmpeg(
        "-f", "lavfi", "-i", "anoisesrc=d=3:c=pink:r=96000:a=0.35",
        "-f", "lavfi", "-i", "sine=f=28000:r=96000:d=3",
        "-filter_complex", "[1:a]volume=0.06[tone];[0:a][tone]amix=inputs=2:duration=shortest:normalize=0",
        "-ac", "2", "-c:a", "flac", "-sample_fmt", "s32", "-bits_per_raw_sample", "24", str(hires_flac),
    )
    files["hires_flac"] = hires_flac

    # 3. Upsampled CD packed into 24-bit/96 kHz FLAC
    upsampled_flac = root / "upsampled_96k_24b.flac"
    _run_ffmpeg(
        "-i", str(cd_flac), "-ar", "96000",
        "-c:a", "flac", "-sample_fmt", "s32", "-bits_per_raw_sample", "24", str(upsampled_flac),
    )
    files["upsampled_flac"] = upsampled_flac

    # 4. Suspect transcoded lossy: 44.1 kHz low-passed at 15 kHz packed into FLAC
    fake_lp15k = root / "fake_lp15k.flac"
    _run_ffmpeg(
        "-f", "lavfi", "-i", "anoisesrc=d=3:c=pink:r=44100:a=0.35",
        "-af", "lowpass=f=15000:poles=2,lowpass=f=15000:poles=2,lowpass=f=15000:poles=2,lowpass=f=15000:poles=2",
        "-ac", "2", "-c:a", "flac", "-sample_fmt", "s16", str(fake_lp15k),
    )
    files["fake_lp15k"] = fake_lp15k

    # 5. Real 128k MP3 transcoded into FLAC
    mp3_128 = root / "source_128k.mp3"
    fake_mp3_flac = root / "fake_from_mp3_128k.flac"
    _run_ffmpeg("-i", str(cd_flac), "-c:a", "libmp3lame", "-b:a", "128k", str(mp3_128))
    _run_ffmpeg("-i", str(mp3_128), "-c:a", "flac", "-sample_fmt", "s16", str(fake_mp3_flac))
    files["fake_mp3_flac"] = fake_mp3_flac

    # 6. WAV 24-bit / 48 kHz stereo
    wav_24_48 = root / "master_48k_24b.wav"
    _run_ffmpeg(
        "-f", "lavfi", "-i", "anoisesrc=d=1:c=pink:r=48000:a=0.25",
        "-ac", "2", "-c:a", "pcm_s24le", str(wav_24_48),
    )
    files["wav_24_48"] = wav_24_48

    # 7. AIFF 24-bit / 96 kHz stereo
    aiff_24_96 = root / "master_96k_24b.aiff"
    _run_ffmpeg(
        "-f", "lavfi", "-i", "anoisesrc=d=1:c=pink:r=96000:a=0.25",
        "-ac", "2", "-c:a", "pcm_s24be", "-f", "aiff", str(aiff_24_96),
    )
    files["aiff_24_96"] = aiff_24_96

    # 8. Faststart ALAC 24-bit / 96 kHz M4A
    alac_24_96 = root / "master_96k_24b.m4a"
    _run_ffmpeg(
        "-i", str(aiff_24_96), "-c:a", "alac", "-movflags", "+faststart", "-f", "ipod", str(alac_24_96),
    )
    files["alac_24_96"] = alac_24_96

    # 9. Faststart AAC-in-M4A
    aac_m4a = root / "lossy_256k.m4a"
    _run_ffmpeg(
        "-i", str(cd_flac), "-c:a", "aac", "-b:a", "256k", "-movflags", "+faststart", "-f", "ipod", str(aac_m4a),
    )
    files["aac_m4a"] = aac_m4a

    # 10. MP3 320k CBR (with ID3v2 metadata header)
    mp3_320 = root / "cbr_320k.mp3"
    _run_ffmpeg(
        "-i", str(cd_flac), "-c:a", "libmp3lame", "-b:a", "320k",
        "-metadata", "title=AuthenticityProbe", str(mp3_320),
    )
    files["mp3_320"] = mp3_320

    # 11. AAC ADTS stream
    aac_adts = root / "stream.aac"
    _run_ffmpeg("-i", str(cd_flac), "-c:a", "aac", "-b:a", "192k", "-f", "adts", str(aac_adts))
    files["aac_adts"] = aac_adts

    # 12. Ogg Opus & Ogg Vorbis
    ogg_opus = root / "stream.opus"
    _run_ffmpeg("-i", str(wav_24_48), "-c:a", "libopus", "-b:a", "128k", str(ogg_opus))
    files["ogg_opus"] = ogg_opus

    ogg_vorbis = root / "stream.ogg"
    _run_ffmpeg("-i", str(cd_flac), "-c:a", "libvorbis", "-b:a", "192k", str(ogg_vorbis))
    files["ogg_vorbis"] = ogg_vorbis

    # 13. Quiet track for ReplayGain +12 dB clamp verification
    quiet_flac = root / "quiet_clamp.flac"
    _run_ffmpeg(
        "-f", "lavfi", "-i", "anoisesrc=d=2:c=pink:r=44100:a=0.02",
        "-ac", "2", "-c:a", "flac", "-sample_fmt", "s16", str(quiet_flac),
    )
    files["quiet_flac"] = quiet_flac

    return files


# ---------------------------------------------------------------------------
# 1. Pure-Python Header Parsing (`inspect_header_bytes`)
# ---------------------------------------------------------------------------


def test_parse_real_flac_24bit_96khz_header(synth_audio_suite):
    path = synth_audio_suite["hires_flac"]
    raw = path.read_bytes()
    spec = AA.inspect_header_bytes(raw[:65536], content_length=len(raw))
    assert spec.verified_header is True
    assert spec.codec == "flac" and spec.container == "flac"
    assert (spec.sample_rate, spec.bit_depth, spec.channels) == (96000, 24, 2)
    assert spec.lossless is True and spec.is_hires is True and spec.is_dsd is False
    assert spec.bitrate_kbps > 500
    assert spec.badge_text == "Hi-Res · 24bit/96kHz"


def test_parse_real_flac_16bit_44100_header(synth_audio_suite):
    path = synth_audio_suite["cd_flac"]
    raw = path.read_bytes()
    spec = AA.inspect_header_bytes(raw[:65536], content_length=len(raw))
    assert spec.verified_header is True
    assert spec.codec == "flac" and spec.container == "flac"
    assert (spec.sample_rate, spec.bit_depth, spec.channels) == (44100, 16, 2)
    assert spec.lossless is True and spec.is_hires is False and spec.is_dsd is False
    assert spec.bitrate_kbps > 200
    assert spec.badge_text == "FLAC · 16bit/44.1kHz"


def test_parse_real_wav_24bit_48khz_header(synth_audio_suite):
    raw = synth_audio_suite["wav_24_48"].read_bytes()
    spec = AA.inspect_header_bytes(raw[:4096], content_length=len(raw))
    assert spec.verified_header is True
    assert spec.container == "wav" and spec.codec == "pcm_s24le"
    assert (spec.sample_rate, spec.bit_depth, spec.channels) == (48000, 24, 2)
    assert spec.bitrate_kbps == 2304
    assert spec.lossless is True and spec.is_hires is True and spec.is_dsd is False
    assert spec.badge_text == "Hi-Res · 24bit/48kHz"


def test_parse_real_aiff_24bit_96khz_header(synth_audio_suite):
    raw = synth_audio_suite["aiff_24_96"].read_bytes()
    spec = AA.inspect_header_bytes(raw[:4096], content_length=len(raw))
    assert spec.verified_header is True
    assert spec.container == "aiff" and spec.codec == "pcm_s24be"
    assert (spec.sample_rate, spec.bit_depth, spec.channels) == (96000, 24, 2)
    assert spec.bitrate_kbps == 4608
    assert spec.lossless is True and spec.is_hires is True
    assert spec.badge_text == "Hi-Res · 24bit/96kHz"


def test_parse_dsf_dsd64_and_dsd128_headers():
    raw64 = _build_dsf(sample_rate=2_822_400, channels=2)
    spec64 = AA.inspect_header_bytes(raw64)
    assert spec64.verified_header is True
    assert spec64.codec == "dsd" and spec64.container == "dsf"
    assert (spec64.sample_rate, spec64.bit_depth, spec64.channels) == (2_822_400, 1, 2)
    assert spec64.lossless is True and spec64.is_hires is True and spec64.is_dsd is True
    assert spec64.dsd_rate_label == "DSD64"
    assert spec64.bitrate_kbps == 5645
    assert spec64.badge_text == "DSD64 · 1bit/2.8MHz"

    raw128 = _build_dsf(sample_rate=5_644_800, channels=2)
    spec128 = AA.inspect_header_bytes(raw128)
    assert spec128.dsd_rate_label == "DSD128"
    assert spec128.badge_text == "DSD128 · 1bit/5.6MHz"


def test_parse_dff_full_and_compact_headers():
    spec_full = AA.inspect_header_bytes(_build_dff_full(sample_rate=5_644_800, channels=2))
    assert spec_full.verified_header is True
    assert spec_full.codec == "dsd" and spec_full.container == "dff"
    assert (spec_full.sample_rate, spec_full.bit_depth, spec_full.channels) == (5_644_800, 1, 2)
    assert spec_full.is_dsd is True and spec_full.dsd_rate_label == "DSD128"
    assert spec_full.badge_text == "DSD128 · 1bit/5.6MHz"

    spec_compact = AA.inspect_header_bytes(_build_dff_compact(sample_rate=2_822_400))
    assert spec_compact.verified_header is True and spec_compact.dsd_rate_label == "DSD64"


def test_parse_real_alac_and_aac_m4a_headers(synth_audio_suite):
    alac_raw = synth_audio_suite["alac_24_96"].read_bytes()
    alac_spec = AA.inspect_header_bytes(alac_raw[:65536], content_length=len(alac_raw))
    assert alac_spec.verified_header is True
    assert alac_spec.codec == "alac" and alac_spec.container == "m4a"
    assert (alac_spec.sample_rate, alac_spec.bit_depth, alac_spec.channels) == (96000, 24, 2)
    assert alac_spec.lossless is True and alac_spec.is_hires is True
    assert alac_spec.badge_text == "Hi-Res · 24bit/96kHz"
    assert AL.sniff_alac_cookie_bytes(alac_raw[:65536]) is not None

    aac_raw = synth_audio_suite["aac_m4a"].read_bytes()
    aac_spec = AA.inspect_header_bytes(aac_raw[:65536], content_length=len(aac_raw))
    assert aac_spec.verified_header is True
    assert aac_spec.codec == "aac" and aac_spec.container == "m4a"
    assert aac_spec.sample_rate == 44100 and aac_spec.channels == 2
    assert aac_spec.lossless is False and aac_spec.is_hires is False


def test_parse_real_mp3_320k_adts_and_ogg_headers(synth_audio_suite):
    mp3_raw = synth_audio_suite["mp3_320"].read_bytes()
    mp3_spec = AA.inspect_header_bytes(mp3_raw[:16384], content_length=len(mp3_raw))
    assert mp3_spec.verified_header is True
    assert mp3_spec.codec == "mp3" and mp3_spec.container == "mp3"
    assert mp3_spec.sample_rate == 44100 and mp3_spec.channels == 2
    assert mp3_spec.bitrate_kbps == 320 and mp3_spec.lossless is False
    assert mp3_spec.badge_text == "MP3 · 320k"

    adts_raw = synth_audio_suite["aac_adts"].read_bytes()
    adts_spec = AA.inspect_header_bytes(adts_raw[:16384])
    assert adts_spec.verified_header is True
    assert adts_spec.codec == "aac" and adts_spec.container == "aac"
    assert adts_spec.sample_rate == 44100 and adts_spec.channels == 2 and adts_spec.lossless is False

    opus_spec = AA.inspect_header_bytes(synth_audio_suite["ogg_opus"].read_bytes()[:4096])
    assert opus_spec.verified_header is True
    assert opus_spec.codec == "opus" and opus_spec.container == "ogg"
    assert opus_spec.sample_rate == 48000 and opus_spec.channels == 2 and opus_spec.lossless is False

    vorbis_spec = AA.inspect_header_bytes(synth_audio_suite["ogg_vorbis"].read_bytes()[:4096])
    assert vorbis_spec.verified_header is True
    assert vorbis_spec.codec == "vorbis" and vorbis_spec.container == "ogg"
    assert vorbis_spec.sample_rate == 44100 and vorbis_spec.channels == 2 and vorbis_spec.lossless is False


def test_html_or_garbage_bytes_never_verify_even_with_flac_url_hint():
    html = b"<!DOCTYPE html><html><body>403 Forbidden</body></html>"
    spec = AA.inspect_header_bytes(html, url_hint="https://cdn.example.invalid/track.flac")
    assert spec.verified_header is False and spec.lossless is False and spec.codec == "" and spec.badge_text == ""
    assert AA.inspect_header_bytes(b"\x01\x02\x03\x04random").verified_header is False


# ---------------------------------------------------------------------------
# 2. Local `audio_quality.py` AIFF & DSF/DFF Helpers + Invariant Preservation
# ---------------------------------------------------------------------------


def test_audio_quality_inspects_real_aiff_and_dsf_dff_preserving_pcm_invariants(synth_audio_suite, tmp_path):
    # MAX_SAMPLE_RATE invariant for PCM remains 1_048_575
    assert AQ.MAX_SAMPLE_RATE == 1_048_575
    with pytest.raises(ValueError):
        AQ.AudioQuality(codec="flac", sample_rate=2_822_400, lossless=True)

    # Real FFmpeg AIFF 24/96
    aiff_q = AQ.inspect_audio_file(synth_audio_suite["aiff_24_96"])
    assert aiff_q.verified is True and aiff_q.lossless is True
    assert aiff_q.container == "aiff" and aiff_q.codec == "pcm_s24be"
    assert (aiff_q.sample_rate, aiff_q.bit_depth, aiff_q.channels) == (96000, 24, 2)

    # Complete local DSF (DSD64)
    dsf_path = tmp_path / "owned.dsf"
    dsf_path.write_bytes(_build_dsf(sample_rate=2_822_400, channels=2))
    dsf_q = AQ.inspect_audio_file(dsf_path)
    assert dsf_q.verified is True and dsf_q.lossless is True
    assert dsf_q.codec == "dsd" and dsf_q.container == "dsf"
    assert (dsf_q.sample_rate, dsf_q.bit_depth, dsf_q.channels) == (2_822_400, 1, 2)

    # Complete local DFF (DSD128)
    dff_path = tmp_path / "owned.dff"
    dff_path.write_bytes(_build_dff_full(sample_rate=5_644_800, channels=2))
    dff_q = AQ.inspect_audio_file(dff_path)
    assert dff_q.verified is True and dff_q.lossless is True
    assert dff_q.codec == "dsd" and dff_q.container == "dff"
    assert (dff_q.sample_rate, dff_q.bit_depth, dff_q.channels) == (5_644_800, 1, 2)

    # Truncated DSF / DFF fail closed
    bad_dsf = tmp_path / "bad.dsf"
    bad_dsf.write_bytes(_build_dsf()[:-10])
    assert AQ.inspect_audio_file(bad_dsf).verified is False


# ---------------------------------------------------------------------------
# 3. Remote Stream Header Probe (`probe_remote_stream_header`) & SSRF Safety
# ---------------------------------------------------------------------------


def test_probe_remote_stream_header_206_partial_content_under_120ms(synth_audio_suite):
    raw = synth_audio_suite["hires_flac"].read_bytes()
    seen_calls: list[tuple[str, dict[str, str]]] = []
    # Simulate a 3-second track with declared 1,200,000 byte Content-Range total
    declared_total = 1_200_000

    def mock_range_get(url: str, *, headers: dict[str, str], timeout: float, proxy: str):
        seen_calls.append((url, dict(headers)))
        return (
            206,
            {"Content-Range": f"bytes 0-{len(raw[:65536]) - 1}/{declared_total}"},
            raw[:65536],
        )

    t0 = time.perf_counter()
    spec = AA.probe_remote_stream_header(
        "https://cdn.example.invalid/albums/track01.flac",
        headers={"Referer": "https://music.example.invalid/"},
        http_range_get=mock_range_get,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert elapsed_ms < 120.0
    assert len(seen_calls) == 1
    assert seen_calls[0][1]["Range"] == "bytes=0-65535"
    assert seen_calls[0][1]["Referer"] == "https://music.example.invalid/"
    assert spec.verified_header is True and spec.codec == "flac" and spec.is_hires is True
    assert (spec.sample_rate, spec.bit_depth, spec.channels) == (96000, 24, 2)
    # 1,200,000 bytes * 8 / (3.0 s * 1000) == 3200 kbps
    assert spec.bitrate_kbps == 3200
    assert spec.badge_text == "Hi-Res · 24bit/96kHz"


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://127.0.0.1/secret.flac",
        "http://10.0.0.5/internal.flac",
        "http://172.16.1.10/private.flac",
        "http://192.168.1.1/lan.flac",
        "http://169.254.169.254/latest/meta-data",
        "http://[::1]/loopback.flac",
        "http://localhost:8080/local.flac",
        "http://nas.local/music.flac",
        "file:///C:/Windows/win.ini",
        "https://user:pass@cdn.example.invalid/track.flac",
    ],
)
def test_probe_remote_stream_header_rejects_ssrf_private_and_invalid_urls(bad_url):
    def forbidden(*_args, **_kwargs):
        pytest.fail("SSRF URL must be rejected before issuing Range GET")

    with pytest.raises((PublicHTTPURLError, ValueError)):
        AA.probe_remote_stream_header(bad_url, http_range_get=forbidden)


def test_probe_remote_stream_header_handles_http_error_cleanly():
    spec = AA.probe_remote_stream_header(
        "https://cdn.example.invalid/missing.flac",
        http_range_get=lambda _u, **_kw: (404, {}, b"Not Found"),
    )
    assert spec.verified_header is False and spec.lossless is False and spec.badge_text == ""


# ---------------------------------------------------------------------------
# 4. Real-FFmpeg Spectral Authenticity & EBU R128 ReplayGain Verifier
# ---------------------------------------------------------------------------


def _assert_valid_lufs_and_replaygain(report: AA.AuthenticityReport) -> None:
    assert report.integrated_lufs is not None and math.isfinite(report.integrated_lufs)
    assert -70.0 < report.integrated_lufs < 0.0
    assert report.true_peak_dbtp is not None and math.isfinite(report.true_peak_dbtp)
    assert report.dynamic_range_lra is not None and report.dynamic_range_lra >= 0.0
    expected_rg = round(max(-12.0, min(12.0, -18.0 - report.integrated_lufs)), 2)
    assert report.replaygain_track_db == expected_rg
    assert -12.0 <= report.replaygain_track_db <= 12.0


def test_verify_true_cd_lossless_44100_pink_noise(synth_audio_suite):
    report = AA.verify_lossless_authenticity(synth_audio_suite["cd_flac"], sample_duration_s=5.0)
    assert report.verdict == "TRUE_CD_LOSSLESS"
    assert report.verdict in AA.AUTHENTICITY_VERDICTS
    assert report.confidence >= 0.80
    assert report.sample_rate == 44100 and report.bit_depth == 16
    assert 19.5 <= report.cutoff_khz <= 22.1
    assert {"low_mid", "lossy_edge", "cd_top"} <= set(report.band_db)
    assert "ultrasonic" not in report.band_db
    assert report.band_db["cd_top"] > -60.0
    _assert_valid_lufs_and_replaygain(report)
    assert report.verdict_zh and report.summary_zh


def test_verify_true_hires_master_96khz_with_28khz_tone(synth_audio_suite):
    report = AA.verify_lossless_authenticity(synth_audio_suite["hires_flac"], sample_duration_s=5.0)
    assert report.verdict == "TRUE_HIRES_MASTER"
    assert report.confidence >= 0.85
    assert report.sample_rate == 96000 and report.bit_depth == 24
    assert report.cutoff_khz > 23.0
    assert {"low_mid", "lossy_edge", "cd_top", "ultrasonic"} <= set(report.band_db)
    assert report.band_db["ultrasonic"] > -55.0
    _assert_valid_lufs_and_replaygain(report)


def test_verify_upsampled_cd_in_24bit_96khz_hires_container(synth_audio_suite):
    report = AA.verify_lossless_authenticity(synth_audio_suite["upsampled_flac"], sample_duration_s=5.0)
    assert report.verdict == "UPSAMPLED_CD_IN_HIRES"
    assert report.sample_rate == 96000 and report.bit_depth == 24
    assert report.cutoff_khz <= 22.1
    assert report.band_db["cd_top"] > -55.0
    assert report.band_db["ultrasonic"] < report.band_db["cd_top"] - 15.0
    _assert_valid_lufs_and_replaygain(report)


def test_verify_suspect_transcoded_lossy_15khz_lowpass_flac(synth_audio_suite):
    report = AA.verify_lossless_authenticity(synth_audio_suite["fake_lp15k"], sample_duration_s=5.0)
    assert report.verdict == "SUSPECT_TRANSCODED_LOSSY"
    assert report.confidence >= 0.80
    assert report.sample_rate == 44100 and report.bit_depth == 16
    assert report.cutoff_khz <= 16.5
    assert report.band_db["cd_top"] < -75.0
    _assert_valid_lufs_and_replaygain(report)


def test_verify_suspect_transcoded_lossy_real_128k_mp3_in_flac(synth_audio_suite):
    report = AA.verify_lossless_authenticity(synth_audio_suite["fake_mp3_flac"], sample_duration_s=5.0)
    assert report.verdict == "SUSPECT_TRANSCODED_LOSSY"
    assert report.cutoff_khz <= 17.5
    assert report.band_db["cd_top"] < -75.0
    _assert_valid_lufs_and_replaygain(report)


def test_verify_lossy_source_mp3_320k_reports_lossy_and_lufs(synth_audio_suite):
    report = AA.verify_lossless_authenticity(synth_audio_suite["mp3_320"], sample_duration_s=5.0)
    assert report.verdict == "LOSSY_SOURCE"
    assert report.sample_rate == 44100
    _assert_valid_lufs_and_replaygain(report)


def test_verify_replaygain_clamps_to_plus_minus_12db(synth_audio_suite):
    report = AA.verify_lossless_authenticity(synth_audio_suite["quiet_flac"], sample_duration_s=3.0)
    assert report.integrated_lufs is not None and report.integrated_lufs < -30.0
    assert report.replaygain_track_db == 12.0


def test_verify_cancellation_and_invalid_paths_fail_safely(synth_audio_suite, tmp_path):
    with pytest.raises(StopRequested):
        AA.verify_lossless_authenticity(synth_audio_suite["cd_flac"], cancel=lambda: True)

    missing = AA.verify_lossless_authenticity(tmp_path / "does-not-exist.flac")
    assert missing.verdict == "UNVERIFIED" and missing.confidence == 0.0

    unc = AA.verify_lossless_authenticity(r"\\server\share\track.flac")
    assert unc.verdict == "UNVERIFIED" and unc.confidence == 0.0
