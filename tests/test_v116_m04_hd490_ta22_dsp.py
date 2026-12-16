"""Tests for universal audiophile acoustic profiles, biquad math, and 64-bit FFmpeg DSP chains."""
from __future__ import annotations

import cmath
import json
import math
import os
import re
import subprocess
import sys

import imageio_ffmpeg
import pytest

from cozone.core.hifi_dsp_profiles import (
    DEFAULT_PEQ_FREQS_HZ,
    HIFI_DSP_PRESETS,
    HIFI_DSP_PRESET_ALIASES,
    HiFiDspConfig,
    HiFiDspPreset,
    PeqBand,
    build_ffmpeg_audio_filter_chain,
    compute_biquad_coefficients,
    compute_biquad_magnitude_db,
    compute_frequency_response_curve,
    compute_safe_preamp_db,
    config_for_preset,
    get_dsp_preset,
    get_hifi_dsp_preset,
    is_bit_perfect_bypass,
    list_hifi_dsp_presets,
    resolve_active_bands,
    resolve_effective_preamp_db,
)


EXPECTED_PRESET_IDS = (
    "bit_perfect_bypass",
    "hd490_producing_ref",
    "hd490_mixing_pleasure",
    "hd490_ta22_tube_synergy",
    "classical_wide_stage",
    "audiophile_vocal_intimate",
    "custom_peq",
)

_FFMPEG_EXE = imageio_ffmpeg.get_ffmpeg_exe()
_CREATE_NO_WINDOW = (
    int(getattr(subprocess, "CREATE_NO_WINDOW", 0) or 0x08000000)
    if (os.name == "nt" or sys.platform == "win32")
    else 0
)


