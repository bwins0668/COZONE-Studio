"""Pure-Python ctypes Win32 CoreAudio / WASAPI Exclusive audio output engine.

Provides zero-dependency ``ctypes`` bindings to Windows MMDevice / WASAPI COM
interfaces (``IMMDeviceEnumerator``, ``IMMDeviceCollection``, ``IMMDevice``,
``IPropertyStore``, ``IAudioClient``, ``IAudioRenderClient``) plus a
thread-safe ring-buffer PCM/DoP streaming renderer (``WasapiExclusivePlayer``).

Design invariants:
- All COM enumeration and playback calls execute on dedicated
  ``COINIT_MULTITHREADED`` worker threads so Qt's STA UI thread is never
  disturbed.
- Device enumeration uses read-only ``IAudioClient::IsFormatSupported`` and
  ``GetMixFormat`` queries only; it never initializes or starts hardware audio
  streams.
- Privacy boundary: raw audio endpoint friendly names (``display_name`` /
  ``device_label``) are returned in memory for UI display only and are NEVER
  written to ``logging``. Log messages contain only SHA-256 redacted device IDs
  and numeric telemetry.
- Non-Windows hosts and systems lacking COM degrade gracefully without import
  errors or crashes.
"""
from __future__ import annotations

from collections.abc import Sequence
import ctypes
from dataclasses import dataclass
import hashlib
import logging
import sys
import threading
import time
from typing import Any

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants, HRESULTs, and audiophile defaults
# ---------------------------------------------------------------------------

STANDARD_AUDIOPHILE_RATES: tuple[int, ...] = (
    44100,
    48000,
    88200,
    96000,
    176400,
    192000,
    352800,
    384000,
)

VALID_WASAPI_MODES: tuple[str, ...] = (
    "wasapi_exclusive",
    "wasapi_shared_hifi",
    "qt_multimedia",
)

# Passive lowercase tokens used ONLY to identify connected OS USB DAC hardware.
# Never use these tokens as fallback UI labels when no matching device is connected.
USB_DAC_KEYWORDS: tuple[str, ...] = (
    "xduoo",
    "ta-22",
    "xmos",
    "usb audio",
    "dac",
    "es9038",
    "fiio",
    "topping",
    "smsl",
    "ifi",
)

# COM / Win32 constants
COINIT_MULTITHREADED = 0x0
COINIT_APARTMENTTHREADED = 0x2
CLSCTX_INPROC_SERVER = 0x1
CLSCTX_ALL = 0x17
STGM_READ = 0x00000000

# MMDevice constants
EDATAFLOW_RENDER = 0
EDATAFLOW_CAPTURE = 1
EDATAFLOW_ALL = 2

EROLE_CONSOLE = 0
EROLE_MULTIMEDIA = 1
EROLE_COMMUNICATIONS = 2

DEVICE_STATE_ACTIVE = 0x00000001

# PROPVARIANT types
VT_EMPTY = 0
VT_BSTR = 8
VT_LPSTR = 30
VT_LPWSTR = 31

# WAVEFORMAT tags & speaker masks
WAVE_FORMAT_PCM = 0x0001
WAVE_FORMAT_IEEE_FLOAT = 0x0003
WAVE_FORMAT_EXTENSIBLE = 0xFFFE

SPEAKER_FRONT_LEFT = 0x00000001
SPEAKER_FRONT_RIGHT = 0x00000002
SPEAKER_FRONT_CENTER = 0x00000004
SPEAKER_LOW_FREQUENCY = 0x00000008
SPEAKER_BACK_LEFT = 0x00000010
SPEAKER_BACK_RIGHT = 0x00000020
SPEAKER_SIDE_LEFT = 0x00000200
SPEAKER_SIDE_RIGHT = 0x00000400

KSAUDIO_SPEAKER_MONO = SPEAKER_FRONT_CENTER
KSAUDIO_SPEAKER_STEREO = SPEAKER_FRONT_LEFT | SPEAKER_FRONT_RIGHT
KSAUDIO_SPEAKER_QUAD = (
    SPEAKER_FRONT_LEFT | SPEAKER_FRONT_RIGHT | SPEAKER_BACK_LEFT | SPEAKER_BACK_RIGHT
)
KSAUDIO_SPEAKER_5POINT1 = (
    SPEAKER_FRONT_LEFT
    | SPEAKER_FRONT_RIGHT
    | SPEAKER_FRONT_CENTER
    | SPEAKER_LOW_FREQUENCY
    | SPEAKER_BACK_LEFT
    | SPEAKER_BACK_RIGHT
)
KSAUDIO_SPEAKER_7POINT1_SURROUND = (
    KSAUDIO_SPEAKER_5POINT1 | SPEAKER_SIDE_LEFT | SPEAKER_SIDE_RIGHT
)

# WASAPI share modes, stream flags, buffer flags
AUDCLNT_SHAREMODE_SHARED = 0
AUDCLNT_SHAREMODE_EXCLUSIVE = 1

AUDCLNT_STREAMFLAGS_EVENTCALLBACK = 0x00040000
AUDCLNT_STREAMFLAGS_NOPERSIST = 0x00080000
AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY = 0x08000000
AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM = 0x80000000

AUDCLNT_BUFFERFLAGS_DATA_DISCONTINUITY = 0x00000001
AUDCLNT_BUFFERFLAGS_SILENT = 0x00000002

# WaitForMultipleObjects / WaitForSingleObject results
WAIT_OBJECT_0 = 0x00000000
WAIT_TIMEOUT = 0x00000102
WAIT_FAILED = 0xFFFFFFFF

# Common COM & WASAPI HRESULTs (unsigned 32-bit representation)
S_OK = 0x00000000
S_FALSE = 0x00000001
E_FAIL = 0x80004005
E_POINTER = 0x80004003
E_INVALIDARG = 0x80070057
E_NOTFOUND = 0x80070490
RPC_E_CHANGED_MODE = 0x80010106

AUDCLNT_E_NOT_INITIALIZED = 0x88890001
AUDCLNT_E_ALREADY_INITIALIZED = 0x88890002
AUDCLNT_E_WRONG_ENDPOINT_TYPE = 0x88890003
AUDCLNT_E_DEVICE_INVALIDATED = 0x88890004
AUDCLNT_E_NOT_STOPPED = 0x88890005
AUDCLNT_E_BUFFER_TOO_LARGE = 0x88890006
AUDCLNT_E_OUT_OF_ORDER = 0x88890007
AUDCLNT_E_UNSUPPORTED_FORMAT = 0x88890008
AUDCLNT_E_INVALID_SIZE = 0x88890009
AUDCLNT_E_DEVICE_IN_USE = 0x8889000A
AUDCLNT_E_BUFFER_OPERATION_PENDING = 0x8889000B
AUDCLNT_E_THREAD_NOT_REGISTERED = 0x8889000C
AUDCLNT_E_EXCLUSIVE_MODE_NOT_ALLOWED = 0x8889000E
AUDCLNT_E_ENDPOINT_CREATE_FAILED = 0x8889000F
AUDCLNT_E_SERVICE_NOT_RUNNING = 0x88890010
AUDCLNT_E_EVENTHANDLE_NOT_EXPECTED = 0x88890011
AUDCLNT_E_EXCLUSIVE_MODE_ONLY = 0x88890012
AUDCLNT_E_BUFDURATION_PERIOD_NOT_EQUAL = 0x88890013
AUDCLNT_E_EVENTHANDLE_NOT_SET = 0x88890014
AUDCLNT_E_INCORRECT_BUFFER_SIZE = 0x88890015
AUDCLNT_E_BUFFER_SIZE_ERROR = 0x88890016
AUDCLNT_E_CPUUSAGE_EXCEEDED = 0x88890017
AUDCLNT_E_BUFFER_SIZE_NOT_ALIGNED = 0x88890019
AUDCLNT_E_INVALID_DEVICE_PERIOD = 0x88890020
AUDCLNT_E_RESOURCES_INVALIDATED = 0x88890026

_HNS_PER_SECOND = 10_000_000
_HNS_PER_MS = 10_000

_USB_DAC_PATTERNS: tuple[str, ...] = (
    "xduoo",
    "ta-22",
    "xmos",
    "es9038",
    "fiio",
    "topping",
    "smsl",
    "s.m.s.l",
)


# ---------------------------------------------------------------------------
# Privacy & HRESULT helpers
# ---------------------------------------------------------------------------


def redact_device_id(device_id: str) -> str:
    """Return a non-reversible redacted token safe for log output."""
    raw = str(device_id or "").strip()
    if not raw:
        return "dev:default"
    digest = hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:12]
    return f"dev:{digest}"


def is_usb_dac_name(display_name: str) -> bool:
    """Detect whether an endpoint friendly name matches known USB DAC hardware."""
    text = str(display_name or "").strip().lower()
    if not text:
        return False
    for token in _USB_DAC_PATTERNS:
        if token in text:
            return True
    # Match "usb audio" with space, hyphen, or underscore separator.
    normalized = text.replace("-", " ").replace("_", " ")
    if "usb audio" in normalized:
        return True
    # Word-bounded matches for short tokens ("dac", "ifi") to avoid false hits
    # on words like "WiFi", "Notification", or "Feedback".
    for short_token in ("dac", "ifi"):
        idx = normalized.find(short_token)
        while idx != -1:
            before_ok = idx == 0 or not ("a" <= normalized[idx - 1] <= "z")
            after_pos = idx + len(short_token)
            after_ok = after_pos >= len(normalized) or not ("a" <= normalized[after_pos] <= "z")
            if before_ok and after_ok:
                return True
            idx = normalized.find(short_token, idx + 1)
    # Also accept hyphenated "i-fi"
    idx = text.find("i-fi")
    while idx != -1:
        before_ok = idx == 0 or not ("a" <= text[idx - 1] <= "z")
        after_pos = idx + 4
        after_ok = after_pos >= len(text) or not ("a" <= text[after_pos] <= "z")
        if before_ok and after_ok:
            return True
        idx = text.find("i-fi", idx + 1)
    return False


def hresult_to_uint(hr: int) -> int:
    """Convert a signed or unsigned HRESULT integer to unsigned 32-bit."""
    return int(hr) & 0xFFFFFFFF


def hresult_succeeded(hr: int) -> bool:
    """Return True if an HRESULT indicates success (sign bit clear)."""
    return (hresult_to_uint(hr) & 0x80000000) == 0


def explain_wasapi_hresult(hr: int) -> str:
    """Translate common WASAPI HRESULT codes into concise Chinese fallback copy."""
    code = hresult_to_uint(hr)
    messages = {
        AUDCLNT_E_DEVICE_IN_USE: "音频设备正被其他程序独占占用，无法启用 WASAPI 独占模式",
        AUDCLNT_E_UNSUPPORTED_FORMAT: "音频设备不支持所请求的独占采样率或位深格式",
        AUDCLNT_E_DEVICE_INVALIDATED: "音频设备已断开或发生变更，请重新选择输出设备",
        AUDCLNT_E_RESOURCES_INVALIDATED: "音频设备资源已失效，播放已停止",
        AUDCLNT_E_EXCLUSIVE_MODE_NOT_ALLOWED: "系统已禁止该设备使用独占模式，请在 Windows 声音设置中允许独占控制",
        AUDCLNT_E_SERVICE_NOT_RUNNING: "Windows 音频服务未运行，无法打开 WASAPI 输出",
        AUDCLNT_E_BUFFER_SIZE_NOT_ALIGNED: "音频设备独占缓冲区未对齐，无法完成初始化",
        AUDCLNT_E_INVALID_DEVICE_PERIOD: "音频设备不支持所请求的独占缓冲周期",
        AUDCLNT_E_ENDPOINT_CREATE_FAILED: "无法创建音频输出端点会话",
        E_NOTFOUND: "未找到指定的音频输出设备",
    }
    return messages.get(code, f"WASAPI 音频引擎错误 (0x{code:08X})")


