"""Unit and read-only host-probe tests for ``cozone.core.hifi_wasapi_engine``.

SAFETY & PRIVACY:
- Never opens or emits non-zero samples to real audio hardware.
- All playback lifecycle tests use an in-memory mock COM backend.
- The single host check calls read-only ``enumerate_hifi_endpoints(probe_exclusive_rates=True)``
  which only queries ``IAudioClient::IsFormatSupported`` and ``GetMixFormat``.
"""
from __future__ import annotations

import ctypes
import logging
import struct
import threading
import time
from typing import Any

import pytest

from cozone.core import hifi_wasapi_engine as wasapi


# ---------------------------------------------------------------------------
# Deterministic Mock COM / Win32 WASAPI Backend
# ---------------------------------------------------------------------------


class _MockPropertyStore:
    def __init__(self, friendly_name: str, tracker: list[str]) -> None:
        self._name = friendly_name
        self._tracker = tracker
        self.released = False

    def get_friendly_name(self) -> str:
        return self._name

    def release(self) -> int:
        if not self.released:
            self.released = True
            self._tracker.append("prop_store.release")
        return 0


class _MockRenderClient:
    def __init__(
        self,
        *,
        frame_bytes: int,
        tracker: list[str],
        invalidate_on_render_call: int | None = None,
    ) -> None:
        self._frame_bytes = frame_bytes
        self._tracker = tracker
        self._invalidate_on_render_call = invalidate_on_render_call
        self.released = False
        self.render_calls = 0
        self.captured_chunks: list[tuple[bytes, int]] = []
        self._pending_buf: bytearray | None = None
        self._lock = threading.Lock()

    def get_buffer(self, num_frames: int) -> tuple[int, bytearray]:
        with self._lock:
            self.render_calls += 1
            if (
                self._invalidate_on_render_call is not None
                and self.render_calls >= self._invalidate_on_render_call
            ):
                return (wasapi.AUDCLNT_E_DEVICE_INVALIDATED, bytearray())
            buf = bytearray(num_frames * self._frame_bytes)
            self._pending_buf = buf
            return (wasapi.S_OK, buf)

    def release_buffer(self, num_frames: int, flags: int = 0) -> int:
        with self._lock:
            buf = bytes(self._pending_buf) if self._pending_buf is not None else b""
            self._pending_buf = None
            self.captured_chunks.append((buf, flags))
            return wasapi.S_OK

    def release(self) -> int:
        if not self.released:
            self.released = True
            self._tracker.append("render_client.release")
        return 0


class _MockAudioClient:
    def __init__(
        self,
        *,
        tracker: list[str],
        supported_formats: set[tuple[int, int, int]] | None = None,
        initialize_hrs: list[int] | None = None,
        buffer_frames: int = 480,
        default_period_hns: int = 100_000,
        min_period_hns: int = 30_000,
        mix_rate: int = 48000,
        mix_bits: int = 32,
        invalidate_on_render_call: int | None = None,
        exclusive_not_allowed: bool = False,
    ) -> None:
        self._tracker = tracker
        self._supported_formats = supported_formats
        self._initialize_hrs = list(initialize_hrs) if initialize_hrs is not None else [wasapi.S_OK]
        self._buffer_frames = buffer_frames
        self._default_period_hns = default_period_hns
        self._min_period_hns = min_period_hns
        self._mix_rate = mix_rate
        self._mix_bits = mix_bits
        self._invalidate_on_render_call = invalidate_on_render_call
        self._exclusive_not_allowed = exclusive_not_allowed

        self.released = False
        self.started = False
        self.stopped_count = 0
        self.started_count = 0
        self.reset_count = 0
        self.probed_formats: list[tuple[int, int, int]] = []
        self.init_calls: list[tuple[int, int, int, int, int, int]] = []
        self.event_handle: int = 0
        self.render_client: _MockRenderClient | None = None
        self._frame_bytes = 8

    def is_format_supported(
        self,
        share_mode: int,
        wf: wasapi.WAVEFORMATEXTENSIBLE,
    ) -> int:
        key = (wf.sample_rate, wf.valid_bits, wf.container_bits)
        self.probed_formats.append(key)
        if share_mode == wasapi.AUDCLNT_SHAREMODE_EXCLUSIVE and self._exclusive_not_allowed:
            return wasapi.AUDCLNT_E_EXCLUSIVE_MODE_NOT_ALLOWED
        if self._supported_formats is None:
            return wasapi.S_OK
        return wasapi.S_OK if key in self._supported_formats else wasapi.AUDCLNT_E_UNSUPPORTED_FORMAT

    def get_mix_format(self) -> tuple[int, wasapi.WAVEFORMATEXTENSIBLE]:
        return (
            wasapi.S_OK,
            wasapi.build_wave_format_extensible(
                self._mix_rate,
                self._mix_bits,
                2,
                is_float=(self._mix_bits == 32),
            ),
        )

    def get_device_period(self) -> tuple[int, int, int]:
        return (wasapi.S_OK, self._default_period_hns, self._min_period_hns)

    def initialize(
        self,
        share_mode: int,
        stream_flags: int,
        buffer_duration_hns: int,
        periodicity_hns: int,
        wf: wasapi.WAVEFORMATEXTENSIBLE,
    ) -> int:
        self._frame_bytes = wf.block_align
        self.init_calls.append(
            (share_mode, stream_flags, buffer_duration_hns, periodicity_hns, wf.valid_bits, wf.container_bits)
        )
        hr = self._initialize_hrs.pop(0) if self._initialize_hrs else wasapi.S_OK
        return hr

    def get_buffer_size(self) -> tuple[int, int]:
        return (wasapi.S_OK, self._buffer_frames)

    def get_current_padding(self) -> tuple[int, int]:
        return (wasapi.S_OK, 0)

    def set_event_handle(self, handle: int) -> int:
        self.event_handle = handle
        return wasapi.S_OK

    def get_render_client(self) -> tuple[int, _MockRenderClient]:
        self.render_client = _MockRenderClient(
            frame_bytes=self._frame_bytes,
            tracker=self._tracker,
            invalidate_on_render_call=self._invalidate_on_render_call,
        )
        return (wasapi.S_OK, self.render_client)

    def start(self) -> int:
        self.started = True
        self.started_count += 1
        self._tracker.append("audio_client.start")
        return wasapi.S_OK

    def stop(self) -> int:
        self.started = False
        self.stopped_count += 1
        self._tracker.append("audio_client.stop")
        return wasapi.S_OK

    def reset(self) -> int:
        self.reset_count += 1
        self._tracker.append("audio_client.reset")
        return wasapi.S_OK

    def release(self) -> int:
        if not self.released:
            self.released = True
            self._tracker.append("audio_client.release")
        return 0


