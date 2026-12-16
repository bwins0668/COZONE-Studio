"""Unit & integration tests for 64-bit lossless HiFi decode pipeline & audio device pinning.

HEARING SAFETY: Every test uses digital-silence (or sub-audible -98 dBFS mock-only)
WAV/FLAC fixtures with in-memory mock PCM sinks. No audio is ever emitted to real
hardware endpoints.
"""
from __future__ import annotations

import array
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import struct
import subprocess
import sys
import threading
import time
import types
import wave

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QByteArray, QCoreApplication, QObject, Qt, Signal
from PySide6.QtWidgets import QApplication
import pytest

from cozone.core import audio_authenticity as AA
from cozone.core import hifi_audio_pipeline as pipeline
from cozone.core.hifi_audio_pipeline import (
    HiFiPipelineConfig,
    HiFiPipelineTelemetry,
    HiFiPlaybackController,
    HiFiTrackSource,
    active_ffmpeg_process_count,
    build_ffmpeg_decode_command,
    format_ffmpeg_http_headers,
    resolve_bundled_ffmpeg,
    scale_pcm_buffer,
)
from cozone.gui import audio_routing


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


@pytest.fixture(autouse=True)
def _clean_audio_router():
    audio_routing.shutdown_audio_output_router()
    yield
    audio_routing.shutdown_audio_output_router()
    app = QCoreApplication.instance()
    if app is not None:
        app.processEvents()


# ---------------------------------------------------------------------------
# Synthetic digital-silence WAV/FLAC fixture helpers (zero audible output)
# ---------------------------------------------------------------------------


def _write_silent_wav_24bit(
    path: Path,
    *,
    sample_rate: int = 96000,
    duration_ms: int = 250,
    channels: int = 2,
    dc_value_24: int = 0,
) -> Path:
    """Write a pure-Python 24-bit PCM WAV file (digital silence by default)."""
    total_frames = int(round(sample_rate * duration_ms / 1000.0))
    if dc_value_24 == 0:
        payload = b"\x00" * (total_frames * channels * 3)
    else:
        # 24-bit signed little-endian sample (used only with in-memory mock sink)
        v = dc_value_24 & 0xFFFFFF
        sample_3 = bytes((v & 0xFF, (v >> 8) & 0xFF, (v >> 16) & 0xFF))
        payload = sample_3 * (total_frames * channels)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(3)  # 24-bit PCM
        wf.setframerate(sample_rate)
        wf.writeframes(payload)
    return path


def _write_silent_flac_24bit(
    path: Path,
    *,
    sample_rate: int = 96000,
    duration_ms: int = 250,
    channels: int = 2,
) -> Path:
    """Encode a 24-bit digital-silence FLAC using bundled FFmpeg."""
    wav_tmp = path.with_suffix(".tmp.wav")
    _write_silent_wav_24bit(wav_tmp, sample_rate=sample_rate, duration_ms=duration_ms, channels=channels)
    exe = resolve_bundled_ffmpeg()
    assert exe, "Bundled FFmpeg executable not found"
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    proc = subprocess.run(
        [
            exe,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(wav_tmp),
            "-c:a",
            "flac",
            str(path),
        ],
        capture_output=True,
        creationflags=flags,
        check=False,
    )
    wav_tmp.unlink(missing_ok=True)
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
    assert path.is_file() and path.stat().st_size > 0
    return path


# ---------------------------------------------------------------------------
# In-memory mock WASAPI & Shared PCM sinks (never touch real audio hardware)
# ---------------------------------------------------------------------------


@dataclass
class _MockWasapiTel:
    mode: str = "wasapi_exclusive"
    active: bool = True
    bit_perfect: bool = True
    device_id: str = "{mock-xduoo}"
    device_label: str = "2- xDuoo USB Audio"
    sample_rate: int = 96000
    bit_depth: int = 24
    channels: int = 2
    buffer_ms: float = 40.0
    fallback_reason: str = ""


class _MockWasapiSink:
    def __init__(
        self,
        *,
        open_succeeds: bool = True,
        fallback_reason: str = "",
        device_label: str = "2- xDuoo USB Audio",
        chunk_delay_s: float = 0.0,
        on_chunk=None,
    ) -> None:
        self.open_succeeds = open_succeeds
        self.fallback_reason = fallback_reason
        self.device_label = device_label
        self.chunk_delay_s = chunk_delay_s
        self.on_chunk = on_chunk

        self.open_calls: list[dict] = []
        self.close_count = 0
        self.stop_count = 0
        self.flush_count = 0
        self.pause_count = 0
        self.resume_count = 0
        self.chunks: list[bytes] = []
        self.total_bytes = 0
        self._sr = 0
        self._bits = 0
        self._ch = 2
        self._dop = False
        self._lock = threading.Lock()

    def open(
        self,
        device_id: str,
        sample_rate: int,
        bit_depth: int,
        channels: int = 2,
        exclusive: bool = True,
        dop_mode: bool = False,
    ) -> bool:
        self.open_calls.append(
            {
                "device_id": device_id,
                "sample_rate": sample_rate,
                "bit_depth": bit_depth,
                "channels": channels,
                "exclusive": exclusive,
                "dop_mode": dop_mode,
            }
        )
        self._sr = sample_rate
        self._bits = bit_depth
        self._ch = channels
        self._dop = dop_mode
        return self.open_succeeds

    def write_pcm_frames(self, data: bytes) -> int:
        if self.chunk_delay_s > 0:
            time.sleep(self.chunk_delay_s)
        with self._lock:
            self.chunks.append(data)
            self.total_bytes += len(data)
        if callable(self.on_chunk):
            self.on_chunk(self, data)
        return len(data)

    def pause(self) -> None:
        self.pause_count += 1

    def resume(self) -> None:
        self.resume_count += 1

    def flush(self) -> None:
        self.flush_count += 1

    def stop(self) -> None:
        self.stop_count += 1

    def close(self) -> None:
        self.close_count += 1

    def telemetry(self) -> _MockWasapiTel:
        return _MockWasapiTel(
            active=self.open_succeeds,
            bit_perfect=self.open_succeeds,
            device_label=self.device_label,
            sample_rate=self._sr,
            bit_depth=self._bits,
            channels=self._ch,
            fallback_reason=self.fallback_reason,
        )


class _MockSharedSink:
    def __init__(
        self,
        *,
        sample_rate: int = 44100,
        bit_depth: int = 24,
        channels: int = 2,
        sample_format: str = "pcm_s32le",
        device_id: str = "",
        device_label: str = "Shared HiFi Mock",
        handles_volume: bool = True,
        chunk_delay_s: float = 0.0,
    ) -> None:
        self.sample_rate = sample_rate
        self.bit_depth = bit_depth
        self.channels = channels
        self.sample_format = sample_format
        self.device_id = device_id
        self.device_label = device_label
        self._handles_volume = handles_volume
        self.chunk_delay_s = chunk_delay_s
        self.chunks: list[bytes] = []
        self.total_bytes = 0
        self.volume_calls: list[float] = []
        self.flush_count = 0
        self.close_count = 0
        self._lock = threading.Lock()
        if not handles_volume:
            # Remove volume setter attribute dynamically for raw PCM volume scaling tests.
            self.set_volume = None  # type: ignore[assignment]

    def write_pcm_frames(self, data: bytes) -> int:
        if self.chunk_delay_s > 0:
            time.sleep(self.chunk_delay_s)
        with self._lock:
            self.chunks.append(data)
            self.total_bytes += len(data)
        return len(data)

    def set_volume(self, vol: float) -> None:
        self.volume_calls.append(float(vol))

    def pause(self) -> None:
        pass

    def resume(self) -> None:
        pass

    def flush(self) -> None:
        self.flush_count += 1

    def stop(self) -> None:
        pass

    def close(self) -> None:
        self.close_count += 1


