"""Audio regression tests with synthetic frames and mock output devices only."""
from __future__ import annotations

import struct
import threading
import time
from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QApplication

from cozone.core import hifi_audio_pipeline as pipeline
from cozone.core import hifi_wasapi_engine as wasapi
from cozone.core.hifi_dop_packer import DSD_SILENCE_BYTE, pack_dsd_to_dop24_le
from tests.test_v116_m01_wasapi_exclusive import _MockAudioClient, _MockWasapiBackend


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def _wait(app, condition, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if condition():
            return True
        time.sleep(0.003)
    return False


def _mock_player(**options):
    backend = _MockWasapiBackend(
        [("mock", "In-memory DAC", True)],
        lambda _id, tracker: _MockAudioClient(tracker=tracker, buffer_frames=480, **options),
    )
    return wasapi.WasapiExclusivePlayer(backend=backend), backend


def _controller(player):
    return pipeline.HiFiPlaybackController(
        config=pipeline.HiFiPipelineConfig(unity_volume_0db=True),
        wasapi_factory=lambda: player,
    )


def _feed(monkeypatch, *chunks):
    frames = iter(chunks)
    ended = threading.Event()

    def _read(self):
        chunk = next(frames, b"")
        if not chunk:
            ended.set()
        return chunk

    monkeypatch.setattr(pipeline._PreparedTrackStream, "read_chunk", _read)
    return ended


def test_eof_waits_for_last_frames_and_honours_pause(app, monkeypatch):
    player, backend = _mock_player()
    ctrl = _controller(player)
    finished = []
    ctrl.track_finished.connect(lambda: finished.append(True))
    data = struct.pack("<ii", 256, -256) * 720
    ended = _feed(monkeypatch, data)
    try:
        assert ctrl.play("synthetic.wav", sample_rate=48000, bit_depth=24)
        assert ended.wait(2)
        assert _wait(app, lambda: not ctrl.active, timeout=0.04) is False
        assert player.buffered_bytes == len(data)
        assert ctrl.position_ms == 0
        ctrl.pause()
        client = backend.active_audio_client()
        render = client.render_client
        backend.signal_event(client.event_handle)
        assert not _wait(app, lambda: bool(finished), timeout=0.04)
        assert player.buffered_bytes == len(data)
        ctrl.resume()
        for _ in range(4):
            before = len(render.captured_chunks)
            backend.signal_event(client.event_handle)
            assert _wait(app, lambda: len(render.captured_chunks) > before)
        assert _wait(app, lambda: bool(finished))
        audio = b"".join(chunk for chunk, flags in render.captured_chunks if not flags)
        assert audio == data + bytes(240 * 8)
        assert ctrl.position_ms == 15
        assert not backend.open_handles
    finally:
        ctrl.shutdown()


def test_device_removed_during_backpressure_ends_playback(app, monkeypatch):
    player, backend = _mock_player(invalidate_on_render_call=2)
    ctrl = _controller(player)
    _feed(monkeypatch, bytes(48000 * 8))
    errors = []
    ctrl.error_occurred.connect(errors.append)
    try:
        assert ctrl.play("synthetic.wav", sample_rate=48000, bit_depth=24)
        assert _wait(app, lambda: player.buffered_bytes == player.ring_capacity_bytes)
        backend.signal_event(backend.active_audio_client().event_handle)
        assert _wait(app, lambda: bool(errors), timeout=1.0)
        assert not ctrl.active and not backend.open_handles
        assert "设备" in errors[0]
    finally:
        ctrl.shutdown()


def test_unity_lock_still_mutes_frames_already_queued(app, monkeypatch):
    player, backend = _mock_player()
    ctrl = _controller(player)
    audio = struct.pack("<ii", 512, -512) * 480
    _feed(monkeypatch, audio * 100)
    try:
        assert ctrl.play("synthetic.wav", sample_rate=48000, bit_depth=24)
        assert _wait(app, lambda: player.buffered_bytes == player.ring_capacity_bytes)
        ctrl.set_volume(0)
        assert ctrl.volume == 0
        assert not ctrl.telemetry().bit_perfect
        client = backend.active_audio_client()
        chunks = client.render_client.captured_chunks
        backend.signal_event(client.event_handle)
        assert _wait(app, lambda: len(chunks) == 2)
        assert chunks[-1][1] == wasapi.AUDCLNT_BUFFERFLAGS_SILENT
        ctrl.set_volume(0.3)
        assert ctrl.volume == 1.0
        backend.signal_event(client.event_handle)
        assert _wait(app, lambda: len(chunks) == 3)
        assert chunks[-1] == (audio, 0)
    finally:
        ctrl.shutdown()


@pytest.mark.parametrize("width", [24, 32])
def test_dop_mute_preserves_markers_and_replaces_only_dsd_bits(app, width):
    player, backend = _mock_player(supported_formats={(176400, 24, width)})
    try:
        assert player.open(sample_rate=176400, bit_depth=24, dop_mode=True)
        chunk, _ = pack_dsd_to_dop24_le(bytes(960), bytes(960), lsb_first=False, container_32bit=width == 32)
        assert player.write_pcm_frames(chunk) == len(chunk)
        player.set_muted(True)
        client = backend.active_audio_client()
        backend.signal_event(client.event_handle)
        chunks = client.render_client.captured_chunks
        assert _wait(app, lambda: len(chunks) == 2)
        silent_channel = bytes([DSD_SILENCE_BYTE]) * 960
        expected, _ = pack_dsd_to_dop24_le(silent_channel, silent_channel, lsb_first=False, container_32bit=width == 32)
        assert chunks[-1] == (expected, 0)
    finally:
        player.close()


def test_shared_float_samples_stay_float_and_nonfinite_scaling_is_silent(app):
    chunks = []
    backend = SimpleNamespace(write_pcm_frames=lambda data: chunks.append(data) or len(data))
    ctrl = pipeline.HiFiPlaybackController(sink_factory=lambda: backend, sample_format="pcm_f32le")
    try:
        stream = ctrl._build_stream(pipeline.HiFiTrackSource("synthetic.wav"))
        sink = ctrl._open_shared_sink(stream, transport_mode="wasapi_shared_hifi")
        samples = struct.pack("<4f", 0.25, -0.5, float("nan"), float("-inf"))
        assert sink.write_pcm(samples) == len(samples)
        assert struct.unpack("<4f", chunks[0]) == (0.25, -0.5, 0.0, 0.0)
        scaled = pipeline.scale_pcm_buffer(samples, 0.5, "pcm_f32le")
        assert struct.unpack("<4f", scaled) == (0.125, -0.25, 0.0, 0.0)
        ctrl.set_volume(float("nan"))
        assert ctrl.volume == 0
    finally:
        ctrl.shutdown()


@pytest.mark.parametrize("int16", [False, True])
def test_qt_short_and_zero_writes_do_not_lose_bytes(app, int16):
    backend = pipeline._QtAudioSinkBackend(sample_rate=48000, bit_depth=24, channels=2)
    backend._convert_to_int16 = int16
    accepted = bytearray()
    quotas = iter([3, 0, 1, 2, 0])

    def short_write(data):
        count = min(next(quotas, 8), len(data))
        accepted.extend(data[:count])
        return count

    backend._sink = SimpleNamespace(bytesFree=lambda: 8, bufferSize=lambda: 8)
    backend._io = SimpleNamespace(write=short_write)
    try:
        src = struct.pack("<iiii", 65536, -65536, 131072, -131072)
        assert backend.write_pcm_frames(src) == len(src)
        assert backend.write_pcm_frames(src) == len(src)
        for _ in range(15):
            backend._pump_to_qt_sink()
        assert accepted == backend._convert_payload(src * 2)
        assert backend.pending_frames == 0
    finally:
        backend._sink = None
        backend.close()


def test_cue_seeking_to_end_never_decodes_into_next_song(app):
    ctrl = pipeline.HiFiPlaybackController()
    try:
        cue = pipeline.HiFiTrackSource("synthetic.wav", start_ms=500, end_ms=1000)
        stream = ctrl._build_stream(cue, seek_offset_ms=500)
        assert stream.max_bytes == 0
        assert not stream.read_chunk()
        assert not stream.error
        assert stream.proc is None
    finally:
        ctrl.shutdown()
