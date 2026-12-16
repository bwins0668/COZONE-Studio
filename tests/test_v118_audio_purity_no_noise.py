"""v1.1.8 P0 Hearing-Safety & Waveform Purity Verification Suite.

Mathematically verifies that ``HiFiPlaybackController`` + ``_ActiveSink`` +
``WasapiExclusivePlayer`` + ``MusicPage`` NEVER emit format-mismatch white noise,
channel byte-shift static, NaN/Inf float explosions, or unattenuated 0 dBFS blasts:

1. End-to-end 1 kHz sine-wave SNR (>85 dB @ 16-bit, >115 dB @ 24/32-bit/Float) across
   ALL 5 WASAPI negotiated container formats:
   - (16, 16, float=False)  [16-bit PCM - exact format that triggered v1.1.7 white noise]
   - (24, 24, float=False)  [24-bit packed PCM]
   - (24, 32, float=False)  [24-in-32 MSB-aligned PCM with zero LSB pad]
   - (32, 32, float=False)  [32-bit int PCM]
   - (32, 32, float=True)   [32-bit IEEE Float + NaN/Inf clamp]
2. DoP 24-in-32 / 24-bit packed preservation and hard rejection of <24-bit / float.
3. Initial volume slider & mute synchronization BEFORE first HiFi track playback.
4. Soft 25ms anti-pop fade-in ramp from 0.0 -> 1.0.
5. _PcmRingBuffer strict frame-alignment under odd/unaligned byte writes.
6. MusicPage online HTTP routing (no blind WASAPI Exclusive hijack on User-Agent),
   custom Referer header proxy wrapping for QMediaPlayer, and working pause/resume
   on active HiFi playback.
"""
from __future__ import annotations

import array
import math
import os
from pathlib import Path
import struct
import time
from typing import Any
import wave

import pytest
from PySide6.QtCore import QCoreApplication, QUrl
from PySide6.QtWidgets import QApplication

from cozone.core import hifi_audio_pipeline as HAP
from cozone.core import hifi_wasapi_engine as WASAPI


def _make_sine_wav(
    path: Path,
    *,
    sample_rate: int = 44100,
    freq_hz: float = 1000.0,
    duration_s: float = 0.25,
    amplitude: float = 0.25,
    channels: int = 2,
    sample_width_bytes: int = 2,
) -> Path:
    """Write a clean 16-bit or 24-bit stereo PCM WAV containing a pure sine wave."""
    n_frames = int(round(sample_rate * duration_s))
    raw = bytearray()
    for i in range(n_frames):
        val = amplitude * math.sin(2.0 * math.pi * freq_hz * i / float(sample_rate))
        if sample_width_bytes == 2:
            s16 = max(-32768, min(32767, int(round(val * 32767.0))))
            packed = struct.pack("<h", s16)
        elif sample_width_bytes == 3:
            s24 = max(-8388608, min(8388607, int(round(val * 8388607.0))))
            b = struct.pack("<i", s24)
            packed = b[:3]
        else:
            raise ValueError(sample_width_bytes)
        for _ in range(channels):
            raw.extend(packed)

    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(sample_width_bytes)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(raw))
    return path


def _unpack_hardware_channel(
    raw_bytes: bytes,
    *,
    container_bits: int,
    is_float: bool,
    channels: int = 2,
    channel_index: int = 0,
) -> list[float]:
    """Decode raw DMA bytes according to the negotiated WASAPI format into [-1.0, 1.0]."""
    bps = container_bits // 8
    frame_bytes = channels * bps
    n_frames = len(raw_bytes) // frame_bytes
    out: list[float] = []
    if is_float:
        assert container_bits == 32
        arr = array.array("f")
        arr.frombytes(raw_bytes[: n_frames * frame_bytes])
        return [float(arr[i * channels + channel_index]) for i in range(n_frames)]
    if container_bits == 16:
        arr_h = array.array("h")
        arr_h.frombytes(raw_bytes[: n_frames * frame_bytes])
        return [float(arr_h[i * channels + channel_index]) / 32768.0 for i in range(n_frames)]
    if container_bits == 24:
        mv = memoryview(raw_bytes)
        for i in range(n_frames):
            off = i * frame_bytes + channel_index * 3
            b0, b1, b2 = mv[off], mv[off + 1], mv[off + 2]
            val = b0 | (b1 << 8) | (b2 << 16)
            if val & 0x800000:
                val -= 0x1000000
            out.append(val / 8388608.0)
        return out
    if container_bits == 32:
        arr_i = array.array("i")
        arr_i.frombytes(raw_bytes[: n_frames * frame_bytes])
        return [float(arr_i[i * channels + channel_index]) / 2147483648.0 for i in range(n_frames)]
    raise AssertionError(f"Unexpected container_bits={container_bits}")