# ---------------------------------------------------------------------------
# Win32 CoreAudio ctypes structures (platform-independent binary layout)
# ---------------------------------------------------------------------------


class GUID(ctypes.Structure):
    """Win32 16-byte GUID / IID / CLSID structure."""

    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_uint8 * 8),
    ]

    @classmethod
    def from_parts(cls, data1: int, data2: int, data3: int, data4: Sequence[int]) -> GUID:
        if len(data4) != 8:
            raise ValueError("GUID Data4 must contain exactly 8 bytes")
        return cls(data1, data2, data3, (ctypes.c_uint8 * 8)(*data4))

    def to_bytes(self) -> bytes:
        return bytes(self)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, GUID):
            return NotImplemented
        return bytes(self) == bytes(other)


# Standard MMDevice / WASAPI / KSMEDIA GUIDs
CLSID_MMDeviceEnumerator = GUID.from_parts(
    0xBCDE0395, 0xE52F, 0x467C, (0x8E, 0x3D, 0xC4, 0x57, 0x92, 0x91, 0x69, 0x2E)
)
IID_IMMDeviceEnumerator = GUID.from_parts(
    0xA95664D2, 0x9614, 0x4F35, (0xA7, 0x46, 0xDE, 0x8D, 0xB6, 0x36, 0x17, 0xE6)
)
IID_IMMDeviceCollection = GUID.from_parts(
    0x0BD7A1BE, 0x7A1A, 0x44DB, (0x83, 0x97, 0xCC, 0x53, 0x92, 0x38, 0x7B, 0x5E)
)
IID_IMMDevice = GUID.from_parts(
    0xD666063F, 0x1587, 0x4E43, (0x81, 0xF1, 0xB9, 0x48, 0xE8, 0x07, 0x36, 0x3F)
)
IID_IPropertyStore = GUID.from_parts(
    0x886D8EEB, 0x8CF2, 0x4446, (0x8D, 0x02, 0xCD, 0xBA, 0x1D, 0xBD, 0xCF, 0x99)
)
IID_IAudioClient = GUID.from_parts(
    0x1CB9AD4C, 0xDBFA, 0x4C32, (0xB1, 0x78, 0xC2, 0xF5, 0x68, 0xA7, 0x03, 0xB2)
)
IID_IAudioRenderClient = GUID.from_parts(
    0xF294ACFC, 0x3146, 0x4483, (0xA7, 0xBF, 0xAD, 0xDC, 0xA7, 0xC2, 0x60, 0xE2)
)

KSDATAFORMAT_SUBTYPE_PCM = GUID.from_parts(
    0x00000001, 0x0000, 0x0010, (0x80, 0x00, 0x00, 0xAA, 0x00, 0x38, 0x9B, 0x71)
)
KSDATAFORMAT_SUBTYPE_IEEE_FLOAT = GUID.from_parts(
    0x00000003, 0x0000, 0x0010, (0x80, 0x00, 0x00, 0xAA, 0x00, 0x38, 0x9B, 0x71)
)


class PROPERTYKEY(ctypes.Structure):
    """Win32 PROPERTYKEY structure for IPropertyStore::GetValue."""

    _fields_ = [
        ("fmtid", GUID),
        ("pid", ctypes.c_uint32),
    ]


_FMTID_DEVICE_PROPS = GUID.from_parts(
    0xA45C254E, 0xDF1C, 0x4EFD, (0x80, 0x20, 0x67, 0xD1, 0x46, 0xA8, 0x50, 0xE0)
)
_FMTID_DEVICE_INTERFACE_PROPS = GUID.from_parts(
    0x026E516E, 0xB814, 0x414B, (0x83, 0xCD, 0x85, 0x6D, 0x6F, 0xEF, 0x48, 0x22)
)

PKEY_Device_DeviceDesc = PROPERTYKEY(_FMTID_DEVICE_PROPS, 2)
PKEY_Device_FriendlyName = PROPERTYKEY(_FMTID_DEVICE_PROPS, 14)
PKEY_DeviceInterface_FriendlyName = PROPERTYKEY(_FMTID_DEVICE_INTERFACE_PROPS, 2)


class _PROPVARIANT_UNION(ctypes.Union):
    _fields_ = [
        ("ptr", ctypes.c_void_p),
        ("ulVal", ctypes.c_uint32),
        ("uhVal", ctypes.c_uint64),
        ("blob_pad", ctypes.c_void_p * 2),
    ]


class PROPVARIANT(ctypes.Structure):
    """Win32 PROPVARIANT structure (24 bytes on 64-bit, 16 bytes on 32-bit)."""

    _fields_ = [
        ("vt", ctypes.c_uint16),
        ("wReserved1", ctypes.c_uint16),
        ("wReserved2", ctypes.c_uint16),
        ("wReserved3", ctypes.c_uint16),
        ("val", _PROPVARIANT_UNION),
    ]


class WAVEFORMATEX(ctypes.Structure):
    """Win32 1-byte-packed 18-byte WAVEFORMATEX structure (mmreg.h)."""

    _pack_ = 1
    _fields_ = [
        ("wFormatTag", ctypes.c_uint16),
        ("nChannels", ctypes.c_uint16),
        ("nSamplesPerSec", ctypes.c_uint32),
        ("nAvgBytesPerSec", ctypes.c_uint32),
        ("nBlockAlign", ctypes.c_uint16),
        ("wBitsPerSample", ctypes.c_uint16),
        ("cbSize", ctypes.c_uint16),
    ]


class _WAVEFORMAT_SAMPLES(ctypes.Union):
    _pack_ = 1
    _fields_ = [
        ("wValidBitsPerSample", ctypes.c_uint16),
        ("wSamplesPerBlock", ctypes.c_uint16),
        ("wReserved", ctypes.c_uint16),
    ]


class WAVEFORMATEXTENSIBLE(ctypes.Structure):
    """Win32 1-byte-packed 40-byte WAVEFORMATEXTENSIBLE structure (ksmedia.h)."""

    _pack_ = 1
    _fields_ = [
        ("Format", WAVEFORMATEX),
        ("Samples", _WAVEFORMAT_SAMPLES),
        ("dwChannelMask", ctypes.c_uint32),
        ("SubFormat", GUID),
    ]

    def to_bytes(self) -> bytes:
        return bytes(self)

    @property
    def sample_rate(self) -> int:
        return int(self.Format.nSamplesPerSec)

    @property
    def channels(self) -> int:
        return int(self.Format.nChannels)

    @property
    def container_bits(self) -> int:
        return int(self.Format.wBitsPerSample)

    @property
    def valid_bits(self) -> int:
        return int(self.Samples.wValidBitsPerSample)

    @property
    def block_align(self) -> int:
        return int(self.Format.nBlockAlign)

    @property
    def is_float(self) -> bool:
        return self.SubFormat == KSDATAFORMAT_SUBTYPE_IEEE_FLOAT


def _default_channel_mask(channels: int) -> int:
    mapping = {
        1: KSAUDIO_SPEAKER_MONO,
        2: KSAUDIO_SPEAKER_STEREO,
        4: KSAUDIO_SPEAKER_QUAD,
        6: KSAUDIO_SPEAKER_5POINT1,
        8: KSAUDIO_SPEAKER_7POINT1_SURROUND,
    }
    if channels in mapping:
        return mapping[channels]
    return (1 << min(channels, 18)) - 1