class _MockDevice:
    def __init__(
        self,
        device_id: str,
        friendly_name: str,
        client_factory,
        tracker: list[str],
    ) -> None:
        self._id = device_id
        self._name = friendly_name
        self._client_factory = client_factory
        self._tracker = tracker
        self.released = False
        self.created_clients: list[_MockAudioClient] = []

    def get_id(self) -> str:
        return self._id

    def open_property_store(self, access: int = wasapi.STGM_READ) -> _MockPropertyStore:
        return _MockPropertyStore(self._name, self._tracker)

    def activate_audio_client(self) -> tuple[int, _MockAudioClient]:
        client = self._client_factory(self._id, self._tracker)
        self.created_clients.append(client)
        return (wasapi.S_OK, client)

    def release(self) -> int:
        if not self.released:
            self.released = True
            self._tracker.append(f"device.release:{self._id}")
        return 0


class _MockDeviceCollection:
    def __init__(self, devices: list[_MockDevice], tracker: list[str]) -> None:
        self._devices = devices
        self._tracker = tracker
        self.released = False

    def get_count(self) -> int:
        return len(self._devices)

    def item(self, index: int) -> _MockDevice | None:
        if 0 <= index < len(self._devices):
            return self._devices[index]
        return None

    def release(self) -> int:
        if not self.released:
            self.released = True
            self._tracker.append("collection.release")
        return 0


class _MockDeviceEnumerator:
    def __init__(
        self,
        specs: list[tuple[str, str, bool]],
        client_factory,
        tracker: list[str],
    ) -> None:
        self._specs = specs
        self._client_factory = client_factory
        self._tracker = tracker
        self.released = False
        self.devices_created: list[_MockDevice] = []

    def _make_dev(self, dev_id: str, name: str) -> _MockDevice:
        dev = _MockDevice(dev_id, name, self._client_factory, self._tracker)
        self.devices_created.append(dev)
        return dev

    def enum_audio_endpoints(self, data_flow: int, state_mask: int) -> _MockDeviceCollection:
        devs = [self._make_dev(dev_id, name) for dev_id, name, _ in self._specs]
        return _MockDeviceCollection(devs, self._tracker)

    def get_default_audio_endpoint(self, data_flow: int, role: int) -> _MockDevice | None:
        for dev_id, name, is_def in self._specs:
            if is_def:
                return self._make_dev(dev_id, name)
        if self._specs:
            return self._make_dev(self._specs[0][0], self._specs[0][1])
        return None

    def get_device(self, device_id: str) -> _MockDevice | None:
        for dev_id, name, _ in self._specs:
            if dev_id == device_id:
                return self._make_dev(dev_id, name)
        return None

    def release(self) -> int:
        if not self.released:
            self.released = True
            self._tracker.append("enumerator.release")
        return 0