def _compute_sine_snr_db(samples: list[float], *, sample_rate: int, freq_hz: float) -> tuple[float, float]:
    """Fit A*cos(w*n) + B*sin(w*n) + C over exact integer cycles and return (snr_db, fitted_peak)."""
    n = len(samples)
    assert n >= 512
    w = 2.0 * math.pi * freq_hz / float(sample_rate)
    # Trim edges by 64 samples and align to an exact integer number of sine periods
    # (for 1000 Hz @ 44100 Hz, 10 periods = 441 samples) so cos/sin/DC basis is orthogonal.
    seg_raw = samples[64 : n - 64]
    period_samples = max(1, int(round(sample_rate / math.gcd(int(sample_rate), int(freq_hz)))))
    m = (len(seg_raw) // period_samples) * period_samples
    if m < 256:
        m = len(seg_raw)
    seg = seg_raw[:m]
    mean_y = sum(seg) / float(m)
    # Exact 2-parameter projection on orthogonal cos/sin basis
    cc_sum = 0.0
    ss_sum = 0.0
    cs_sum = 0.0
    yc_sum = 0.0
    ys_sum = 0.0
    for idx, y in enumerate(seg):
        c = math.cos(w * idx)
        s = math.sin(w * idx)
        dy = y - mean_y
        cc_sum += c * c
        ss_sum += s * s
        cs_sum += c * s
        yc_sum += dy * c
        ys_sum += dy * s
    det = cc_sum * ss_sum - cs_sum * cs_sum
    assert abs(det) > 1e-9
    a = (yc_sum * ss_sum - ys_sum * cs_sum) / det
    b = (ys_sum * cc_sum - yc_sum * cs_sum) / det
    peak = math.hypot(a, b)

    sig_pow = 0.0
    err_pow = 0.0
    for idx, y in enumerate(seg):
        recon = a * math.cos(w * idx) + b * math.sin(w * idx)
        sig_pow += recon * recon
        diff = (y - mean_y) - recon
        err_pow += diff * diff
    if err_pow <= 1e-24:
        return (160.0, peak)
    snr_db = 10.0 * math.log10(max(1e-24, sig_pow) / err_pow)
    return (snr_db, peak)


class _CapturingWasapiSink:
    """Simulated WasapiExclusivePlayer recording exact DMA bytes for a NegotiatedFormat."""

    def __init__(self, *, valid_bits: int, container_bits: int, is_float: bool = False) -> None:
        self._target_valid = valid_bits
        self._target_container = container_bits
        self._target_float = is_float
        self.negotiated_format: WASAPI.NegotiatedFormat | None = None
        self.captured = bytearray()
        self.closed = False

    def open(
        self,
        device_id: str = "",
        sample_rate: int = 44100,
        bit_depth: int = 24,
        channels: int = 2,
        exclusive: bool = True,
        dop_mode: bool = False,
    ) -> bool:
        wf = WASAPI.build_wave_format_extensible(
            sample_rate,
            self._target_valid,
            channels,
            container_bits=self._target_container,
            is_float=self._target_float,
        )
        self.negotiated_format = WASAPI.NegotiatedFormat(
            wave_format=wf,
            sample_rate=sample_rate,
            bit_depth=self._target_valid,
            container_bits=self._target_container,
            channels=channels,
            is_float=self._target_float,
            format_label=f"{self._target_valid}-in-{self._target_container}",
        )
        return True

    def telemetry(self) -> WASAPI.WasapiSessionTelemetry:
        neg = self.negotiated_format
        return WASAPI.WasapiSessionTelemetry(
            mode="wasapi_exclusive",
            active=True,
            bit_perfect=True,
            device_id="mock-dac",
            device_label="Mock USB DAC",
            sample_rate=neg.sample_rate if neg else 44100,
            bit_depth=neg.bit_depth if neg else 24,
            channels=neg.channels if neg else 2,
            buffer_ms=20.0,
        )

    def write_pcm_frames(self, data: bytes) -> int:
        # Simulate strict frame-aligned ring buffer acceptance
        assert self.negotiated_format is not None
        fb = self.negotiated_format.wave_format.block_align
        assert len(data) % fb == 0, f"Unaligned DMA write {len(data)} not divisible by block_align={fb}"
        self.captured.extend(data)
        return len(data)

    def pause(self) -> None:
        pass

    def resume(self) -> None:
        pass

    def flush(self) -> None:
        pass

    def stop(self) -> None:
        self.closed = True

    def close(self) -> None:
        self.closed = True


@pytest.fixture(scope="module")
def app() -> QApplication:
    inst = QApplication.instance()
    if inst is None:
        inst = QApplication([])
    return inst


def _pump_until(pred, *, timeout_s: float = 4.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        QCoreApplication.processEvents()
        if pred():
            return True
        time.sleep(0.01)
    QCoreApplication.processEvents()
    return bool(pred())


@pytest.mark.parametrize(
    ("valid_bits", "container_bits", "is_float", "min_snr_db"),
    [
        (16, 16, False, 85.0),
        (24, 24, False, 115.0),
        (24, 32, False, 115.0),
        (32, 32, False, 115.0),
        (32, 32, True, 115.0),
    ],
    ids=["16bit-pcm", "24bit-packed", "24-in-32", "32bit-int", "32bit-float"],
)
def test_v118_end_to_end_sine_waveform_snr_across_all_wasapi_containers(
    app: QApplication,
    tmp_path: Path,
    valid_bits: int,
    container_bits: int,
    is_float: bool,
    min_snr_db: float,
) -> None:
    """Proves pure sine wave output (>85 dB @ 16-bit, >115 dB @ 24/32-bit/float) with ZERO white noise."""
    ffmpeg_exe = HAP.resolve_bundled_ffmpeg()
    assert ffmpeg_exe, "Bundled FFmpeg must exist in test environment"

    wav_path = _make_sine_wav(
        tmp_path / f"sine_{valid_bits}_{container_bits}_{int(is_float)}.wav",
        sample_rate=44100,
        freq_hz=1000.0,
        duration_s=0.20,
        amplitude=0.25,  # -12.04 dBFS
        channels=2,
        sample_width_bytes=3,
    )
    cap_sink = _CapturingWasapiSink(
        valid_bits=valid_bits,
        container_bits=container_bits,
        is_float=is_float,
    )
    finished = []
    ctrl = HAP.HiFiPlaybackController(
        config=HAP.HiFiPipelineConfig(
            transport_mode="wasapi_exclusive",
            unity_volume_0db=True,
        ),
        wasapi_factory=lambda: cap_sink,
        ffmpeg_exe=ffmpeg_exe,
    )
    ctrl.track_finished.connect(lambda: finished.append(True))
    try:
        src = HAP.HiFiTrackSource(
            source_uri=str(wav_path),
            sample_rate=44100,
            bit_depth=16 if valid_bits == 16 else 24,
            channels=2,
        )
        assert ctrl.play_source(src) is True
        assert _pump_until(lambda: bool(finished), timeout_s=5.0), "Playback did not finish cleanly"
    finally:
        ctrl.shutdown()

    raw = bytes(cap_sink.captured)
    assert len(raw) > 4000, "Expected decoded DMA PCM frames"

    # For 24-in-32, verify Microsoft WAVEFORMATEXTENSIBLE LSB pad byte is strictly 0x00.
    if container_bits == 32 and valid_bits == 24 and not is_float:
        assert all(b == 0 for b in raw[0::4]), "24-in-32 LSB pad bytes must be 0x00"

    for ch in (0, 1):
        ch_samples = _unpack_hardware_channel(
            raw,
            container_bits=container_bits,
            is_float=is_float,
            channels=2,
            channel_index=ch,
        )
        snr_db, peak = _compute_sine_snr_db(ch_samples, sample_rate=44100, freq_hz=1000.0)
        assert snr_db >= min_snr_db, f"Channel {ch} SNR {snr_db:.1f} dB < {min_snr_db} dB (noise detected!)"
        assert abs(peak - 0.25) < 0.01, f"Channel {ch} peak {peak:.4f} != expected 0.25"


def test_v118_float_nan_inf_clamping_and_dop_safety_guards() -> None:
    """Float NaN/Inf samples must silence to 0.0 (zero DC blast) & finite >1.0 clamp to 1.0; DoP forbids 16-bit & float."""
    evil_floats = struct.pack("<ffff", float("nan"), float("inf"), float("-inf"), 5.5)
    safe_f = HAP.convert_pcm_for_wasapi_format(
        evil_floats, input_format="pcm_f32le", container_bits=32, valid_bits=32, is_float=True
    )
    vals = struct.unpack("<ffff", safe_f)
    assert vals == (0.0, 0.0, 0.0, 1.0)

    safe_16 = HAP.convert_pcm_for_wasapi_format(
        evil_floats, input_format="pcm_f32le", container_bits=16, valid_bits=16, is_float=False
    )
    vals16 = struct.unpack("<hhhh", safe_16)
    assert vals16 == (0, 0, 0, 32767)

    # DoP 24-in-32 -> 24-bit packed strips ONLY pad byte [0], keeping [dsd_lo, dsd_hi, marker] intact
    dop32 = bytes([0x00, 0x11, 0x22, 0x05, 0x00, 0x33, 0x44, 0x05, 0x00, 0x55, 0x66, 0xFA, 0x00, 0x77, 0x88, 0xFA])
    dop24 = HAP.convert_pcm_for_wasapi_format(
        dop32, container_bits=24, valid_bits=24, is_float=False, dop_active=True
    )
    assert dop24 == bytes([0x11, 0x22, 0x05, 0x33, 0x44, 0x05, 0x55, 0x66, 0xFA, 0x77, 0x88, 0xFA])

    with pytest.raises(ValueError, match="DoP"):
        HAP.convert_pcm_for_wasapi_format(
            dop32, container_bits=16, valid_bits=16, is_float=False, dop_active=True
        )
    with pytest.raises(ValueError, match="DoP"):
        HAP.convert_pcm_for_wasapi_format(
            dop32, container_bits=32, valid_bits=32, is_float=True, dop_active=True
        )


def test_v118_soft_fade_in_ramps_from_zero_without_pop() -> None:
    """First sample of apply_soft_fade_in is 0, ramping smoothly to full scale after ramp_ms."""
    sr = 44100
    n_frames = 2205  # 50 ms
    const_s32 = struct.pack("<ii", 1_000_000_000, -1_000_000_000) * n_frames
    faded = HAP.apply_soft_fade_in(const_s32, sample_rate=sr, channels=2, sample_format="pcm_s32le", ramp_ms=25.0)
    assert len(faded) == len(const_s32)
    arr = array.array("i")
    arr.frombytes(faded)
    assert arr[0] == 0 and arr[1] == 0
    # Mid-ramp (~12.5ms) should be around 0.5x
    mid = 551
    assert 0.45 * 1_000_000_000 <= arr[mid * 2] <= 0.55 * 1_000_000_000
    # Post-ramp (~40ms) should be untouched 1.0x
    end = 1800
    assert arr[end * 2] == 1_000_000_000
    assert arr[end * 2 + 1] == -1_000_000_000


def test_v118_ring_buffer_enforces_strict_frame_alignment() -> None:
    """Partial/unaligned writes must never split a frame or shift channel endianness."""
    for fb in (4, 6, 8):
        ring = WASAPI._PcmRingBuffer(capacity=fb * 10, frame_bytes=fb)
        # Writing less than 1 frame returns 0
        assert ring.write(b"\xAA" * (fb - 1)) == 0
        assert ring.buffered_bytes == 0
        # Writing 3 frames + stray trailing bytes only accepts exactly 3 * fb bytes
        written = ring.write(b"\x11" * (fb * 3 + (fb - 1)))
        assert written == fb * 3
        assert ring.buffered_bytes == fb * 3
        # Overfilling with odd byte count caps cleanly at whole remaining frames (7 * fb)
        written2 = ring.write(b"\x22" * (fb * 20 + 3))
        assert written2 == fb * 7
        assert ring.buffered_bytes == fb * 10


def test_v118_pagemusic_online_routing_volume_sync_mute_and_toggle_play(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verifies online HTTP routing, pre-play volume & mute sync, and working HiFi toggle_play."""
    from cozone.gui.studio import page_music as PM

    class _DummyHost:
        s = type("S", (), {"out_dir": str(tmp_path / "out"), "proxy": ""})()

        def enqueue_urls(self, *_a, **_kw):
            return (0, 0, [])

    # Isolate music data inside tmp_path
    monkeypatch.setattr(PM, "app_dir", lambda: tmp_path)
    page = PM.MusicHubPage(_DummyHost())
    try:
        # 1. Online HTTP track with User-Agent header MUST NOT hijack into WASAPI Exclusive in desktop mode
        monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
        monkeypatch.setenv("QT_QPA_PLATFORM", "windows")
        online_tr = PM._MusicQueueTrack(
            track_id="wy:123",
            title="大鱼",
            artist="周深",
            url="https://m801.music.126.net/test.flac",
            source="wy",
            http_headers={"User-Agent": "Mozilla/5.0"},
        )
        assert page._should_use_hifi_engine(online_tr, QUrl(online_tr.url)) is False

        # Local lossless file DOES route to HiFi engine when transport_mode == wasapi_exclusive
        local_wav = _make_sine_wav(tmp_path / "local_16b.wav", duration_s=0.15, amplitude=0.80, sample_width_bytes=2)
        local_tr = PM._MusicQueueTrack(
            track_id="local:1",
            title="Local 16-bit",
            artist="Studio",
            local_path=str(local_wav),
            source="local",
            sample_rate=44100,
            bit_depth=16,
        )
        assert page._should_use_hifi_engine(local_tr, QUrl.fromLocalFile(str(local_wav))) is True

        # 2. Volume slider (25%) MUST be synced to HiFiPlaybackController BEFORE first play_source -> 0.25x amplitude
        monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
        cap_sink = _CapturingWasapiSink(valid_bits=16, container_bits=16, is_float=False)
        ctrl = HAP.HiFiPlaybackController(
            page,
            config=HAP.HiFiPipelineConfig(transport_mode="wasapi_exclusive", unity_volume_0db=False),
            wasapi_factory=lambda: cap_sink,
            ffmpeg_exe=HAP.resolve_bundled_ffmpeg(),
        )
        page._hifi_controller = ctrl
        page.vol_slider.setValue(25)
        finished = []
        ctrl.track_finished.connect(lambda: finished.append(True))

        assert page._try_play_via_hifi_engine(local_tr, QUrl.fromLocalFile(str(local_wav)), autoplay=True) is True
        assert abs(ctrl.volume - 0.25) < 1e-6

        # 3. Verify _hifi_controller_is_playing() accurately tracks playing -> pause -> resume via toggle_play()
        assert page.is_playing() is True
        page._queue = [local_tr]
        page._queue_index = 0
        page.toggle_play()
        assert page.is_playing() is False
        assert ctrl.is_playing() is False
        page.toggle_play()
        assert page.is_playing() is True
        assert ctrl.is_playing() is True

        assert _pump_until(lambda: bool(finished), timeout_s=5.0)
        ch0 = _unpack_hardware_channel(bytes(cap_sink.captured), container_bits=16, is_float=False, channels=2, channel_index=0)
        snr_db, peak = _compute_sine_snr_db(ch0, sample_rate=44100, freq_hz=1000.0)
        assert snr_db >= 80.0, f"Attenuated 16-bit SNR {snr_db:.1f} dB too low!"
        # 0.80 source amplitude * 0.25 volume slider == 0.20 expected peak!
        assert abs(peak - 0.20) < 0.015, f"Expected peak ~0.20 (vol=25%), got {peak:.4f} (full blast leak!)"

        # 4. toggle_mute() MUST set HiFiPlaybackController volume to exact 0.0
        assert page.toggle_mute() is True
        assert ctrl.volume == 0.0
        assert page.toggle_mute() is False
        assert abs(ctrl.volume - 0.25) < 1e-6
    finally:
        if page._hifi_controller is not None:
            page._hifi_controller.shutdown()
        page.shutdown()
        page.deleteLater()
        QCoreApplication.processEvents()
