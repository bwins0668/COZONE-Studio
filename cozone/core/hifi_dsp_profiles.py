"""Universal audiophile headphone & DAC acoustic profiles, pure-Python biquad math, and 64-bit FFmpeg DSP chain.

This module uses only the Python 3.12 standard library (``math`` / ``dataclasses``).
It provides:

* Universal studio audiophile calibration presets for open-back velour/fabric monitoring
  headphones and hybrid tube/solid-state headphone amplifiers, plus a true zero-filter
  ``bit_perfect_bypass`` default.
* Exact Audio-EQ-Cookbook (Robert Bristow-Johnson) biquad frequency response math for
  peaking, low-shelf, and high-shelf filters at 96 kHz (or any sample rate).
* Automatic worst-case headroom calculation (``compute_safe_preamp_db``) so positive
  EQ boosts never introduce digital inter-sample clipping.
* Validated FFmpeg 7.1 64-bit double-precision (``dblp`` / ``f64``) audio filter graph
  generation, returning ``""`` whenever Bit-Perfect bypass is active.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import math
from typing import Any


DEFAULT_PEQ_FREQS_HZ: tuple[int, ...] = (
    31, 62, 125, 250, 500, 1000, 2000, 4000, 8000, 16000,
)
VALID_FILTER_TYPES: tuple[str, ...] = ("peaking", "lowshelf", "highshelf")
_FFMPEG_FILTER_MAP: dict[str, str] = {
    "peaking": "equalizer",
    "lowshelf": "lowshelf",
    "highshelf": "highshelf",
}

_MIN_FREQ_HZ = 10.0
_MAX_FREQ_HZ = 24000.0
_MIN_GAIN_DB = -24.0
_MAX_GAIN_DB = 24.0
_MIN_Q = 0.1
_MAX_Q = 20.0
_MIN_PREAMP_DB = -30.0
_MAX_PREAMP_DB = 12.0
_MIN_REPLAYGAIN_DB = -24.0
_MAX_REPLAYGAIN_DB = 24.0
_MAX_CUSTOM_BANDS = 32
_ACTIVE_EPS_DB = 0.005
_CURVE_DEFAULT_POINTS = 121
_PREAMP_SCAN_POINTS = 241

# Universal neutral preset aliases mapped onto stable internal preset keys
# so legacy saved user configurations and clean aliases resolve identically.
HIFI_DSP_PRESET_ALIASES: dict[str, str] = {
    "open_velour_ref": "hd490_producing_ref",
    "open_fabric_studio": "hd490_mixing_pleasure",
    "tube_hybrid_synergy": "hd490_ta22_tube_synergy",
}


def _resolve_preset_key(preset_id: str | None) -> str:
    key = str(preset_id or "").strip().lower()
    return HIFI_DSP_PRESET_ALIASES.get(key, key)


def _finite_float(value: Any, name: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a finite number, not bool")
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite number") from exc
    if not math.isfinite(num):
        raise ValueError(f"{name} must be finite")
    return num


def _clamp(value: float, lo: float, hi: float) -> float:
    return lo if value < lo else (hi if value > hi else value)


def _fmt_num(value: float, decimals: int = 2) -> str:
    """Format a finite float cleanly for FFmpeg filter expressions (no scientific notation)."""
    if abs(value) < 0.5 * (10.0 ** (-decimals)):
        value = 0.0
    text = f"{value:.{decimals}f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


@dataclass(frozen=True)
class PeqBand:
    """Single parametric EQ biquad section."""

    freq_hz: float
    gain_db: float
    q: float = 1.41
    filter_type: str = "peaking"

    def __post_init__(self) -> None:
        freq = _finite_float(self.freq_hz, "freq_hz")
        if freq <= 0.0:
            raise ValueError("freq_hz must be > 0")
        gain = _finite_float(self.gain_db, "gain_db")
        if not (_MIN_GAIN_DB <= gain <= _MAX_GAIN_DB):
            raise ValueError(f"gain_db must be within [{_MIN_GAIN_DB}, {_MAX_GAIN_DB}]")
        q_val = _finite_float(self.q, "q")
        if q_val <= 0.0:
            raise ValueError("q must be > 0")
        ftype = str(self.filter_type or "").strip().lower()
        if ftype not in _FFMPEG_FILTER_MAP:
            raise ValueError(
                f"filter_type must be one of {VALID_FILTER_TYPES}, got {self.filter_type!r}"
            )
        object.__setattr__(self, "freq_hz", freq)
        object.__setattr__(self, "gain_db", gain)
        object.__setattr__(self, "q", q_val)
        object.__setattr__(self, "filter_type", ftype)

    def to_dict(self) -> dict[str, Any]:
        return {
            "freq_hz": self.freq_hz,
            "gain_db": self.gain_db,
            "q": self.q,
            "filter_type": self.filter_type,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PeqBand:
        if not isinstance(data, Mapping):
            raise ValueError("PeqBand data must be a mapping")
        return cls(
            freq_hz=data["freq_hz"],
            gain_db=data.get("gain_db", 0.0),
            q=data.get("q", 1.41),
            filter_type=data.get("filter_type", "peaking"),
        )


@dataclass(frozen=True)
class HiFiDspPreset:
    """Hardware-calibrated audiophile acoustic profile."""

    preset_id: str
    name_zh: str
    short_label: str
    subtitle_zh: str
    headphone_model: str
    dac_amp_model: str
    earpad_type: str
    bypass_dsp: bool
    recommended_unity_0db: bool
    preamp_db: float
    crossfeed_strength: float
    bands: tuple[PeqBand, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "preset_id": self.preset_id,
            "name_zh": self.name_zh,
            "short_label": self.short_label,
            "subtitle_zh": self.subtitle_zh,
            "headphone_model": self.headphone_model,
            "dac_amp_model": self.dac_amp_model,
            "earpad_type": self.earpad_type,
            "bypass_dsp": self.bypass_dsp,
            "recommended_unity_0db": self.recommended_unity_0db,
            "preamp_db": self.preamp_db,
            "crossfeed_strength": self.crossfeed_strength,
            "bands": [band.to_dict() for band in self.bands],
        }

    def to_config(self) -> HiFiDspConfig:
        """Build a ready-to-use ``HiFiDspConfig`` initialized from this preset."""
        has_cf = self.crossfeed_strength > 1e-4
        return HiFiDspConfig(
            preset_id=self.preset_id,
            custom_bands=self.bands if self.preset_id == "custom_peq" else (),
            preamp_db=None,
            crossfeed_enabled=has_cf,
            crossfeed_strength=self.crossfeed_strength if has_cf else 0.25,
            replaygain_enabled=False,
            replaygain_db=0.0,
            true_peak_guard=True,
        )


@dataclass(frozen=True)
class HiFiDspConfig:
    """User-facing DSP session configuration."""

    preset_id: str = "bit_perfect_bypass"
    custom_bands: tuple[PeqBand, ...] = ()
    preamp_db: float | None = None
    crossfeed_enabled: bool = False
    crossfeed_strength: float = 0.25
    replaygain_enabled: bool = False
    replaygain_db: float = 0.0
    true_peak_guard: bool = True

    def __post_init__(self) -> None:
        raw_pid = str(self.preset_id or "bit_perfect_bypass").strip().lower() or "bit_perfect_bypass"
        pid = HIFI_DSP_PRESET_ALIASES.get(raw_pid, raw_pid)
        raw_bands = self.custom_bands or ()
        normalized_bands: list[PeqBand] = []
        for idx, item in enumerate(raw_bands):
            if idx >= _MAX_CUSTOM_BANDS:
                break
            if isinstance(item, PeqBand):
                normalized_bands.append(item)
            elif isinstance(item, Mapping):
                normalized_bands.append(PeqBand.from_dict(item))
            else:
                raise ValueError(f"custom_bands[{idx}] must be PeqBand or mapping")

        if self.preamp_db is None:
            preamp: float | None = None
        else:
            preamp = _clamp(
                _finite_float(self.preamp_db, "preamp_db"),
                _MIN_PREAMP_DB,
                _MAX_PREAMP_DB,
            )

        cf_strength = _clamp(
            _finite_float(self.crossfeed_strength, "crossfeed_strength"),
            0.0,
            1.0,
        )
        rg_db = _clamp(
            _finite_float(self.replaygain_db, "replaygain_db"),
            _MIN_REPLAYGAIN_DB,
            _MAX_REPLAYGAIN_DB,
        )

        object.__setattr__(self, "preset_id", pid)
        object.__setattr__(self, "custom_bands", tuple(normalized_bands))
        object.__setattr__(self, "preamp_db", preamp)
        object.__setattr__(self, "crossfeed_enabled", bool(self.crossfeed_enabled))
        object.__setattr__(self, "crossfeed_strength", cf_strength)
        object.__setattr__(self, "replaygain_enabled", bool(self.replaygain_enabled))
        object.__setattr__(self, "replaygain_db", rg_db)
        object.__setattr__(self, "true_peak_guard", bool(self.true_peak_guard))

    def to_dict(self) -> dict[str, Any]:
        return {
            "preset_id": self.preset_id,
            "custom_bands": [band.to_dict() for band in self.custom_bands],
            "preamp_db": self.preamp_db,
            "crossfeed_enabled": self.crossfeed_enabled,
            "crossfeed_strength": self.crossfeed_strength,
            "replaygain_enabled": self.replaygain_enabled,
            "replaygain_db": self.replaygain_db,
            "true_peak_guard": self.true_peak_guard,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> HiFiDspConfig:
        if data is None:
            return cls()
        if not isinstance(data, Mapping):
            raise ValueError("HiFiDspConfig data must be a mapping or None")

        raw_pid = _resolve_preset_key(data.get("preset_id", "bit_perfect_bypass"))
        preset_id = raw_pid if raw_pid in HIFI_DSP_PRESETS else "bit_perfect_bypass"

        raw_bands = data.get("custom_bands", ())
        bands: list[PeqBand] = []
        if isinstance(raw_bands, Sequence) and not isinstance(raw_bands, (str, bytes, bytearray)):
            for item in raw_bands[:_MAX_CUSTOM_BANDS]:
                if isinstance(item, PeqBand):
                    bands.append(item)
                elif isinstance(item, Mapping):
                    bands.append(PeqBand.from_dict(item))

        raw_preamp = data.get("preamp_db", None)
        preamp_db = None if raw_preamp is None else _finite_float(raw_preamp, "preamp_db")

        return cls(
            preset_id=preset_id,
            custom_bands=tuple(bands),
            preamp_db=preamp_db,
            crossfeed_enabled=bool(data.get("crossfeed_enabled", False)),
            crossfeed_strength=_finite_float(
                data.get("crossfeed_strength", 0.25), "crossfeed_strength"
            ),
            replaygain_enabled=bool(data.get("replaygain_enabled", False)),
            replaygain_db=_finite_float(data.get("replaygain_db", 0.0), "replaygain_db"),
            true_peak_guard=bool(data.get("true_peak_guard", True)),
        )


def _log_freq_grid(low_hz: float = 20.0, high_hz: float = 20000.0, count: int = _CURVE_DEFAULT_POINTS) -> list[float]:
    if count <= 1:
        return [float(low_hz)]
    ratio = high_hz / low_hz
    step = count - 1
    return [low_hz * (ratio ** (idx / step)) for idx in range(count)]


def compute_biquad_coefficients(
    band: PeqBand,
    sample_rate: int = 96000,
) -> tuple[float, float, float, float, float, float]:
    """Return normalized RBJ Audio-EQ-Cookbook biquad coefficients ``(b0, b1, b2, 1.0, a1, a2)``."""
    fs = float(sample_rate)
    if fs <= 0.0 or not math.isfinite(fs):
        raise ValueError("sample_rate must be positive and finite")
    if abs(band.gain_db) < 1e-9 or band.freq_hz >= fs * 0.499:
        return (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)

    w0 = 2.0 * math.pi * band.freq_hz / fs
    cos_w0 = math.cos(w0)
    sin_w0 = math.sin(w0)
    alpha = sin_w0 / (2.0 * band.q)
    amp = 10.0 ** (band.gain_db / 40.0)

    if band.filter_type == "peaking":
        b0 = 1.0 + alpha * amp
        b1 = -2.0 * cos_w0
        b2 = 1.0 - alpha * amp
        a0 = 1.0 + alpha / amp
        a1 = -2.0 * cos_w0
        a2 = 1.0 - alpha / amp
    elif band.filter_type == "lowshelf":
        two_sqrt_a_alpha = 2.0 * math.sqrt(amp) * alpha
        b0 = amp * ((amp + 1.0) - (amp - 1.0) * cos_w0 + two_sqrt_a_alpha)
        b1 = 2.0 * amp * ((amp - 1.0) - (amp + 1.0) * cos_w0)
        b2 = amp * ((amp + 1.0) - (amp - 1.0) * cos_w0 - two_sqrt_a_alpha)
        a0 = (amp + 1.0) + (amp - 1.0) * cos_w0 + two_sqrt_a_alpha
        a1 = -2.0 * ((amp - 1.0) + (amp + 1.0) * cos_w0)
        a2 = (amp + 1.0) + (amp - 1.0) * cos_w0 - two_sqrt_a_alpha
    elif band.filter_type == "highshelf":
        two_sqrt_a_alpha = 2.0 * math.sqrt(amp) * alpha
        b0 = amp * ((amp + 1.0) + (amp - 1.0) * cos_w0 + two_sqrt_a_alpha)
        b1 = -2.0 * amp * ((amp - 1.0) + (amp + 1.0) * cos_w0)
        b2 = amp * ((amp + 1.0) + (amp - 1.0) * cos_w0 - two_sqrt_a_alpha)
        a0 = (amp + 1.0) - (amp - 1.0) * cos_w0 + two_sqrt_a_alpha
        a1 = 2.0 * ((amp - 1.0) - (amp + 1.0) * cos_w0)
        a2 = (amp + 1.0) - (amp - 1.0) * cos_w0 - two_sqrt_a_alpha
    else:  # pragma: no cover - guarded by PeqBand.__post_init__
        raise ValueError(f"Unsupported filter_type: {band.filter_type!r}")

    if abs(a0) < 1e-18:
        return (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)

    inv_a0 = 1.0 / a0
    return (b0 * inv_a0, b1 * inv_a0, b2 * inv_a0, 1.0, a1 * inv_a0, a2 * inv_a0)


def _eval_biquad_mag_db(
    coeffs: tuple[float, float, float, float, float, float],
    freq_hz: float,
    sample_rate: float,
) -> float:
    """Evaluate 20*log10(|H(e^{jw})|) using the cancellation-free sin^2(w/2) identity."""
    if freq_hz <= 0.0 or freq_hz >= sample_rate * 0.5:
        return 0.0
    b0, b1, b2, a0, a1, a2 = coeffs
    half_w = math.pi * freq_hz / sample_rate
    sin_half = math.sin(half_w)
    phi = sin_half * sin_half

    b_sum = b0 + b1 + b2
    a_sum = a0 + a1 + a2
    num = (
        b_sum * b_sum
        - 4.0 * phi * (b0 * b1 + 4.0 * b0 * b2 + b1 * b2)
        + 16.0 * phi * phi * b0 * b2
    )
    den = (
        a_sum * a_sum
        - 4.0 * phi * (a0 * a1 + 4.0 * a0 * a2 + a1 * a2)
        + 16.0 * phi * phi * a0 * a2
    )
    if den <= 1e-30:
        return 0.0
    ratio = max(num / den, 1e-30)
    return 10.0 * math.log10(ratio)


def compute_biquad_magnitude_db(
    band: PeqBand,
    freq_hz: float,
    sample_rate: int = 96000,
) -> float:
    """Compute exact magnitude response (in dB) of a single ``PeqBand`` at ``freq_hz``."""
    fs = float(sample_rate)
    if fs <= 0.0 or not math.isfinite(fs):
        raise ValueError("sample_rate must be positive and finite")
    if abs(band.gain_db) < 1e-9:
        return 0.0
    coeffs = compute_biquad_coefficients(band, sample_rate=sample_rate)
    return _eval_biquad_mag_db(coeffs, float(freq_hz), fs)


def compute_frequency_response_curve(
    bands: Sequence[PeqBand],
    *,
    preamp_db: float = 0.0,
    freqs_hz: Sequence[float] | None = None,
    sample_rate: int = 96000,
) -> list[tuple[float, float]]:
    """Compute composite magnitude response ``[(freq_hz, total_db), ...]`` across 20 Hz–20 kHz."""
    fs = float(sample_rate)
    if fs <= 0.0 or not math.isfinite(fs):
        raise ValueError("sample_rate must be positive and finite")
    base_db = _finite_float(preamp_db, "preamp_db")
    grid = (
        _log_freq_grid(20.0, min(20000.0, fs * 0.495), _CURVE_DEFAULT_POINTS)
        if freqs_hz is None
        else [float(f) for f in freqs_hz]
    )
    active_coeffs = [
        compute_biquad_coefficients(band, sample_rate=sample_rate)
        for band in bands
        if abs(band.gain_db) >= 1e-9
    ]
    curve: list[tuple[float, float]] = []
    for freq in grid:
        total = base_db
        for coeffs in active_coeffs:
            total += _eval_biquad_mag_db(coeffs, freq, fs)
        curve.append((freq, total))
    return curve


def compute_safe_preamp_db(
    bands: Sequence[PeqBand],
    *,
    margin_db: float = 0.5,
    sample_rate: int = 96000,
) -> float:
    """Return worst-case negative headroom offset (``<= 0.0`` dB) preventing inter-sample clipping."""
    margin = max(0.0, _finite_float(margin_db, "margin_db"))
    active_bands = [band for band in bands if abs(band.gain_db) >= 1e-9]
    if not active_bands:
        return 0.0

    fs = float(sample_rate)
    max_eval_hz = min(20000.0, fs * 0.495)
    eval_freqs = _log_freq_grid(20.0, max_eval_hz, _PREAMP_SCAN_POINTS)
    for band in active_bands:
        if 20.0 <= band.freq_hz <= max_eval_hz:
            eval_freqs.append(band.freq_hz)

    curve = compute_frequency_response_curve(
        active_bands,
        preamp_db=0.0,
        freqs_hz=eval_freqs,
        sample_rate=sample_rate,
    )
    peak_db = max((db for _, db in curve), default=0.0)
    if peak_db <= 1e-6:
        return 0.0

    raw = -(peak_db + margin)
    # Round conservatively downward to 0.01 dB so peak + preamp never exceeds -margin_db.
    safe = math.floor((raw + 1e-9) * 100.0) / 100.0
    return min(0.0, safe)


# ---------------------------------------------------------------------------
# Built-in Universal Audiophile Acoustic Presets
# ---------------------------------------------------------------------------

_OPEN_VELOUR_REF_BANDS: tuple[PeqBand, ...] = (
    PeqBand(32.0, 2.2, 0.71, "lowshelf"),     # Sub-bass extension
    PeqBand(65.0, -0.6, 1.40, "peaking"),     # Upper sub-bass tightening
    PeqBand(135.0, -2.4, 1.10, "peaking"),    # Clean velour-pad mid-bass bloom
    PeqBand(310.0, -0.7, 1.50, "peaking"),    # Lower-mid transparency
    PeqBand(950.0, 0.5, 1.60, "peaking"),     # Midrange density continuity
    PeqBand(2100.0, 1.8, 1.80, "peaking"),    # Vocal clarity / ear-gain lift
    PeqBand(3700.0, 0.9, 2.20, "peaking"),    # Presence definition
    PeqBand(6200.0, -1.5, 3.20, "peaking"),   # Treble smoothness / sibilance tame
    PeqBand(8400.0, -0.8, 3.50, "peaking"),   # Upper-treble peak control
    PeqBand(11500.0, 1.1, 0.71, "highshelf"), # High-frequency air extension
)

_OPEN_FABRIC_STUDIO_BANDS: tuple[PeqBand, ...] = (
    PeqBand(35.0, 4.2, 0.71, "lowshelf"),     # Compensate open-back sub-bass roll-off
    PeqBand(85.0, 1.4, 1.20, "peaking"),      # Low-end punch & weight
    PeqBand(260.0, -0.5, 1.40, "peaking"),    # Preserve flat neutral lower-mid
    PeqBand(1800.0, 0.6, 1.80, "peaking"),    # Upper-mid imaging focus
    PeqBand(3200.0, -0.9, 2.50, "peaking"),   # Smooth upper-mid edge
    PeqBand(6000.0, -0.6, 3.00, "peaking"),   # Gentle treble polish
    PeqBand(8500.0, -1.0, 3.00, "peaking"),   # Tame fabric-pad 8.5 kHz peak
    PeqBand(12500.0, 0.6, 0.71, "highshelf"), # Subtle open-air shimmer
)

_TUBE_HYBRID_SYNERGY_BANDS: tuple[PeqBand, ...] = (
    PeqBand(34.0, 2.0, 0.71, "lowshelf"),     # Taut sub-bass foundation
    PeqBand(160.0, -1.7, 1.20, "peaking"),    # Clean lower-mid stacking from tube preamp warmth
    PeqBand(420.0, -0.6, 1.50, "peaking"),    # Keep vocal chest transparent on Class-A output stage
    PeqBand(2400.0, 1.2, 1.80, "peaking"),    # Crisp transient articulation
    PeqBand(5800.0, -0.9, 2.80, "peaking"),   # Smooth upper-treble transition
    PeqBand(12000.0, 1.4, 0.71, "highshelf"), # Open holographic stage & overtone air
)

_CLASSICAL_WIDE_STAGE_BANDS: tuple[PeqBand, ...] = (
    PeqBand(36.0, 2.6, 0.71, "lowshelf"),     # Timpani & double-bass hall weight
    PeqBand(150.0, -1.2, 1.30, "peaking"),    # Prevent cello / hall low-mid boom
    PeqBand(1600.0, -0.6, 1.40, "peaking"),   # Subtle depth perspective for orchestral stage
    PeqBand(3400.0, 0.8, 2.00, "peaking"),    # String & woodwind harmonic separation
    PeqBand(7500.0, -0.7, 3.00, "peaking"),   # Natural brass sheen without glare
    PeqBand(12500.0, 1.6, 0.71, "highshelf"), # Concert-hall air & reverberant decay
)

_AUDIOPHILE_VOCAL_BANDS: tuple[PeqBand, ...] = (
    PeqBand(45.0, 1.2, 0.71, "lowshelf"),     # Gentle acoustic bass support
    PeqBand(180.0, -1.1, 1.30, "peaking"),    # Reduce lower-mid chest muddiness
    PeqBand(1100.0, 1.0, 1.30, "peaking"),    # Intimate vocal body fullness
    PeqBand(2600.0, 2.0, 1.70, "peaking"),    # Forward vocal presence & articulation
    PeqBand(6400.0, -1.8, 3.20, "peaking"),   # Sibilance & lip-smack control
    PeqBand(11000.0, 0.8, 0.71, "highshelf"), # Delicate breath & acoustic shimmer
)

_CUSTOM_PEQ_DEFAULT_BANDS: tuple[PeqBand, ...] = tuple(
    PeqBand(float(freq), 0.0, 1.41, "peaking") for freq in DEFAULT_PEQ_FREQS_HZ
)

HIFI_DSP_PRESETS: dict[str, HiFiDspPreset] = {
    "bit_perfect_bypass": HiFiDspPreset(
        preset_id="bit_perfect_bypass",
        name_zh="原音直通 · Bit-Perfect",
        short_label="原音直通",
        subtitle_zh="零 DSP 染色直出，配合外置解码耳放 0 dB 硬件直通",
        headphone_model="通用开放式 / 封闭式监听耳机",
        dac_amp_model="外置 USB DAC / 平衡解码耳放",
        earpad_type="any",
        bypass_dsp=True,
        recommended_unity_0db=True,
        preamp_db=0.0,
        crossfeed_strength=0.0,
        bands=(),
    ),
    "hd490_producing_ref": HiFiDspPreset(
        preset_id="hd490_producing_ref",
        name_zh="开放式监听 · 天鹅绒耳罩校准",
        short_label="天鹅绒校准",
        subtitle_zh="平直低频延展与精准声场结像，适合大编制与母带审听",
        headphone_model="开放式高解析监听耳机（天鹅绒耳罩）",
        dac_amp_model="平衡解码耳放 / USB DAC",
        earpad_type="producing_velour",
        bypass_dsp=False,
        recommended_unity_0db=True,
        preamp_db=compute_safe_preamp_db(_OPEN_VELOUR_REF_BANDS),
        crossfeed_strength=0.0,
        bands=_OPEN_VELOUR_REF_BANDS,
    ),
    "hd490_mixing_pleasure": HiFiDspPreset(
        preset_id="hd490_mixing_pleasure",
        name_zh="开放式监听 · 织物耳罩均衡",
        short_label="织物监听",
        subtitle_zh="清晰中高频瞬态与人声层次分离，适合混音参考与耐听鉴赏",
        headphone_model="开放式高解析监听耳机（织物耳罩）",
        dac_amp_model="平衡解码耳放 / USB DAC",
        earpad_type="mixing_fabric",
        bypass_dsp=False,
        recommended_unity_0db=True,
        preamp_db=compute_safe_preamp_db(_OPEN_FABRIC_STUDIO_BANDS),
        crossfeed_strength=0.0,
        bands=_OPEN_FABRIC_STUDIO_BANDS,
    ),
    "hd490_ta22_tube_synergy": HiFiDspPreset(
        preset_id="hd490_ta22_tube_synergy",
        name_zh="电子管胆味 · 偶次谐波协同",
        short_label="胆味协同",
        subtitle_zh="温和收敛高频毛刺并赋予润泽中频空气感，适配胆石混合放大",
        headphone_model="高阻抗动圈 / 开放式监听耳机",
        dac_amp_model="电子管前级 / 胆石混合解码耳放",
        earpad_type="producing_velour",
        bypass_dsp=False,
        recommended_unity_0db=True,
        preamp_db=compute_safe_preamp_db(_TUBE_HYBRID_SYNERGY_BANDS),
        crossfeed_strength=0.22,
        bands=_TUBE_HYBRID_SYNERGY_BANDS,
    ),
    "classical_wide_stage": HiFiDspPreset(
        preset_id="classical_wide_stage",
        name_zh="古典交响 · 宽声场",
        short_label="古典宽声场",
        subtitle_zh="保持管弦乐动态与厅堂空气感，适度延伸定音鼓下潜并开启轻度自然交叉馈送",
        headphone_model="开放式监听 / 宽声场高解析耳机",
        dac_amp_model="平衡解码耳放 / USB DAC",
        earpad_type="mixing_fabric",
        bypass_dsp=False,
        recommended_unity_0db=True,
        preamp_db=compute_safe_preamp_db(_CLASSICAL_WIDE_STAGE_BANDS),
        crossfeed_strength=0.28,
        bands=_CLASSICAL_WIDE_STAGE_BANDS,
    ),
    "audiophile_vocal_intimate": HiFiDspPreset(
        preset_id="audiophile_vocal_intimate",
        name_zh="发烧人声 · 近场润泽",
        short_label="发烧人声",
        subtitle_zh="突出人声口型密度与气声微动态，收敛 6.4 kHz 齿音刺激并保持背景宁静通透",
        headphone_model="开放式 / 动圈高解析监听耳机",
        dac_amp_model="平衡解码耳放 / 电子管前级",
        earpad_type="producing_velour",
        bypass_dsp=False,
        recommended_unity_0db=True,
        preamp_db=compute_safe_preamp_db(_AUDIOPHILE_VOCAL_BANDS),
        crossfeed_strength=0.18,
        bands=_AUDIOPHILE_VOCAL_BANDS,
    ),
    "custom_peq": HiFiDspPreset(
        preset_id="custom_peq",
        name_zh="自定义 10 段参量均衡 (PEQ)",
        short_label="自定义 PEQ",
        subtitle_zh="31 Hz 至 16 kHz 十段参量自由调节，实时计算防削波安全前置衰减",
        headphone_model="通用自定义监听耳机",
        dac_amp_model="外置 USB DAC / 平衡解码耳放",
        earpad_type="custom",
        bypass_dsp=False,
        recommended_unity_0db=False,
        preamp_db=0.0,
        crossfeed_strength=0.0,
        bands=_CUSTOM_PEQ_DEFAULT_BANDS,
    ),
}


def list_hifi_dsp_presets() -> list[HiFiDspPreset]:
    """Return all built-in audiophile DSP presets in display order."""
    return list(HIFI_DSP_PRESETS.values())


def get_hifi_dsp_preset(preset_id: str | None) -> HiFiDspPreset:
    """Return preset by ID or universal alias, safely falling back to ``bit_perfect_bypass`` if unknown."""
    key = _resolve_preset_key(preset_id)
    return HIFI_DSP_PRESETS.get(key, HIFI_DSP_PRESETS["bit_perfect_bypass"])


get_dsp_preset = get_hifi_dsp_preset


def _coerce_config(config: HiFiDspConfig | Mapping[str, Any] | None) -> HiFiDspConfig:
    if config is None:
        return HiFiDspConfig()
    if isinstance(config, HiFiDspConfig):
        return config
    if isinstance(config, Mapping):
        return HiFiDspConfig.from_dict(config)
    raise TypeError(f"Expected HiFiDspConfig or mapping, got {type(config).__name__}")


def config_for_preset(preset_id: str, **overrides: Any) -> HiFiDspConfig:
    """Create a ``HiFiDspConfig`` initialized from a built-in preset with optional field overrides."""
    base = get_hifi_dsp_preset(preset_id).to_config()
    if not overrides:
        return base
    merged = base.to_dict()
    merged.update(overrides)
    return HiFiDspConfig.from_dict(merged)


def resolve_active_bands(config: HiFiDspConfig) -> tuple[PeqBand, ...]:
    """Return the effective EQ bands for ``config`` (custom bands only when ``preset_id == 'custom_peq'``)."""
    cfg = _coerce_config(config)
    preset = get_hifi_dsp_preset(cfg.preset_id)
    if preset.bypass_dsp:
        return ()
    if preset.preset_id == "custom_peq":
        return cfg.custom_bands if cfg.custom_bands else preset.bands
    return preset.bands


def resolve_effective_preamp_db(
    config: HiFiDspConfig,
    *,
    margin_db: float = 0.5,
    sample_rate: int = 96000,
) -> float:
    """Return the effective preamp gain in dB (manual override or automatic anti-clipping headroom)."""
    cfg = _coerce_config(config)
    if cfg.preamp_db is not None:
        return cfg.preamp_db
    bands = resolve_active_bands(cfg)
    if not bands:
        return 0.0
    return compute_safe_preamp_db(bands, margin_db=margin_db, sample_rate=sample_rate)


def is_bit_perfect_bypass(config: HiFiDspConfig | Mapping[str, Any] | None) -> bool:
    """Return True when the DSP graph should be completely bypassed for Bit-Perfect passthrough."""
    cfg = _coerce_config(config)
    preset = get_hifi_dsp_preset(cfg.preset_id)
    has_crossfeed = bool(cfg.crossfeed_enabled and cfg.crossfeed_strength > 1e-4)
    has_replaygain = bool(cfg.replaygain_enabled and abs(cfg.replaygain_db) >= _ACTIVE_EPS_DB)
    has_manual_preamp = cfg.preamp_db is not None and abs(cfg.preamp_db) >= _ACTIVE_EPS_DB
    if has_crossfeed or has_replaygain or has_manual_preamp:
        return False
    if preset.bypass_dsp:
        return True
    bands = resolve_active_bands(cfg)
    return not any(abs(band.gain_db) >= _ACTIVE_EPS_DB for band in bands)


def build_ffmpeg_audio_filter_chain(config: HiFiDspConfig | Mapping[str, Any] | None) -> str:
    """Build a validated FFmpeg 7.1 64-bit double-precision ``-af`` filter graph, or ``""`` on bypass."""
    cfg = _coerce_config(config)
    if is_bit_perfect_bypass(cfg):
        return ""

    stages: list[str] = ["aformat=sample_fmts=dblp"]

    bands = resolve_active_bands(cfg)
    active_bands = [band for band in bands if abs(band.gain_db) >= _ACTIVE_EPS_DB]

    preamp_db = resolve_effective_preamp_db(cfg)
    if abs(preamp_db) >= _ACTIVE_EPS_DB:
        stages.append(f"volume={_fmt_num(preamp_db)}dB:precision=double")

    for band in active_bands:
        ff_name = _FFMPEG_FILTER_MAP[band.filter_type]
        freq = _clamp(band.freq_hz, _MIN_FREQ_HZ, _MAX_FREQ_HZ)
        q_val = _clamp(band.q, _MIN_Q, _MAX_Q)
        gain = _clamp(band.gain_db, _MIN_GAIN_DB, _MAX_GAIN_DB)
        stages.append(
            f"{ff_name}=f={_fmt_num(freq)}:t=q:w={_fmt_num(q_val)}:g={_fmt_num(gain)}:r=f64"
        )

    if cfg.crossfeed_enabled and cfg.crossfeed_strength > 1e-4:
        strength = _clamp(cfg.crossfeed_strength, 0.01, 1.0)
        stages.append(f"crossfeed=strength={_fmt_num(strength)}:range=0.5:slope=0.5")

    if cfg.replaygain_enabled and abs(cfg.replaygain_db) >= _ACTIVE_EPS_DB:
        rg = _clamp(cfg.replaygain_db, _MIN_REPLAYGAIN_DB, _MAX_REPLAYGAIN_DB)
        stages.append(f"volume={_fmt_num(rg)}dB:precision=double")

    if cfg.true_peak_guard:
        # level=false keeps linear unity gain below -0.175 dBFS (0.98) while preventing inter-sample clipping.
        stages.append("alimiter=limit=0.98:attack=5:release=50:level=false")

    return ",".join(stages)


__all__ = [
    "DEFAULT_PEQ_FREQS_HZ",
    "HIFI_DSP_PRESETS",
    "HIFI_DSP_PRESET_ALIASES",
    "VALID_FILTER_TYPES",
    "HiFiDspConfig",
    "HiFiDspPreset",
    "PeqBand",
    "build_ffmpeg_audio_filter_chain",
    "compute_biquad_coefficients",
    "compute_biquad_magnitude_db",
    "compute_frequency_response_curve",
    "compute_safe_preamp_db",
    "config_for_preset",
    "get_dsp_preset",
    "get_hifi_dsp_preset",
    "is_bit_perfect_bypass",
    "list_hifi_dsp_presets",
    "resolve_active_bands",
    "resolve_effective_preamp_db",
]