class _MockWasapiBackend:
    """Thread-safe deterministic mock COM + Win32 Event backend."""

    def __init__(
        self,
        specs: list[tuple[str, str, bool]],
        client_factory,
        *,
        available: bool = True,
    ) -> None:
        self.is_available = available
        self._specs = specs
        self._client_factory = client_factory
        self.tracker: list[str] = []
        self.co_init_threads: list[int] = []
        self.co_init_count = 0
        self.co_uninit_count = 0
        self.enumerators: list[_MockDeviceEnumerator] = []

        self._lock = threading.Lock()
        self._next_handle = 100
        self._events: dict[int, bool] = {}
        self._closed_handles: set[int] = set()
        self._cond = threading.Condition(self._lock)

    def co_initialize(self) -> tuple[int, bool]:
        with self._lock:
            self.co_init_threads.append(threading.get_ident())
            self.co_init_count += 1
        return (wasapi.S_OK, True)

    def co_uninitialize(self) -> None:
        with self._lock:
            self.co_uninit_count += 1

    def create_device_enumerator(self) -> _MockDeviceEnumerator:
        enum = _MockDeviceEnumerator(self._specs, self._client_factory, self.tracker)
        self.enumerators.append(enum)
        return enum

    def create_event(self) -> int:
        with self._lock:
            handle = self._next_handle
            self._next_handle += 1
            self._events[handle] = False
            self.tracker.append(f"event.create:{handle}")
            return handle

    def signal_event(self, handle: int) -> bool:
        with self._cond:
            if handle not in self._events:
                return False
            self._events[handle] = True
            self._cond.notify_all()
            return True

    def wait_for_events(self, control_handle: int, audio_handle: int, timeout_ms: int) -> str:
        deadline = time.monotonic() + max(0.001, timeout_ms / 1000.0)
        with self._cond:
            while True:
                if self._events.get(control_handle):
                    self._events[control_handle] = False
                    return "control"
                if self._events.get(audio_handle):
                    self._events[audio_handle] = False
                    return "audio"
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return "timeout"
                self._cond.wait(timeout=remaining)

    def close_event(self, handle: int) -> None:
        with self._cond:
            if handle in self._events:
                self._events.pop(handle, None)
                self._closed_handles.add(handle)
                self.tracker.append(f"event.close:{handle}")
                self._cond.notify_all()

    def enter_pro_audio_mmcss(self) -> int:
        return 777

    def leave_pro_audio_mmcss(self, handle: int) -> None:
        if handle:
            self.tracker.append(f"mmcss.revert:{handle}")

    @property
    def open_handles(self) -> set[int]:
        with self._lock:
            return set(self._events.keys())

    def active_audio_client(self) -> _MockAudioClient | None:
        for enum in reversed(self.enumerators):
            for dev in reversed(enum.devices_created):
                if dev.created_clients:
                    return dev.created_clients[-1]
        return None