def build_wave_format_extensible(
    sample_rate: int,
    bit_depth: int,
    channels: int = 2,
    *,
    container_bits: int | None = None,
    is_float: bool = False,
) -> WAVEFORMATEXTENSIBLE:
    """Build a 40-byte Win32 ``WAVEFORMATEXTENSIBLE`` descriptor.

    Args:
        sample_rate: Sampling rate in Hz (e.g. 44100..384000).
        bit_depth: Valid bits per sample (e.g. 16, 24, 32).
        channels: Number of audio channels (1..18, default 2 stereo).
        container_bits: Sample storage container width in bits (e.g. 32 for
            ``24-in-32``, or 24 for packed 24-bit). Defaults to the byte-aligned
            width matching ``bit_depth``.
        is_float: Use ``KSDATAFORMAT_SUBTYPE_IEEE_FLOAT`` instead of PCM.
    """
    if not isinstance(sample_rate, int) or isinstance(sample_rate, bool) or not (8000 <= sample_rate <= 1_536_000):
        raise ValueError(f"Unsupported sample_rate: {sample_rate!r}")
    if not isinstance(channels, int) or isinstance(channels, bool) or not (1 <= channels <= 18):
        raise ValueError(f"Unsupported channels: {channels!r}")
    if not isinstance(bit_depth, int) or isinstance(bit_depth, bool):
        raise ValueError(f"Unsupported bit_depth: {bit_depth!r}")

    if is_float:
        if bit_depth not in (32, 64):
            raise ValueError(f"IEEE float bit_depth must be 32 or 64, got {bit_depth}")
        resolved_container = bit_depth if container_bits is None else container_bits
        if resolved_container != bit_depth:
            raise ValueError("IEEE float container_bits must match bit_depth")
    else:
        if bit_depth not in (8, 16, 20, 24, 32):
            raise ValueError(f"Unsupported PCM bit_depth: {bit_depth}")
        resolved_container = ((bit_depth + 7) // 8) * 8 if container_bits is None else container_bits
        if (
            not isinstance(resolved_container, int)
            or isinstance(resolved_container, bool)
            or resolved_container not in (8, 16, 24, 32)
            or resolved_container < bit_depth
        ):
            raise ValueError(f"Invalid container_bits {resolved_container!r} for bit_depth {bit_depth}")

    block_align = channels * (resolved_container // 8)
    avg_bytes_per_sec = sample_rate * block_align

    wf = WAVEFORMATEXTENSIBLE()
    wf.Format.wFormatTag = WAVE_FORMAT_EXTENSIBLE
    wf.Format.nChannels = channels
    wf.Format.nSamplesPerSec = sample_rate
    wf.Format.nAvgBytesPerSec = avg_bytes_per_sec
    wf.Format.nBlockAlign = block_align
    wf.Format.wBitsPerSample = resolved_container
    wf.Format.cbSize = 22
    wf.Samples.wValidBitsPerSample = bit_depth
    wf.dwChannelMask = _default_channel_mask(channels)
    wf.SubFormat = KSDATAFORMAT_SUBTYPE_IEEE_FLOAT if is_float else KSDATAFORMAT_SUBTYPE_PCM
    return wf


# ---------------------------------------------------------------------------
# Public dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HiFiAudioEndpoint:
    """Read-only description of an active Windows audio render endpoint."""

    device_id: str
    display_name: str
    is_default: bool
    is_usb_dac: bool
    native_sample_rates: tuple[int, ...]
    max_bit_depth: int
    supports_exclusive: bool


@dataclass(frozen=True)
class WasapiSessionTelemetry:
    """Immutable telemetry snapshot for the active or fallback audio session."""

    mode: str
    active: bool
    bit_perfect: bool
    device_id: str
    device_label: str
    sample_rate: int
    bit_depth: int
    channels: int
    buffer_ms: float
    fallback_reason: str = ""

    def __post_init__(self) -> None:
        if self.mode not in VALID_WASAPI_MODES:
            raise ValueError(f"Invalid WASAPI telemetry mode: {self.mode!r}")


@dataclass(frozen=True)
class NegotiatedFormat:
    """Result of ``negotiate_exclusive_format``."""

    wave_format: WAVEFORMATEXTENSIBLE
    sample_rate: int
    bit_depth: int
    container_bits: int
    channels: int
    is_float: bool = False
    format_label: str = ""


# ---------------------------------------------------------------------------
# Win32 DLL loader & COM vtable wrappers
# ---------------------------------------------------------------------------


class _Win32Apis:
    """Lazily bound Win32 ``ole32``, ``kernel32``, ``mmdevapi``, and ``avrt`` DLLs."""

    def __init__(self) -> None:
        self.available = False
        self.ole32: Any = None
        self.kernel32: Any = None
        self.mmdevapi: Any = None
        self.avrt: Any = None

        if sys.platform != "win32" or not hasattr(ctypes, "WinDLL") or not hasattr(ctypes, "WINFUNCTYPE"):
            return

        try:
            ole32 = ctypes.WinDLL("ole32", use_last_error=False)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        except OSError:
            return

        # ole32
        ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        ole32.CoInitializeEx.restype = ctypes.c_int32

        ole32.CoUninitialize.argtypes = []
        ole32.CoUninitialize.restype = None

        ole32.CoCreateInstance.argtypes = [
            ctypes.POINTER(GUID),
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.POINTER(GUID),
            ctypes.POINTER(ctypes.c_void_p),
        ]
        ole32.CoCreateInstance.restype = ctypes.c_int32

        ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
        ole32.CoTaskMemFree.restype = None

        ole32.PropVariantClear.argtypes = [ctypes.POINTER(PROPVARIANT)]
        ole32.PropVariantClear.restype = ctypes.c_int32

        # kernel32
        kernel32.CreateEventW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.c_wchar_p,
        ]
        kernel32.CreateEventW.restype = ctypes.c_void_p

        kernel32.SetEvent.argtypes = [ctypes.c_void_p]
        kernel32.SetEvent.restype = ctypes.c_int32

        kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        kernel32.WaitForSingleObject.restype = ctypes.c_uint32

        kernel32.WaitForMultipleObjects.argtypes = [
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.c_int32,
            ctypes.c_uint32,
        ]
        kernel32.WaitForMultipleObjects.restype = ctypes.c_uint32

        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int32

        # mmdevapi (optional direct load check; MMDevice COM activation relies on it)
        try:
            self.mmdevapi = ctypes.WinDLL("mmdevapi", use_last_error=False)
        except OSError:
            self.mmdevapi = None

        # avrt (optional MMCSS Pro Audio priority boost)
        try:
            avrt = ctypes.WinDLL("avrt", use_last_error=True)
            avrt.AvSetMmThreadCharacteristicsW.argtypes = [
                ctypes.c_wchar_p,
                ctypes.POINTER(ctypes.c_uint32),
            ]
            avrt.AvSetMmThreadCharacteristicsW.restype = ctypes.c_void_p
            avrt.AvRevertMmThreadCharacteristics.argtypes = [ctypes.c_void_p]
            avrt.AvRevertMmThreadCharacteristics.restype = ctypes.c_int32
            self.avrt = avrt
        except (OSError, AttributeError):
            self.avrt = None

        self.ole32 = ole32
        self.kernel32 = kernel32
        self.available = True


_WIN32_APIS: _Win32Apis | None = None
_WIN32_APIS_LOCK = threading.Lock()


def _get_win32_apis() -> _Win32Apis:
    global _WIN32_APIS
    with _WIN32_APIS_LOCK:
        if _WIN32_APIS is None:
            _WIN32_APIS = _Win32Apis()
        return _WIN32_APIS


def _vtable_call(ptr: int, slot: int, restype: Any, argtypes: Sequence[Any], *args: Any) -> Any:
    if not ptr:
        raise OSError("Null COM interface pointer")
    vtable_ptr = ctypes.c_void_p.from_address(ptr).value
    if not vtable_ptr:
        raise OSError("Null COM vtable pointer")
    fn_addr = ctypes.c_void_p.from_address(
        vtable_ptr + slot * ctypes.sizeof(ctypes.c_void_p)
    ).value
    if not fn_addr:
        raise OSError(f"Null COM vtable slot {slot}")
    proto = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    return proto(fn_addr)(ptr, *args)


class _ComObject:
    """Base RAII wrapper for a raw Win32 COM interface pointer."""

    def __init__(self, ptr: int, apis: _Win32Apis) -> None:
        self._ptr: int = int(ptr)
        self._apis = apis

    @property
    def ptr(self) -> int:
        return self._ptr

    def release(self) -> int:
        ptr = self._ptr
        self._ptr = 0
        if not ptr:
            return 0
        try:
            return int(_vtable_call(ptr, 2, ctypes.c_uint32, ()))
        except Exception:  # noqa: BLE001
            return 0

    def __enter__(self) -> Any:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.release()


class IPropertyStore(_ComObject):
    """Thin ctypes COM wrapper for Win32 ``IPropertyStore``."""

    def get_string_value(self, key: PROPERTYKEY) -> str:
        if not self._ptr:
            return ""
        pv = PROPVARIANT()
        try:
            hr = _vtable_call(
                self._ptr,
                5,
                ctypes.c_int32,
                (ctypes.POINTER(PROPERTYKEY), ctypes.POINTER(PROPVARIANT)),
                ctypes.byref(key),
                ctypes.byref(pv),
            )
            if not hresult_succeeded(hr):
                return ""
            if pv.vt == VT_LPWSTR and pv.val.ptr:
                return ctypes.wstring_at(pv.val.ptr)
            if pv.vt == VT_LPSTR and pv.val.ptr:
                return ctypes.string_at(pv.val.ptr).decode("mbcs", errors="replace")
            return ""
        finally:
            try:
                self._apis.ole32.PropVariantClear(ctypes.byref(pv))
            except Exception:  # noqa: BLE001
                pass

    def get_friendly_name(self) -> str:
        for key in (
            PKEY_Device_FriendlyName,
            PKEY_Device_DeviceDesc,
            PKEY_DeviceInterface_FriendlyName,
        ):
            value = self.get_string_value(key).strip()
            if value:
                return value
        return ""


class IAudioRenderClient(_ComObject):
    """Thin ctypes COM wrapper for Win32 ``IAudioRenderClient``."""

    def get_buffer(self, num_frames_requested: int) -> tuple[int, int]:
        if not self._ptr:
            return (AUDCLNT_E_NOT_INITIALIZED, 0)
        data_ptr = ctypes.c_void_p(0)
        hr = _vtable_call(
            self._ptr,
            3,
            ctypes.c_int32,
            (ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)),
            int(num_frames_requested),
            ctypes.byref(data_ptr),
        )
        return (hresult_to_uint(hr), int(data_ptr.value or 0))

    def release_buffer(self, num_frames_written: int, flags: int = 0) -> int:
        if not self._ptr:
            return AUDCLNT_E_NOT_INITIALIZED
        hr = _vtable_call(
            self._ptr,
            4,
            ctypes.c_int32,
            (ctypes.c_uint32, ctypes.c_uint32),
            int(num_frames_written),
            int(flags),
        )
        return hresult_to_uint(hr)


class IAudioClient(_ComObject):
    """Thin ctypes COM wrapper for Win32 ``IAudioClient``."""

    def initialize(
        self,
        share_mode: int,
        stream_flags: int,
        buffer_duration_hns: int,
        periodicity_hns: int,
        wave_format: WAVEFORMATEXTENSIBLE | WAVEFORMATEX,
    ) -> int:
        if not self._ptr:
            return AUDCLNT_E_NOT_INITIALIZED
        fmt_ptr = ctypes.cast(ctypes.byref(wave_format), ctypes.c_void_p)
        hr = _vtable_call(
            self._ptr,
            3,
            ctypes.c_int32,
            (
                ctypes.c_uint32,
                ctypes.c_uint32,
                ctypes.c_int64,
                ctypes.c_int64,
                ctypes.c_void_p,
                ctypes.c_void_p,
            ),
            int(share_mode),
            int(stream_flags),
            int(buffer_duration_hns),
            int(periodicity_hns),
            fmt_ptr,
            None,
        )
        return hresult_to_uint(hr)

    def get_buffer_size(self) -> tuple[int, int]:
        if not self._ptr:
            return (AUDCLNT_E_NOT_INITIALIZED, 0)
        frames = ctypes.c_uint32(0)
        hr = _vtable_call(
            self._ptr,
            4,
            ctypes.c_int32,
            (ctypes.POINTER(ctypes.c_uint32),),
            ctypes.byref(frames),
        )
        return (hresult_to_uint(hr), int(frames.value))

    def get_current_padding(self) -> tuple[int, int]:
        if not self._ptr:
            return (AUDCLNT_E_NOT_INITIALIZED, 0)
        padding = ctypes.c_uint32(0)
        hr = _vtable_call(
            self._ptr,
            6,
            ctypes.c_int32,
            (ctypes.POINTER(ctypes.c_uint32),),
            ctypes.byref(padding),
        )
        return (hresult_to_uint(hr), int(padding.value))

    def is_format_supported(
        self,
        share_mode: int,
        wave_format: WAVEFORMATEXTENSIBLE | WAVEFORMATEX,
    ) -> int:
        if not self._ptr:
            return AUDCLNT_E_NOT_INITIALIZED
        fmt_ptr = ctypes.cast(ctypes.byref(wave_format), ctypes.c_void_p)
        closest = ctypes.c_void_p(0)
        closest_arg = None if share_mode == AUDCLNT_SHAREMODE_EXCLUSIVE else ctypes.byref(closest)
        try:
            hr = _vtable_call(
                self._ptr,
                7,
                ctypes.c_int32,
                (ctypes.c_uint32, ctypes.c_void_p, ctypes.c_void_p),
                int(share_mode),
                fmt_ptr,
                closest_arg,
            )
            return hresult_to_uint(hr)
        finally:
            if closest.value:
                self._apis.ole32.CoTaskMemFree(closest.value)

    def get_mix_format(self) -> tuple[int, WAVEFORMATEXTENSIBLE | None]:
        if not self._ptr:
            return (AUDCLNT_E_NOT_INITIALIZED, None)
        raw_ptr = ctypes.c_void_p(0)
        hr = _vtable_call(
            self._ptr,
            8,
            ctypes.c_int32,
            (ctypes.POINTER(ctypes.c_void_p),),
            ctypes.byref(raw_ptr),
        )
        code = hresult_to_uint(hr)
        if not hresult_succeeded(code) or not raw_ptr.value:
            return (code, None)
        try:
            base = WAVEFORMATEX.from_address(raw_ptr.value)
            wf = WAVEFORMATEXTENSIBLE()
            if base.wFormatTag == WAVE_FORMAT_EXTENSIBLE and base.cbSize >= 22:
                ctypes.memmove(ctypes.byref(wf), raw_ptr.value, ctypes.sizeof(WAVEFORMATEXTENSIBLE))
            else:
                ctypes.memmove(ctypes.byref(wf.Format), raw_ptr.value, ctypes.sizeof(WAVEFORMATEX))
                wf.Samples.wValidBitsPerSample = base.wBitsPerSample
                wf.dwChannelMask = _default_channel_mask(max(1, int(base.nChannels)))
                wf.SubFormat = (
                    KSDATAFORMAT_SUBTYPE_IEEE_FLOAT
                    if base.wFormatTag == WAVE_FORMAT_IEEE_FLOAT
                    else KSDATAFORMAT_SUBTYPE_PCM
                )
            return (code, wf)
        finally:
            self._apis.ole32.CoTaskMemFree(raw_ptr.value)

    def get_device_period(self) -> tuple[int, int, int]:
        if not self._ptr:
            return (AUDCLNT_E_NOT_INITIALIZED, 0, 0)
        default_period = ctypes.c_int64(0)
        min_period = ctypes.c_int64(0)
        hr = _vtable_call(
            self._ptr,
            9,
            ctypes.c_int32,
            (ctypes.POINTER(ctypes.c_int64), ctypes.POINTER(ctypes.c_int64)),
            ctypes.byref(default_period),
            ctypes.byref(min_period),
        )
        return (hresult_to_uint(hr), int(default_period.value), int(min_period.value))

    def start(self) -> int:
        if not self._ptr:
            return AUDCLNT_E_NOT_INITIALIZED
        return hresult_to_uint(_vtable_call(self._ptr, 10, ctypes.c_int32, ()))

    def stop(self) -> int:
        if not self._ptr:
            return AUDCLNT_E_NOT_INITIALIZED
        return hresult_to_uint(_vtable_call(self._ptr, 11, ctypes.c_int32, ()))

    def reset(self) -> int:
        if not self._ptr:
            return AUDCLNT_E_NOT_INITIALIZED
        return hresult_to_uint(_vtable_call(self._ptr, 12, ctypes.c_int32, ()))

    def set_event_handle(self, event_handle: int) -> int:
        if not self._ptr:
            return AUDCLNT_E_NOT_INITIALIZED
        hr = _vtable_call(
            self._ptr,
            13,
            ctypes.c_int32,
            (ctypes.c_void_p,),
            ctypes.c_void_p(int(event_handle)),
        )
        return hresult_to_uint(hr)

    def get_render_client(self) -> tuple[int, IAudioRenderClient | None]:
        if not self._ptr:
            return (AUDCLNT_E_NOT_INITIALIZED, None)
        out_ptr = ctypes.c_void_p(0)
        hr = _vtable_call(
            self._ptr,
            14,
            ctypes.c_int32,
            (ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)),
            ctypes.byref(IID_IAudioRenderClient),
            ctypes.byref(out_ptr),
        )
        code = hresult_to_uint(hr)
        if not hresult_succeeded(code) or not out_ptr.value:
            return (code, None)
        return (code, IAudioRenderClient(out_ptr.value, self._apis))