def _wait_event(ev: threading.Event, qapp: QApplication, timeout_s: float = 8.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if ev.is_set():
            qapp.processEvents()
            return True
        qapp.processEvents()
        time.sleep(0.01)
    qapp.processEvents()
    return ev.is_set()


# ---------------------------------------------------------------------------
# 1. Pipeline Decode, DSP, Resample, CUE Slicing & Gapless Tests
# ---------------------------------------------------------------------------


def test_decode_24bit_96khz_flac_bit_perfect_exclusive(qapp, tmp_path):
    flac_path = _write_silent_flac_24bit(tmp_path / "silent_96k.flac", sample_rate=96000, duration_ms=250)
    sinks: list[_MockWasapiSink] = []

    def _make_wasapi():
        s = _MockWasapiSink(device_label="2- xDuoo USB Audio")
        sinks.append(s)
        return s

    ctrl = HiFiPlaybackController(
        config=HiFiPipelineConfig(transport_mode="wasapi_exclusive", unity_volume_0db=True),
        wasapi_factory=_make_wasapi,
    )
    finished = threading.Event()
    states: list[str] = []
    telemetries: list[HiFiPipelineTelemetry] = []
    ctrl.track_finished.connect(finished.set)
    ctrl.state_changed.connect(states.append)
    ctrl.telemetry_changed.connect(telemetries.append)

    try:
        src = HiFiTrackSource(source_uri=str(flac_path), sample_rate=96000, bit_depth=24, channels=2, track_id="t96")
        assert ctrl.play_source(src) is True
        assert _wait_event(finished, qapp), "24-bit/96kHz FLAC playback did not finish in time"
        tel = telemetries[0]
        assert tel.transport_mode == "wasapi_exclusive"
        assert tel.bit_perfect is True
        assert tel.source_sample_rate == 96000
        assert tel.output_sample_rate == 96000
        assert tel.bit_depth == 24
        assert tel.channels == 2
        assert tel.dsp_active is False
        assert tel.dop_active is False

        assert len(sinks) == 1
        expected_bytes = int(round(96000 * 0.250)) * 2 * 4  # 24,000 frames * 8 bytes = 192,000
        assert sinks[0].total_bytes == expected_bytes
        assert all(len(c) % 8 == 0 for c in sinks[0].chunks)
        assert "playing" in states and states[-1] == "stopped"
        assert ctrl.is_playing() is False
    finally:
        ctrl.shutdown()
    assert active_ffmpeg_process_count() == 0


def test_decode_pcm_f32le_with_64bit_dsp_filter_chain(qapp, tmp_path):
    wav_path = _write_silent_wav_24bit(tmp_path / "silent_dsp.wav", sample_rate=96000, duration_ms=200)
    sinks: list[_MockWasapiSink] = []

    ctrl = HiFiPlaybackController(
        config=HiFiPipelineConfig(
            transport_mode="wasapi_exclusive",
            unity_volume_0db=True,
            filter_chain="volume=-2.0dB,equalizer=f=1000:t=q:w=1.41:g=1.5",
        ),
        wasapi_factory=lambda: (sinks.append(_MockWasapiSink()) or sinks[-1]),
        sample_format="pcm_f32le",
    )
    finished = threading.Event()
    errors: list[str] = []
    telemetries: list[HiFiPipelineTelemetry] = []
    ctrl.track_finished.connect(finished.set)
    ctrl.error_occurred.connect(errors.append)
    ctrl.telemetry_changed.connect(telemetries.append)

    try:
        src = HiFiTrackSource(source_uri=str(wav_path), sample_rate=96000, bit_depth=24, channels=2)
        assert ctrl.play_source(src) is True
        assert _wait_event(finished, qapp)
        tel = telemetries[0]
        assert tel.dsp_active is True
        assert tel.bit_perfect is False  # DSP active disables bit-perfect badge

        assert errors == []
        expected_bytes = int(round(96000 * 0.200)) * 2 * 4
        assert sinks[0].total_bytes == expected_bytes
    finally:
        ctrl.shutdown()


def test_high_precision_resampling_target_sample_rate(qapp, tmp_path):
    wav_path = _write_silent_wav_24bit(tmp_path / "silent_44k.wav", sample_rate=44100, duration_ms=200)
    sinks: list[_MockWasapiSink] = []

    ctrl = HiFiPlaybackController(
        config=HiFiPipelineConfig(
            transport_mode="wasapi_exclusive",
            unity_volume_0db=True,
            target_sample_rate=96000,
        ),
        wasapi_factory=lambda: (sinks.append(_MockWasapiSink()) or sinks[-1]),
    )
    finished = threading.Event()
    telemetries: list[HiFiPipelineTelemetry] = []
    ctrl.track_finished.connect(finished.set)
    ctrl.telemetry_changed.connect(telemetries.append)

    try:
        src = HiFiTrackSource(source_uri=str(wav_path), sample_rate=44100, bit_depth=24, channels=2)
        assert ctrl.play_source(src) is True
        assert _wait_event(finished, qapp)
        tel = telemetries[0]
        assert tel.source_sample_rate == 44100
        assert tel.output_sample_rate == 96000
        assert tel.bit_perfect is False  # Resampling alters bit stream

        expected_bytes = int(round(96000 * 0.200)) * 2 * 4
        # Resampler filter tail can differ by at most a handful of frames
        assert abs(sinks[0].total_bytes - expected_bytes) <= 256 * 8
    finally:
        ctrl.shutdown()


def test_cue_start_end_ms_exact_frame_trimming(qapp, tmp_path):
    # Whole-disc 1000ms 24-bit/96kHz FLAC -> slice [250ms, 625ms] = exactly 375ms = 36,000 frames!
    disc_flac = _write_silent_flac_24bit(tmp_path / "album_disc.flac", sample_rate=96000, duration_ms=1000)
    sinks: list[_MockWasapiSink] = []

    ctrl = HiFiPlaybackController(
        config=HiFiPipelineConfig(transport_mode="wasapi_exclusive", unity_volume_0db=True),
        wasapi_factory=lambda: (sinks.append(_MockWasapiSink()) or sinks[-1]),
    )
    finished = threading.Event()
    durations: list[int] = []
    ctrl.track_finished.connect(finished.set)
    ctrl.duration_changed.connect(durations.append)

    try:
        cue_track = HiFiTrackSource(
            source_uri=str(disc_flac),
            sample_rate=96000,
            bit_depth=24,
            channels=2,
            start_ms=250,
            end_ms=625,
            track_id="cue-track-02",
        )
        assert ctrl.play_source(cue_track) is True
        assert _wait_event(finished, qapp)
        assert durations == [375]
        expected_frames = 36000  # 0.375 * 96000
        assert sinks[0].total_bytes == expected_frames * 8
    finally:
        ctrl.shutdown()


def test_gapless_transition_matching_rate_reuses_open_sink(qapp, tmp_path):
    track_a_path = _write_silent_flac_24bit(tmp_path / "gapless_a.flac", sample_rate=96000, duration_ms=250)
    track_b_path = _write_silent_flac_24bit(tmp_path / "gapless_b.flac", sample_rate=96000, duration_ms=300)

    sinks: list[_MockWasapiSink] = []
    close_at_transition: list[int] = []
    open_at_transition: list[int] = []
    transitions: list[str] = []
    seen_gapless_ready = threading.Event()
    finished = threading.Event()

    def _make_wasapi():
        s = _MockWasapiSink(chunk_delay_s=0.015)
        sinks.append(s)
        return s

    ctrl = HiFiPlaybackController(
        config=HiFiPipelineConfig(transport_mode="wasapi_exclusive", unity_volume_0db=True),
        wasapi_factory=_make_wasapi,
    )

    def _on_tel(tel: HiFiPipelineTelemetry):
        if tel.gapless_ready:
            seen_gapless_ready.set()

    def _on_transition(tid: str):
        transitions.append(tid)
        open_at_transition.append(len(sinks))
        close_at_transition.append(sinks[0].close_count)

    ctrl.telemetry_changed.connect(_on_tel)
    ctrl.gapless_transitioned.connect(_on_transition)
    ctrl.track_finished.connect(finished.set)

    try:
        src_a = HiFiTrackSource(source_uri=str(track_a_path), sample_rate=96000, bit_depth=24, channels=2, track_id="trk-A")
        src_b = HiFiTrackSource(source_uri=str(track_b_path), sample_rate=96000, bit_depth=24, channels=2, track_id="trk-B")
        assert ctrl.play_source(src_a) is True
        ctrl.set_next_gapless_source(src_b)

        assert _wait_event(seen_gapless_ready, qapp), "gapless_ready never became True during Track A"
        assert _wait_event(finished, qapp), "Gapless A->B sequence did not finish"

        assert transitions == ["trk-B"]
        # Hardware sink was NEVER closed or reopened across the gapless boundary!
        assert len(sinks) == 1
        assert len(sinks[0].open_calls) == 1
        assert open_at_transition == [1]
        assert close_at_transition == [0]
        expected_total_bytes = (int(96000 * 0.250) + int(96000 * 0.300)) * 8
        assert sinks[0].total_bytes == expected_total_bytes
        assert ctrl.telemetry().gapless_ready is False
    finally:
        ctrl.shutdown()
    assert active_ffmpeg_process_count() == 0


def test_gapless_transition_different_sample_rate_switches_clock(qapp, tmp_path):
    track_44 = _write_silent_wav_24bit(tmp_path / "rate_44k.wav", sample_rate=44100, duration_ms=150)
    track_96 = _write_silent_wav_24bit(tmp_path / "rate_96k.wav", sample_rate=96000, duration_ms=150)

    sinks: list[_MockWasapiSink] = []
    transitions: list[str] = []
    finished = threading.Event()

    ctrl = HiFiPlaybackController(
        config=HiFiPipelineConfig(transport_mode="wasapi_exclusive", unity_volume_0db=True),
        wasapi_factory=lambda: (sinks.append(_MockWasapiSink()) or sinks[-1]),
    )
    ctrl.gapless_transitioned.connect(transitions.append)
    ctrl.track_finished.connect(finished.set)

    try:
        src_a = HiFiTrackSource(source_uri=str(track_44), sample_rate=44100, bit_depth=24, channels=2, track_id="rate-44")
        src_b = HiFiTrackSource(source_uri=str(track_96), sample_rate=96000, bit_depth=24, channels=2, track_id="rate-96")
        # Pre-queue before play_source to verify pre-play queuing works cleanly too.
        ctrl.set_next_gapless_source(src_b)
        assert ctrl.play_source(src_a) is True
        assert _wait_event(finished, qapp)

        assert transitions == ["rate-96"]
        assert len(sinks) == 2
        assert sinks[0].open_calls[0]["sample_rate"] == 44100
        assert sinks[0].close_count == 1
        assert sinks[1].open_calls[0]["sample_rate"] == 96000
        assert sinks[0].total_bytes == int(round(44100 * 0.150)) * 8
        assert sinks[1].total_bytes == int(round(96000 * 0.150)) * 8
    finally:
        ctrl.shutdown()


def test_unity_volume_0db_lock_preserves_exact_pcm_bits_and_toggles(qapp, tmp_path):
    # Sub-audible -98 dBFS DC marker (value=100 in 24-bit) routed ONLY to in-memory mock sink.
    wav_path = _write_silent_wav_24bit(
        tmp_path / "unity_marker.wav",
        sample_rate=48000,
        duration_ms=100,
        dc_value_24=100,
    )

    # 1) unity_volume_0db=True ignores set_volume(0.15) -> bit-exact s32le samples (100 << 8 = 25600)
    unity_sinks: list[_MockWasapiSink] = []
    ctrl = HiFiPlaybackController(
        config=HiFiPipelineConfig(transport_mode="wasapi_exclusive", unity_volume_0db=True),
        wasapi_factory=lambda: (unity_sinks.append(_MockWasapiSink()) or unity_sinks[-1]),
    )
    done_unity = threading.Event()
    unity_tels: list[HiFiPipelineTelemetry] = []
    ctrl.track_finished.connect(done_unity.set)
    ctrl.telemetry_changed.connect(unity_tels.append)
    try:
        ctrl.set_volume(0.15)
        assert ctrl.volume == pytest.approx(1.0)
        assert ctrl.play_source(HiFiTrackSource(source_uri=str(wav_path), sample_rate=48000, bit_depth=24)) is True
        ctrl.set_volume(0.05)  # Must remain ignored mid-playback too!
        assert ctrl.volume == pytest.approx(1.0)
        assert _wait_event(done_unity, qapp)
        assert unity_tels[0].bit_perfect is True

        raw = b"".join(unity_sinks[0].chunks)
        samples = array.array("i")
        samples.frombytes(raw[:64])
        assert all(s == (100 << 8) for s in samples)
    finally:
        ctrl.shutdown()

    # 2) unity_volume_0db=False honors set_volume(0.25) -> PCM attenuated to 25% & bit_perfect=False
    scaled_sinks: list[_MockWasapiSink] = []
    ctrl2 = HiFiPlaybackController(
        config=HiFiPipelineConfig(transport_mode="wasapi_exclusive", unity_volume_0db=False),
        wasapi_factory=lambda: (scaled_sinks.append(_MockWasapiSink()) or scaled_sinks[-1]),
    )
    done_scaled = threading.Event()
    ctrl2.track_finished.connect(done_scaled.set)
    try:
        ctrl2.set_volume(0.25)
        assert ctrl2.volume == pytest.approx(0.25)
        assert ctrl2.play_source(HiFiTrackSource(source_uri=str(wav_path), sample_rate=48000, bit_depth=24)) is True
        assert ctrl2.telemetry().bit_perfect is False
        assert _wait_event(done_scaled, qapp)

        raw2 = b"".join(scaled_sinks[0].chunks)
        samples2 = array.array("i")
        samples2.frombytes(raw2[:64])
        assert all(s == int(round((100 << 8) * 0.25)) for s in samples2)

        # Re-enabling unity_volume_0db restores 1.0 immediately
        ctrl2.configure(HiFiPipelineConfig(transport_mode="wasapi_exclusive", unity_volume_0db=True))
        assert ctrl2.volume == pytest.approx(1.0)
    finally:
        ctrl2.shutdown()

    # Direct scale_pcm_buffer zero-copy check at unity
    buf = struct.pack("<2f", 0.5, -0.5)
    assert scale_pcm_buffer(buf, 1.0, "pcm_f32le") is buf
    scaled_f = struct.unpack("<2f", scale_pcm_buffer(buf, 0.5, "pcm_f32le"))
    assert scaled_f == pytest.approx((0.25, -0.25))


def test_exclusive_to_shared_automatic_fallback_telemetry(qapp, tmp_path):
    wav_path = _write_silent_wav_24bit(tmp_path / "fallback.wav", sample_rate=96000, duration_ms=150)
    shared_sinks: list[_MockSharedSink] = []

    def _failing_wasapi():
        return _MockWasapiSink(
            open_succeeds=False,
            fallback_reason="设备正被其他应用占用 (AUDCLNT_E_DEVICE_IN_USE)",
        )

    def _make_shared(**kwargs):
        s = _MockSharedSink(**kwargs, device_label="Shared HiFi Fallback")
        shared_sinks.append(s)
        return s

    ctrl = HiFiPlaybackController(
        config=HiFiPipelineConfig(transport_mode="wasapi_exclusive", unity_volume_0db=True),
        wasapi_factory=_failing_wasapi,
        sink_factory=_make_shared,
    )
    finished = threading.Event()
    telemetries: list[HiFiPipelineTelemetry] = []
    ctrl.track_finished.connect(finished.set)
    ctrl.telemetry_changed.connect(telemetries.append)

    try:
        src = HiFiTrackSource(source_uri=str(wav_path), sample_rate=96000, bit_depth=24, channels=2)
        assert ctrl.play_source(src) is True
        assert _wait_event(finished, qapp)
        tel = telemetries[0]
        assert tel.transport_mode == "wasapi_shared_hifi"
        assert tel.bit_perfect is False
        assert "AUDCLNT_E_DEVICE_IN_USE" in tel.fallback_reason
        assert tel.output_sample_rate == 96000
        assert len(shared_sinks) == 1
        assert shared_sinks[0].total_bytes == int(round(96000 * 0.150)) * 8
    finally:
        ctrl.shutdown()


def test_pause_resume_and_seek_ms_reuses_sink_without_reopen(qapp, tmp_path):
    flac_path = _write_silent_flac_24bit(tmp_path / "seekable.flac", sample_rate=48000, duration_ms=600)
    sinks: list[_MockWasapiSink] = []
    first_chunk_seen = threading.Event()
    finished = threading.Event()
    states: list[str] = []
    positions: list[int] = []

    def _on_chunk(_sink, _data):
        first_chunk_seen.set()

    ctrl = HiFiPlaybackController(
        config=HiFiPipelineConfig(transport_mode="wasapi_exclusive", unity_volume_0db=True),
        wasapi_factory=lambda: (
            sinks.append(_MockWasapiSink(chunk_delay_s=0.02, on_chunk=_on_chunk)) or sinks[-1]
        ),
    )
    ctrl.state_changed.connect(states.append)
    ctrl.position_changed.connect(positions.append)
    ctrl.track_finished.connect(finished.set)

    try:
        src = HiFiTrackSource(source_uri=str(flac_path), sample_rate=48000, bit_depth=24, channels=2)
        assert ctrl.play_source(src) is True
        assert _wait_event(first_chunk_seen, qapp)

        ctrl.pause()
        assert ctrl.is_playing() is False
        assert sinks[0].pause_count >= 1
        # Allow any single in-flight write_pcm_frames() call (20ms delay) to complete,
        # then verify streaming stays completely halted while paused.
        time.sleep(0.035)
        bytes_while_paused = sinks[0].total_bytes
        time.sleep(0.08)
        assert sinks[0].total_bytes == bytes_while_paused

        # Seek while paused -> stays paused, flushes existing sink (no hardware reopen!)
        assert ctrl.seek_ms(300) is True
        assert len(sinks) == 1
        assert sinks[0].flush_count >= 1
        assert ctrl.is_playing() is False
        assert 300 in positions

        ctrl.resume()
        assert ctrl.is_playing() is True
        assert _wait_event(finished, qapp)
        assert len(sinks) == 1
        assert "paused" in states and "playing" in states
    finally:
        ctrl.shutdown()


def test_build_ffmpeg_decode_command_headers_and_hybrid_seek():
    src = HiFiTrackSource(
        source_uri="https://cdn.example.com/master.flac",
        sample_rate=192000,
        bit_depth=24,
        channels=2,
        start_ms=1000,
        end_ms=4000,
        http_headers={"Referer": "https://music.example.com/\r\nX-Injected: bad", "User-Agent": "HiFiTest/1.0"},
    )
    cmd = build_ffmpeg_decode_command(
        "ffmpeg.exe",
        src,
        output_sample_rate=192000,
        channels=2,
        sample_format="pcm_s32le",
        filter_chain="",
        seek_offset_ms=500,
    )
    assert "-headers" in cmd
    hdr_val = cmd[cmd.index("-headers") + 1]
    assert "Referer: https://music.example.com/X-Injected: bad\r\n" in hdr_val
    assert "User-Agent: HiFiTest/1.0\r\n" in hdr_val
    assert "-af" not in cmd  # Bit-Perfect zero-filter passthrough
    assert cmd[cmd.index("-ss") + 1] == "1.500000"
    assert cmd[cmd.index("-t") + 1] == "2.500000"
    assert cmd[-4:] == ["-f", "s32le", "-c:a", "pcm_s32le", "pipe:1"][-4:]

    # Local deep seek (> 5000ms) uses hybrid coarse input seek + exact 2.0s post-seek
    local_src = HiFiTrackSource(source_uri="album.flac", sample_rate=96000, start_ms=60000, end_ms=120000)
    cmd_deep = build_ffmpeg_decode_command(
        "ffmpeg.exe",
        local_src,
        output_sample_rate=96000,
        filter_chain="equalizer=f=125:t=q:w=1.2:g=-1.5",
    )
    i_idx = cmd_deep.index("-i")
    ss_indices = [idx for idx, tok in enumerate(cmd_deep) if tok == "-ss"]
    assert len(ss_indices) == 2 and ss_indices[0] < i_idx < ss_indices[1]
    assert cmd_deep[ss_indices[0] + 1] == "58.000000"
    assert cmd_deep[ss_indices[1] + 1] == "2.000000"
    assert "-af" in cmd_deep
    assert cmd_deep[cmd_deep.index("-af") + 1].startswith("aformat=sample_fmts=dblp,")


def test_lazy_dop_packer_integration_and_dsp_bypass(qapp, monkeypatch, tmp_path):
    fake_dsf = tmp_path / "test_dsd64.dsf"
    fake_dsf.write_bytes(b"DSD " + b"\x00" * 128)

    @dataclass
    class _FakeDsdInfo:
        bit_rate_hz: int = 2822400
        dop_pcm_rate_hz: int = 176400
        channels: int = 2
        duration_s: float = 0.1

    fake_dop_mod = types.ModuleType("cozone.core.hifi_dop_packer")
    fake_dop_mod.inspect_dsd_source = lambda _p: _FakeDsdInfo()

    def _fake_iter_dop(_p, *, chunk_frames=4096, container_32bit=True, start_ms=0, cancel=None):
        # 2 stereo DoP frames with alternating 0x05 / 0xFA markers
        frame0 = bytes((0x00, 0xAA, 0x55, 0x05, 0x00, 0xAA, 0x55, 0x05))
        frame1 = bytes((0x00, 0x11, 0x22, 0xFA, 0x00, 0x11, 0x22, 0xFA))
        yield (frame0 + frame1, _FakeDsdInfo())

    fake_dop_mod.iter_dop_frames_from_file = _fake_iter_dop
    monkeypatch.setattr(pipeline, "_lazy_import_dop_packer", lambda: fake_dop_mod)

    sinks: list[_MockWasapiSink] = []
    telemetries: list[HiFiPipelineTelemetry] = []
    ctrl = HiFiPlaybackController(
        config=HiFiPipelineConfig(transport_mode="wasapi_exclusive", dop_enabled=True, unity_volume_0db=True),
        wasapi_factory=lambda: (sinks.append(_MockWasapiSink()) or sinks[-1]),
    )
    finished = threading.Event()
    ctrl.telemetry_changed.connect(telemetries.append)
    ctrl.track_finished.connect(finished.set)
    try:
        src = HiFiTrackSource(source_uri=str(fake_dsf), is_dsd=True, track_id="dsd64-1")
        assert ctrl.play_source(src) is True
        assert _wait_event(finished, qapp)
        playing_tels = [t for t in telemetries if t.dop_active]
        assert len(playing_tels) >= 1
        tel = playing_tels[0]
        assert tel.dop_active is True
        assert tel.bit_perfect is True
        assert tel.output_sample_rate == 176400
        assert tel.source_sample_rate == 2822400
        assert sinks[0].open_calls[0]["dop_mode"] is True
        assert sinks[0].total_bytes == 16
    finally:
        ctrl.shutdown()

    # When DSP filter_chain is active, DoP MUST be bypassed (no corrupted 0x05/0xFA markers!)
    ctrl_dsp = HiFiPlaybackController(
        config=HiFiPipelineConfig(
            transport_mode="wasapi_exclusive",
            dop_enabled=True,
            unity_volume_0db=True,
            filter_chain="equalizer=f=1000:t=q:w=1.41:g=-2.0",
        ),
        wasapi_factory=lambda: _MockWasapiSink(),
    )
    try:
        stream_dsp = ctrl_dsp._build_stream(HiFiTrackSource(source_uri=str(fake_dsf), is_dsd=True))
        assert stream_dsp.dop_active is False
        assert stream_dsp.dsp_active is True
        stream_dsp.close()
    finally:
        ctrl_dsp.shutdown()


def test_cancel_gapless_next_clears_prewarm_and_reaps_ffmpeg(qapp, tmp_path):
    long_a = _write_silent_flac_24bit(tmp_path / "cancel_a.flac", sample_rate=96000, duration_ms=3000)
    long_b = _write_silent_flac_24bit(tmp_path / "cancel_b.flac", sample_rate=96000, duration_ms=3000)
    prewarm_ready = threading.Event()

    ctrl = HiFiPlaybackController(
        config=HiFiPipelineConfig(transport_mode="wasapi_exclusive", unity_volume_0db=True),
        wasapi_factory=lambda: _MockWasapiSink(chunk_delay_s=0.05),
    )
    ctrl.telemetry_changed.connect(lambda t: prewarm_ready.set() if t.gapless_ready else None)
    try:
        assert ctrl.play_source(HiFiTrackSource(source_uri=str(long_a), sample_rate=96000, bit_depth=24)) is True
        ctrl.set_next_gapless_source(HiFiTrackSource(source_uri=str(long_b), sample_rate=96000, bit_depth=24))
        assert _wait_event(prewarm_ready, qapp)
        assert ctrl.telemetry().gapless_ready is True

        # Clearing next gapless source immediately tears down its pre-warmed FFmpeg
        ctrl.set_next_gapless_source(None)
        assert ctrl.telemetry().gapless_ready is False
    finally:
        ctrl.shutdown()
    assert active_ffmpeg_process_count() == 0


def test_missing_source_emits_error_and_leaves_zero_orphans(qapp, tmp_path):
    missing = tmp_path / "does_not_exist.flac"
    sinks: list[_MockWasapiSink] = []
    ctrl = HiFiPlaybackController(
        config=HiFiPipelineConfig(transport_mode="wasapi_exclusive"),
        wasapi_factory=lambda: (sinks.append(_MockWasapiSink()) or sinks[-1]),
    )
    err_ev = threading.Event()
    errors: list[str] = []
    ctrl.error_occurred.connect(lambda msg: (errors.append(msg), err_ev.set()))

    try:
        assert ctrl.play_source(HiFiTrackSource(source_uri=str(missing), sample_rate=48000)) is True
        assert _wait_event(err_ev, qapp)
        assert len(errors) == 1
        assert ctrl.is_playing() is False
        assert sinks[0].close_count >= 1
    finally:
        ctrl.shutdown()
    assert active_ffmpeg_process_count() == 0


def test_shutdown_reaps_active_and_prewarmed_ffmpeg_processes(qapp, tmp_path):
    long_a = _write_silent_flac_24bit(tmp_path / "long_a.flac", sample_rate=96000, duration_ms=4000)
    long_b = _write_silent_flac_24bit(tmp_path / "long_b.flac", sample_rate=96000, duration_ms=4000)

    chunk_seen = threading.Event()
    prewarm_ready = threading.Event()

    ctrl = HiFiPlaybackController(
        config=HiFiPipelineConfig(transport_mode="wasapi_exclusive", unity_volume_0db=True),
        wasapi_factory=lambda: _MockWasapiSink(chunk_delay_s=0.05, on_chunk=lambda _s, _d: chunk_seen.set()),
    )
    ctrl.telemetry_changed.connect(lambda t: prewarm_ready.set() if t.gapless_ready else None)

    assert ctrl.play_source(HiFiTrackSource(source_uri=str(long_a), sample_rate=96000, bit_depth=24)) is True
    ctrl.set_next_gapless_source(HiFiTrackSource(source_uri=str(long_b), sample_rate=96000, bit_depth=24))

    assert _wait_event(chunk_seen, qapp)
    assert _wait_event(prewarm_ready, qapp)

    # Capture active process handles before shutdown
    procs_snapshot = list(pipeline._LIVE_FFMPEG_PROCS)
    assert len(procs_snapshot) >= 1

    ctrl.shutdown()
    assert active_ffmpeg_process_count() == 0
    for proc in procs_snapshot:
        assert proc.poll() is not None, f"Orphan FFmpeg PID {proc.pid} still alive after shutdown()"


def test_pipeline_never_logs_private_device_label(qapp, tmp_path, caplog):
    wav_path = _write_silent_wav_24bit(tmp_path / "privacy.wav", sample_rate=48000, duration_ms=100)
    secret_label = "2- xDuoo USB Audio (Alice TA-22)"
    ctrl = HiFiPlaybackController(
        config=HiFiPipelineConfig(transport_mode="wasapi_exclusive", preferred_device_id="{secret-xduoo-id}"),
        wasapi_factory=lambda: _MockWasapiSink(device_label=secret_label),
    )
    finished = threading.Event()
    telemetries: list[HiFiPipelineTelemetry] = []
    ctrl.track_finished.connect(finished.set)
    ctrl.telemetry_changed.connect(telemetries.append)

    with caplog.at_level(logging.DEBUG, logger=pipeline.__name__):
        try:
            assert ctrl.play_source(HiFiTrackSource(source_uri=str(wav_path), sample_rate=48000)) is True
            assert _wait_event(finished, qapp)
            assert telemetries[0].device_label == secret_label
        finally:
            ctrl.shutdown()

    assert "xDuoo" not in caplog.text
    assert "Alice" not in caplog.text
    assert "TA-22" not in caplog.text


# ---------------------------------------------------------------------------
# 2. audio_routing Device Enumeration, Lookup & Pinning Tests
# ---------------------------------------------------------------------------


class _FakeAudioFormat:
    def __init__(self, rate: int) -> None:
        self._rate = rate

    def sampleRate(self) -> int:  # noqa: N802
        return self._rate


class _FakeHiFiDevice:
    def __init__(
        self,
        dev_id: bytes | str,
        description: str,
        *,
        preferred_rate: int = 48000,
        is_default: bool = False,
        null: bool = False,
    ) -> None:
        self._id = QByteArray(dev_id.encode("utf-8") if isinstance(dev_id, str) else dev_id)
        self._description = description
        self._preferred_rate = preferred_rate
        self._is_default = is_default
        self._null = null

    def id(self) -> QByteArray:
        return self._id

    def description(self) -> str:
        return self._description

    def isDefault(self) -> bool:  # noqa: N802
        return self._is_default

    def isNull(self) -> bool:  # noqa: N802
        return self._null

    def preferredFormat(self) -> _FakeAudioFormat:  # noqa: N802
        return _FakeAudioFormat(self._preferred_rate)


class _FakeAudioOutput(QObject):
    def __init__(self, device: _FakeHiFiDevice, *, volume: float = 0.8, muted: bool = False) -> None:
        super().__init__()
        self._device = device
        self._volume = volume
        self._muted = muted
        self.set_device_calls: list[_FakeHiFiDevice] = []

    def device(self) -> _FakeHiFiDevice:
        return self._device

    def setDevice(self, dev: _FakeHiFiDevice) -> None:  # noqa: N802
        self._device = dev
        self.set_device_calls.append(dev)
        # Simulate Qt backend resetting volume/mute on device change
        self._volume = 1.0
        self._muted = False

    def volume(self) -> float:
        return self._volume

    def setVolume(self, vol: float) -> None:  # noqa: N802
        self._volume = float(vol)

    def isMuted(self) -> bool:  # noqa: N802
        return self._muted

    def setMuted(self, muted: bool) -> None:  # noqa: N802
        self._muted = bool(muted)


class _FakePlaybackState:
    StoppedState = 0
    PlayingState = 1
    PausedState = 2


class _FakeMediaPlayer(QObject):
    PlaybackState = _FakePlaybackState
    playbackStateChanged = Signal(object)


def _make_multi_device_cls(devices: list[_FakeHiFiDevice], default_dev: _FakeHiFiDevice):
    instances: list[QObject] = []
    state = {"devices": list(devices), "default": default_dev}

    class _FakeMultiMediaDevices(QObject):
        audioOutputsChanged = Signal()

        def __init__(self, parent: QObject | None = None) -> None:
            super().__init__(parent)
            instances.append(self)

        @staticmethod
        def audioOutputs() -> list[_FakeHiFiDevice]:  # noqa: N802
            return list(state["devices"])

        @staticmethod
        def defaultAudioOutput() -> _FakeHiFiDevice:  # noqa: N802
            return state["default"]

    return _FakeMultiMediaDevices, state, instances


def test_list_output_devices_for_ui_detects_usb_dac_and_keeps_logs_private(caplog):
    speaker = _FakeHiFiDevice(b"{realtek-spk-1}", "Speakers (Realtek High Definition Audio)", preferred_rate=48000)
    dac = _FakeHiFiDevice(b"{xduoo-ta22-usb}", "2- xDuoo USB Audio", preferred_rate=192000)
    null_dev = _FakeHiFiDevice(b"", "Null", null=True)
    fake_cls, _state, _instances = _make_multi_device_cls([speaker, dac, null_dev], speaker)

    with caplog.at_level(logging.DEBUG, logger=audio_routing.__name__):
        items = audio_routing.list_output_devices_for_ui(devices_cls=fake_cls)

    assert len(items) == 2
    assert items[0] == {
        "id": "{realtek-spk-1}",
        "id_bytes": b"{realtek-spk-1}",
        "name": "Speakers (Realtek High Definition Audio)",
        "is_default": True,
        "is_usb_dac": False,
        "preferred_sample_rate": 48000,
    }
    assert items[1] == {
        "id": "{xduoo-ta22-usb}",
        "id_bytes": b"{xduoo-ta22-usb}",
        "name": "2- xDuoo USB Audio",
        "is_default": False,
        "is_usb_dac": True,
        "preferred_sample_rate": 192000,
    }
    assert "xDuoo" not in caplog.text
    assert "Realtek" not in caplog.text


def test_find_audio_device_by_id_supports_utf8_bytes_hex_and_binary():
    dac = _FakeHiFiDevice(b"{XDUOO-GUID-01}", "2- xDuoo USB Audio")
    bin_dev = _FakeHiFiDevice(b"\xff\xfe\xab\x12", "Binary ID DAC")
    fake_cls, _state, _instances = _make_multi_device_cls([dac, bin_dev], dac)

    assert audio_routing.find_audio_device_by_id("{XDUOO-GUID-01}", devices_cls=fake_cls) is dac
    assert audio_routing.find_audio_device_by_id(b"{XDUOO-GUID-01}", devices_cls=fake_cls) is dac
    assert audio_routing.find_audio_device_by_id("{xduoo-guid-01}", devices_cls=fake_cls) is dac
    assert audio_routing.find_audio_device_by_id(b"{XDUOO-GUID-01}".hex(), devices_cls=fake_cls) is dac
    assert audio_routing.find_audio_device_by_id("hex:" + b"\xff\xfe\xab\x12".hex(), devices_cls=fake_cls) is bin_dev
    assert audio_routing.find_audio_device_by_id(b"\xff\xfe\xab\x12".hex(), devices_cls=fake_cls) is bin_dev
    assert audio_routing.find_audio_device_by_id("", devices_cls=fake_cls) is None
    assert audio_routing.find_audio_device_by_id("nonexistent", devices_cls=fake_cls) is None


def test_pin_and_unpin_audio_output_device_blocks_default_follower_override(qapp, monkeypatch, caplog):
    speaker = _FakeHiFiDevice(b"{spk-1}", "Realtek Speakers", preferred_rate=48000)
    headset = _FakeHiFiDevice(b"{bt-2}", "Office Bluetooth Headset", preferred_rate=48000)
    dac = _FakeHiFiDevice(b"{xduoo-ta22}", "2- xDuoo USB Audio", preferred_rate=192000)

    fake_cls, state, instances = _make_multi_device_cls([speaker, headset, dac], speaker)
    monkeypatch.setattr(audio_routing, "_load_media_devices_class", lambda: fake_cls)

    player = _FakeMediaPlayer()
    ao = _FakeAudioOutput(speaker, volume=0.65, muted=True)
    assert audio_routing.follow_default_audio_output(ao, player=player) is True

    with caplog.at_level(logging.DEBUG, logger=audio_routing.__name__):
        # Pin to dedicated xDuoo USB DAC -> preserves volume & mute!
        assert audio_routing.pin_audio_output_device(ao, "{xduoo-ta22}", devices_cls=fake_cls) is True
        assert audio_routing.is_audio_output_pinned(ao) is True
        assert bytes(ao.device().id()) == b"{xduoo-ta22}"
        assert ao.volume() == pytest.approx(0.65)
        assert ao.isMuted() is True

        # OS default switches to Bluetooth headset -> follower MUST NOT override pinned DAC!
        state["default"] = headset
        instances[0].audioOutputsChanged.emit()
        qapp.processEvents()
        assert audio_routing.sync_all_audio_outputs() == 0
        player.playbackStateChanged.emit(_FakePlaybackState.PlayingState)
        assert audio_routing._router is not None
        audio_routing._router._on_app_state_changed(Qt.ApplicationState.ApplicationActive)
        assert audio_routing.sync_audio_output_to_default(ao, devices_cls=fake_cls) is False
        assert bytes(ao.device().id()) == b"{xduoo-ta22}"

        # Unknown device id returns False without disturbing active pin.
        assert audio_routing.pin_audio_output_device(ao, "{missing-id}", devices_cls=fake_cls) is False
        assert bytes(ao.device().id()) == b"{xduoo-ta22}"

        # Unpin with None -> immediately returns to OS default (Bluetooth headset)!
        assert audio_routing.pin_audio_output_device(ao, None, devices_cls=fake_cls) is True
        assert audio_routing.is_audio_output_pinned(ao) is False
        assert bytes(ao.device().id()) == b"{bt-2}"

        # Subsequent OS default change back to speakers now tracks normally again!
        state["default"] = speaker
        instances[0].audioOutputsChanged.emit()
        qapp.processEvents()
        assert bytes(ao.device().id()) == b"{spk-1}"

        # Pin again and unpin with empty string ""
        assert audio_routing.pin_audio_output_device(ao, b"{xduoo-ta22}", devices_cls=fake_cls) is True
        assert bytes(ao.device().id()) == b"{xduoo-ta22}"
        assert audio_routing.pin_audio_output_device(ao, "", devices_cls=fake_cls) is True
        assert audio_routing.is_audio_output_pinned(ao) is False
        assert bytes(ao.device().id()) == b"{spk-1}"

    # Privacy redline: NO personal device names in logs
    for forbidden in ("xDuoo", "Realtek", "Bluetooth", "Headset"):
        assert forbidden not in caplog.text


# ---------------------------------------------------------------------------
# 3. v1.1.7 HTTP Headers, Clean stop() Reset & Late-Callback Suppression Tests
# ---------------------------------------------------------------------------


def test_ffmpeg_http_headers_bilibili_format_crlf_sanitization_and_local_guard():
    bili_url = "https://upos-sz-mirror.bilivideo.com/upgcxcode/demo/master.m4s"
    src = HiFiTrackSource(
        source_uri=bili_url,
        sample_rate=96000,
        bit_depth=24,
        channels=2,
        http_headers={"Referer": "https://www.bilibili.com/"},
    )
    cmd = build_ffmpeg_decode_command(
        "ffmpeg.exe",
        src,
        output_sample_rate=96000,
        http_headers={
            "User-Agent": "Mozilla/5.0 COZONE-HiFi\r\nX-Injected: bad",
            "Cookie": "SESSDATA=abc; bili_jct=xyz\x00\nEvil: 1",
            "X-Test\r\nKey:Bad": "clean-val",
        },
    )
    assert "-headers" in cmd
    hdr_idx = cmd.index("-headers")
    in_idx = cmd.index("-i")
    assert hdr_idx < in_idx, "-headers MUST appear before -i <url>"
    hdr_blob = cmd[hdr_idx + 1]
    assert hdr_blob.endswith("\r\n")
    lines = [line for line in hdr_blob.split("\r\n") if line]
    # Exactly 4 headers -> zero injected extra header lines from CR/LF smuggling.
    assert len(lines) == 4
    assert "Referer: https://www.bilibili.com/" in lines
    assert any(l.startswith("User-Agent: Mozilla/5.0 COZONE-HiFi") for l in lines)
    assert any(l.startswith("Cookie: SESSDATA=abc; bili_jct=xyz") for l in lines)
    assert "\x00" not in hdr_blob
    assert "\r\nX-Injected:" not in hdr_blob
    assert "\r\nEvil:" not in hdr_blob
    assert not any(l.startswith("X-Injected:") or l.startswith("Evil:") for l in lines)

    # Local files must NEVER receive -headers even when http_headers is supplied.
    local_cmd = build_ffmpeg_decode_command(
        "ffmpeg.exe",
        HiFiTrackSource(source_uri="C:/music/demo.flac", sample_rate=96000),
        output_sample_rate=96000,
        http_headers={"Referer": "https://www.bilibili.com/"},
    )
    assert "-headers" not in local_cmd

    # Backward compatibility: no headers -> no -headers flag.
    plain_cmd = build_ffmpeg_decode_command(
        "ffmpeg.exe",
        HiFiTrackSource(source_uri="https://cdn.example.com/plain.flac", sample_rate=96000),
        output_sample_rate=96000,
    )
    assert "-headers" not in plain_cmd
    assert format_ffmpeg_http_headers(None) == ""
    assert format_ffmpeg_http_headers({}) == ""


def test_controller_play_and_play_source_http_headers_and_backward_compat(qapp, tmp_path, monkeypatch):
    captured_cmds: list[list[str]] = []

    class _FakeSilentProc:
        def __init__(self, cmd: list[str]) -> None:
            self.cmd = list(cmd)
            self._polled = False
            self.stdin = None
            self._chunks = [b"\x00" * (4096 * 8), b""]
            self.stdout = types.SimpleNamespace(
                read=lambda _n=0: self._chunks.pop(0) if self._chunks else b"",
                close=lambda: None,
            )
            self.stderr = types.SimpleNamespace(read=lambda _n=0: b"", close=lambda: None)

        def poll(self):
            return 0 if self._polled else None

        def terminate(self):
            self._polled = True

        def kill(self):
            self._polled = True

        def wait(self, timeout=None):
            self._polled = True
            return 0

    def _fake_popen(cmd, **_kw):
        captured_cmds.append(list(cmd))
        return _FakeSilentProc(cmd)

    ctrl = HiFiPlaybackController(
        config=HiFiPipelineConfig(transport_mode="wasapi_exclusive", unity_volume_0db=True),
        wasapi_factory=lambda: _MockWasapiSink(),
        ffmpeg_exe=resolve_bundled_ffmpeg(),
    )
    finished = threading.Event()
    ctrl.track_finished.connect(finished.set)

    try:
        # 1) Controller.play(url, http_headers=...) passes -headers before -i
        with monkeypatch.context() as mp:
            mp.setattr(pipeline.subprocess, "Popen", _fake_popen)
            assert (
                ctrl.play(
                    "https://upos-sz-mirror.bilivideo.com/hi_res.m4s",
                    http_headers={
                        "Referer": "https://www.bilibili.com/",
                        "User-Agent": "COZONE-Test/1.1.7",
                        "Cookie": "SESSDATA=unit-test",
                    },
                    sample_rate=96000,
                    bit_depth=24,
                    channels=2,
                )
                is True
            )
            assert _wait_event(finished, qapp)

        assert len(captured_cmds) == 1
        cmd1 = captured_cmds[0]
        assert "-headers" in cmd1 and cmd1.index("-headers") < cmd1.index("-i")
        hdr1 = cmd1[cmd1.index("-headers") + 1]
        assert "Referer: https://www.bilibili.com/\r\n" in hdr1
        assert "User-Agent: COZONE-Test/1.1.7\r\n" in hdr1
        assert "Cookie: SESSDATA=unit-test\r\n" in hdr1

        # 2) play_source(src, http_headers=...) merges headers without mutating caller's source
        finished.clear()
        orig_headers = {"Referer": "https://www.bilibili.com/"}
        src = HiFiTrackSource(
            source_uri="https://upos-sz-mirror.bilivideo.com/hi_res_2.m4s",
            sample_rate=96000,
            bit_depth=24,
            channels=2,
            http_headers=orig_headers,
        )
        with monkeypatch.context() as mp:
            mp.setattr(pipeline.subprocess, "Popen", _fake_popen)
            assert ctrl.play_source(src, http_headers={"Cookie": "SESSDATA=merged"}) is True
            assert _wait_event(finished, qapp)
        assert orig_headers == {"Referer": "https://www.bilibili.com/"}
        cmd2 = captured_cmds[1]
        hdr2 = cmd2[cmd2.index("-headers") + 1]
        assert "Referer: https://www.bilibili.com/\r\n" in hdr2
        assert "Cookie: SESSDATA=merged\r\n" in hdr2

        # 3) Backward-compatible local play() with default http_headers=None
        finished.clear()
        wav_path = _write_silent_wav_24bit(tmp_path / "compat_local.wav", sample_rate=48000, duration_ms=100)
        assert ctrl.play(wav_path) is True
        assert _wait_event(finished, qapp)
    finally:
        ctrl.shutdown()
    assert active_ffmpeg_process_count() == 0


def test_stop_resets_position_duration_telemetry_and_suppresses_late_callbacks(qapp, tmp_path):
    long_flac = _write_silent_flac_24bit(tmp_path / "stop_reset_3s.flac", sample_rate=96000, duration_ms=3000)
    next_wav = _write_silent_wav_24bit(tmp_path / "next_track_120ms.wav", sample_rate=48000, duration_ms=120)

    pos_advanced = threading.Event()
    positions: list[int] = []
    durations: list[int] = []
    telemetries: list[HiFiPipelineTelemetry] = []
    states: list[str] = []
    finished_count = {"n": 0}

    ctrl = HiFiPlaybackController(
        config=HiFiPipelineConfig(transport_mode="wasapi_exclusive", unity_volume_0db=True),
        wasapi_factory=lambda: _MockWasapiSink(chunk_delay_s=0.015),
    )

    def _on_pos(ms: int) -> None:
        positions.append(ms)
        if ms > 0:
            pos_advanced.set()

    ctrl.position_changed.connect(_on_pos)
    ctrl.duration_changed.connect(durations.append)
    ctrl.telemetry_changed.connect(telemetries.append)
    ctrl.state_changed.connect(states.append)
    ctrl.track_finished.connect(lambda: finished_count.__setitem__("n", finished_count["n"] + 1))

    try:
        src1 = HiFiTrackSource(
            source_uri=str(long_flac),
            sample_rate=96000,
            bit_depth=24,
            channels=2,
            duration_ms=3000,
            track_id="track-1",
        )
        assert ctrl.play_source(src1) is True
        assert _wait_event(pos_advanced, qapp), "Track 1 position did not advance before stop()"

        old_gen = ctrl.playback_generation
        assert ctrl.active is True
        assert ctrl.duration_ms == 3000
        assert ctrl.position_ms > 0
        assert ctrl.telemetry().active is True
        assert ctrl.telemetry().bit_perfect is True

        # Queue stale cross-thread Qt signals from old_gen (simulating in-flight 1:19 / 3:40
        # ticks and stale Bit-Perfect telemetry sitting in Qt's event queue right before stop()).
        stale_bp_tel = HiFiPipelineTelemetry(
            transport_mode="wasapi_exclusive",
            bit_perfect=True,
            device_label="Mock Exclusive DAC",
            source_sample_rate=96000,
            output_sample_rate=96000,
            bit_depth=24,
            channels=2,
            dsp_active=False,
            dop_active=False,
            gapless_ready=False,
            fallback_reason="",
            active=True,
        )
        ctrl._worker_position_signal.emit(old_gen, 79_000)
        ctrl._worker_position_signal.emit(old_gen, 220_000)
        ctrl._worker_telemetry_signal.emit(old_gen, stale_bp_tel)
        ctrl._worker_track_finished_signal.emit(old_gen)

        # Call stop() BEFORE processEvents() drains those queued old-generation signals.
        ctrl.stop()

        # Immediate deterministic reset on stop()
        assert ctrl.playback_generation > old_gen
        assert ctrl.position_ms == 0
        assert ctrl.duration_ms == 0
        assert ctrl.active is False
        assert ctrl.is_playing() is False
        stopped_tel = ctrl.telemetry()
        assert stopped_tel.active is False
        assert stopped_tel.bit_perfect is False
        assert stopped_tel.source_sample_rate == 0
        assert stopped_tel.output_sample_rate == 0
        assert stopped_tel.bit_depth == 0
        assert stopped_tel.channels == 0
        assert stopped_tel.device_label == ""
        assert positions[-1] == 0
        assert durations[-1] == 0
        assert telemetries[-1].active is False and telemetries[-1].bit_perfect is False
        assert states[-1] == "stopped"

        # Clear recorders and drain queued Qt signals + attempt late worker-thread callbacks
        positions.clear()
        durations.clear()
        telemetries.clear()
        states.clear()
        finished_before = finished_count["n"]

        qapp.processEvents()

        late_done = threading.Event()

        def _late_worker_attempt() -> None:
            ctrl._emit_position_for_gen(old_gen, 79_000)
            ctrl._emit_duration_for_gen(old_gen, 220_000)
            ctrl._emit_telemetry_for_gen(old_gen, stale_bp_tel)
            ctrl._emit_state_for_gen(old_gen, "playing")
            ctrl._emit_track_finished_for_gen(old_gen)
            late_done.set()

        t = threading.Thread(target=_late_worker_attempt, daemon=True)
        t.start()
        t.join(timeout=2.0)
        assert late_done.is_set()
        qapp.processEvents()

        # ZERO stale callbacks leaked after stop()!
        assert positions == []
        assert durations == []
        assert telemetries == []
        assert states == []
        assert finished_count["n"] == finished_before
        assert ctrl.position_ms == 0
        assert ctrl.duration_ms == 0
        assert ctrl.active is False
        assert ctrl.telemetry().bit_perfect is False

        # Start Track 2 and verify old_gen signals STILL cannot leak 1:19 into Track 2!
        track2_done = threading.Event()
        ctrl.track_finished.connect(track2_done.set)
        src2 = HiFiTrackSource(
            source_uri=str(next_wav),
            sample_rate=48000,
            bit_depth=24,
            channels=2,
            duration_ms=120,
            track_id="track-2",
        )
        assert ctrl.play_source(src2) is True
        ctrl._worker_position_signal.emit(old_gen, 79_000)
        ctrl._emit_position_for_gen(old_gen, 220_000)
        assert _wait_event(track2_done, qapp)
        assert 79_000 not in positions
        assert 220_000 not in positions
    finally:
        ctrl.shutdown()
    assert active_ffmpeg_process_count() == 0


def test_audio_authenticity_http_headers_probe_and_ffmpeg_args(tmp_path, monkeypatch):
    # 1. format_ffmpeg_http_headers sanitizes CR/LF/NUL injection
    blob = AA.format_ffmpeg_http_headers(
        {
            "Referer": "https://www.bilibili.com/\r\nX-Injected: evil",
            "User-Agent": "COZONE-Probe/1.1.7",
            "Cookie": "SESSDATA=ok\x00\nExtra: 1",
        }
    )
    lines = [ln for ln in blob.split("\r\n") if ln]
    assert len(lines) == 3
    assert "\r\nX-Injected:" not in blob
    assert "\r\nExtra:" not in blob
    assert "\x00" not in blob

    # 2. probe_remote_stream_header accepts http_headers= and strips/blocks CR/LF injection
    seen_probe_headers: list[dict[str, str]] = []

    def _mock_range_get(url: str, *, headers: dict[str, str], timeout: float, proxy: str):
        seen_probe_headers.append(dict(headers))
        return (404, {}, b"")

    AA.probe_remote_stream_header(
        "https://cdn.example.invalid/bili.m4a",
        http_headers={
            "Referer": "https://www.bilibili.com/",
            "Cookie": "SESSDATA=abc",
            "X-Evil": "bad\r\nInjected: 1",
        },
        http_range_get=_mock_range_get,
    )
    assert len(seen_probe_headers) == 1
    assert seen_probe_headers[0]["Referer"] == "https://www.bilibili.com/"
    assert seen_probe_headers[0]["Cookie"] == "SESSDATA=abc"
    assert "X-Evil" not in seen_probe_headers[0]

    # 3. verify_lossless_authenticity passes -headers BEFORE -i to both FFmpeg probe and analysis
    captured_ff_cmds: list[list[str]] = []
    captured_range_hdrs: list[dict[str, str] | None] = []

    monkeypatch.setattr(AA, "validate_public_http_url", lambda u, **_kw: u)

    def _fake_remote_probe(url: str, *, headers=None, **_kw):
        captured_range_hdrs.append(dict(headers) if headers else None)
        # Return unverified spec with sample_rate=0 so FFmpeg stream-probe command ALSO executes.
        return AA.StreamTechnicalSpec(
            codec="",
            container="m4a",
            sample_rate=0,
            bit_depth=0,
            channels=0,
            bitrate_kbps=0,
            lossless=False,
            is_hires=False,
            is_dsd=False,
            verified_header=False,
        )

    fake_probe_stderr = "Stream #0:0: Audio: flac, 96000 Hz, stereo, s32 (24 bit)\n"
    fake_analysis_stderr = (
        "[astats@band_low_mid @ 0x1] RMS level dB: -20.0\n"
        "[astats@band_lossy_edge @ 0x1] RMS level dB: -25.0\n"
        "[astats@band_cd_top @ 0x1] RMS level dB: -28.0\n"
        "[astats@band_ultrasonic @ 0x1] RMS level dB: -35.0\n"
        "[ebur128@eb @ 0x1] Summary:\n"
        "  I: -16.0 LUFS\n"
        "  LRA: 7.5 LU\n"
        "  Peak: -1.0 dBFS\n"
    )

    def _fake_run_ffmpeg(argv: list[str], **_kw):
        captured_ff_cmds.append(list(argv))
        if len(captured_ff_cmds) == 1:
            return (0, fake_probe_stderr)
        return (0, fake_analysis_stderr)

    monkeypatch.setattr(AA, "probe_remote_stream_header", _fake_remote_probe)
    monkeypatch.setattr(AA, "_run_ffmpeg_cancellable", _fake_run_ffmpeg)

    report = AA.verify_lossless_authenticity(
        "https://upos-sz-mirror.bilivideo.com/upgcxcode/master.m4s",
        sample_duration_s=3.0,
        http_headers={
            "Referer": "https://www.bilibili.com/\r\nX-Injected: evil",
            "User-Agent": "COZONE-Audio/1.1.7",
            "Cookie": "SESSDATA=demo",
        },
    )
    assert report.verdict == "TRUE_HIRES_MASTER"
    assert len(captured_range_hdrs) == 1
    assert captured_range_hdrs[0] is not None
    assert "Referer" in captured_range_hdrs[0]
    assert len(captured_ff_cmds) == 2
    for ff_cmd in captured_ff_cmds:
        assert "-headers" in ff_cmd
        h_idx = ff_cmd.index("-headers")
        i_idx = ff_cmd.index("-i")
        assert h_idx < i_idx
        h_val = ff_cmd[h_idx + 1]
        assert "Referer: https://www.bilibili.com/X-Injected: evil\r\n" in h_val
        assert "User-Agent: COZONE-Audio/1.1.7\r\n" in h_val
        assert "Cookie: SESSDATA=demo\r\n" in h_val
        assert "\r\nX-Injected:" not in h_val

    # 4. Local files must NEVER pass -headers even when http_headers is provided
    captured_ff_cmds.clear()
    local_wav = _write_silent_wav_24bit(tmp_path / "auth_local.wav", sample_rate=96000, duration_ms=100)
    AA.verify_lossless_authenticity(
        local_wav,
        sample_duration_s=1.0,
        http_headers={"Referer": "https://www.bilibili.com/"},
    )
    assert len(captured_ff_cmds) == 1
    assert "-headers" not in captured_ff_cmds[0]

    # 5. Backward compatibility: remote URL with http_headers=None omits -headers
    captured_ff_cmds.clear()
    AA.verify_lossless_authenticity("https://cdn.example.invalid/open.flac", sample_duration_s=2.0)
    assert len(captured_ff_cmds) >= 1
    assert all("-headers" not in cmd for cmd in captured_ff_cmds)