def _wait_until(predicate, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return bool(predicate())


# ---------------------------------------------------------------------------
# 1. WAVEFORMATEXTENSIBLE binary layout tests (24-in-32, 24, 32, 16, Float)
# ---------------------------------------------------------------------------


def test_wave_format_extensible_struct_sizes_match_win32_abi() -> None:
    assert ctypes.sizeof(wasapi.GUID) == 16
    assert ctypes.sizeof(wasapi.WAVEFORMATEX) == 18
    assert ctypes.sizeof(wasapi.WAVEFORMATEXTENSIBLE) == 40


@pytest.mark.parametrize(
    ("rate", "bit_depth", "container_bits", "is_float", "expected_align", "expected_subformat"),
    [
        (96000, 24, 32, False, 8, wasapi.KSDATAFORMAT_SUBTYPE_PCM),
        (192000, 24, 24, False, 6, wasapi.KSDATAFORMAT_SUBTYPE_PCM),
        (384000, 32, 32, False, 8, wasapi.KSDATAFORMAT_SUBTYPE_PCM),
        (44100, 16, 16, False, 4, wasapi.KSDATAFORMAT_SUBTYPE_PCM),
        (96000, 32, 32, True, 8, wasapi.KSDATAFORMAT_SUBTYPE_IEEE_FLOAT),
    ],
    ids=["24-in-32", "24-bit-packed", "32-bit-int", "16-bit-int", "32-bit-float"],
)
def test_build_wave_format_extensible_exact_wire_bytes(
    rate: int,
    bit_depth: int,
    container_bits: int,
    is_float: bool,
    expected_align: int,
    expected_subformat: wasapi.GUID,
) -> None:
    wf = wasapi.build_wave_format_extensible(
        rate,
        bit_depth,
        channels=2,
        container_bits=container_bits,
        is_float=is_float,
    )
    raw = wf.to_bytes()
    assert len(raw) == 40
    (
        tag,
        ch,
        sr,
        avg_bps,
        block_align,
        bits_per_sample,
        cb_size,
        valid_bits,
        channel_mask,
        subformat_bytes,
    ) = struct.unpack("<HHIIHHHHI16s", raw)

    assert tag == 0xFFFE
    assert ch == 2
    assert sr == rate
    assert block_align == expected_align
    assert avg_bps == rate * expected_align
    assert bits_per_sample == container_bits
    assert cb_size == 22
    assert valid_bits == bit_depth
    assert channel_mask == wasapi.KSAUDIO_SPEAKER_STEREO
    assert subformat_bytes == expected_subformat.to_bytes()
    assert wf.is_float is is_float


def test_build_wave_format_extensible_rejects_invalid_params() -> None:
    with pytest.raises(ValueError):
        wasapi.build_wave_format_extensible(0, 24)
    with pytest.raises(ValueError):
        wasapi.build_wave_format_extensible(48000, 24, container_bits=16)
    with pytest.raises(ValueError):
        wasapi.build_wave_format_extensible(48000, 16, is_float=True)
    with pytest.raises(ValueError):
        wasapi.build_wave_format_extensible(48000, 24, channels=0)


# ---------------------------------------------------------------------------
# 2. Format negotiation ladder (24-in-32 -> 24-bit -> 32-bit -> 16-bit)
# ---------------------------------------------------------------------------


def test_negotiate_exclusive_format_follows_xmos_es9038_fallback_ladder() -> None:
    tracker: list[str] = []
    # Only 32-bit int accepted: verify exact probing order before landing on 32-bit
    client = _MockAudioClient(
        tracker=tracker,
        supported_formats={(192000, 32, 32)},
    )
    neg = wasapi.negotiate_exclusive_format(client, 192000, bit_depth=24, channels=2)
    assert neg is not None
    assert (neg.bit_depth, neg.container_bits) == (32, 32)
    assert client.probed_formats == [
        (192000, 24, 32),
        (192000, 24, 24),
        (192000, 32, 32),
    ]

    # Only 16-bit accepted for PCM: falls all the way through to 16-bit
    client16 = _MockAudioClient(
        tracker=tracker,
        supported_formats={(44100, 16, 16)},
    )
    neg16 = wasapi.negotiate_exclusive_format(client16, 44100, bit_depth=24, channels=2)
    assert neg16 is not None
    assert (neg16.bit_depth, neg16.container_bits) == (16, 16)
    assert client16.probed_formats == [
        (44100, 24, 32),
        (44100, 24, 24),
        (44100, 32, 32),
        (44100, 16, 16),
    ]

    # In DoP mode, 16-bit MUST NEVER be accepted (would destroy 0x05/0xFA markers)
    client_dop = _MockAudioClient(
        tracker=tracker,
        supported_formats={(176400, 16, 16)},
    )
    assert wasapi.negotiate_exclusive_format(client_dop, 176400, 24, 2, dop_mode=True) is None
    assert (176400, 16, 16) not in client_dop.probed_formats


# ---------------------------------------------------------------------------
# 3. USB DAC detection & preferred endpoint selection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("2- xDuoo USB Audio", True),
        ("xDuoo TA-22", True),
        ("TA-22 Balanced USB", True),
        ("XMOS XS1 Audio 2.0", True),
        ("Generic USB Audio Device", True),
        ("HiFi Desktop DAC", True),
        ("ESS ES9038Q2M Balanced", True),
        ("FiiO K9 Pro ESS", True),
        ("Topping DX3 Pro+", True),
        ("SMSL SU-9n", True),
        ("S.M.S.L DO100", True),
        ("iFi ZEN Signature", True),
        ("Speakers (Realtek High Definition Audio)", False),
        ("NVIDIA High Definition Audio", False),
        ("WiFi Display Audio", False),
        ("Feedback Loopback Speaker", False),
        ("", False),
    ],
)
def test_usb_dac_detection_keywords_and_false_positive_guards(name: str, expected: bool) -> None:
    assert wasapi.is_usb_dac_name(name) is expected


def test_select_preferred_hifi_endpoint_priority_and_override() -> None:
    realtek = wasapi.HiFiAudioEndpoint(
        device_id="{dev-realtek}",
        display_name="Speakers (Realtek Audio)",
        is_default=True,
        is_usb_dac=False,
        native_sample_rates=(44100, 48000, 96000, 192000),
        max_bit_depth=24,
        supports_exclusive=True,
    )
    dac = wasapi.HiFiAudioEndpoint(
        device_id="{dev-xduoo}",
        display_name="2- xDuoo USB Audio",
        is_default=False,
        is_usb_dac=True,
        native_sample_rates=wasapi.STANDARD_AUDIOPHILE_RATES,
        max_bit_depth=32,
        supports_exclusive=True,
    )

    # Empty preference auto-selects exclusive USB DAC even when Realtek is OS default.
    assert wasapi.select_preferred_hifi_endpoint("", [realtek, dac]) == dac
    # Explicit preference overrides auto-selection (including case-insensitive ID).
    assert wasapi.select_preferred_hifi_endpoint("{DEV-REALTEK}", [realtek, dac]) == realtek
    # Missing preferred ID falls back to best available endpoint.
    assert wasapi.select_preferred_hifi_endpoint("{unplugged-dac}", [realtek]) == realtek
    # Empty endpoint list returns None.
    assert wasapi.select_preferred_hifi_endpoint("", []) is None


# ---------------------------------------------------------------------------
# 4. MTA thread endpoint enumeration & unavailable platform resilience
# ---------------------------------------------------------------------------