class IMMDevice(_ComObject):
    """Thin ctypes COM wrapper for Win32 ``IMMDevice``."""

    def activate_audio_client(self) -> tuple[int, IAudioClient | None]:
        if not self._ptr:
            return (E_FAIL, None)
        out_ptr = ctypes.c_void_p(0)
        hr = _vtable_call(
            self._ptr,
            3,
            ctypes.c_int32,
            (
                ctypes.POINTER(GUID),
                ctypes.c_uint32,
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_void_p),
            ),
            ctypes.byref(IID_IAudioClient),
            CLSCTX_ALL,
            None,
            ctypes.byref(out_ptr),
        )
        code = hresult_to_uint(hr)
        if not hresult_succeeded(code) or not out_ptr.value:
            return (code, None)
        return (code, IAudioClient(out_ptr.value, self._apis))

    def open_property_store(self, access: int = STGM_READ) -> IPropertyStore | None:
        if not self._ptr:
            return None
        out_ptr = ctypes.c_void_p(0)
        hr = _vtable_call(
            self._ptr,
            4,
            ctypes.c_int32,
            (ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)),
            int(access),
            ctypes.byref(out_ptr),
        )
        if not hresult_succeeded(hr) or not out_ptr.value:
            return None
        return IPropertyStore(out_ptr.value, self._apis)

    def get_id(self) -> str:
        if not self._ptr:
            return ""
        raw_ptr = ctypes.c_void_p(0)
        hr = _vtable_call(
            self._ptr,
            5,
            ctypes.c_int32,
            (ctypes.POINTER(ctypes.c_void_p),),
            ctypes.byref(raw_ptr),
        )
        if not hresult_succeeded(hr) or not raw_ptr.value:
            return ""
        try:
            return ctypes.wstring_at(raw_ptr.value)
        finally:
            self._apis.ole32.CoTaskMemFree(raw_ptr.value)


class IMMDeviceCollection(_ComObject):
    """Thin ctypes COM wrapper for Win32 ``IMMDeviceCollection``."""

    def get_count(self) -> int:
        if not self._ptr:
            return 0
        count = ctypes.c_uint32(0)
        hr = _vtable_call(
            self._ptr,
            3,
            ctypes.c_int32,
            (ctypes.POINTER(ctypes.c_uint32),),
            ctypes.byref(count),
        )
        return int(count.value) if hresult_succeeded(hr) else 0

    def item(self, index: int) -> IMMDevice | None:
        if not self._ptr:
            return None
        out_ptr = ctypes.c_void_p(0)
        hr = _vtable_call(
            self._ptr,
            4,
            ctypes.c_int32,
            (ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)),
            int(index),
            ctypes.byref(out_ptr),
        )
        if not hresult_succeeded(hr) or not out_ptr.value:
            return None
        return IMMDevice(out_ptr.value, self._apis)


class IMMDeviceEnumerator(_ComObject):
    """Thin ctypes COM wrapper for Win32 ``IMMDeviceEnumerator``."""

    def enum_audio_endpoints(
        self,
        data_flow: int = EDATAFLOW_RENDER,
        state_mask: int = DEVICE_STATE_ACTIVE,
    ) -> IMMDeviceCollection | None:
        if not self._ptr:
            return None
        out_ptr = ctypes.c_void_p(0)
        hr = _vtable_call(
            self._ptr,
            3,
            ctypes.c_int32,
            (ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)),
            int(data_flow),
            int(state_mask),
            ctypes.byref(out_ptr),
        )
        if not hresult_succeeded(hr) or not out_ptr.value:
            return None
        return IMMDeviceCollection(out_ptr.value, self._apis)

    def get_default_audio_endpoint(
        self,
        data_flow: int = EDATAFLOW_RENDER,
        role: int = EROLE_MULTIMEDIA,
    ) -> IMMDevice | None:
        if not self._ptr:
            return None
        out_ptr = ctypes.c_void_p(0)
        hr = _vtable_call(
            self._ptr,
            4,
            ctypes.c_int32,
            (ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)),
            int(data_flow),
            int(role),
            ctypes.byref(out_ptr),
        )
        if not hresult_succeeded(hr) or not out_ptr.value:
            return None
        return IMMDevice(out_ptr.value, self._apis)

    def get_device(self, device_id: str) -> IMMDevice | None:
        if not self._ptr or not device_id:
            return None
        out_ptr = ctypes.c_void_p(0)
        hr = _vtable_call(
            self._ptr,
            5,
            ctypes.c_int32,
            (ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_void_p)),
            str(device_id),
            ctypes.byref(out_ptr),
        )
        if not hresult_succeeded(hr) or not out_ptr.value:
            return None
        return IMMDevice(out_ptr.value, self._apis)


# ---------------------------------------------------------------------------
# Injectable Win32 COM backend abstraction
# ---------------------------------------------------------------------------


class Win32WasapiBackend:
    """Default real Win32 COM / CoreAudio backend using stdlib ``ctypes``."""

    def __init__(self, apis: _Win32Apis | None = None) -> None:
        self._apis = apis if apis is not None else _get_win32_apis()

    @property
    def is_available(self) -> bool:
        return bool(self._apis.available)

    def co_initialize(self) -> tuple[int, bool]:
        """Initialize COM in ``COINIT_MULTITHREADED`` mode on the current thread."""
        if not self.is_available:
            return (E_FAIL, False)
        hr = hresult_to_uint(self._apis.ole32.CoInitializeEx(None, COINIT_MULTITHREADED))
        if hr in (S_OK, S_FALSE):
            return (hr, True)
        if hr == RPC_E_CHANGED_MODE:
            return (hr, False)
        return (hr, False)

    def co_uninitialize(self) -> None:
        if self.is_available:
            self._apis.ole32.CoUninitialize()

    def create_device_enumerator(self) -> IMMDeviceEnumerator | None:
        if not self.is_available:
            return None
        out_ptr = ctypes.c_void_p(0)
        hr = self._apis.ole32.CoCreateInstance(
            ctypes.byref(CLSID_MMDeviceEnumerator),
            None,
            CLSCTX_ALL,
            ctypes.byref(IID_IMMDeviceEnumerator),
            ctypes.byref(out_ptr),
        )
        if not hresult_succeeded(hr) or not out_ptr.value:
            return None
        return IMMDeviceEnumerator(out_ptr.value, self._apis)

    def create_event(self) -> int:
        if not self.is_available:
            return 0
        handle = self._apis.kernel32.CreateEventW(None, 0, 0, None)
        return int(handle or 0)

    def signal_event(self, handle: int) -> bool:
        if not self.is_available or not handle:
            return False
        return bool(self._apis.kernel32.SetEvent(ctypes.c_void_p(int(handle))))

    def wait_for_events(
        self,
        control_handle: int,
        audio_handle: int,
        timeout_ms: int,
    ) -> str:
        """Wait for either ``control_handle`` or ``audio_handle``.

        Returns ``"control"``, ``"audio"``, or ``"timeout"``.
        """
        if not self.is_available:
            time.sleep(max(0.001, timeout_ms / 1000.0))
            return "timeout"
        handles = (ctypes.c_void_p * 2)(
            ctypes.c_void_p(int(control_handle)),
            ctypes.c_void_p(int(audio_handle)),
        )
        res = int(
            self._apis.kernel32.WaitForMultipleObjects(
                2,
                handles,
                0,
                max(0, int(timeout_ms)),
            )
        )
        if res == WAIT_OBJECT_0:
            return "control"
        if res == WAIT_OBJECT_0 + 1:
            return "audio"
        return "timeout"

    def close_event(self, handle: int) -> None:
        if self.is_available and handle:
            try:
                self._apis.kernel32.CloseHandle(ctypes.c_void_p(int(handle)))
            except Exception:  # noqa: BLE001
                pass

    def enter_pro_audio_mmcss(self) -> int:
        if not self.is_available or self._apis.avrt is None:
            return 0
        try:
            task_index = ctypes.c_uint32(0)
            handle = self._apis.avrt.AvSetMmThreadCharacteristicsW(
                "Pro Audio",
                ctypes.byref(task_index),
            )
            return int(handle or 0)
        except Exception:  # noqa: BLE001
            return 0

    def leave_pro_audio_mmcss(self, handle: int) -> None:
        if self.is_available and self._apis.avrt is not None and handle:
            try:
                self._apis.avrt.AvRevertMmThreadCharacteristics(ctypes.c_void_p(int(handle)))
            except Exception:  # noqa: BLE001
                pass


# ---------------------------------------------------------------------------
# Exclusive format negotiation
# ---------------------------------------------------------------------------


def _is_format_supported_ok(result: Any) -> bool:
    """Interpret COM HRESULT (0 == S_OK) or bool from ``is_format_supported``."""
    if isinstance(result, bool):
        return result
    return isinstance(result, int) and hresult_to_uint(result) == S_OK


def _candidate_pcm_formats(bit_depth: int, *, dop_mode: bool) -> list[tuple[int, int, str]]:
    """Return ordered ``(valid_bits, container_bits, label)`` fallback candidates.

    For 24-bit and DoP streams, tries ``24-in-32`` -> ``24-bit packed`` ->
    ``32-bit int`` (and ``16-bit int`` for non-DoP) to maximize compatibility
    with XMOS XU208 / ES9038Q2M USB DAC drivers.
    """
    if dop_mode:
        # DoP v1.1 requires 24-bit sample slots (0x05/0xFA markers live in bits
        # 16..23); 16-bit is strictly forbidden for DoP transport.
        return [
            (24, 32, "24-in-32 DoP"),
            (24, 24, "24-bit DoP"),
            (32, 32, "32-bit DoP"),
        ]
    if bit_depth == 32:
        return [
            (32, 32, "32-bit PCM"),
            (24, 32, "24-in-32 PCM"),
            (24, 24, "24-bit PCM"),
            (16, 16, "16-bit PCM"),
        ]
    if bit_depth == 16:
        return [
            (16, 16, "16-bit PCM"),
            (24, 32, "24-in-32 PCM"),
            (24, 24, "24-bit PCM"),
            (32, 32, "32-bit PCM"),
        ]
    return [
        (24, 32, "24-in-32 PCM"),
        (24, 24, "24-bit PCM"),
        (32, 32, "32-bit PCM"),
        (16, 16, "16-bit PCM"),
    ]