def _run_ffmpeg(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [_FFMPEG_EXE, "-hide_banner", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
        creationflags=_CREATE_NO_WINDOW,
        check=False,
    )


def test_all_seven_presets_registered_and_copy_clean():
    presets = list_hifi_dsp_presets()
    assert tuple(p.preset_id for p in presets) == EXPECTED_PRESET_IDS
    assert tuple(HIFI_DSP_PRESETS.keys()) == EXPECTED_PRESET_IDS
    assert DEFAULT_PEQ_FREQS_HZ == (31, 62, 125, 250, 500, 1000, 2000, 4000, 8000, 16000)

    hype_re = re.compile(
        r"极致|极速|高定|奢华|无缝|智能|一键|全新|沉浸|旗舰|专业级|影院级|主机级|赋能|打造|秒播|秒开|"
        r"丝滑|焕新|强大|轻松|畅享|畅听|闭环|顺手|无感|投喂|母带馆|剧院舞台"
    )
    model_brand_re = re.compile(
        r"HD\s*490|490\s*PRO|HD490|Sennheiser|TA-22|xDuoo|ES9038",
        re.IGNORECASE,
    )
    for pid in EXPECTED_PRESET_IDS:
        preset = get_hifi_dsp_preset(pid)
        assert isinstance(preset, HiFiDspPreset)
        assert preset.preset_id == pid
        assert preset.name_zh.strip()
        assert preset.short_label.strip()
        assert preset.subtitle_zh.strip()
        assert preset.headphone_model.strip()
        assert preset.dac_amp_model.strip()
        assert preset.preamp_db <= 0.0
        for text in (
            preset.name_zh,
            preset.short_label,
            preset.subtitle_zh,
            preset.headphone_model,
            preset.dac_amp_model,
        ):
            assert not hype_re.search(text), f"Banned copy token in {pid}: {text!r}"
            assert not model_brand_re.search(text), f"Hardcoded hardware model copy in {pid}: {text!r}"

    # Unknown or empty IDs safely fall back to Bit-Perfect bypass.
    assert get_hifi_dsp_preset("nonexistent_preset").preset_id == "bit_perfect_bypass"
    assert get_hifi_dsp_preset("").preset_id == "bit_perfect_bypass"
    assert get_hifi_dsp_preset(None).preset_id == "bit_perfect_bypass"
    assert get_dsp_preset("nonexistent_preset").preset_id == "bit_perfect_bypass"


def test_universal_preset_labels_and_clean_alias_compatibility():
    bp = get_dsp_preset("bit_perfect_bypass")
    assert bp.name_zh == "原音直通 · Bit-Perfect"
    assert bp.subtitle_zh == "零 DSP 染色直出，配合外置解码耳放 0 dB 硬件直通"
    assert bp.headphone_model == "通用开放式 / 封闭式监听耳机"
    assert bp.dac_amp_model == "外置 USB DAC / 平衡解码耳放"

    velour = get_dsp_preset("hd490_producing_ref")
    assert velour.name_zh == "开放式监听 · 天鹅绒耳罩校准"
    assert velour.subtitle_zh == "平直低频延展与精准声场结像，适合大编制与母带审听"
    assert velour.headphone_model == "开放式高解析监听耳机（天鹅绒耳罩）"
    assert velour.dac_amp_model == "平衡解码耳放 / USB DAC"

    fabric = get_dsp_preset("hd490_mixing_pleasure")
    assert fabric.name_zh == "开放式监听 · 织物耳罩均衡"
    assert fabric.subtitle_zh == "清晰中高频瞬态与人声层次分离，适合混音参考与耐听鉴赏"
    assert fabric.headphone_model == "开放式高解析监听耳机（织物耳罩）"
    assert fabric.dac_amp_model == "平衡解码耳放 / USB DAC"

    tube = get_dsp_preset("hd490_ta22_tube_synergy")
    assert tube.name_zh == "电子管胆味 · 偶次谐波协同"
    assert tube.subtitle_zh == "温和收敛高频毛刺并赋予润泽中频空气感，适配胆石混合放大"
    assert tube.headphone_model == "高阻抗动圈 / 开放式监听耳机"
    assert tube.dac_amp_model == "电子管前级 / 胆石混合解码耳放"

    expected_aliases = {
        "open_velour_ref": "hd490_producing_ref",
        "open_fabric_studio": "hd490_mixing_pleasure",
        "tube_hybrid_synergy": "hd490_ta22_tube_synergy",
    }
    assert HIFI_DSP_PRESET_ALIASES == expected_aliases
    for alias, canonical in expected_aliases.items():
        assert get_dsp_preset(alias) == get_hifi_dsp_preset(canonical)
        assert get_hifi_dsp_preset(f"  {alias.upper()}  ").preset_id == canonical
        assert config_for_preset(alias).preset_id == canonical
        assert HiFiDspConfig(preset_id=alias).preset_id == canonical
        assert HiFiDspConfig.from_dict({"preset_id": alias}).preset_id == canonical
        assert build_ffmpeg_audio_filter_chain({"preset_id": alias}) == build_ffmpeg_audio_filter_chain(
            {"preset_id": canonical}
        )


def test_bit_perfect_bypass_default_returns_empty_filter_chain():
    preset = get_hifi_dsp_preset("bit_perfect_bypass")
    assert preset.bypass_dsp is True
    assert preset.recommended_unity_0db is True
    assert preset.bands == ()
    assert preset.preamp_db == 0.0
    assert preset.crossfeed_strength == 0.0

    default_cfg = HiFiDspConfig()
    assert default_cfg.preset_id == "bit_perfect_bypass"
    assert is_bit_perfect_bypass(default_cfg) is True
    assert build_ffmpeg_audio_filter_chain(default_cfg) == ""
    assert build_ffmpeg_audio_filter_chain(None) == ""

    # Stale custom_bands must not break Bit-Perfect bypass when preset_id is bit_perfect_bypass.
    stale_cfg = HiFiDspConfig(
        preset_id="bit_perfect_bypass",
        custom_bands=(PeqBand(1000.0, 4.0, 1.41, "peaking"),),
    )
    assert resolve_active_bands(stale_cfg) == ()
    assert is_bit_perfect_bypass(stale_cfg) is True
    assert build_ffmpeg_audio_filter_chain(stale_cfg) == ""


def test_hd490_producing_ref_preset_ten_band_targets_and_headroom():
    preset = get_hifi_dsp_preset("hd490_producing_ref")
    assert preset.bypass_dsp is False
    assert preset.recommended_unity_0db is True
    assert len(preset.bands) == 10
    assert preset.preamp_db < 0.0

    by_freq = {round(b.freq_hz): b for b in preset.bands}
    assert by_freq[32] == PeqBand(32.0, 2.2, 0.71, "lowshelf")
    assert by_freq[135] == PeqBand(135.0, -2.4, 1.1, "peaking")
    assert by_freq[2100] == PeqBand(2100.0, 1.8, 1.8, "peaking")
    assert by_freq[6200] == PeqBand(6200.0, -1.5, 3.2, "peaking")
    assert by_freq[11500] == PeqBand(11500.0, 1.1, 0.71, "highshelf")

    curve = compute_frequency_response_curve(preset.bands, preamp_db=preset.preamp_db)
    assert max(db for _, db in curve) <= -0.49


def test_hd490_mixing_pleasure_preset_targets_and_headroom():
    preset = get_hifi_dsp_preset("hd490_mixing_pleasure")
    assert preset.bypass_dsp is False
    assert preset.recommended_unity_0db is True
    assert preset.preamp_db <= -4.0

    by_freq = {round(b.freq_hz): b for b in preset.bands}
    assert by_freq[35] == PeqBand(35.0, 4.2, 0.71, "lowshelf")
    assert by_freq[85] == PeqBand(85.0, 1.4, 1.2, "peaking")
    assert by_freq[3200] == PeqBand(3200.0, -0.9, 2.5, "peaking")
    assert by_freq[8500] == PeqBand(8500.0, -1.0, 3.0, "peaking")

    curve = compute_frequency_response_curve(preset.bands, preamp_db=preset.preamp_db)
    assert max(db for _, db in curve) <= -0.49


def test_hd490_ta22_tube_synergy_preset_and_crossfeed():
    preset = get_hifi_dsp_preset("hd490_ta22_tube_synergy")
    assert preset.bypass_dsp is False
    assert preset.recommended_unity_0db is True
    assert preset.crossfeed_strength == pytest.approx(0.22)
    assert preset.preamp_db < 0.0

    by_freq = {round(b.freq_hz): b for b in preset.bands}
    assert by_freq[160] == PeqBand(160.0, -1.7, 1.2, "peaking")
    assert by_freq[12000] == PeqBand(12000.0, 1.4, 0.71, "highshelf")

    cfg = config_for_preset("hd490_ta22_tube_synergy")
    assert cfg.crossfeed_enabled is True
    assert cfg.crossfeed_strength == pytest.approx(0.22)
    chain = build_ffmpeg_audio_filter_chain(cfg)
    assert "crossfeed=strength=0.22" in chain

    # User explicitly toggling crossfeed off must suppress the crossfeed stage.
    cfg_no_cf = config_for_preset("hd490_ta22_tube_synergy", crossfeed_enabled=False)
    assert "crossfeed=" not in build_ffmpeg_audio_filter_chain(cfg_no_cf)


@pytest.mark.parametrize("filter_type", ("peaking", "lowshelf", "highshelf"))
def test_biquad_zero_gain_returns_zero_db_across_spectrum(filter_type: str):
    band = PeqBand(1000.0, 0.0, 1.41, filter_type)
    for freq in (20.0, 100.0, 1000.0, 8000.0, 20000.0):
        assert compute_biquad_magnitude_db(band, freq, sample_rate=96000) == pytest.approx(0.0, abs=1e-9)


def test_biquad_peaking_exact_center_gain_symmetry_and_q_width():
    boost = PeqBand(1000.0, 4.0, 1.41, "peaking")
    cut = PeqBand(1000.0, -4.0, 1.41, "peaking")
    assert compute_biquad_magnitude_db(boost, 1000.0, sample_rate=96000) == pytest.approx(4.0, abs=1e-6)
    assert compute_biquad_magnitude_db(cut, 1000.0, sample_rate=96000) == pytest.approx(-4.0, abs=1e-6)

    # Far from center frequency approaches 0 dB, and boost + cut cancel identically.
    assert abs(compute_biquad_magnitude_db(boost, 20.0, sample_rate=96000)) < 0.05
    assert abs(compute_biquad_magnitude_db(boost, 20000.0, sample_rate=96000)) < 0.05
    for freq in (50.0, 250.0, 700.0, 1000.0, 1500.0, 5000.0):
        total = compute_biquad_magnitude_db(boost, freq) + compute_biquad_magnitude_db(cut, freq)
        assert total == pytest.approx(0.0, abs=1e-6)

    # Higher Q is narrower off-center than lower Q.
    wide = PeqBand(1000.0, 6.0, 0.7, "peaking")
    narrow = PeqBand(1000.0, 6.0, 6.0, "peaking")
    assert compute_biquad_magnitude_db(wide, 1500.0) > compute_biquad_magnitude_db(narrow, 1500.0)


def test_biquad_lowshelf_and_highshelf_response_shape():
    ls = PeqBand(100.0, 4.0, 0.71, "lowshelf")
    assert compute_biquad_magnitude_db(ls, 20.0, sample_rate=96000) == pytest.approx(4.0, abs=0.15)
    assert compute_biquad_magnitude_db(ls, 100.0, sample_rate=96000) == pytest.approx(2.0, abs=0.05)
    assert abs(compute_biquad_magnitude_db(ls, 10000.0, sample_rate=96000)) < 0.02

    hs = PeqBand(10000.0, 3.0, 0.71, "highshelf")
    assert abs(compute_biquad_magnitude_db(hs, 100.0, sample_rate=96000)) < 0.02
    assert compute_biquad_magnitude_db(hs, 10000.0, sample_rate=96000) == pytest.approx(1.5, abs=0.05)
    assert compute_biquad_magnitude_db(hs, 20000.0, sample_rate=96000) > 2.6


@pytest.mark.parametrize("sample_rate", (44100, 96000, 192000))
def test_biquad_matches_direct_complex_transfer_function(sample_rate: int):
    bands = (
        PeqBand(32.0, 3.5, 0.71, "lowshelf"),
        PeqBand(2100.0, -2.8, 2.4, "peaking"),
        PeqBand(11500.0, 2.2, 0.71, "highshelf"),
    )
    for band in bands:
        b0, b1, b2, a0, a1, a2 = compute_biquad_coefficients(band, sample_rate=sample_rate)
        for freq in (20.0, 63.0, 1000.0, 6200.0, 16000.0):
            w = 2.0 * math.pi * freq / sample_rate
            z1 = cmath.exp(-1j * w)
            z2 = z1 * z1
            h = (b0 + b1 * z1 + b2 * z2) / (a0 + a1 * z1 + a2 * z2)
            expected_db = 20.0 * math.log10(abs(h))
            actual_db = compute_biquad_magnitude_db(band, freq, sample_rate=sample_rate)
            assert actual_db == pytest.approx(expected_db, abs=1e-7)


def test_compute_frequency_response_curve_log_grid_and_preamp_offset():
    bands = (PeqBand(1000.0, 3.0, 1.41, "peaking"),)
    curve_0 = compute_frequency_response_curve(bands, preamp_db=0.0)
    curve_pre = compute_frequency_response_curve(bands, preamp_db=-3.5)

    assert len(curve_0) >= 64
    assert curve_0[0][0] == pytest.approx(20.0, rel=1e-6)
    assert curve_0[-1][0] == pytest.approx(20000.0, rel=1e-6)
    freqs = [f for f, _ in curve_0]
    assert all(freqs[i] < freqs[i + 1] for i in range(len(freqs) - 1))

    for (f0, db0), (f1, db1) in zip(curve_0, curve_pre, strict=True):
        assert f0 == f1
        assert db1 == pytest.approx(db0 - 3.5, abs=1e-9)


def test_compute_safe_preamp_db_prevents_clipping_and_never_boosts():
    # Empty or purely cut bands require 0 dB headroom reduction (never positive!).
    assert compute_safe_preamp_db(()) == 0.0
    cuts = (PeqBand(135.0, -3.0, 1.2, "peaking"), PeqBand(6200.0, -2.0, 3.0, "peaking"))
    assert compute_safe_preamp_db(cuts) == 0.0

    # High-Q off-grid peaking filter peak must be caught accurately.
    narrow_boost = (PeqBand(1234.5, 6.0, 12.0, "peaking"),)
    preamp_narrow = compute_safe_preamp_db(narrow_boost, margin_db=0.5)
    assert preamp_narrow <= -6.5
    assert compute_biquad_magnitude_db(narrow_boost[0], 1234.5) + preamp_narrow <= -0.5 + 1e-6

    # Stacked low-end boosts cannot clip anywhere in 20 Hz - 20 kHz.
    stacked = (
        PeqBand(120.0, 4.0, 0.71, "lowshelf"),
        PeqBand(55.0, 3.0, 1.2, "peaking"),
    )
    preamp_stacked = compute_safe_preamp_db(stacked, margin_db=0.5)
    assert preamp_stacked < -6.5
    curve = compute_frequency_response_curve(stacked, preamp_db=preamp_stacked)
    assert max(db for _, db in curve) <= -0.5 + 1e-4


def test_filter_chain_64bit_stages_crossfeed_replaygain_and_limiter_toggle():
    cfg = HiFiDspConfig(
        preset_id="hd490_producing_ref",
        crossfeed_enabled=True,
        crossfeed_strength=0.25,
        replaygain_enabled=True,
        replaygain_db=-4.2,
        true_peak_guard=True,
    )
    chain = build_ffmpeg_audio_filter_chain(cfg)
    stages = chain.split(",")

    assert stages[0] == "aformat=sample_fmts=dblp"
    assert stages[1].startswith("volume=") and "dB:precision=double" in stages[1]
    assert any(s.startswith("lowshelf=f=32:") and ":r=f64" in s for s in stages)
    assert any(s.startswith("equalizer=f=135:") and ":r=f64" in s for s in stages)
    assert any(s.startswith("highshelf=f=11500:") and ":r=f64" in s for s in stages)

    cf_idx = next(i for i, s in enumerate(stages) if s.startswith("crossfeed=strength=0.25"))
    rg_idx = next(i for i, s in enumerate(stages) if s == "volume=-4.2dB:precision=double")
    lim_idx = next(i for i, s in enumerate(stages) if s.startswith("alimiter=limit=0.98:attack=5:release=50"))
    assert cf_idx < rg_idx < lim_idx

    # Turning off true_peak_guard omits alimiter.
    cfg_no_lim = HiFiDspConfig(preset_id="hd490_producing_ref", true_peak_guard=False)
    assert "alimiter=" not in build_ffmpeg_audio_filter_chain(cfg_no_lim)

    # Enabling crossfeed or ReplayGain on bit_perfect_bypass exits bypass cleanly.
    cf_only = HiFiDspConfig(preset_id="bit_perfect_bypass", crossfeed_enabled=True, crossfeed_strength=0.2)
    assert is_bit_perfect_bypass(cf_only) is False
    cf_chain = build_ffmpeg_audio_filter_chain(cf_only)
    assert cf_chain.startswith("aformat=sample_fmts=dblp,")
    assert "crossfeed=strength=0.2" in cf_chain

    rg_only = HiFiDspConfig(preset_id="bit_perfect_bypass", replaygain_enabled=True, replaygain_db=-3.0)
    assert is_bit_perfect_bypass(rg_only) is False
    assert "volume=-3dB:precision=double" in build_ffmpeg_audio_filter_chain(rg_only)


def test_custom_peq_bypass_when_flat_and_serialization_roundtrip():
    flat_custom = HiFiDspConfig(preset_id="custom_peq")
    assert is_bit_perfect_bypass(flat_custom) is True
    assert build_ffmpeg_audio_filter_chain(flat_custom) == ""

    custom = HiFiDspConfig(
        preset_id="custom_peq",
        custom_bands=(
            PeqBand(31.0, 2.5, 0.71, "lowshelf"),
            PeqBand(250.0, -1.5, 1.41, "peaking"),
            PeqBand(16000.0, 1.2, 0.71, "highshelf"),
        ),
        preamp_db=-3.1,
        crossfeed_enabled=True,
        crossfeed_strength=0.3,
        replaygain_enabled=True,
        replaygain_db=-2.4,
        true_peak_guard=True,
    )
    assert is_bit_perfect_bypass(custom) is False
    assert resolve_effective_preamp_db(custom) == pytest.approx(-3.1)

    encoded = json.dumps(custom.to_dict(), ensure_ascii=False)
    restored = HiFiDspConfig.from_dict(json.loads(encoded))
    assert restored == custom
    assert build_ffmpeg_audio_filter_chain(restored) == build_ffmpeg_audio_filter_chain(custom)

    # Dict duck-typing works directly in build_ffmpeg_audio_filter_chain & from_dict(None).
    assert build_ffmpeg_audio_filter_chain(custom.to_dict()) == build_ffmpeg_audio_filter_chain(custom)
    assert HiFiDspConfig.from_dict(None) == HiFiDspConfig()
    assert HiFiDspConfig.from_dict({"preset_id": "unknown_legacy"}).preset_id == "bit_perfect_bypass"


def test_peq_band_and_config_validation_rejects_invalid_values():
    with pytest.raises(ValueError):
        PeqBand(1000.0, 1.0, 1.41, "bandpass")
    with pytest.raises(ValueError):
        PeqBand(-50.0, 1.0)
    with pytest.raises(ValueError):
        PeqBand(1000.0, 1.0, 0.0)
    with pytest.raises(ValueError):
        PeqBand(1000.0, float("nan"))
    with pytest.raises(ValueError):
        PeqBand(1000.0, 30.0)
    with pytest.raises(ValueError):
        HiFiDspConfig.from_dict("not-a-mapping")  # type: ignore[arg-type]


@pytest.mark.parametrize("preset_id", EXPECTED_PRESET_IDS)
def test_real_ffmpeg_validates_every_preset_filter_chain(preset_id: str):
    if preset_id == "custom_peq":
        cfg = HiFiDspConfig(
            preset_id="custom_peq",
            custom_bands=(
                PeqBand(31.0, 2.0, 0.71, "lowshelf"),
                PeqBand(1000.0, -1.5, 1.41, "peaking"),
                PeqBand(16000.0, 1.5, 0.71, "highshelf"),
            ),
            crossfeed_enabled=True,
            crossfeed_strength=0.25,
            replaygain_enabled=True,
            replaygain_db=-1.8,
        )
    else:
        cfg = config_for_preset(preset_id)

    chain = build_ffmpeg_audio_filter_chain(cfg)
    if preset_id == "bit_perfect_bypass":
        assert chain == ""
        proc = _run_ffmpeg(["-f", "lavfi", "-i", "anullsrc=r=96000:cl=stereo", "-t", "0.05", "-f", "null", "-"])
    else:
        assert chain.startswith("aformat=sample_fmts=dblp,")
        proc = _run_ffmpeg(
            ["-f", "lavfi", "-i", "anullsrc=r=96000:cl=stereo", "-t", "0.05", "-af", chain, "-f", "null", "-"]
        )
    assert proc.returncode == 0, f"FFmpeg rejected {preset_id} chain {chain!r}:\n{proc.stderr}"


def test_real_ffmpeg_biquad_response_matches_pure_python_math():
    """Verify pure-Python RBJ biquad math agrees with real FFmpeg 7.1 equalizer and lowshelf."""
    peaking_band = PeqBand(1000.0, 4.0, 1.41, "peaking")
    cfg_peak = HiFiDspConfig(
        preset_id="custom_peq",
        custom_bands=(peaking_band,),
        preamp_db=-10.0,
        true_peak_guard=False,
    )
    chain_peak = build_ffmpeg_audio_filter_chain(cfg_peak)
    proc = _run_ffmpeg(
        [
            "-f", "lavfi",
            "-i", "aevalsrc=0.5*sin(2*PI*1000*t)|0.5*sin(2*PI*1000*t):s=96000:d=0.2",
            "-af", f"{chain_peak},volumedetect",
            "-f", "null", "-",
        ]
    )
    assert proc.returncode == 0, proc.stderr
    match = re.search(r"max_volume:\s*(-?\d+(?:\.\d+)?)\s*dB", proc.stderr)
    assert match is not None, proc.stderr
    measured_max_db = float(match.group(1))
    # 0.5 amplitude = -6.02 dBFS; preamp = -10.0 dB; +4.0 dB peaking => expected -12.02 dBFS.
    expected_db = 20.0 * math.log10(0.5) - 10.0 + compute_biquad_magnitude_db(peaking_band, 1000.0, 96000)
    assert measured_max_db == pytest.approx(expected_db, abs=0.25)

    # Check lowshelf corner (100 Hz) steady-state agreement after IIR startup transient settles.
    ls_band = PeqBand(100.0, 4.0, 0.71, "lowshelf")
    cfg_ls = HiFiDspConfig(
        preset_id="custom_peq",
        custom_bands=(ls_band,),
        preamp_db=-10.0,
        true_peak_guard=False,
    )
    chain_ls = build_ffmpeg_audio_filter_chain(cfg_ls)
    proc_ls = _run_ffmpeg(
        [
            "-f", "lavfi",
            "-i", "aevalsrc=0.5*sin(2*PI*100*t)|0.5*sin(2*PI*100*t):s=96000:d=0.4",
            "-af", f"{chain_ls},atrim=start=0.15,volumedetect",
            "-f", "null", "-",
        ]
    )
    assert proc_ls.returncode == 0, proc_ls.stderr
    match_ls = re.search(r"max_volume:\s*(-?\d+(?:\.\d+)?)\s*dB", proc_ls.stderr)
    assert match_ls is not None, proc_ls.stderr
    expected_ls_db = 20.0 * math.log10(0.5) - 10.0 + compute_biquad_magnitude_db(ls_band, 100.0, 96000)
    assert float(match_ls.group(1)) == pytest.approx(expected_ls_db, abs=0.2)


def test_real_ffmpeg_safe_preamp_and_limiter_prevent_clipping_on_fullscale_signal():
    """Full-scale 0 dBFS 35 Hz tone through +4.2 dB Mixing Pad boost must not clip."""
    cfg = config_for_preset("hd490_mixing_pleasure")
    chain = build_ffmpeg_audio_filter_chain(cfg)
    proc = _run_ffmpeg(
        [
            "-f", "lavfi",
            "-i", "aevalsrc=sin(2*PI*35*t)|sin(2*PI*35*t):s=96000:d=0.3",
            "-af", f"{chain},volumedetect",
            "-f", "null", "-",
        ]
    )
    assert proc.returncode == 0, proc.stderr
    match = re.search(r"max_volume:\s*(-?\d+(?:\.\d+)?)\s*dB", proc.stderr)
    assert match is not None, proc.stderr
    assert float(match.group(1)) <= -0.1