def test_enumerate_hifi_endpoints_runs_on_mta_thread_and_releases_com() -> None:
    main_tid = threading.get_ident()
    supported = {
        (44100, 32, 32),
        (48000, 32, 32),
        (96000, 32, 32),
        (192000, 32, 32),
        (384000, 32, 32),
    }

    def factory(dev_id: str, tracker: list[str]) -> _MockAudioClient:
        if dev_id == "{dac}":
            return _MockAudioClient(tracker=tracker, supported_formats=supported)
        return _MockAudioClient(tracker=tracker, supported_formats={(48000, 24, 32)})

    backend = _MockWasapiBackend(
        [
            ("{spk}", "Speakers (Realtek Audio)", True),
            ("{dac}", "2- xDuoo USB Audio", False),
        ],
        factory,
    )
    endpoints = wasapi.enumerate_hifi_endpoints(probe_exclusive_rates=True, backend=backend)

    assert len(endpoints) == 2
    assert backend.co_init_count == 1
    assert backend.co_uninit_count == 1
    assert backend.co_init_threads[0] != main_tid

    spk, dac = endpoints
    assert spk.is_default is True and spk.is_usb_dac is False
    assert spk.native_sample_rates == (48000,) and spk.max_bit_depth == 24
    assert dac.is_default is False and dac.is_usb_dac is True
    assert dac.native_sample_rates == (44100, 48000, 96000, 192000, 384000)
    assert dac.max_bit_depth == 32 and dac.supports_exclusive is True

    # Every COM object must be released.
    assert "enumerator.release" in backend.tracker
    assert "collection.release" in backend.tracker
    assert backend.tracker.count("audio_client.release") == 2
    assert backend.tracker.count("prop_store.release") == 2


def test_non_windows_or_missing_com_degrades_gracefully() -> None:
    unavailable_backend = _MockWasapiBackend([], lambda *_: None, available=False)
    assert wasapi.enumerate_hifi_endpoints(backend=unavailable_backend) == []

    player = wasapi.WasapiExclusivePlayer(backend=unavailable_backend)
    assert player.open("{any}", 96000, 24, 2, exclusive=True) is False
    telem = player.telemetry()
    assert telem.mode == "qt_multimedia"
    assert telem.active is False
    assert telem.bit_perfect is False
    assert "不支持 WASAPI" in telem.fallback_reason


# ---------------------------------------------------------------------------
# 5. WasapiExclusivePlayer lifecycle: ring buffer, pause, resume, flush, close
# ---------------------------------------------------------------------------


def test_player_ring_buffer_streaming_position_and_silence_underrun() -> None:
    def factory(_dev_id: str, tracker: list[str]) -> _MockAudioClient:
        return _MockAudioClient(
            tracker=tracker,
            supported_formats={(48000, 24, 32)},
            buffer_frames=480,  # 10 ms at 48 kHz
        )

    backend = _MockWasapiBackend([("{dac}", "2- xDuoo USB Audio", True)], factory)
    player = wasapi.WasapiExclusivePlayer(backend=backend, ring_buffer_ms=100.0)

    assert player.open("{dac}", sample_rate=48000, bit_depth=24, channels=2, exclusive=True) is True
    telem = player.telemetry()
    assert telem.mode == "wasapi_exclusive"
    assert telem.active is True
    assert telem.bit_perfect is True
    assert telem.sample_rate == 48000
    assert telem.bit_depth == 24
    assert telem.channels == 2
    assert telem.buffer_ms == 10.0
    assert telem.fallback_reason == ""
    assert player.frame_bytes == 8  # stereo 24-in-32

    client = backend.active_audio_client()
    assert client is not None and client.render_client is not None
    # Initial buffer pre-fill must be digital silence BEFORE playback data.
    assert len(client.render_client.captured_chunks) == 1
    assert client.render_client.captured_chunks[0][1] == wasapi.AUDCLNT_BUFFERFLAGS_SILENT

    # Write 960 frames (20 ms) of deterministic synthetic pattern into the mock backend.
    frame_a = b"\x00\x11\x22\x33\x00\x44\x55\x66"
    payload = frame_a * 960
    assert player.write_pcm_frames(payload) == len(payload)
    assert player.buffered_bytes == len(payload)

    # Trigger two audio events -> 480 + 480 frames rendered = 20 ms!
    backend.signal_event(client.event_handle)
    assert _wait_until(lambda: len(client.render_client.captured_chunks) >= 2)
    backend.signal_event(client.event_handle)
    assert _wait_until(lambda: len(client.render_client.captured_chunks) >= 3)

    assert player.position_ms() == 20
    assert player.buffered_bytes == 0
    assert client.render_client.captured_chunks[1] == (frame_a * 480, 0)
    assert client.render_client.captured_chunks[2] == (frame_a * 480, 0)

    # Trigger an underrun tick -> must emit SILENT flag and NOT advance position_ms.
    backend.signal_event(client.event_handle)
    assert _wait_until(lambda: len(client.render_client.captured_chunks) >= 4)
    assert client.render_client.captured_chunks[3][1] == wasapi.AUDCLNT_BUFFERFLAGS_SILENT
    assert player.position_ms() == 20

    # Clean teardown: COM Release + CloseHandle + CoUninitialize
    player.close()
    assert player.is_open is False
    assert player.telemetry().active is False
    assert client.released is True
    assert client.render_client.released is True
    assert backend.open_handles == set()
    assert backend.co_init_count == backend.co_uninit_count == 1
    # Close is idempotent
    player.close()