def _negotiate_exclusive_format_with_hr(
    audio_client: Any,
    sample_rate: int,
    bit_depth: int = 24,
    channels: int = 2,
    *,
    dop_mode: bool = False,
) -> tuple[NegotiatedFormat | None, int]:
    """Internal negotiator returning ``(NegotiatedFormat | None, last_hresult)``."""
    if audio_client is None:
        return (None, AUDCLNT_E_NOT_INITIALIZED)
    last_hr = AUDCLNT_E_UNSUPPORTED_FORMAT
    for valid_bits, container_bits, label in _candidate_pcm_formats(bit_depth, dop_mode=dop_mode):
        wf = build_wave_format_extensible(
            sample_rate,
            valid_bits,
            channels,
            container_bits=container_bits,
            is_float=False,
        )
        try:
            res = audio_client.is_format_supported(AUDCLNT_SHAREMODE_EXCLUSIVE, wf)
        except Exception:  # noqa: BLE001
            return (None, E_FAIL)
        if _is_format_supported_ok(res):
            return (
                NegotiatedFormat(
                    wave_format=wf,
                    sample_rate=sample_rate,
                    bit_depth=valid_bits,
                    container_bits=container_bits,
                    channels=channels,
                    is_float=False,
                    format_label=label,
                ),
                S_OK,
            )
        if not isinstance(res, bool) and isinstance(res, int):
            code = hresult_to_uint(res)
            if code in (
                AUDCLNT_E_DEVICE_INVALIDATED,
                AUDCLNT_E_RESOURCES_INVALIDATED,
                AUDCLNT_E_EXCLUSIVE_MODE_NOT_ALLOWED,
                AUDCLNT_E_DEVICE_IN_USE,
            ):
                return (None, code)
            if code != S_FALSE:
                last_hr = code
    return (None, last_hr)


def negotiate_exclusive_format(
    audio_client: Any,
    sample_rate: int,
    bit_depth: int = 24,
    channels: int = 2,
    *,
    dop_mode: bool = False,
) -> NegotiatedFormat | None:
    """Negotiate the best hardware-accepted WASAPI Exclusive PCM format.

    Tries ``24-in-32`` -> ``24-bit packed`` -> ``32-bit int`` -> ``16-bit int``
    (omitting 16-bit in DoP mode) via read-only
    ``IAudioClient::IsFormatSupported(AUDCLNT_SHAREMODE_EXCLUSIVE, ...)``.
    """
    negotiated, _ = _negotiate_exclusive_format_with_hr(
        audio_client,
        sample_rate,
        bit_depth,
        channels,
        dop_mode=dop_mode,
    )
    return negotiated


# ---------------------------------------------------------------------------
# Endpoint enumeration & selection
# ---------------------------------------------------------------------------


def _probe_endpoint_formats(
    audio_client: Any,
    *,
    probe_exclusive_rates: bool,
) -> tuple[tuple[int, ...], int, bool]:
    """Read-only probe of supported exclusive rates and bit depth."""
    supported_rates: list[int] = []
    max_depth = 0
    supports_exclusive = False

    if probe_exclusive_rates:
        probe_candidates: tuple[tuple[int, int], ...] = (
            (32, 32),
            (24, 32),
            (24, 24),
            (16, 16),
        )
        exclusive_blocked = False
        for rate in STANDARD_AUDIOPHILE_RATES:
            if exclusive_blocked:
                break
            for valid_bits, container_bits in probe_candidates:
                wf = build_wave_format_extensible(
                    rate,
                    valid_bits,
                    2,
                    container_bits=container_bits,
                    is_float=False,
                )
                try:
                    res = audio_client.is_format_supported(AUDCLNT_SHAREMODE_EXCLUSIVE, wf)
                except Exception:  # noqa: BLE001
                    exclusive_blocked = True
                    break
                if _is_format_supported_ok(res):
                    supported_rates.append(rate)
                    supports_exclusive = True
                    if valid_bits > max_depth:
                        max_depth = valid_bits
                    break
                if not isinstance(res, bool) and isinstance(res, int):
                    code = hresult_to_uint(res)
                    if code in (
                        AUDCLNT_E_DEVICE_INVALIDATED,
                        AUDCLNT_E_RESOURCES_INVALIDATED,
                        AUDCLNT_E_EXCLUSIVE_MODE_NOT_ALLOWED,
                    ):
                        exclusive_blocked = True
                        break

    # Fall back to read-only GetMixFormat for baseline bit depth / sample rate
    # when exclusive probing was skipped or disallowed.
    if max_depth == 0 or not supported_rates:
        try:
            hr, mix_wf = audio_client.get_mix_format()
            if hresult_succeeded(hr) and mix_wf is not None:
                mix_bits = int(mix_wf.valid_bits or mix_wf.container_bits or 16)
                if max_depth == 0:
                    max_depth = mix_bits
                if not probe_exclusive_rates and mix_wf.sample_rate > 0:
                    supported_rates.append(int(mix_wf.sample_rate))
        except Exception:  # noqa: BLE001
            pass

    return (tuple(supported_rates), max_depth, supports_exclusive)


def _enumerate_on_mta_thread(
    backend: Any,
    *,
    probe_exclusive_rates: bool,
) -> list[HiFiAudioEndpoint]:
    hr_init, should_uninit = backend.co_initialize()
    if not hresult_succeeded(hr_init) and hresult_to_uint(hr_init) != RPC_E_CHANGED_MODE:
        logger.debug("wasapi: CoInitializeEx failed during enumeration (0x%08X)", hresult_to_uint(hr_init))
        return []

    endpoints: list[HiFiAudioEndpoint] = []
    enumerator = None
    collection = None
    try:
        enumerator = backend.create_device_enumerator()
        if enumerator is None:
            return []

        default_id = ""
        default_dev = enumerator.get_default_audio_endpoint(EDATAFLOW_RENDER, EROLE_MULTIMEDIA)
        if default_dev is None:
            default_dev = enumerator.get_default_audio_endpoint(EDATAFLOW_RENDER, EROLE_CONSOLE)
        if default_dev is not None:
            try:
                default_id = default_dev.get_id()
            finally:
                default_dev.release()

        collection = enumerator.enum_audio_endpoints(EDATAFLOW_RENDER, DEVICE_STATE_ACTIVE)
        if collection is None:
            return []

        count = collection.get_count()
        for idx in range(count):
            device = collection.item(idx)
            if device is None:
                continue
            try:
                dev_id = device.get_id()
                display_name = ""
                prop_store = device.open_property_store(STGM_READ)
                if prop_store is not None:
                    try:
                        display_name = prop_store.get_friendly_name()
                    finally:
                        prop_store.release()
                if not display_name:
                    display_name = "音频输出设备"

                rates: tuple[int, ...] = ()
                max_depth = 0
                supports_exclusive = False
                hr_act, audio_client = device.activate_audio_client()
                if hresult_succeeded(hr_act) and audio_client is not None:
                    try:
                        rates, max_depth, supports_exclusive = _probe_endpoint_formats(
                            audio_client,
                            probe_exclusive_rates=probe_exclusive_rates,
                        )
                    finally:
                        audio_client.release()
                else:
                    logger.debug(
                        "wasapi: activate failed for %s (0x%08X)",
                        redact_device_id(dev_id),
                        hresult_to_uint(hr_act),
                    )

                is_default = bool(default_id and dev_id == default_id)
                is_usb_dac = is_usb_dac_name(display_name)
                endpoints.append(
                    HiFiAudioEndpoint(
                        device_id=dev_id,
                        display_name=display_name,
                        is_default=is_default,
                        is_usb_dac=is_usb_dac,
                        native_sample_rates=rates,
                        max_bit_depth=max_depth,
                        supports_exclusive=supports_exclusive,
                    )
                )
            finally:
                device.release()

        logger.debug(
            "wasapi: enumerated %d active render endpoint(s) (exclusive_probe=%s)",
            len(endpoints),
            bool(probe_exclusive_rates),
        )
        return endpoints
    finally:
        if collection is not None:
            collection.release()
        if enumerator is not None:
            enumerator.release()
        if should_uninit:
            backend.co_uninitialize()


def enumerate_hifi_endpoints(
    *,
    probe_exclusive_rates: bool = True,
    backend: Any = None,
    timeout: float = 10.0,
) -> list[HiFiAudioEndpoint]:
    """Enumerate active Windows render endpoints on a dedicated MTA thread.

    Uses read-only ``IAudioClient::IsFormatSupported`` queries across standard
    audiophile sample rates ``44.1 kHz .. 384 kHz``. Safe to invoke from a Qt
    GUI STA thread and safe on non-Windows platforms (returns ``[]``).
    """
    active_backend = backend if backend is not None else Win32WasapiBackend()
    if not getattr(active_backend, "is_available", True):
        return []

    result_box: list[list[HiFiAudioEndpoint]] = []
    error_box: list[BaseException] = []

    def _worker() -> None:
        try:
            result_box.append(
                _enumerate_on_mta_thread(
                    active_backend,
                    probe_exclusive_rates=probe_exclusive_rates,
                )
            )
        except BaseException as exc:  # noqa: BLE001
            error_box.append(exc)

    thread = threading.Thread(target=_worker, name="cozone-wasapi-enum", daemon=True)
    thread.start()
    thread.join(timeout=max(0.5, float(timeout)))

    if thread.is_alive():
        logger.warning("wasapi: endpoint enumeration timed out after %.1fs", timeout)
        return []
    if error_box:
        logger.warning(
            "wasapi: endpoint enumeration failed (%s)",
            type(error_box[0]).__name__,
        )
        return []
    return result_box[0] if result_box else []


def select_preferred_hifi_endpoint(
    preferred_id: str = "",
    endpoints: list[HiFiAudioEndpoint] | None = None,
) -> HiFiAudioEndpoint | None:
    """Select the best HiFi endpoint by explicit preference or DAC capability.

    Selection order:
    1. Exact (or case-insensitive) match for ``preferred_id`` if provided.
    2. Exclusive-capable USB DAC (preferring OS default, then highest rate/bits).
    3. Any detected USB DAC.
    4. OS default endpoint (preferring exclusive-capable).
    5. Highest-capability exclusive endpoint.
    6. First available endpoint.
    """
    pool = endpoints if endpoints is not None else enumerate_hifi_endpoints(probe_exclusive_rates=True)
    if not pool:
        return None

    wanted = str(preferred_id or "").strip()
    if wanted:
        for ep in pool:
            if ep.device_id == wanted:
                return ep
        wanted_lower = wanted.lower()
        for ep in pool:
            if ep.device_id.lower() == wanted_lower:
                return ep

    def _score(ep: HiFiAudioEndpoint) -> tuple[int, int, int, int, int]:
        max_rate = max(ep.native_sample_rates) if ep.native_sample_rates else 0
        if ep.is_usb_dac and ep.supports_exclusive:
            tier = 5
        elif ep.is_usb_dac:
            tier = 4
        elif ep.is_default and ep.supports_exclusive:
            tier = 3
        elif ep.is_default:
            tier = 2
        elif ep.supports_exclusive:
            tier = 1
        else:
            tier = 0
        return (tier, int(ep.is_default), int(ep.supports_exclusive), max_rate, ep.max_bit_depth)

    return max(pool, key=_score)


# ---------------------------------------------------------------------------
# Thread-safe circular PCM ring buffer
# ---------------------------------------------------------------------------