def test_player_pause_resume_and_seek_flush_lifecycle() -> None:
    def factory(_dev_id: str, tracker: list[str]) -> _MockAudioClient:
        return _MockAudioClient(
            tracker=tracker,
            supported_formats={(48000, 24, 32)},
            buffer_frames=480,
        )

    backend = _MockWasapiBackend([("{dac}", "2- xDuoo USB Audio", True)], factory)
    player = wasapi.WasapiExclusivePlayer(backend=backend)
    assert player.open("{dac}", 48000, 24, 2, exclusive=True) is True
    client = backend.active_audio_client()
    assert client is not None and client.render_client is not None

    chunk_1 = b"\x00\x01\x02\x03\x00\x04\x05\x06" * 960
    player.write_pcm_frames(chunk_1)
    backend.signal_event(client.event_handle)
    assert _wait_until(lambda: player.position_ms() == 10)

    # Pause freezes DMA and preserves remaining 480 frames in ring buffer.
    player.pause()
    assert player.is_paused is True
    assert client.started is False
    before_chunks = len(client.render_client.captured_chunks)
    backend.signal_event(client.event_handle)
    time.sleep(0.03)
    assert len(client.render_client.captured_chunks) == before_chunks
    assert player.position_ms() == 10
    assert player.buffered_bytes == 480 * 8

    # Resume continues draining preserved frames.
    player.resume()
    assert player.is_paused is False
    assert client.started is True
    backend.signal_event(client.event_handle)
    assert _wait_until(lambda: player.position_ms() == 20)

    # Flush (seek) clears queued bytes, resets position_ms to 0, calls IAudioClient::Reset().
    player.write_pcm_frames(b"\x00\xaa\xbb\xcc\x00\xdd\xee\xff" * 480)
    assert player.buffered_bytes == 480 * 8
    player.flush()
    assert player.buffered_bytes == 0
    assert player.position_ms() == 0
    assert client.reset_count == 1
    assert client.started is True

    # Post-seek PCM renders cleanly from 0 ms.
    post_seek = b"\x00\x77\x88\x99\x00\xaa\xbb\xcc" * 480
    player.write_pcm_frames(post_seek)
    backend.signal_event(client.event_handle)
    assert _wait_until(lambda: player.position_ms() == 10)
    assert client.render_client.captured_chunks[-1] == (post_seek, 0)

    player.stop()
    assert backend.open_handles == set()


def test_player_ring_buffer_backpressure_and_wraparound() -> None:
    def factory(_dev_id: str, tracker: list[str]) -> _MockAudioClient:
        return _MockAudioClient(
            tracker=tracker,
            supported_formats={(48000, 16, 16)},
            buffer_frames=240,
        )

    backend = _MockWasapiBackend([("{dac}", "USB DAC", True)], factory)
    player = wasapi.WasapiExclusivePlayer(backend=backend, ring_buffer_ms=40.0)
    assert player.open("{dac}", 48000, 16, 2, exclusive=True) is True
    client = backend.active_audio_client()
    assert client is not None and client.render_client is not None

    cap = player.ring_capacity_bytes
    assert cap > 0
    # Overfilling returns exact capacity without crashing or blocking when timeout=0.
    overfill = b"\x01\x02\x03\x04" * (cap // 4 + 100)
    written = player.write_pcm_frames(overfill)
    assert written == cap
    assert player.write_pcm_frames(b"\x00\x00\x00\x00") == 0

    # Drain one hardware buffer and write again to exercise circular wrap-around.
    backend.signal_event(client.event_handle)
    assert _wait_until(lambda: player.buffered_bytes < cap)
    freed = cap - player.buffered_bytes
    assert player.write_pcm_frames(b"\x09\x08\x07\x06" * (freed // 4)) == freed
    player.close()


# ---------------------------------------------------------------------------
# 6. Error handling & fallbacks (DEVICE_IN_USE, UNSUPPORTED, ALIGNED, INVALIDATED)
# ---------------------------------------------------------------------------


def test_player_handles_device_in_use_with_chinese_fallback_and_clean_teardown() -> None:
    def factory(_dev_id: str, tracker: list[str]) -> _MockAudioClient:
        return _MockAudioClient(
            tracker=tracker,
            supported_formats={(96000, 24, 32)},
            initialize_hrs=[wasapi.AUDCLNT_E_DEVICE_IN_USE],
        )

    backend = _MockWasapiBackend([("{dac}", "2- xDuoo USB Audio", True)], factory)
    player = wasapi.WasapiExclusivePlayer(backend=backend)
    assert player.open("{dac}", 96000, 24, 2, exclusive=True) is False

    telem = player.telemetry()
    assert telem.mode == "qt_multimedia"
    assert telem.active is False
    assert telem.bit_perfect is False
    assert "独占占用" in telem.fallback_reason
    assert backend.open_handles == set()
    assert backend.co_init_count == backend.co_uninit_count == 1
    assert "audio_client.release" in backend.tracker
    assert "enumerator.release" in backend.tracker


def test_player_handles_unsupported_format_with_clean_fallback() -> None:
    def factory(_dev_id: str, tracker: list[str]) -> _MockAudioClient:
        return _MockAudioClient(tracker=tracker, supported_formats=set())

    backend = _MockWasapiBackend([("{dac}", "2- xDuoo USB Audio", True)], factory)
    player = wasapi.WasapiExclusivePlayer(backend=backend)
    assert player.open("{dac}", 384000, 24, 2, exclusive=True) is False

    telem = player.telemetry()
    assert telem.mode == "qt_multimedia"
    assert telem.active is False
    assert "不支持" in telem.fallback_reason
    assert backend.co_init_count == backend.co_uninit_count == 1


def test_player_retries_on_buffer_size_not_aligned_and_succeeds() -> None:
    attempts = {"count": 0}

    def factory(_dev_id: str, tracker: list[str]) -> _MockAudioClient:
        attempts["count"] += 1
        if attempts["count"] == 1:
            return _MockAudioClient(
                tracker=tracker,
                supported_formats={(96000, 24, 32)},
                initialize_hrs=[wasapi.AUDCLNT_E_BUFFER_SIZE_NOT_ALIGNED],
                buffer_frames=1024,
            )
        return _MockAudioClient(
            tracker=tracker,
            supported_formats={(96000, 24, 32)},
            initialize_hrs=[wasapi.S_OK],
            buffer_frames=1024,
        )

    backend = _MockWasapiBackend([("{dac}", "2- xDuoo USB Audio", True)], factory)
    player = wasapi.WasapiExclusivePlayer(backend=backend)
    assert player.open("{dac}", 96000, 24, 2, exclusive=True) is True
    assert attempts["count"] == 2
    assert player.telemetry().bit_perfect is True
    assert player.telemetry().active is True
    player.close()
    assert backend.tracker.count("audio_client.release") == 2


def test_player_handles_mid_stream_device_invalidated_cleanly() -> None:
    def factory(_dev_id: str, tracker: list[str]) -> _MockAudioClient:
        # Call 1 = initial silence pre-fill; Call 2 = hot-unplug invalidation!
        return _MockAudioClient(
            tracker=tracker,
            supported_formats={(48000, 24, 32)},
            buffer_frames=480,
            invalidate_on_render_call=2,
        )

    backend = _MockWasapiBackend([("{dac}", "2- xDuoo USB Audio", True)], factory)
    player = wasapi.WasapiExclusivePlayer(backend=backend)
    assert player.open("{dac}", 48000, 24, 2, exclusive=True) is True
    client = backend.active_audio_client()
    assert client is not None

    backend.signal_event(client.event_handle)
    assert _wait_until(lambda: not player.is_open)
    telem = player.telemetry()
    assert telem.active is False
    assert telem.bit_perfect is False
    assert telem.mode == "qt_multimedia"
    assert "断开" in telem.fallback_reason

    player.close()
    assert backend.open_handles == set()
    assert backend.co_init_count == backend.co_uninit_count == 1


def test_player_blocks_dop_over_shared_mixer_for_hearing_safety() -> None:
    backend = _MockWasapiBackend([("{dac}", "2- xDuoo USB Audio", True)], lambda *_: None)
    player = wasapi.WasapiExclusivePlayer(backend=backend)
    assert player.open("{dac}", 176400, 24, 2, exclusive=False, dop_mode=True) is False
    telem = player.telemetry()
    assert telem.active is False
    assert telem.bit_perfect is False
    assert "DoP" in telem.fallback_reason and "独占" in telem.fallback_reason


def test_player_shared_hifi_mode_telemetry_and_streaming() -> None:
    def factory(_dev_id: str, tracker: list[str]) -> _MockAudioClient:
        return _MockAudioClient(
            tracker=tracker,
            supported_formats={(48000, 24, 32)},
            buffer_frames=480,
        )

    backend = _MockWasapiBackend([("{spk}", "Speakers (Realtek Audio)", True)], factory)
    player = wasapi.WasapiExclusivePlayer(backend=backend)
    assert player.open("{spk}", 48000, 24, 2, exclusive=False, dop_mode=False) is True
    telem = player.telemetry()
    assert telem.mode == "wasapi_shared_hifi"
    assert telem.active is True
    assert telem.bit_perfect is False
    player.close()


# ---------------------------------------------------------------------------
# 7. Strict Privacy Guard: device display_name NEVER appears in logs
# ---------------------------------------------------------------------------


def test_device_display_names_never_leak_into_logging(caplog: pytest.LogCaptureFixture) -> None:
    secret_dac_name = "2- xDuoo TA-22 PrivateHeadphoneDAC"
    secret_headset_name = "Sennheiser HD 490 PRO SecretMonitor"
    secret_id = "{0.0.0.00000000}.{unique-private-endpoint-guid}"

    def factory(_dev_id: str, tracker: list[str]) -> _MockAudioClient:
        return _MockAudioClient(
            tracker=tracker,
            supported_formats={(96000, 24, 32)},
            initialize_hrs=[wasapi.AUDCLNT_E_DEVICE_IN_USE],
        )

    backend = _MockWasapiBackend(
        [
            (secret_id, secret_dac_name, True),
            ("{other-private-id}", secret_headset_name, False),
        ],
        factory,
    )

    with caplog.at_level(logging.DEBUG, logger="cozone.core.hifi_wasapi_engine"):
        endpoints = wasapi.enumerate_hifi_endpoints(probe_exclusive_rates=True, backend=backend)
        assert endpoints[0].display_name == secret_dac_name
        assert endpoints[1].display_name == secret_headset_name

        # Trigger open failure path (logs at INFO)
        player = wasapi.WasapiExclusivePlayer(backend=backend)
        assert player.open(secret_id, 96000, 24, 2, exclusive=True) is False
        assert player.telemetry().device_label == secret_dac_name

        # Trigger open success + device invalidation path (logs at INFO + WARNING)
        backend_ok = _MockWasapiBackend(
            [(secret_id, secret_dac_name, True)],
            lambda _id, trk: _MockAudioClient(
                tracker=trk,
                supported_formats={(48000, 24, 32)},
                invalidate_on_render_call=2,
            ),
        )
        player_ok = wasapi.WasapiExclusivePlayer(backend=backend_ok)
        assert player_ok.open(secret_id, 48000, 24, 2, exclusive=True) is True
        client = backend_ok.active_audio_client()
        assert client is not None
        backend_ok.signal_event(client.event_handle)
        assert _wait_until(lambda: not player_ok.is_open)
        player_ok.close()

    # Verify we actually emitted log records and NONE leaked raw device info.
    assert len(caplog.records) >= 3
    logged_text = caplog.text
    for forbidden in (
        "xDuoo",
        "TA-22",
        "PrivateHeadphoneDAC",
        "Sennheiser",
        "HD 490",
        "SecretMonitor",
        "unique-private-endpoint-guid",
        "other-private-id",
    ):
        assert forbidden not in logged_text
    assert wasapi.redact_device_id(secret_id) in logged_text


# ---------------------------------------------------------------------------
# 8. Real Host Read-Only Probe (zero audio output, zero crash, zero log leak)
# ---------------------------------------------------------------------------


def test_host_readonly_enumerate_hifi_endpoints_zero_crash_and_no_log_leak(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.DEBUG, logger="cozone.core.hifi_wasapi_engine"):
        endpoints = wasapi.enumerate_hifi_endpoints(probe_exclusive_rates=True)

    assert isinstance(endpoints, list)
    for ep in endpoints:
        assert isinstance(ep, wasapi.HiFiAudioEndpoint)
        assert isinstance(ep.device_id, str)
        assert isinstance(ep.display_name, str) and ep.display_name
        assert isinstance(ep.native_sample_rates, tuple)
        assert all(rate in wasapi.STANDARD_AUDIOPHILE_RATES for rate in ep.native_sample_rates)
        assert ep.max_bit_depth >= 0
        # Real host device display names must NEVER appear in captured logs.
        assert ep.display_name not in caplog.text
        if ep.device_id:
            assert ep.device_id not in caplog.text


def test_neutral_fallback_telemetry_never_hardcodes_hardware_models() -> None:
    """Passive USB DAC tokens identify real OS devices only; never used as fallback labels."""
    assert "xduoo" in wasapi.USB_DAC_KEYWORDS
    assert "ta-22" in wasapi.USB_DAC_KEYWORDS
    assert all(tok == tok.lower() for tok in wasapi.USB_DAC_KEYWORDS)

    # Endpoint with blank friendly name gets neutral Chinese fallback, never a brand model.
    backend = _MockWasapiBackend(
        [("{generic-out}", "", True)],
        lambda _id, trk: _MockAudioClient(tracker=trk, supported_formats={(48000, 24, 32)}),
    )
    endpoints = wasapi.enumerate_hifi_endpoints(probe_exclusive_rates=True, backend=backend)
    assert len(endpoints) == 1
    assert endpoints[0].display_name == "音频输出设备"
    assert endpoints[0].is_usb_dac is False
    for forbidden in ("HD 490", "490 PRO", "TA-22", "xDuoo"):
        assert forbidden.lower() not in endpoints[0].display_name.lower()

    # Idle / unavailable player reports neutral empty device_label and inactive telemetry.
    unavailable = _MockWasapiBackend([], lambda *_: None, available=False)
    player = wasapi.WasapiExclusivePlayer(backend=unavailable)
    idle_tel = player.telemetry()
    assert idle_tel.active is False
    assert idle_tel.bit_perfect is False
    assert idle_tel.device_label == ""
    assert player.position_ms() == 0

    assert player.open("", 48000, 24, 2, exclusive=True) is False
    fail_tel = player.telemetry()
    assert fail_tel.active is False
    assert fail_tel.bit_perfect is False
    assert fail_tel.device_label == ""
    for forbidden in ("HD 490", "490 PRO", "TA-22", "xDuoo"):
        assert forbidden.lower() not in fail_tel.device_label.lower()
        assert forbidden.lower() not in fail_tel.fallback_reason.lower()