class _PcmRingBuffer:
    """Bounded, lock-protected circular byte buffer for PCM/DoP streaming."""

    def __init__(self, capacity: int, *, frame_bytes: int = 1) -> None:
        if capacity <= 0:
            raise ValueError("Ring buffer capacity must be positive")
        self._frame_bytes = max(1, int(frame_bytes))
        self._buf = bytearray(capacity)
        self._capacity = capacity
        self._head = 0
        self._tail = 0
        self._size = 0
        self._closed = False
        self._cond = threading.Condition(threading.Lock())

    @property
    def capacity(self) -> int:
        return self._capacity

    @property
    def buffered_bytes(self) -> int:
        with self._cond:
            return self._size

    @property
    def free_bytes(self) -> int:
        with self._cond:
            return self._capacity - self._size

    def write(self, data: bytes | bytearray | memoryview, *, timeout: float = 0.0) -> int:
        view = memoryview(data)
        fb = self._frame_bytes
        total = (len(view) // fb) * fb
        if total <= 0:
            return 0
        deadline = time.monotonic() + timeout if timeout > 0 else 0.0
        with self._cond:
            avail = ((self._capacity - self._size) // fb) * fb
            while avail <= 0 and not self._closed:
                if timeout <= 0:
                    return 0
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return 0
                self._cond.wait(timeout=remaining)
                avail = ((self._capacity - self._size) // fb) * fb
            if self._closed:
                return 0
            to_write = min(total, avail)
            first = min(to_write, self._capacity - self._tail)
            self._buf[self._tail : self._tail + first] = view[:first]
            second = to_write - first
            if second > 0:
                self._buf[0:second] = view[first : first + second]
            self._tail = (self._tail + to_write) % self._capacity
            self._size += to_write
            self._cond.notify_all()
            return to_write

    def read_frames(self, max_frames: int, frame_bytes: int) -> bytes:
        if max_frames <= 0 or frame_bytes <= 0:
            return b""
        with self._cond:
            avail_frames = min(max_frames, self._size // frame_bytes)
            if avail_frames <= 0:
                return b""
            to_read = avail_frames * frame_bytes
            first = min(to_read, self._capacity - self._head)
            second = to_read - first
            if second == 0:
                out = bytes(self._buf[self._head : self._head + first])
            else:
                out = bytes(self._buf[self._head : self._head + first]) + bytes(self._buf[0:second])
            self._head = (self._head + to_read) % self._capacity
            self._size -= to_read
            self._cond.notify_all()
            return out

    def clear(self) -> int:
        with self._cond:
            dropped = self._size
            self._head = 0
            self._tail = 0
            self._size = 0
            self._cond.notify_all()
            return dropped

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()


# Balanced DSD idle pattern (MSB-first) used to mute a DoP stream without
# dropping the DoP markers (which would make the DAC fall back to loud PCM noise).
_DOP_MUTE_DSD_BYTE = 0x69
# Endpoint periods that may still hold audio after the last data period was submitted.
_HW_TAIL_PERIODS = 2


def _dop_mute_payload(payload: bytes, container_bytes: int) -> bytes:
    """Replace the 16 DSD bits of every DoP sample with DSD silence, keeping the markers."""
    cb = int(container_bytes)
    if cb not in (3, 4) or not payload:
        return payload
    out = bytearray(payload[: (len(payload) // cb) * cb])
    fill = bytes((_DOP_MUTE_DSD_BYTE,)) * (len(out) // cb)
    out[cb - 3 :: cb] = fill
    out[cb - 2 :: cb] = fill
    return bytes(out)


def _copy_pcm_to_buffer(target: Any, payload: bytes, total_bytes: int) -> None:
    """Copy ``payload`` into either a Win32 ``BYTE*`` address or a mutable mock buffer."""
    payload_len = len(payload)
    pad_len = max(0, total_bytes - payload_len)
    if isinstance(target, int):
        if not target:
            raise OSError("Null WASAPI render buffer pointer")
        if payload_len > 0:
            ctypes.memmove(target, payload, payload_len)
        if pad_len > 0:
            ctypes.memset(target + payload_len, 0, pad_len)
    elif isinstance(target, (bytearray, memoryview)):
        if payload_len > 0:
            target[:payload_len] = payload
        if pad_len > 0:
            target[payload_len : payload_len + pad_len] = b"\x00" * pad_len
    else:
        raise TypeError(f"Unsupported WASAPI render buffer target: {type(target).__name__}")


# ---------------------------------------------------------------------------
# WasapiExclusivePlayer
# ---------------------------------------------------------------------------


class WasapiExclusivePlayer:
    """Thread-safe ring-buffer PCM/DoP streaming renderer over WASAPI.

    Supports both real Win32 CoreAudio COM (via ``Win32WasapiBackend``) and
    injectable mock COM backends for deterministic unit testing.
    """

    def __init__(
        self,
        *,
        backend: Any = None,
        ring_buffer_ms: float = 800.0,
        buffer_duration_ms: float = 20.0,
    ) -> None:
        self._backend = backend if backend is not None else Win32WasapiBackend()
        self._ring_buffer_ms = max(40.0, float(ring_buffer_ms))
        self._buffer_duration_ms = max(5.0, float(buffer_duration_ms))

        self._state_lock = threading.RLock()
        self._ring: _PcmRingBuffer | None = None
        self._worker: threading.Thread | None = None
        self._stop_flag = False
        self._paused = False
        self._is_open = False

        self._sample_rate = 0
        self._bit_depth = 0
        self._container_bits = 0
        self._channels = 0
        self._frame_bytes = 0
        self._frames_rendered = 0
        self._negotiated: NegotiatedFormat | None = None
        self._dop_mode = False
        self._muted = False
        # Data periods possibly still playing in the endpoint buffer (see is_drained).
        self._tail_periods = 0

        self._control_event_handle = 0
        self._pending_cmds: list[tuple[str, threading.Event]] = []

        self._telemetry = WasapiSessionTelemetry(
            mode="qt_multimedia",
            active=False,
            bit_perfect=False,
            device_id="",
            device_label="",
            sample_rate=0,
            bit_depth=0,
            channels=0,
            buffer_ms=0.0,
            fallback_reason="",
        )

    @property
    def is_open(self) -> bool:
        with self._state_lock:
            return self._is_open

    @property
    def is_paused(self) -> bool:
        with self._state_lock:
            return self._paused

    @property
    def frame_bytes(self) -> int:
        with self._state_lock:
            return self._frame_bytes

    @property
    def negotiated_format(self) -> NegotiatedFormat | None:
        with self._state_lock:
            return self._negotiated

    @property
    def buffered_bytes(self) -> int:
        ring = self._ring
        return ring.buffered_bytes if ring is not None else 0

    @property
    def pending_frames(self) -> int:
        """Frames accepted by ``write_pcm_frames`` that have not been rendered yet."""
        with self._state_lock:
            ring = self._ring
            fb = self._frame_bytes
        if ring is None or fb <= 0:
            return 0
        return ring.buffered_bytes // fb

    @property
    def is_drained(self) -> bool:
        """True once the ring is empty and the endpoint has played out its last data period."""
        with self._state_lock:
            ring = self._ring
            tail = self._tail_periods
        return (ring is None or ring.buffered_bytes == 0) and tail <= 0

    @property
    def is_muted(self) -> bool:
        with self._state_lock:
            return self._muted

    def set_muted(self, muted: bool) -> None:
        """Mute output immediately, including frames already queued in the ring.

        PCM periods are submitted with ``AUDCLNT_BUFFERFLAGS_SILENT``; DoP periods keep
        their markers and carry DSD silence so the DAC stays locked in DSD mode.
        """
        with self._state_lock:
            self._muted = bool(muted)

    @property
    def ring_capacity_bytes(self) -> int:
        ring = self._ring
        return ring.capacity if ring is not None else 0

    def telemetry(self) -> WasapiSessionTelemetry:
        with self._state_lock:
            return self._telemetry

    def position_ms(self) -> int:
        with self._state_lock:
            if self._sample_rate <= 0:
                return 0
            return int((self._frames_rendered * 1000) // self._sample_rate)

    def _set_fallback_telemetry(
        self,
        *,
        device_id: str,
        device_label: str,
        sample_rate: int,
        bit_depth: int,
        channels: int,
        reason: str,
    ) -> None:
        with self._state_lock:
            self._telemetry = WasapiSessionTelemetry(
                mode="qt_multimedia",
                active=False,
                bit_perfect=False,
                device_id=device_id,
                device_label=device_label,
                sample_rate=sample_rate,
                bit_depth=bit_depth,
                channels=channels,
                buffer_ms=0.0,
                fallback_reason=reason,
            )

    def open(
        self,
        device_id: str = "",
        sample_rate: int = 44100,
        bit_depth: int = 24,
        channels: int = 2,
        exclusive: bool = True,
        dop_mode: bool = False,
    ) -> bool:
        """Open a WASAPI output session on a dedicated MTA render thread."""
        self.close()

        try:
            # Validate base format parameters up front.
            build_wave_format_extensible(sample_rate, bit_depth, channels)
        except ValueError as exc:
            self._set_fallback_telemetry(
                device_id=str(device_id or ""),
                device_label="",
                sample_rate=int(sample_rate or 0),
                bit_depth=int(bit_depth or 0),
                channels=int(channels or 0),
                reason=f"不支持的音频流参数：{exc}",
            )
            return False

        if dop_mode and not exclusive:
            self._set_fallback_telemetry(
                device_id=str(device_id or ""),
                device_label="",
                sample_rate=sample_rate,
                bit_depth=bit_depth,
                channels=channels,
                reason="DoP 传输仅支持 WASAPI 独占模式，已阻止共享混音输出以保护听力",
            )
            return False

        if not getattr(self._backend, "is_available", True):
            self._set_fallback_telemetry(
                device_id=str(device_id or ""),
                device_label="",
                sample_rate=sample_rate,
                bit_depth=bit_depth,
                channels=channels,
                reason="当前平台不支持 WASAPI，已回退到共享播放",
            )
            return False

        open_ready = threading.Event()
        open_outcome: dict[str, Any] = {"ok": False}

        with self._state_lock:
            self._stop_flag = False
            self._paused = False
            self._frames_rendered = 0
            self._tail_periods = 0
            self._pending_cmds.clear()

        worker = threading.Thread(
            target=self._render_thread_main,
            args=(
                str(device_id or "").strip(),
                int(sample_rate),
                int(bit_depth),
                int(channels),
                bool(exclusive),
                bool(dop_mode),
                open_ready,
                open_outcome,
            ),
            name="cozone-wasapi-render",
            daemon=True,
        )
        self._worker = worker
        worker.start()

        if not open_ready.wait(timeout=10.0):
            logger.warning("wasapi: open timed out for %s", redact_device_id(device_id))
            self._set_fallback_telemetry(
                device_id=str(device_id or ""),
                device_label="",
                sample_rate=sample_rate,
                bit_depth=bit_depth,
                channels=channels,
                reason="WASAPI 设备初始化超时，已回退到共享播放",
            )
            self.close()
            return False

        if not open_outcome.get("ok"):
            worker.join(timeout=2.0)
            self._worker = None
            return False

        return True

    def _enqueue_command(self, name: str, *, wait_timeout: float = 2.0) -> None:
        done = threading.Event()
        with self._state_lock:
            if not self._is_open or self._worker is None or not self._worker.is_alive():
                return
            self._pending_cmds.append((name, done))
            ctrl = self._control_event_handle
        if ctrl:
            self._backend.signal_event(ctrl)
        done.wait(timeout=wait_timeout)

    def write_pcm_frames(self, data: bytes | bytearray | memoryview, *, timeout: float = 0.0) -> int:
        """Write raw PCM/DoP frame bytes into the render ring buffer.

        Returns the number of bytes accepted into the ring buffer.
        """
        with self._state_lock:
            if not self._is_open or self._stop_flag or self._ring is None:
                return 0
            ring = self._ring
        return ring.write(data, timeout=timeout)

    def pause(self) -> None:
        """Pause hardware DMA playback while retaining buffered frames."""
        with self._state_lock:
            if not self._is_open or self._paused:
                return
        self._enqueue_command("pause")

    def resume(self) -> None:
        """Resume a paused WASAPI session."""
        with self._state_lock:
            if not self._is_open or not self._paused:
                return
        self._enqueue_command("resume")

    def flush(self) -> None:
        """Discard queued PCM frames and reset the hardware endpoint buffer (e.g. on seek)."""
        with self._state_lock:
            ring = self._ring
            if ring is not None:
                ring.clear()
            self._frames_rendered = 0
            self._tail_periods = 0
            is_open = self._is_open
        if is_open:
            self._enqueue_command("flush")

    def stop(self) -> None:
        """Stop playback, clear queued audio, and tear down the active session."""
        self.close()

    def close(self) -> None:
        """Stop the render thread and release all COM objects and Win32 handles."""
        with self._state_lock:
            self._stop_flag = True
            ring = self._ring
            worker = self._worker
            ctrl = self._control_event_handle
        if ring is not None:
            ring.clear()
            ring.close()
        if ctrl:
            self._backend.signal_event(ctrl)
        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout=5.0)
        with self._state_lock:
            self._worker = None
            self._ring = None
            self._is_open = False
            self._paused = False
            self._frames_rendered = 0
            self._negotiated = None
            self._control_event_handle = 0
            for _, ev in self._pending_cmds:
                ev.set()
            self._pending_cmds.clear()
            prev = self._telemetry
            if prev.active:
                self._telemetry = WasapiSessionTelemetry(
                    mode=prev.mode,
                    active=False,
                    bit_perfect=False,
                    device_id=prev.device_id,
                    device_label=prev.device_label,
                    sample_rate=prev.sample_rate,
                    bit_depth=prev.bit_depth,
                    channels=prev.channels,
                    buffer_ms=prev.buffer_ms,
                    fallback_reason=prev.fallback_reason,
                )

    def __enter__(self) -> WasapiExclusivePlayer:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:  # noqa: BLE001
            pass

    # -- Render worker thread -----------------------------------------------

    def _resolve_device(
        self,
        enumerator: Any,
        requested_id: str,
    ) -> tuple[Any, str, str]:
        device = None
        if requested_id:
            device = enumerator.get_device(requested_id)
        if device is None:
            device = enumerator.get_default_audio_endpoint(EDATAFLOW_RENDER, EROLE_MULTIMEDIA)
        if device is None:
            device = enumerator.get_default_audio_endpoint(EDATAFLOW_RENDER, EROLE_CONSOLE)
        if device is None:
            return (None, requested_id, "")

        resolved_id = device.get_id() or requested_id
        display_name = ""
        prop_store = device.open_property_store(STGM_READ)
        if prop_store is not None:
            try:
                display_name = prop_store.get_friendly_name()
            finally:
                prop_store.release()
        return (device, resolved_id, display_name)

    def _initialize_exclusive_client(
        self,
        device: Any,
        audio_client: Any,
        negotiated: NegotiatedFormat,
    ) -> tuple[int, Any]:
        hr_per, default_period, min_period = audio_client.get_device_period()
        if not hresult_succeeded(hr_per) or default_period <= 0:
            default_period = int(self._buffer_duration_ms * _HNS_PER_MS)
        desired_hns = max(default_period, min_period or 0)
        requested_hns = int(self._buffer_duration_ms * _HNS_PER_MS)
        if requested_hns > desired_hns:
            # Round up to a whole multiple of default_period for hardware alignment.
            mult = max(1, (requested_hns + default_period - 1) // default_period)
            desired_hns = default_period * mult

        hr = audio_client.initialize(
            AUDCLNT_SHAREMODE_EXCLUSIVE,
            AUDCLNT_STREAMFLAGS_EVENTCALLBACK,
            desired_hns,
            desired_hns,
            negotiated.wave_format,
        )
        if hresult_to_uint(hr) == AUDCLNT_E_BUFFER_SIZE_NOT_ALIGNED:
            hr_sz, aligned_frames = audio_client.get_buffer_size()
            if hresult_succeeded(hr_sz) and aligned_frames > 0:
                aligned_hns = int((_HNS_PER_SECOND * aligned_frames / negotiated.sample_rate) + 0.5)
                audio_client.release()
                hr_act, fresh_client = device.activate_audio_client()
                if not hresult_succeeded(hr_act) or fresh_client is None:
                    return (hresult_to_uint(hr_act), None)
                audio_client = fresh_client
                hr = audio_client.initialize(
                    AUDCLNT_SHAREMODE_EXCLUSIVE,
                    AUDCLNT_STREAMFLAGS_EVENTCALLBACK,
                    aligned_hns,
                    aligned_hns,
                    negotiated.wave_format,
                )
        return (hresult_to_uint(hr), audio_client)

    def _initialize_shared_client(
        self,
        audio_client: Any,
        sample_rate: int,
        bit_depth: int,
        channels: int,
    ) -> tuple[int, NegotiatedFormat | None]:
        wf = build_wave_format_extensible(
            sample_rate,
            bit_depth,
            channels,
            container_bits=32 if bit_depth == 24 else bit_depth,
            is_float=False,
        )
        hr_sup = audio_client.is_format_supported(AUDCLNT_SHAREMODE_SHARED, wf)
        flags = AUDCLNT_STREAMFLAGS_EVENTCALLBACK
        if not _is_format_supported_ok(hr_sup):
            flags |= AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM | AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY
        duration_hns = int(self._buffer_duration_ms * _HNS_PER_MS)
        hr = audio_client.initialize(
            AUDCLNT_SHAREMODE_SHARED,
            flags,
            duration_hns,
            0,
            wf,
        )
        if not hresult_succeeded(hr):
            return (hresult_to_uint(hr), None)
        return (
            S_OK,
            NegotiatedFormat(
                wave_format=wf,
                sample_rate=sample_rate,
                bit_depth=wf.valid_bits,
                container_bits=wf.container_bits,
                channels=channels,
                is_float=wf.is_float,
                format_label=f"{wf.valid_bits}-in-{wf.container_bits} Shared",
            ),
        )

    def _render_thread_main(
        self,
        requested_id: str,
        sample_rate: int,
        bit_depth: int,
        channels: int,
        exclusive: bool,
        dop_mode: bool,
        open_ready: threading.Event,
        open_outcome: dict[str, Any],
    ) -> None:
        hr_com, should_uninit = self._backend.co_initialize()
        if not hresult_succeeded(hr_com) and hresult_to_uint(hr_com) != RPC_E_CHANGED_MODE:
            self._set_fallback_telemetry(
                device_id=requested_id,
                device_label="",
                sample_rate=sample_rate,
                bit_depth=bit_depth,
                channels=channels,
                reason=f"COM 初始化失败 (0x{hresult_to_uint(hr_com):08X})",
            )
            open_ready.set()
            return

        enumerator = None
        device = None
        audio_client = None
        render_client = None
        audio_event = 0
        control_event = 0
        mmcss_handle = 0
        resolved_id = requested_id
        device_label = ""
        opened_signaled = False

        def _fail_open(reason: str, hr_code: int = 0) -> None:
            nonlocal opened_signaled
            logger.info(
                "wasapi: open fallback for %s (exclusive=%s rate=%d bits=%d hr=0x%08X)",
                redact_device_id(resolved_id),
                exclusive,
                sample_rate,
                bit_depth,
                hresult_to_uint(hr_code),
            )
            self._set_fallback_telemetry(
                device_id=resolved_id,
                device_label=device_label,
                sample_rate=sample_rate,
                bit_depth=bit_depth,
                channels=channels,
                reason=reason,
            )
            open_outcome["ok"] = False
            opened_signaled = True
            open_ready.set()

        try:
            enumerator = self._backend.create_device_enumerator()
            if enumerator is None:
                _fail_open("无法创建 Windows 音频设备枚举器", E_FAIL)
                return

            device, resolved_id, device_label = self._resolve_device(enumerator, requested_id)
            if device is None:
                _fail_open(explain_wasapi_hresult(E_NOTFOUND), E_NOTFOUND)
                return

            hr_act, audio_client = device.activate_audio_client()
            if not hresult_succeeded(hr_act) or audio_client is None:
                _fail_open(explain_wasapi_hresult(hr_act), hr_act)
                return

            negotiated: NegotiatedFormat | None = None
            if exclusive:
                negotiated, hr_neg = _negotiate_exclusive_format_with_hr(
                    audio_client,
                    sample_rate,
                    bit_depth,
                    channels,
                    dop_mode=dop_mode,
                )
                if negotiated is None:
                    _fail_open(explain_wasapi_hresult(hr_neg), hr_neg)
                    return
                hr_init, audio_client = self._initialize_exclusive_client(
                    device,
                    audio_client,
                    negotiated,
                )
                if not hresult_succeeded(hr_init) or audio_client is None:
                    _fail_open(explain_wasapi_hresult(hr_init), hr_init)
                    return
            else:
                hr_init, negotiated = self._initialize_shared_client(
                    audio_client,
                    sample_rate,
                    bit_depth,
                    channels,
                )
                if not hresult_succeeded(hr_init) or negotiated is None:
                    _fail_open(explain_wasapi_hresult(hr_init), hr_init)
                    return

            audio_event = self._backend.create_event()
            control_event = self._backend.create_event()
            if not audio_event or not control_event:
                _fail_open("无法创建 WASAPI 事件同步句柄", E_FAIL)
                return

            hr_ev = audio_client.set_event_handle(audio_event)
            if not hresult_succeeded(hr_ev):
                _fail_open(explain_wasapi_hresult(hr_ev), hr_ev)
                return

            hr_sz, buffer_frames = audio_client.get_buffer_size()
            if not hresult_succeeded(hr_sz) or buffer_frames <= 0:
                _fail_open(explain_wasapi_hresult(hr_sz), hr_sz)
                return

            hr_rc, render_client = audio_client.get_render_client()
            if not hresult_succeeded(hr_rc) or render_client is None:
                _fail_open(explain_wasapi_hresult(hr_rc), hr_rc)
                return

            # Pre-fill the initial endpoint buffer with digital silence before
            # Start() so real DAC hardware never receives uninitialized memory.
            hr_gb, init_buf = render_client.get_buffer(buffer_frames)
            if not hresult_succeeded(hr_gb):
                _fail_open(explain_wasapi_hresult(hr_gb), hr_gb)
                return
            if init_buf:
                _copy_pcm_to_buffer(
                    init_buf,
                    b"",
                    buffer_frames * negotiated.wave_format.block_align,
                )
            hr_rb = render_client.release_buffer(buffer_frames, AUDCLNT_BUFFERFLAGS_SILENT)
            if not hresult_succeeded(hr_rb):
                _fail_open(explain_wasapi_hresult(hr_rb), hr_rb)
                return

            frame_bytes = negotiated.wave_format.block_align
            ring_frames = max(
                buffer_frames * 4,
                int((sample_rate * self._ring_buffer_ms) / 1000.0),
            )
            ring = _PcmRingBuffer(ring_frames * frame_bytes, frame_bytes=frame_bytes)
            buffer_ms = round((buffer_frames * 1000.0) / float(sample_rate), 2)

            hr_start = audio_client.start()
            if not hresult_succeeded(hr_start):
                _fail_open(explain_wasapi_hresult(hr_start), hr_start)
                return

            mmcss_handle = self._backend.enter_pro_audio_mmcss()

            with self._state_lock:
                self._ring = ring
                self._sample_rate = sample_rate
                self._bit_depth = negotiated.bit_depth
                self._container_bits = negotiated.container_bits
                self._channels = channels
                self._frame_bytes = frame_bytes
                self._negotiated = negotiated
                self._dop_mode = bool(dop_mode)
                self._control_event_handle = control_event
                self._is_open = True
                self._paused = False
                self._frames_rendered = 0
                self._telemetry = WasapiSessionTelemetry(
                    mode="wasapi_exclusive" if exclusive else "wasapi_shared_hifi",
                    active=True,
                    bit_perfect=bool(exclusive),
                    device_id=resolved_id,
                    device_label=device_label,
                    sample_rate=sample_rate,
                    bit_depth=negotiated.bit_depth,
                    channels=channels,
                    buffer_ms=buffer_ms,
                    fallback_reason="",
                )

            logger.info(
                "wasapi: opened %s mode=%s rate=%d bits=%d/%d ch=%d buf=%.2fms dop=%s",
                redact_device_id(resolved_id),
                "exclusive" if exclusive else "shared_hifi",
                sample_rate,
                negotiated.bit_depth,
                negotiated.container_bits,
                channels,
                buffer_ms,
                bool(dop_mode),
            )
            open_outcome["ok"] = True
            opened_signaled = True
            open_ready.set()

            # Main event-driven render loop
            self._run_render_loop(
                audio_client=audio_client,
                render_client=render_client,
                ring=ring,
                buffer_frames=buffer_frames,
                frame_bytes=frame_bytes,
                exclusive=exclusive,
                control_event=control_event,
                audio_event=audio_event,
                resolved_id=resolved_id,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "wasapi: unexpected worker error on %s (%s)",
                redact_device_id(resolved_id),
                type(exc).__name__,
            )
            if not opened_signaled:
                _fail_open(f"WASAPI 音频线程异常 ({type(exc).__name__})", E_FAIL)
        finally:
            if not opened_signaled:
                open_ready.set()
            if mmcss_handle:
                self._backend.leave_pro_audio_mmcss(mmcss_handle)
            if audio_client is not None:
                try:
                    audio_client.stop()
                except Exception:  # noqa: BLE001
                    pass
            if render_client is not None:
                render_client.release()
            if audio_client is not None:
                audio_client.release()
            if device is not None:
                device.release()
            if enumerator is not None:
                enumerator.release()
            if audio_event:
                self._backend.close_event(audio_event)
            if control_event:
                self._backend.close_event(control_event)
            if should_uninit:
                self._backend.co_uninitialize()

    def _handle_control_commands(self, audio_client: Any) -> bool:
        """Process queued pause/resume/flush commands on the render thread.

        Returns False if the device became invalidated and the loop must exit.
        """
        with self._state_lock:
            cmds = list(self._pending_cmds)
            self._pending_cmds.clear()

        for name, done in cmds:
            try:
                if name == "pause":
                    hr = audio_client.stop()
                    if hresult_to_uint(hr) in (
                        AUDCLNT_E_DEVICE_INVALIDATED,
                        AUDCLNT_E_RESOURCES_INVALIDATED,
                    ):
                        return False
                    with self._state_lock:
                        self._paused = True
                elif name == "resume":
                    hr = audio_client.start()
                    if hresult_to_uint(hr) in (
                        AUDCLNT_E_DEVICE_INVALIDATED,
                        AUDCLNT_E_RESOURCES_INVALIDATED,
                    ):
                        return False
                    with self._state_lock:
                        self._paused = False
                elif name == "flush":
                    with self._state_lock:
                        was_paused = self._paused
                        ring = self._ring
                        if ring is not None:
                            ring.clear()
                        self._frames_rendered = 0
                        self._tail_periods = 0
                    audio_client.stop()
                    hr_reset = audio_client.reset()
                    if hresult_to_uint(hr_reset) in (
                        AUDCLNT_E_DEVICE_INVALIDATED,
                        AUDCLNT_E_RESOURCES_INVALIDATED,
                    ):
                        return False
                    if not was_paused:
                        hr_start = audio_client.start()
                        if hresult_to_uint(hr_start) in (
                            AUDCLNT_E_DEVICE_INVALIDATED,
                            AUDCLNT_E_RESOURCES_INVALIDATED,
                        ):
                            return False
            finally:
                done.set()
        return True

    def _run_render_loop(
        self,
        *,
        audio_client: Any,
        render_client: Any,
        ring: _PcmRingBuffer,
        buffer_frames: int,
        frame_bytes: int,
        exclusive: bool,
        control_event: int,
        audio_event: int,
        resolved_id: str,
    ) -> None:
        while True:
            with self._state_lock:
                if self._stop_flag:
                    return
                paused = self._paused

            wait_result = self._backend.wait_for_events(control_event, audio_event, 50)

            if not self._handle_control_commands(audio_client):
                self._mark_device_invalidated(resolved_id, AUDCLNT_E_DEVICE_INVALIDATED)
                return

            with self._state_lock:
                if self._stop_flag:
                    return
                paused = self._paused

            if paused:
                continue

            if wait_result != "audio":
                if exclusive:
                    continue
                # In shared mode, a timeout can still service available frames.

            if exclusive:
                frames_to_write = buffer_frames
            else:
                hr_pad, padding = audio_client.get_current_padding()
                code_pad = hresult_to_uint(hr_pad)
                if code_pad in (AUDCLNT_E_DEVICE_INVALIDATED, AUDCLNT_E_RESOURCES_INVALIDATED):
                    self._mark_device_invalidated(resolved_id, code_pad)
                    return
                if not hresult_succeeded(code_pad):
                    continue
                frames_to_write = max(0, buffer_frames - padding)
                if frames_to_write == 0:
                    continue

            hr_gb, buf_target = render_client.get_buffer(frames_to_write)
            code_gb = hresult_to_uint(hr_gb)
            if code_gb in (AUDCLNT_E_DEVICE_INVALIDATED, AUDCLNT_E_RESOURCES_INVALIDATED):
                self._mark_device_invalidated(resolved_id, code_gb)
                return
            if not hresult_succeeded(code_gb):
                continue

            payload = ring.read_frames(frames_to_write, frame_bytes)
            got_frames = len(payload) // frame_bytes
            with self._state_lock:
                muted = self._muted
                dop_mode = self._dop_mode
                container_bytes = self._container_bits // 8
            if got_frames == 0:
                hr_rb = render_client.release_buffer(frames_to_write, AUDCLNT_BUFFERFLAGS_SILENT)
            elif muted and not dop_mode:
                # Queued frames are consumed (timing preserved) but rendered as silence.
                if buf_target:
                    _copy_pcm_to_buffer(buf_target, b"", frames_to_write * frame_bytes)
                hr_rb = render_client.release_buffer(frames_to_write, AUDCLNT_BUFFERFLAGS_SILENT)
            else:
                if muted:
                    payload = _dop_mute_payload(payload, container_bytes)
                _copy_pcm_to_buffer(buf_target, payload, frames_to_write * frame_bytes)
                hr_rb = render_client.release_buffer(frames_to_write, 0)

            code_rb = hresult_to_uint(hr_rb)
            if code_rb in (AUDCLNT_E_DEVICE_INVALIDATED, AUDCLNT_E_RESOURCES_INVALIDATED):
                self._mark_device_invalidated(resolved_id, code_rb)
                return
            if hresult_succeeded(code_rb):
                with self._state_lock:
                    if got_frames > 0:
                        self._frames_rendered += got_frames
                        self._tail_periods = _HW_TAIL_PERIODS
                    elif self._tail_periods > 0:
                        self._tail_periods -= 1

    def _mark_device_invalidated(self, resolved_id: str, hr_code: int) -> None:
        logger.warning(
            "wasapi: device invalidated on %s (0x%08X)",
            redact_device_id(resolved_id),
            hresult_to_uint(hr_code),
        )
        reason = explain_wasapi_hresult(hr_code)
        with self._state_lock:
            self._is_open = False
            self._stop_flag = True
            prev = self._telemetry
            self._telemetry = WasapiSessionTelemetry(
                mode="qt_multimedia",
                active=False,
                bit_perfect=False,
                device_id=prev.device_id,
                device_label=prev.device_label,
                sample_rate=prev.sample_rate,
                bit_depth=prev.bit_depth,
                channels=prev.channels,
                buffer_ms=prev.buffer_ms,
                fallback_reason=reason,
            )


__all__ = [
    "AUDCLNT_BUFFERFLAGS_DATA_DISCONTINUITY",
    "AUDCLNT_BUFFERFLAGS_SILENT",
    "AUDCLNT_E_ALREADY_INITIALIZED",
    "AUDCLNT_E_BUFFER_SIZE_NOT_ALIGNED",
    "AUDCLNT_E_DEVICE_INVALIDATED",
    "AUDCLNT_E_DEVICE_IN_USE",
    "AUDCLNT_E_EXCLUSIVE_MODE_NOT_ALLOWED",
    "AUDCLNT_E_INVALID_DEVICE_PERIOD",
    "AUDCLNT_E_NOT_INITIALIZED",
    "AUDCLNT_E_RESOURCES_INVALIDATED",
    "AUDCLNT_E_SERVICE_NOT_RUNNING",
    "AUDCLNT_E_UNSUPPORTED_FORMAT",
    "AUDCLNT_SHAREMODE_EXCLUSIVE",
    "AUDCLNT_SHAREMODE_SHARED",
    "AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM",
    "AUDCLNT_STREAMFLAGS_EVENTCALLBACK",
    "AUDCLNT_STREAMFLAGS_NOPERSIST",
    "AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY",
    "CLSID_MMDeviceEnumerator",
    "COINIT_APARTMENTTHREADED",
    "COINIT_MULTITHREADED",
    "DEVICE_STATE_ACTIVE",
    "EDATAFLOW_ALL",
    "EDATAFLOW_CAPTURE",
    "EDATAFLOW_RENDER",
    "EROLE_COMMUNICATIONS",
    "EROLE_CONSOLE",
    "EROLE_MULTIMEDIA",
    "GUID",
    "HiFiAudioEndpoint",
    "IAudioClient",
    "IAudioRenderClient",
    "IID_IAudioClient",
    "IID_IAudioRenderClient",
    "IID_IMMDevice",
    "IID_IMMDeviceCollection",
    "IID_IMMDeviceEnumerator",
    "IID_IPropertyStore",
    "IMMDevice",
    "IMMDeviceCollection",
    "IMMDeviceEnumerator",
    "IPropertyStore",
    "KSDATAFORMAT_SUBTYPE_IEEE_FLOAT",
    "KSDATAFORMAT_SUBTYPE_PCM",
    "NegotiatedFormat",
    "PKEY_DeviceInterface_FriendlyName",
    "PKEY_Device_DeviceDesc",
    "PKEY_Device_FriendlyName",
    "PROPERTYKEY",
    "PROPVARIANT",
    "S_FALSE",
    "S_OK",
    "STANDARD_AUDIOPHILE_RATES",
    "USB_DAC_KEYWORDS",
    "VALID_WASAPI_MODES",
    "WAVEFORMATEX",
    "WAVEFORMATEXTENSIBLE",
    "WAVE_FORMAT_EXTENSIBLE",
    "WAVE_FORMAT_IEEE_FLOAT",
    "WAVE_FORMAT_PCM",
    "WasapiExclusivePlayer",
    "WasapiSessionTelemetry",
    "Win32WasapiBackend",
    "build_wave_format_extensible",
    "enumerate_hifi_endpoints",
    "explain_wasapi_hresult",
    "hresult_succeeded",
    "hresult_to_uint",
    "is_usb_dac_name",
    "negotiate_exclusive_format",
    "redact_device_id",
    "select_preferred_hifi_endpoint",
]
