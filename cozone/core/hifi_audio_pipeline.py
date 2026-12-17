"""64-bit lossless FFmpeg decode, gapless playback, and WASAPI/Shared-HiFi pipeline.

Decodes lossless and archival audio formats (FLAC, WAV, ALAC, APE, WV, TTA, TAK,
AIFF, DSF, DFF, MP3, AAC) via the bundled FFmpeg binary (always with
``CREATE_NO_WINDOW`` on Windows) into ``pcm_s32le`` or ``pcm_f32le`` streams:

- Bit-Perfect zero-filter passthrough when no DSP filter chain or resampling is
  active and digital unity volume (0 dB) is engaged.
- 64-bit double-precision (``dblp``) internal filter graph whenever PEQ/crossfeed
  DSP or high-precision resampling is requested.
- Sample-accurate CUE ``[start_ms, end_ms]`` slicing enforced to exact frame counts.
- True gapless transitions: pre-spawns and buffers the next track's initial PCM
  frames so matching sample-rate tracks stream continuously into the already-open
  sink without closing or reopening hardware endpoints.
- Runtime lazy integration with ``cozone.core.hifi_wasapi_engine`` (WASAPI Exclusive)
  and ``cozone.core.hifi_dop_packer`` (native DoP 1.1 DSD), falling back gracefully
  to Shared-HiFi (``QAudioSink`` or an injected ``sink_factory``).

Privacy contract: personal audio device labels (``device_label`` / ``description()``)
are returned only in in-memory telemetry for UI display and are NEVER written to logs.
"""
from __future__ import annotations

import array
import atexit
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
import inspect
import logging
import math
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Iterator

from PySide6.QtCore import QCoreApplication, QObject, Qt, QThread, QTimer, Signal

try:
    from shiboken6 import isValid as _shiboken_is_valid
except Exception:  # noqa: BLE001
    _shiboken_is_valid = None

logger = logging.getLogger(__name__)

_WIN32_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

SUPPORTED_HIFI_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".flac",
        ".wav",
        ".alac",
        ".m4a",
        ".ape",
        ".wv",
        ".tta",
        ".tak",
        ".aiff",
        ".aif",
        ".dsf",
        ".dff",
        ".mp3",
        ".aac",
        ".ogg",
        ".opus",
    }
)
DSD_EXTENSIONS: frozenset[str] = frozenset({".dsf", ".dff"})
VALID_SAMPLE_FORMATS: tuple[str, ...] = ("pcm_s32le", "pcm_f32le")
_CHUNK_FRAMES_DEFAULT = 4096
_PREWARM_TARGET_MS = 250
_POSITION_EMIT_STEP_MS = 25
_UNITY_EPSILON = 1e-6
# Give up waiting for the device to play out its queue after this long without progress.
_EOF_DRAIN_STALL_TIMEOUT_S = 2.0

_PROC_REGISTRY_LOCK = threading.Lock()
_LIVE_FFMPEG_PROCS: set[subprocess.Popen[bytes]] = set()


def _is_qt_alive(obj: Any) -> bool:
    if obj is None:
        return False
    if isinstance(obj, QObject) and _shiboken_is_valid is not None:
        try:
            return bool(_shiboken_is_valid(obj))
        except Exception:  # noqa: BLE001
            return False
    return True


def _register_proc(proc: subprocess.Popen[bytes]) -> None:
    with _PROC_REGISTRY_LOCK:
        _LIVE_FFMPEG_PROCS.add(proc)


def _unregister_proc(proc: subprocess.Popen[bytes] | None) -> None:
    if proc is None:
        return
    with _PROC_REGISTRY_LOCK:
        _LIVE_FFMPEG_PROCS.discard(proc)


def _terminate_proc(proc: subprocess.Popen[bytes] | None) -> None:
    if proc is None:
        return
    _unregister_proc(proc)
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=0.4)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    pass
    except Exception:  # noqa: BLE001
        pass
    for stream in (proc.stdout, proc.stderr, proc.stdin):
        if stream is not None:
            try:
                stream.close()
            except Exception:  # noqa: BLE001
                pass


def active_ffmpeg_process_count() -> int:
    """Return the count of still-running FFmpeg child processes tracked by this module."""
    stale: list[subprocess.Popen[bytes]] = []
    alive = 0
    with _PROC_REGISTRY_LOCK:
        for proc in _LIVE_FFMPEG_PROCS:
            if proc.poll() is None:
                alive += 1
            else:
                stale.append(proc)
        for proc in stale:
            _LIVE_FFMPEG_PROCS.discard(proc)
    return alive


def _cleanup_all_pipeline_procs() -> None:
    with _PROC_REGISTRY_LOCK:
        procs = list(_LIVE_FFMPEG_PROCS)
        _LIVE_FFMPEG_PROCS.clear()
    for proc in procs:
        _terminate_proc(proc)


atexit.register(_cleanup_all_pipeline_procs)


def resolve_bundled_ffmpeg(explicit_exe: str | None = None) -> str:
    """Resolve bundled FFmpeg executable without triggering network downloads."""
    if explicit_exe:
        p = Path(explicit_exe)
        if p.is_file():
            return str(p)
    try:
        import imageio_ffmpeg

        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and Path(exe).is_file():
            return str(exe)
    except Exception:  # noqa: BLE001
        pass
    try:
        from cozone.core.live_ffmpeg_bridge import resolve_ffmpeg_exe

        exe = resolve_ffmpeg_exe()
        if exe and Path(exe).is_file():
            return str(exe)
    except Exception:  # noqa: BLE001
        pass
    found = shutil.which("ffmpeg")
    if found and "\\windowsapps\\" not in found.lower():
        return found
    return ""


@dataclass
class HiFiTrackSource:
    """Audio track descriptor for local lossless files, CUE slices, DSD, or HTTP streams."""

    source_uri: str
    sample_rate: int = 44100
    bit_depth: int = 24
    channels: int = 2
    duration_ms: int = 0
    start_ms: int = 0
    end_ms: int = 0
    is_dsd: bool = False
    http_headers: dict[str, str] | None = None
    track_id: str = ""


@dataclass
class HiFiPipelineConfig:
    """Playback transport, device preference, DoP, unity gain, and DSP settings."""

    transport_mode: str = "wasapi_exclusive"
    preferred_device_id: str = ""
    dop_enabled: bool = True
    unity_volume_0db: bool = False
    filter_chain: str = ""
    target_sample_rate: int = 0


@dataclass
class HiFiPipelineTelemetry:
    """Live signal-path telemetry snapshot for the audiophile UI."""

    transport_mode: str
    bit_perfect: bool
    device_label: str
    source_sample_rate: int
    output_sample_rate: int
    bit_depth: int
    channels: int
    dsp_active: bool
    dop_active: bool
    gapless_ready: bool
    fallback_reason: str = ""
    active: bool = False


def _is_http_uri(uri: str) -> bool:
    low = (uri or "").strip().lower()
    return low.startswith("http://") or low.startswith("https://")


def _normalize_source_uri(uri: str) -> str:
    text = (uri or "").strip()
    if text.lower().startswith("file:///"):
        raw = text[8:]
        if os.name != "nt" and not raw.startswith("/"):
            raw = "/" + raw
        return raw
    return text


def _is_dsd_source(source: HiFiTrackSource) -> bool:
    if source.is_dsd:
        return True
    uri = _normalize_source_uri(source.source_uri).lower()
    base = uri.split("?", 1)[0]
    return Path(base).suffix in DSD_EXTENSIONS


_FFMPEG_AUDIO_STREAM_RE = re.compile(
    r"Audio:.*?,\s*(\d{4,7})\s*Hz\s*,\s*([^,\r\n]+)",
    re.IGNORECASE,
)


def _probe_local_header_ffmpeg(path: Path, ffmpeg_exe: str = "") -> tuple[int, int, int, int] | None:
    """Fast local audio header probe via bundled FFmpeg stderr for non-WAV/FLAC formats."""
    exe = ffmpeg_exe or resolve_bundled_ffmpeg()
    if not exe:
        return None
    creationflags = _WIN32_CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        proc = subprocess.run(
            [exe, "-hide_banner", "-nostdin", "-i", str(path)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=1.5,
            creationflags=creationflags,
            check=False,
        )
        stderr_txt = (proc.stderr or b"").decode("utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        return None
    m = _FFMPEG_AUDIO_STREAM_RE.search(stderr_txt)
    if not m:
        return None
    sr = int(m.group(1))
    ch_tok = m.group(2).strip().lower()
    if "mono" in ch_tok or ch_tok == "1 channels":
        ch = 1
    elif "stereo" in ch_tok or ch_tok == "2 channels":
        ch = 2
    else:
        m_ch = re.search(r"(\d+)\s*channels?", ch_tok)
        ch = max(1, min(8, int(m_ch.group(1)))) if m_ch else 2
    bps = 24 if any(tok in stderr_txt.lower() for tok in ("s24", "s32", "flt", "dbl")) else 16
    dur_ms = 0
    m_dur = re.search(r"Duration:\s*(\d+):(\d+):(\d+)(?:\.(\d+))?", stderr_txt)
    if m_dur:
        hh, mm, ss = int(m_dur.group(1)), int(m_dur.group(2)), int(m_dur.group(3))
        frac = m_dur.group(4) or "0"
        ms_part = int(round(float(f"0.{frac}") * 1000.0))
        dur_ms = ((hh * 3600) + (mm * 60) + ss) * 1000 + ms_part
    return (sr, bps, ch, dur_ms) if sr >= 8000 else None


def _probe_local_header(uri: str, *, ffmpeg_exe: str = "") -> tuple[int, int, int, int] | None:
    """Fast pure-Python header probe for local WAV/FLAC files, with FFmpeg fallback for others.

    Returns ``(sample_rate, bit_depth, channels, duration_ms)`` or ``None``.
    """
    if _is_http_uri(uri):
        return None
    path = Path(_normalize_source_uri(uri))
    try:
        if not path.is_file():
            return None
        with path.open("rb") as fh:
            head = fh.read(12)
            if len(head) < 12:
                return None
            # FLAC: fLaC + STREAMINFO metadata block (type 0, 34 bytes)
            if head[:4] == b"fLaC":
                fh.seek(4)
                block_hdr = fh.read(4)
                if len(block_hdr) < 4:
                    return None
                block_type = block_hdr[0] & 0x7F
                block_len = (block_hdr[1] << 16) | (block_hdr[2] << 8) | block_hdr[3]
                if block_type == 0 and block_len >= 34:
                    info = fh.read(34)
                    if len(info) >= 18:
                        packed = int.from_bytes(info[10:18], "big")
                        sr = (packed >> 44) & 0xFFFFF
                        ch = ((packed >> 41) & 0x7) + 1
                        bps = ((packed >> 36) & 0x1F) + 1
                        total_samples = packed & 0xFFFFFFFFF
                        if sr > 0:
                            dur_ms = int(round(total_samples * 1000.0 / sr)) if total_samples > 0 else 0
                            return (sr, bps, ch, dur_ms)
                return None

            # WAV: RIFF .... WAVE
            if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
                fh.seek(12)
                sr = 0
                bps = 0
                ch = 0
                block_align = 0
                data_size = 0
                for _ in range(32):
                    chunk_hdr = fh.read(8)
                    if len(chunk_hdr) < 8:
                        break
                    cid = chunk_hdr[:4]
                    csize = struct.unpack("<I", chunk_hdr[4:8])[0]
                    if cid == b"fmt " and csize >= 16:
                        fmt = fh.read(min(csize, 64))
                        if len(fmt) >= 16:
                            _fmt_tag, ch, sr, _byte_rate, block_align, bps = struct.unpack("<HHIIHH", fmt[:16])
                        rem = csize - len(fmt)
                        if rem > 0:
                            fh.seek(rem, os.SEEK_CUR)
                    elif cid == b"data":
                        data_size = csize
                        break
                    else:
                        fh.seek(csize, os.SEEK_CUR)
                    if csize % 2 == 1:
                        fh.seek(1, os.SEEK_CUR)
                if sr > 0 and ch > 0 and bps > 0:
                    eff_align = block_align if block_align > 0 else (ch * max(1, bps // 8))
                    total_frames = data_size // eff_align if (data_size > 0 and eff_align > 0) else 0
                    dur_ms = int(round(total_frames * 1000.0 / sr)) if total_frames > 0 else 0
                    return (sr, bps, ch, dur_ms)
    except OSError:
        return None
    if path.suffix.lower() not in DSD_EXTENSIONS:
        return _probe_local_header_ffmpeg(path, ffmpeg_exe=ffmpeg_exe)
    return None


def format_ffmpeg_http_headers(headers: Mapping[str, str] | None) -> str:
    """Format HTTP headers for FFmpeg ``-headers`` while blocking CR/LF injection."""
    if not headers:
        return ""
    lines: list[str] = []
    for raw_k, raw_v in headers.items():
        if not raw_k or raw_v is None:
            continue
        k = (
            str(raw_k)
            .replace("\r", "")
            .replace("\n", "")
            .replace("\x00", "")
            .replace(":", "")
            .strip()
        )
        v = str(raw_v).replace("\r", "").replace("\n", "").replace("\x00", "").strip()
        if k:
            lines.append(f"{k}: {v}\r\n")
    return "".join(lines)


def _sanitize_http_headers(headers: Mapping[str, str] | None) -> str:
    return format_ffmpeg_http_headers(headers)


def _merge_http_headers(
    base: Mapping[str, str] | None,
    extra: Mapping[str, str] | None,
) -> dict[str, str] | None:
    if not base and not extra:
        return None
    merged: dict[str, str] = {}
    if base:
        merged.update(base)
    if extra:
        merged.update(extra)
    return merged or None


def _with_http_headers(
    source: HiFiTrackSource,
    http_headers: Mapping[str, str] | None = None,
) -> HiFiTrackSource:
    if not http_headers:
        return source
    return HiFiTrackSource(
        source_uri=source.source_uri,
        sample_rate=source.sample_rate,
        bit_depth=source.bit_depth,
        channels=source.channels,
        duration_ms=source.duration_ms,
        start_ms=source.start_ms,
        end_ms=source.end_ms,
        is_dsd=source.is_dsd,
        http_headers=_merge_http_headers(source.http_headers, http_headers),
        track_id=source.track_id,
    )


def _fmt_sec(ms: int) -> str:
    return f"{max(0, int(ms)) / 1000.0:.6f}"


def build_ffmpeg_decode_command(
    ffmpeg_exe: str,
    source: HiFiTrackSource,
    *,
    output_sample_rate: int,
    channels: int = 2,
    sample_format: str = "pcm_s32le",
    filter_chain: str = "",
    seek_offset_ms: int = 0,
    http_headers: dict[str, str] | None = None,
) -> list[str]:
    """Build FFmpeg CLI arguments for lossless 32-bit int/float PCM pipe decoding."""
    if sample_format not in VALID_SAMPLE_FORMATS:
        raise ValueError(f"Unsupported sample_format: {sample_format!r}")
    raw_fmt = "s32le" if sample_format == "pcm_s32le" else "f32le"
    uri = _normalize_source_uri(source.source_uri)
    out_rate = max(8000, int(output_sample_rate or source.sample_rate or 44100))
    out_ch = max(1, int(channels or source.channels or 2))

    base_start_ms = max(0, int(source.start_ms or 0))
    eff_start_ms = base_start_ms + max(0, int(seek_offset_ms or 0))
    end_ms = max(0, int(source.end_ms or 0))
    slice_dur_ms = max(0, end_ms - eff_start_ms) if end_ms > eff_start_ms else 0

    cmd: list[str] = [ffmpeg_exe, "-hide_banner", "-loglevel", "error", "-nostdin"]

    if _is_http_uri(uri):
        merged_headers = _merge_http_headers(source.http_headers, http_headers)
        header_blob = _sanitize_http_headers(merged_headers)
        if header_blob:
            cmd.extend(["-headers", header_blob])

    # Hybrid seek: fast input pre-seek for deep offsets (> 5s) + exact output post-seek.
    post_seek_ms = eff_start_ms
    if eff_start_ms > 5000 and not _is_http_uri(uri):
        fast_seek_ms = eff_start_ms - 2000
        cmd.extend(["-ss", _fmt_sec(fast_seek_ms)])
        post_seek_ms = 2000

    cmd.extend(["-i", uri])

    if post_seek_ms > 0:
        cmd.extend(["-ss", _fmt_sec(post_seek_ms)])
    if slice_dur_ms > 0:
        cmd.extend(["-t", _fmt_sec(slice_dur_ms)])

    clean_filter = (filter_chain or "").strip()
    src_rate = int(source.sample_rate or 0)
    needs_resample = src_rate > 0 and out_rate != src_rate and not _is_dsd_source(source)

    if clean_filter or needs_resample:
        parts: list[str] = []
        if "sample_fmts=dblp" not in clean_filter:
            parts.append("aformat=sample_fmts=dblp")
        if clean_filter:
            parts.append(clean_filter)
        if needs_resample:
            parts.append(
                f"aresample={out_rate}:filter_size=64:phase_shift=10:cutoff=0.98:dither_method=triangular"
            )
        cmd.extend(["-af", ",".join(parts)])

    cmd.extend(
        [
            "-vn",
            "-sn",
            "-dn",
            "-ac",
            str(out_ch),
            "-ar",
            str(out_rate),
            "-f",
            raw_fmt,
            "-c:a",
            sample_format,
            "pipe:1",
        ]
    )
    return cmd


def scale_pcm_buffer(data: bytes, gain: float, sample_format: str = "pcm_s32le") -> bytes:
    """Apply linear digital volume scaling to ``pcm_s32le`` or ``pcm_f32le`` bytes.

    Returns ``data`` untouched (zero-copy) at digital unity (``gain >= 1.0 - 1e-6``).
    """
    if not data or gain >= 1.0 - _UNITY_EPSILON:
        return data
    if gain <= _UNITY_EPSILON:
        return b"\x00" * len(data)
    g = max(0.0, min(1.0, float(gain)))
    if sample_format == "pcm_f32le":
        samples = array.array("f")
        samples.frombytes(data)
        if sys.byteorder != "little":
            samples.byteswap()
        out_f = array.array(
            "f",
            (0.0 if not math.isfinite(s) else max(-1.0, min(1.0, s * g)) for s in samples),
        )
        if sys.byteorder != "little":
            out_f.byteswap()
        return out_f.tobytes()

    # Default: pcm_s32le (32-bit signed int)
    samples_i = array.array("i")
    samples_i.frombytes(data)
    if sys.byteorder != "little":
        samples_i.byteswap()
    out_i = array.array(
        "i",
        (max(-2147483648, min(2147483647, int(round(s * g)))) for s in samples_i),
    )
    if sys.byteorder != "little":
        out_i.byteswap()
    return out_i.tobytes()


def convert_pcm_for_wasapi_format(
    data: bytes,
    *,
    input_format: str = "pcm_s32le",
    container_bits: int = 32,
    valid_bits: int = 32,
    is_float: bool = False,
    dop_active: bool = False,
) -> bytes:
    """Pack 4-byte ``pcm_s32le``/``pcm_f32le`` (or 24-in-32 DoP) into the exact WASAPI hardware container.

    Prevents container-width and float/int mismatches (e.g. writing 32-bit ``s32le``
    into a 16-bit ``s16le`` WASAPI Exclusive buffer, which would interpret low 16 bits
    as full-scale white noise).
    """
    if not data:
        return b""
    usable = (len(data) // 4) * 4
    if usable <= 0:
        return b""
    raw = data[:usable]
    n_samples = usable // 4

    if dop_active:
        if is_float or container_bits not in (24, 32):
            raise ValueError(
                f"DoP transport strictly requires 24-bit or 32-bit integer container, "
                f"got container_bits={container_bits} is_float={is_float}"
            )
        if container_bits == 32:
            return raw
        mv = memoryview(raw)
        out24 = bytearray(n_samples * 3)
        out24[0::3] = mv[1::4]
        out24[1::3] = mv[2::4]
        out24[2::3] = mv[3::4]
        return bytes(out24)

    if is_float:
        if container_bits != 32:
            raise ValueError(f"Unsupported IEEE float container_bits: {container_bits}")
        if input_format == "pcm_f32le":
            src_f = array.array("f")
            src_f.frombytes(raw)
            if sys.byteorder != "little":
                src_f.byteswap()
            dst_f = array.array(
                "f",
                (0.0 if not math.isfinite(s) else max(-1.0, min(1.0, s)) for s in src_f),
            )
            if sys.byteorder != "little":
                dst_f.byteswap()
            return dst_f.tobytes()
        src_i = array.array("i")
        src_i.frombytes(raw)
        if sys.byteorder != "little":
            src_i.byteswap()
        inv = 1.0 / 2147483648.0
        dst_f = array.array("f", (max(-1.0, min(1.0, s * inv)) for s in src_i))
        if sys.byteorder != "little":
            dst_f.byteswap()
        return dst_f.tobytes()

    if container_bits not in (16, 24, 32):
        raise ValueError(f"Unsupported PCM container_bits: {container_bits}")

    # Normalize float32 input to int32 first when outputting integer PCM.
    if input_format == "pcm_f32le":
        src_f = array.array("f")
        src_f.frombytes(raw)
        if sys.byteorder != "little":
            src_f.byteswap()
        if container_bits == 16:
            dst_h = array.array(
                "h",
                (
                    0
                    if not math.isfinite(s)
                    else max(-32768, min(32767, int(round(max(-1.0, min(1.0, s)) * 32767.0))))
                    for s in src_f
                ),
            )
            if sys.byteorder != "little":
                dst_h.byteswap()
            return dst_h.tobytes()
        src_i = array.array(
            "i",
            (
                0
                if not math.isfinite(s)
                else max(-2147483648, min(2147483392, int(round(max(-1.0, min(1.0, s)) * 2147483392.0))))
                for s in src_f
            ),
        )
    else:
        src_i = array.array("i")
        src_i.frombytes(raw)
        if sys.byteorder != "little":
            src_i.byteswap()

    if container_bits == 16:
        dst_h = array.array(
            "h",
            (max(-32768, min(32767, (s + 0x8000) >> 16)) for s in src_i),
        )
        if sys.byteorder != "little":
            dst_h.byteswap()
        return dst_h.tobytes()

    if container_bits == 24:
        rounded_i = array.array(
            "i",
            (max(-2147483648, min(2147483392, s + 0x80)) for s in src_i),
        )
        if sys.byteorder != "little":
            rounded_i.byteswap()
        mv = memoryview(rounded_i.tobytes())
        out24 = bytearray(n_samples * 3)
        out24[0::3] = mv[1::4]
        out24[1::3] = mv[2::4]
        out24[2::3] = mv[3::4]
        return bytes(out24)

    # container_bits == 32 (24-in-32 MSB-aligned or full 32-bit PCM)
    if valid_bits == 24:
        rounded_i = array.array(
            "i",
            (max(-2147483648, min(2147483392, s + 0x80)) & ~0xFF for s in src_i),
        )
        if sys.byteorder != "little":
            rounded_i.byteswap()
        return rounded_i.tobytes()

    if input_format == "pcm_s32le":
        return raw
    if sys.byteorder != "little":
        src_i.byteswap()
    return src_i.tobytes()


def apply_soft_fade_in(
    data: bytes,
    *,
    sample_rate: int,
    channels: int,
    sample_format: str = "pcm_s32le",
    ramp_ms: float = 25.0,
) -> bytes:
    """Apply a short linear fade-in ramp to eliminate DAC start/seek transient clicks."""
    if not data or sample_rate <= 0 or channels <= 0 or ramp_ms <= 0.0:
        return data
    frame_bytes = channels * 4
    total_frames = len(data) // frame_bytes
    if total_frames <= 1:
        return data
    ramp_frames = min(total_frames, max(16, int(round(sample_rate * ramp_ms / 1000.0))))
    ramp_bytes = ramp_frames * frame_bytes
    head = data[:ramp_bytes]
    tail = data[ramp_bytes:]

    if sample_format == "pcm_f32le":
        src_f = array.array("f")
        src_f.frombytes(head)
        if sys.byteorder != "little":
            src_f.byteswap()
        inv_r = 1.0 / float(ramp_frames)
        for frame_idx in range(ramp_frames):
            g = frame_idx * inv_r
            base = frame_idx * channels
            for ch in range(channels):
                v = src_f[base + ch]
                src_f[base + ch] = 0.0 if not math.isfinite(v) else max(-1.0, min(1.0, v * g))
        if sys.byteorder != "little":
            src_f.byteswap()
        return src_f.tobytes() + tail

    src_i = array.array("i")
    src_i.frombytes(head)
    if sys.byteorder != "little":
        src_i.byteswap()
    inv_r = 1.0 / float(ramp_frames)
    for frame_idx in range(ramp_frames):
        g = frame_idx * inv_r
        base = frame_idx * channels
        for ch in range(channels):
            src_i[base + ch] = max(-2147483648, min(2147483647, int(round(src_i[base + ch] * g))))
    if sys.byteorder != "little":
        src_i.byteswap()
    return src_i.tobytes() + tail


def _lazy_import_wasapi_engine() -> Any:
    try:
        from cozone.core import hifi_wasapi_engine

        return hifi_wasapi_engine
    except Exception:  # noqa: BLE001
        return None


def _lazy_import_dop_packer() -> Any:
    try:
        from cozone.core import hifi_dop_packer

        return hifi_dop_packer
    except Exception:  # noqa: BLE001
        return None


class _SinkLostError(RuntimeError):
    """The output device session died (unplugged / invalidated) during playback."""


class _ActiveSink:
    """Uniform internal wrapper around WASAPI exclusive, custom mock sinks, or Qt QAudioSink."""

    def __init__(
        self,
        backend: Any,
        *,
        transport_mode: str,
        bit_perfect_capable: bool,
        device_label: str,
        sample_rate: int,
        bit_depth: int,
        channels: int,
        sample_format: str,
        dop_active: bool = False,
        fallback_reason: str = "",
        handles_volume_natively: bool = False,
        hw_container_bits: int = 32,
        hw_valid_bits: int = 32,
        hw_is_float: bool = False,
    ) -> None:
        self.backend = backend
        self.transport_mode = transport_mode
        self.bit_perfect_capable = bit_perfect_capable
        self.device_label = device_label
        self.sample_rate = sample_rate
        self.bit_depth = bit_depth
        self.channels = channels
        self.sample_format = sample_format
        self.dop_active = dop_active
        self.fallback_reason = fallback_reason
        self.handles_volume_natively = handles_volume_natively
        self.hw_container_bits = int(hw_container_bits or 32)
        self.hw_valid_bits = int(hw_valid_bits or self.hw_container_bits)
        self.hw_is_float = bool(hw_is_float)
        self._closed = False

    def format_key(self) -> tuple[int, int, str, bool]:
        return (self.sample_rate, self.channels, self.sample_format, self.dop_active)

    def _needs_hw_pack(self) -> bool:
        if self.dop_active:
            return self.hw_is_float or self.hw_container_bits != 32
        if self.hw_is_float:
            return True
        if self.hw_container_bits != 32:
            return True
        if self.hw_valid_bits == 24:
            return True
        return self.sample_format != "pcm_s32le"

    def write_pcm(self, data: bytes) -> int:
        if self._closed or not data:
            return 0
        in_frame_bytes = max(4, self.channels * 4)
        n_frames = len(data) // in_frame_bytes
        if n_frames <= 0:
            return 0
        aligned_in = data[: n_frames * in_frame_bytes]
        hw_frame_bytes = max(2, self.channels * max(1, self.hw_container_bits // 8))
        if self._needs_hw_pack():
            payload = convert_pcm_for_wasapi_format(
                aligned_in,
                input_format=self.sample_format,
                container_bits=self.hw_container_bits,
                valid_bits=self.hw_valid_bits,
                is_float=self.hw_is_float,
                dop_active=self.dop_active,
            )
        else:
            payload = aligned_in

        fn = getattr(self.backend, "write_pcm_frames", None)
        if callable(fn):
            hw_written = int(fn(payload))
        else:
            fn_w = getattr(self.backend, "write", None)
            hw_written = int(fn_w(payload)) if callable(fn_w) else 0
        if hw_written <= 0:
            return 0
        accepted_frames = min(n_frames, hw_written // hw_frame_bytes)
        return accepted_frames * in_frame_bytes

    def set_volume(self, vol: float) -> None:
        if self._closed:
            return
        for attr in ("set_volume", "setVolume"):
            fn = getattr(self.backend, attr, None)
            if callable(fn):
                try:
                    fn(float(vol))
                except Exception:  # noqa: BLE001
                    pass
                return

    def set_muted(self, muted: bool) -> bool:
        """Mute at the output stage (including frames already queued); False if unsupported."""
        fn = getattr(self.backend, "set_muted", None)
        if self._closed or not callable(fn):
            return False
        try:
            fn(bool(muted))
        except Exception:  # noqa: BLE001
            return False
        return True

    @property
    def handles_mute(self) -> bool:
        return callable(getattr(self.backend, "set_muted", None))

    def pending_frames(self) -> int:
        """Frames accepted by the backend but not yet rendered (0 if unknown)."""
        try:
            return max(0, int(getattr(self.backend, "pending_frames", 0) or 0))
        except Exception:  # noqa: BLE001
            return 0

    def is_drained(self) -> bool:
        """True once every accepted frame has been played out by the device."""
        drained = getattr(self.backend, "is_drained", None)
        if drained is not None:
            try:
                return bool(drained() if callable(drained) else drained)
            except Exception:  # noqa: BLE001
                return True
        return self.pending_frames() == 0

    def lost_reason(self) -> str:
        """Non-empty when the backend reports that its device session has died."""
        if self._closed:
            return ""
        is_open = getattr(self.backend, "is_open", None)
        if is_open is None or callable(is_open) or bool(is_open):
            return ""
        reason = ""
        tel_fn = getattr(self.backend, "telemetry", None)
        if callable(tel_fn):
            try:
                reason = str(getattr(tel_fn(), "fallback_reason", "") or "")
            except Exception:  # noqa: BLE001
                reason = ""
        return reason or "音频输出设备已断开，播放已停止"

    def pause(self) -> None:
        if self._closed:
            return
        for attr in ("pause", "suspend"):
            fn = getattr(self.backend, attr, None)
            if callable(fn):
                try:
                    fn()
                except Exception:  # noqa: BLE001
                    pass
                return

    def resume(self) -> None:
        if self._closed:
            return
        fn = getattr(self.backend, "resume", None)
        if callable(fn):
            try:
                fn()
            except Exception:  # noqa: BLE001
                pass

    def flush(self) -> None:
        if self._closed:
            return
        for attr in ("flush", "reset"):
            fn = getattr(self.backend, attr, None)
            if callable(fn):
                try:
                    fn()
                except Exception:  # noqa: BLE001
                    pass
                return

    def stop(self) -> None:
        if self._closed:
            return
        fn = getattr(self.backend, "stop", None)
        if callable(fn):
            try:
                fn()
            except Exception:  # noqa: BLE001
                pass

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for attr in ("stop", "close"):
            fn = getattr(self.backend, attr, None)
            if callable(fn):
                try:
                    fn()
                except Exception:  # noqa: BLE001
                    pass


class _QtAudioSinkBackend(QObject):
    """Qt-thread-safe ``QAudioSink`` shared-HiFi PCM backend (production fallback)."""

    _start_req = Signal()
    _pause_req = Signal()
    _resume_req = Signal()
    _flush_req = Signal()
    _stop_req = Signal()
    _volume_req = Signal(float)

    def __init__(
        self,
        *,
        sample_rate: int,
        bit_depth: int,
        channels: int,
        sample_format: str = "pcm_s32le",
        device_id: str = "",
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._sample_rate = max(8000, int(sample_rate))
        self._bit_depth = int(bit_depth or 24)
        self._channels = max(1, int(channels or 2))
        self._input_format = sample_format
        self._device_id = device_id
        self._sink: Any = None
        self._io: Any = None
        self._convert_to_int16 = False
        self._convert_int32_to_float = False
        self._device_label = ""
        self._buf: deque[bytes] = deque()
        self._buf_bytes = 0
        # Converted bytes already taken from ``_buf`` but not yet accepted by
        # ``QIODevice.write`` (short / zero writes); sent before the next chunk.
        self._out_carry = b""
        self._max_buf_bytes = max(32768, self._sample_rate * self._channels * 4 // 4)
        self._lock = threading.Lock()
        self._paused = False
        self._closed = False

        self._pump_timer = QTimer(self)
        self._pump_timer.setInterval(10)
        self._pump_timer.timeout.connect(self._pump_to_qt_sink)

        self._start_req.connect(self._do_start)
        self._pause_req.connect(self._do_pause)
        self._resume_req.connect(self._do_resume)
        self._flush_req.connect(self._do_flush)
        self._stop_req.connect(self._do_stop)
        self._volume_req.connect(self._do_set_volume)

    @property
    def device_label(self) -> str:
        return self._device_label

    def open(self) -> bool:
        try:
            from PySide6.QtMultimedia import QAudioFormat, QAudioSink, QMediaDevices
        except Exception:  # noqa: BLE001
            return False

        device = None
        if self._device_id:
            try:
                from cozone.gui.audio_routing import find_audio_device_by_id

                device = find_audio_device_by_id(self._device_id)
            except Exception:  # noqa: BLE001
                device = None
        if device is None:
            try:
                device = QMediaDevices.defaultAudioOutput()
            except Exception:  # noqa: BLE001
                return False
        if device is None or (callable(getattr(device, "isNull", None)) and device.isNull()):
            return False

        desc_fn = getattr(device, "description", None)
        self._device_label = str(desc_fn() if callable(desc_fn) else "")

        fmt = QAudioFormat()
        fmt.setSampleRate(self._sample_rate)
        fmt.setChannelCount(self._channels)
        if self._input_format == "pcm_f32le":
            fmt.setSampleFormat(QAudioFormat.SampleFormat.Float)
        else:
            fmt.setSampleFormat(QAudioFormat.SampleFormat.Int32)

        if not device.isFormatSupported(fmt):
            if self._input_format == "pcm_s32le":
                alt_float = QAudioFormat(fmt)
                alt_float.setSampleFormat(QAudioFormat.SampleFormat.Float)
                if device.isFormatSupported(alt_float):
                    fmt = alt_float
                    self._convert_int32_to_float = True
                else:
                    alt_i16 = QAudioFormat(fmt)
                    alt_i16.setSampleFormat(QAudioFormat.SampleFormat.Int16)
                    if device.isFormatSupported(alt_i16):
                        fmt = alt_i16
                        self._convert_to_int16 = True
                    else:
                        return False
            else:
                return False

        try:
            self._sink = QAudioSink(device, fmt, self)
            self._sink.setBufferSize(self._max_buf_bytes)
        except Exception:  # noqa: BLE001
            self._sink = None
            return False

        if QThread.currentThread() == self.thread():
            self._do_start()
        else:
            self._start_req.emit()
        return True

    def _do_start(self) -> None:
        if self._closed or self._sink is None:
            return
        try:
            self._io = self._sink.start()
            self._pump_timer.start()
        except Exception:  # noqa: BLE001
            self._io = None

    def _convert_payload(self, data: bytes) -> bytes:
        if self._convert_int32_to_float:
            src = array.array("i")
            src.frombytes(data)
            if sys.byteorder != "little":
                src.byteswap()
            inv = 1.0 / 2147483648.0
            dst = array.array("f", (s * inv for s in src))
            if sys.byteorder != "little":
                dst.byteswap()
            return dst.tobytes()
        if self._convert_to_int16:
            src = array.array("i")
            src.frombytes(data)
            if sys.byteorder != "little":
                src.byteswap()
            dst_h = array.array("h", (s >> 16 for s in src))
            if sys.byteorder != "little":
                dst_h.byteswap()
            return dst_h.tobytes()
        return data

    def write_pcm_frames(self, data: bytes) -> int:
        if self._closed or not data:
            return 0
        with self._lock:
            if self._buf_bytes >= self._max_buf_bytes:
                return 0
            self._buf.append(data)
            self._buf_bytes += len(data)
            return len(data)

    @property
    def pending_frames(self) -> int:
        """Frames queued here (input buffer plus unaccepted output) not yet handed to Qt."""
        out_sample_bytes = 2 if self._convert_to_int16 else 4
        with self._lock:
            return self._buf_bytes // (self._channels * 4) + len(self._out_carry) // (
                self._channels * out_sample_bytes
            )

    def _pump_to_qt_sink(self) -> None:
        if self._closed or self._paused or self._sink is None or self._io is None:
            return
        try:
            free = int(self._sink.bytesFree())
        except RuntimeError:
            return
        with self._lock:
            while free > 0:
                if not self._out_carry:
                    if not self._buf:
                        return
                    chunk = self._buf.popleft()
                    self._buf_bytes -= len(chunk)
                    self._out_carry = self._convert_payload(chunk)
                    continue
                try:
                    written = int(self._io.write(self._out_carry[:free]))
                except RuntimeError:
                    return
                if written <= 0:
                    return
                self._out_carry = self._out_carry[written:]
                free -= written

    def set_volume(self, vol: float) -> None:
        clamped = max(0.0, min(1.0, float(vol)))
        if QThread.currentThread() == self.thread():
            self._do_set_volume(clamped)
        else:
            self._volume_req.emit(clamped)

    def _do_set_volume(self, vol: float) -> None:
        if self._sink is not None and _is_qt_alive(self._sink):
            try:
                self._sink.setVolume(vol)
            except RuntimeError:
                pass

    def pause(self) -> None:
        self._paused = True
        if QThread.currentThread() == self.thread():
            self._do_pause()
        else:
            self._pause_req.emit()

    def _do_pause(self) -> None:
        if self._sink is not None and _is_qt_alive(self._sink):
            try:
                self._sink.suspend()
            except RuntimeError:
                pass

    def resume(self) -> None:
        self._paused = False
        if QThread.currentThread() == self.thread():
            self._do_resume()
        else:
            self._resume_req.emit()

    def _do_resume(self) -> None:
        if self._sink is not None and _is_qt_alive(self._sink):
            try:
                self._sink.resume()
            except RuntimeError:
                pass

    def flush(self) -> None:
        with self._lock:
            self._buf.clear()
            self._buf_bytes = 0
            self._out_carry = b""
        if QThread.currentThread() == self.thread():
            self._do_flush()
        else:
            self._flush_req.emit()

    def _do_flush(self) -> None:
        if self._sink is not None and _is_qt_alive(self._sink):
            try:
                self._sink.reset()
                self._io = self._sink.start()
            except RuntimeError:
                pass

    def stop(self) -> None:
        self._closed = True
        with self._lock:
            self._buf.clear()
            self._buf_bytes = 0
            self._out_carry = b""
        if QThread.currentThread() == self.thread():
            self._do_stop()
        else:
            self._stop_req.emit()

    def _do_stop(self) -> None:
        if _is_qt_alive(self._pump_timer):
            try:
                self._pump_timer.stop()
            except RuntimeError:
                pass
        if self._sink is not None and _is_qt_alive(self._sink):
            try:
                self._sink.stop()
                self._sink.deleteLater()
            except RuntimeError:
                pass
        self._sink = None
        self._io = None

    def close(self) -> None:
        self.stop()
        if _is_qt_alive(self):
            try:
                self.deleteLater()
            except RuntimeError:
                pass


class _PreparedTrackStream:
    """Single-track PCM/DoP decode stream supporting background gapless pre-warming."""

    def __init__(
        self,
        *,
        source: HiFiTrackSource,
        ffmpeg_exe: str,
        sample_format: str,
        filter_chain: str,
        target_sample_rate: int,
        dop_enabled: bool,
        allow_dop: bool,
        seek_offset_ms: int = 0,
    ) -> None:
        self.source = source
        self.ffmpeg_exe = ffmpeg_exe
        self.sample_format = sample_format
        self.filter_chain = (filter_chain or "").strip()
        self.target_sample_rate = max(0, int(target_sample_rate or 0))
        self.seek_offset_ms = max(0, int(seek_offset_ms or 0))

        self.is_dsd = _is_dsd_source(source)
        self.dsp_active = bool(self.filter_chain)
        self.dop_active = False
        self._dop_info: Any = None
        self._dop_iter: Iterator[tuple[bytes, Any]] | None = None

        probed = _probe_local_header(source.source_uri, ffmpeg_exe=ffmpeg_exe)
        src_rate = int(source.sample_rate or 0)
        src_bits = int(source.bit_depth or 0)
        src_ch = int(source.channels or 0)
        file_dur_ms = 0
        if probed is not None:
            p_rate, p_bits, p_ch, p_dur = probed
            if src_rate <= 0:
                src_rate = p_rate
            if src_bits <= 0:
                src_bits = p_bits
            if src_ch <= 0:
                src_ch = p_ch
            file_dur_ms = p_dur

        self.source_sample_rate = src_rate if src_rate > 0 else 44100
        self.bit_depth = src_bits if src_bits > 0 else 24
        self.channels = src_ch if src_ch > 0 else 2
        self.start_ms = max(0, int(source.start_ms or 0))
        self.end_ms = max(0, int(source.end_ms or 0))

        # Check native DoP eligibility when DSD + exclusive + no DSP + no resample.
        if (
            self.is_dsd
            and dop_enabled
            and allow_dop
            and not self.dsp_active
            and self.target_sample_rate == 0
            and not _is_http_uri(source.source_uri)
        ):
            dop_mod = _lazy_import_dop_packer()
            if dop_mod is not None and callable(getattr(dop_mod, "inspect_dsd_source", None)):
                try:
                    info = dop_mod.inspect_dsd_source(_normalize_source_uri(source.source_uri))
                except Exception:  # noqa: BLE001
                    info = None
                if info is not None and int(getattr(info, "dop_pcm_rate_hz", 0)) > 0:
                    self._dop_info = info
                    self.dop_active = True
                    self.source_sample_rate = int(getattr(info, "bit_rate_hz", self.source_sample_rate))
                    self.output_sample_rate = int(getattr(info, "dop_pcm_rate_hz", 176400))
                    self.channels = int(getattr(info, "channels", 2))
                    self.bit_depth = 1
                    dsd_dur = int(round(float(getattr(info, "duration_s", 0.0)) * 1000.0))
                    if dsd_dur > 0:
                        file_dur_ms = dsd_dur

        if not self.dop_active:
            if self.target_sample_rate > 0:
                self.output_sample_rate = self.target_sample_rate
            elif self.is_dsd:
                self.output_sample_rate = (
                    self.source_sample_rate
                    if self.source_sample_rate in (88200, 96000, 176400, 192000, 352800, 384000)
                    else 176400
                )
            else:
                self.output_sample_rate = self.source_sample_rate

        if self.end_ms > self.start_ms:
            self.duration_ms = self.end_ms - self.start_ms
        elif int(source.duration_ms or 0) > 0:
            self.duration_ms = int(source.duration_ms)
        else:
            self.duration_ms = file_dur_ms

        self.frame_bytes = self.channels * 4  # s32le, f32le, and DoP 24-in-32 are all 4 bytes/sample
        eff_start = self.start_ms + self.seek_offset_ms
        if self.end_ms > 0:
            # A bounded (CUE) slice: seeking to/past its end must yield nothing,
            # never an unbounded decode that bleeds into the next song.
            exact_frames = int(round(max(0, self.end_ms - eff_start) * self.output_sample_rate / 1000.0))
            self.max_bytes: int | None = max(0, exact_frames) * self.frame_bytes
        else:
            self.max_bytes = None

        self.proc: subprocess.Popen[bytes] | None = None
        self._started = False
        self._carry = b""
        self._bytes_delivered = 0
        self._prebuffer: deque[bytes] = deque()
        self._prebuffer_bytes = 0
        self._eof = False
        self.error: str = ""
        self._stderr_tail: str = ""
        self._cancel = threading.Event()
        self._handoff = threading.Event()
        self._prewarm_thread: threading.Thread | None = None
        self._ready = False
        self._closed = False
        self._lock = threading.Lock()

    def format_key(self) -> tuple[int, int, str, bool]:
        return (self.output_sample_rate, self.channels, self.sample_format, self.dop_active)

    @property
    def ready(self) -> bool:
        return self._ready

    def disable_dop_for_pcm_fallback(self) -> None:
        """Switch from DoP mode to 64-bit FFmpeg DSD->PCM if exclusive DoP open failed."""
        if not self.dop_active:
            return
        self.handoff_from_prewarm()
        with self._lock:
            self.dop_active = False
            self._dop_info = None
            self._dop_iter = None
            self._started = False
            self._eof = False
            self._ready = False
            self._carry = b""
            self._bytes_delivered = 0
            self._prebuffer.clear()
            self._prebuffer_bytes = 0
            self.error = ""
        if self.target_sample_rate > 0:
            self.output_sample_rate = self.target_sample_rate
        else:
            self.output_sample_rate = 176400
        eff_start = self.start_ms + self.seek_offset_ms
        if self.end_ms > 0:
            exact_frames = int(round(max(0, self.end_ms - eff_start) * self.output_sample_rate / 1000.0))
            self.max_bytes = max(0, exact_frames) * self.frame_bytes

    def _spawn_if_needed(self) -> bool:
        with self._lock:
            if self._started:
                return not bool(self.error)
            if self._closed or self._cancel.is_set():
                return False
            self._started = True

        if self.dop_active:
            dop_mod = _lazy_import_dop_packer()
            if dop_mod is None or not callable(getattr(dop_mod, "iter_dop_frames_from_file", None)):
                self.error = "DoP 打包模块不可用"
                self._eof = True
                return False
            eff_start = self.start_ms + self.seek_offset_ms
            try:
                self._dop_iter = iter(
                    dop_mod.iter_dop_frames_from_file(
                        _normalize_source_uri(self.source.source_uri),
                        chunk_frames=_CHUNK_FRAMES_DEFAULT,
                        container_32bit=True,
                        start_ms=eff_start,
                        cancel=self._cancel,
                    )
                )
                return True
            except Exception as exc:  # noqa: BLE001
                self.error = f"DoP 流初始化失败：{exc}"
                self._eof = True
                return False

        if not self.ffmpeg_exe:
            self.error = "未找到内置 FFmpeg 解码器"
            self._eof = True
            return False

        cmd = self._build_decode_cmd()
        creationflags = _WIN32_CREATE_NO_WINDOW if os.name == "nt" else 0
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                creationflags=creationflags,
            )
        except Exception as exc:  # noqa: BLE001
            self.error = f"启动 FFmpeg 解码失败：{exc}"
            self._eof = True
            return False

        _register_proc(proc)
        with self._lock:
            if self._closed or self._cancel.is_set():
                self.proc = None
            else:
                self.proc = proc
        if self.proc is None:
            _terminate_proc(proc)
            return False
        return True

    def _build_decode_cmd(self) -> list[str]:
        if self.is_dsd and not self.dop_active:
            dop_mod = _lazy_import_dop_packer()
            builder = getattr(dop_mod, "build_dsd_to_pcm_ffmpeg_args", None) if dop_mod is not None else None
            if callable(builder) and not _is_http_uri(self.source.source_uri):
                eff_start = self.start_ms + self.seek_offset_ms
                slice_dur = max(0, self.end_ms - eff_start) if self.end_ms > eff_start else 0
                try:
                    args = list(
                        builder(
                            self.ffmpeg_exe,
                            _normalize_source_uri(self.source.source_uri),
                            target_rate=self.output_sample_rate,
                            sample_fmt=self.sample_format,
                            filter_chain=self.filter_chain,
                            start_ms=eff_start,
                            duration_ms=slice_dur,
                        )
                    )
                    if args:
                        return args
                except Exception:  # noqa: BLE001
                    pass
        return build_ffmpeg_decode_command(
            self.ffmpeg_exe,
            self.source,
            output_sample_rate=self.output_sample_rate,
            channels=self.channels,
            sample_format=self.sample_format,
            filter_chain=self.filter_chain,
            seek_offset_ms=self.seek_offset_ms,
        )

    def _read_raw_aligned_chunk(self, target_bytes: int) -> bytes:
        """Read next frame-aligned chunk directly from the underlying decoder."""
        if self._eof or self._cancel.is_set():
            return b""
        if self.max_bytes is not None and self._bytes_delivered >= self.max_bytes:
            self._finish_source_eof()
            return b""
        if not self._spawn_if_needed():
            return b""

        if self.dop_active:
            if self._dop_iter is None:
                self._eof = True
                return b""
            try:
                chunk, _info = next(self._dop_iter)
            except StopIteration:
                self._eof = True
                return b""
            except Exception as exc:  # noqa: BLE001
                self.error = f"DoP 流读取失败：{exc}"
                self._eof = True
                return b""
            return self._align_and_budget(bytes(chunk))

        proc = self.proc
        if proc is None or proc.stdout is None:
            self._eof = True
            return b""

        read_len = max(self.frame_bytes, (int(target_bytes) // self.frame_bytes) * self.frame_bytes)
        if self.max_bytes is not None:
            remaining = self.max_bytes - self._bytes_delivered
            if remaining <= 0:
                self._finish_source_eof()
                return b""
            read_len = min(read_len, max(self.frame_bytes, remaining))

        try:
            raw = proc.stdout.read(read_len)
        except Exception:  # noqa: BLE001
            raw = b""

        if not raw:
            self._finish_ffmpeg_eof(proc)
            return b""
        return self._align_and_budget(raw)

    def _align_and_budget(self, raw: bytes) -> bytes:
        combined = self._carry + raw if self._carry else raw
        usable_len = (len(combined) // self.frame_bytes) * self.frame_bytes
        if usable_len == 0:
            self._carry = combined
            return b""
        self._carry = combined[usable_len:]
        out = combined[:usable_len]

        if self.max_bytes is not None:
            remaining = self.max_bytes - self._bytes_delivered
            if remaining <= 0:
                self._finish_source_eof()
                return b""
            if len(out) > remaining:
                out = out[: (remaining // self.frame_bytes) * self.frame_bytes]
                self._bytes_delivered += len(out)
                self._finish_source_eof()
                return out
        self._bytes_delivered += len(out)
        if self.max_bytes is not None and self._bytes_delivered >= self.max_bytes:
            self._finish_source_eof()
        return out

    def _finish_source_eof(self) -> None:
        self._eof = True
        self._carry = b""
        proc = self.proc
        self.proc = None
        if proc is not None:
            _terminate_proc(proc)

    def _finish_ffmpeg_eof(self, proc: subprocess.Popen[bytes]) -> None:
        self._eof = True
        self._carry = b""
        err_bytes = b""
        if proc.stderr is not None:
            try:
                err_bytes = proc.stderr.read(4096) or b""
            except Exception:  # noqa: BLE001
                err_bytes = b""
        rc: int | None = None
        try:
            rc = proc.wait(timeout=1.0)
        except Exception:  # noqa: BLE001
            rc = proc.poll()
        self.proc = None
        _terminate_proc(proc)
        if rc not in (None, 0) and self._bytes_delivered == 0 and not self._cancel.is_set():
            err_txt = err_bytes.decode("utf-8", errors="replace").strip()
            self._stderr_tail = err_txt[:240]
            self.error = f"FFmpeg 解码失败（退出码 {rc}）：{self._stderr_tail}" if self._stderr_tail else f"FFmpeg 解码失败（退出码 {rc}）"

    def start_prewarm(
        self,
        *,
        on_ready: Callable[[], None] | None = None,
        target_ms: int = _PREWARM_TARGET_MS,
    ) -> None:
        """Pre-spawn FFmpeg and fill initial PCM frames for instant gapless handoff."""
        target_frames = max(_CHUNK_FRAMES_DEFAULT, int(self.output_sample_rate * target_ms / 1000))
        target_bytes = target_frames * self.frame_bytes
        chunk_bytes = _CHUNK_FRAMES_DEFAULT * self.frame_bytes

        def _prewarm_worker() -> None:
            notified = False
            try:
                while (
                    not self._cancel.is_set()
                    and not self._handoff.is_set()
                    and not self._eof
                    and self._prebuffer_bytes < target_bytes
                ):
                    need = min(chunk_bytes, target_bytes - self._prebuffer_bytes)
                    chunk = self._read_raw_aligned_chunk(need)
                    if chunk:
                        with self._lock:
                            self._prebuffer.append(chunk)
                            self._prebuffer_bytes += len(chunk)
                        if not notified:
                            self._ready = True
                            notified = True
                            if callable(on_ready):
                                on_ready()
                    elif self._eof:
                        break
                if not notified and not self._cancel.is_set() and not self.error:
                    self._ready = True
                    if callable(on_ready):
                        on_ready()
            except Exception:  # noqa: BLE001
                pass

        t = threading.Thread(target=_prewarm_worker, name="hifi-gapless-prewarm", daemon=True)
        self._prewarm_thread = t
        t.start()

    def handoff_from_prewarm(self) -> None:
        """Stop the pre-warm thread cleanly without terminating the live FFmpeg process."""
        self._handoff.set()
        t = self._prewarm_thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=2.0)
        self._prewarm_thread = None

    def read_chunk(self, target_bytes: int | None = None) -> bytes:
        """Return next frame-aligned PCM/DoP chunk, draining any gapless prebuffer first."""
        with self._lock:
            if self._prebuffer:
                chunk = self._prebuffer.popleft()
                self._prebuffer_bytes = max(0, self._prebuffer_bytes - len(chunk))
                return chunk
        if self._eof or self._cancel.is_set():
            return b""
        size = target_bytes if target_bytes is not None else (_CHUNK_FRAMES_DEFAULT * self.frame_bytes)
        while not self._eof and not self._cancel.is_set():
            chunk = self._read_raw_aligned_chunk(size)
            if chunk:
                return chunk
        return b""

    def close(self) -> None:
        self._closed = True
        self._cancel.set()
        self._handoff.set()
        with self._lock:
            proc = self.proc
            self.proc = None
        if proc is not None:
            _terminate_proc(proc)
        t = self._prewarm_thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=2.0)
        self._prewarm_thread = None
        with self._lock:
            proc2 = self.proc
            self.proc = None
            self._prebuffer.clear()
            self._prebuffer_bytes = 0
        if proc2 is not None:
            _terminate_proc(proc2)
        self._dop_iter = None


class HiFiPlaybackController(QObject):
    """Audiophile 64-bit lossless playback controller with WASAPI Exclusive & gapless support."""

    position_changed = Signal(int)
    duration_changed = Signal(int)
    state_changed = Signal(str)
    telemetry_changed = Signal(object)
    track_finished = Signal()
    gapless_transitioned = Signal(str)
    error_occurred = Signal(str)

    # Generation-tagged internal cross-thread signals so queued Qt deliveries
    # from a terminated worker thread are strictly filtered on the controller thread.
    _worker_position_signal = Signal(int, int)
    _worker_duration_signal = Signal(int, int)
    _worker_telemetry_signal = Signal(int, object)
    _worker_state_signal = Signal(int, str)
    _worker_track_finished_signal = Signal(int)
    _worker_gapless_signal = Signal(int, str)
    _worker_error_signal = Signal(int, str)

    def __init__(
        self,
        parent: QObject | None = None,
        *,
        config: HiFiPipelineConfig | None = None,
        wasapi_factory: Callable[..., Any] | None = None,
        sink_factory: Callable[..., Any] | None = None,
        ffmpeg_exe: str | None = None,
        sample_format: str = "pcm_s32le",
    ) -> None:
        super().__init__(parent)
        if sample_format not in VALID_SAMPLE_FORMATS:
            raise ValueError(f"Unsupported sample_format: {sample_format!r}")
        self._config = (
            HiFiPipelineConfig(
                transport_mode=config.transport_mode,
                preferred_device_id=config.preferred_device_id,
                dop_enabled=config.dop_enabled,
                unity_volume_0db=config.unity_volume_0db,
                filter_chain=config.filter_chain,
                target_sample_rate=config.target_sample_rate,
            )
            if config is not None
            else HiFiPipelineConfig()
        )
        self._wasapi_factory = wasapi_factory
        self._sink_factory = sink_factory
        self._ffmpeg_exe = resolve_bundled_ffmpeg(ffmpeg_exe)
        self._sample_format = sample_format

        self._lock = threading.RLock()
        self._state = "stopped"
        self._active = False
        self._volume = 1.0
        # Under the unity 0 dB lock the only permitted attenuation is a full mute.
        self._unity_muted = False
        self._position_ms = 0
        self._duration_ms = 0
        self._session_gen = 0
        self._shut = False

        self._current_source: HiFiTrackSource | None = None
        self._active_stream: _PreparedTrackStream | None = None
        self._active_sink: _ActiveSink | None = None
        self._next_source: HiFiTrackSource | None = None
        self._next_stream: _PreparedTrackStream | None = None

        self._stop_event = threading.Event()
        self._pause_event = threading.Event()
        self._pause_event.set()
        self._worker_thread: threading.Thread | None = None

        self._telemetry = HiFiPipelineTelemetry(
            transport_mode=self._config.transport_mode,
            bit_perfect=False,
            device_label="",
            source_sample_rate=0,
            output_sample_rate=0,
            bit_depth=0,
            channels=0,
            dsp_active=bool((self._config.filter_chain or "").strip()),
            dop_active=False,
            gapless_ready=False,
            fallback_reason="",
            active=False,
        )

        self._worker_position_signal.connect(
            self._on_worker_position, Qt.ConnectionType.QueuedConnection
        )
        self._worker_duration_signal.connect(
            self._on_worker_duration, Qt.ConnectionType.QueuedConnection
        )
        self._worker_telemetry_signal.connect(
            self._on_worker_telemetry, Qt.ConnectionType.QueuedConnection
        )
        self._worker_state_signal.connect(
            self._on_worker_state, Qt.ConnectionType.QueuedConnection
        )
        self._worker_track_finished_signal.connect(
            self._on_worker_track_finished, Qt.ConnectionType.QueuedConnection
        )
        self._worker_gapless_signal.connect(
            self._on_worker_gapless, Qt.ConnectionType.QueuedConnection
        )
        self._worker_error_signal.connect(
            self._on_worker_error, Qt.ConnectionType.QueuedConnection
        )

    @property
    def volume(self) -> float:
        """Effective linear volume in ``[0.0, 1.0]`` (always ``1.0`` under unity 0 dB lock)."""
        with self._lock:
            return self._effective_volume_locked()

    @property
    def position_ms(self) -> int:
        with self._lock:
            return self._position_ms

    @property
    def duration_ms(self) -> int:
        with self._lock:
            return self._duration_ms

    @property
    def active(self) -> bool:
        with self._lock:
            return self._active

    @property
    def playback_generation(self) -> int:
        with self._lock:
            return self._session_gen

    def _effective_volume_locked(self) -> float:
        if self._config.unity_volume_0db:
            return 0.0 if self._unity_muted else 1.0
        return self._volume

    def _apply_sink_volume_locked(
        self,
        sink: _ActiveSink | None,
        stream: _PreparedTrackStream | None,
    ) -> None:
        """Push the effective volume / mute state to ``sink`` (call with ``_lock`` held)."""
        if sink is None:
            return
        eff_vol = self._effective_volume_locked()
        dop = stream is not None and stream.dop_active
        if sink.handles_volume_natively:
            sink.set_volume(1.0 if dop else eff_vol)
        # Output-stage mute also silences frames already queued in the device ring.
        sink.set_muted(eff_vol <= _UNITY_EPSILON)

    def _is_generation_current(self, gen: int) -> bool:
        with self._lock:
            return (not self._shut) and (gen == self._session_gen)

    def _should_queue_worker_signal(self) -> bool:
        return QCoreApplication.instance() is not None

    def _on_worker_position(self, gen: int, pos_ms: int) -> None:
        if not self._is_generation_current(gen) or not _is_qt_alive(self):
            return
        self.position_changed.emit(pos_ms)

    def _on_worker_duration(self, gen: int, dur_ms: int) -> None:
        if not self._is_generation_current(gen) or not _is_qt_alive(self):
            return
        self.duration_changed.emit(dur_ms)

    def _on_worker_telemetry(self, gen: int, tel: Any) -> None:
        if not self._is_generation_current(gen) or not _is_qt_alive(self):
            return
        self.telemetry_changed.emit(tel)

    def _on_worker_state(self, gen: int, state: str) -> None:
        if not self._is_generation_current(gen) or not _is_qt_alive(self):
            return
        self.state_changed.emit(state)

    def _on_worker_track_finished(self, gen: int) -> None:
        if not self._is_generation_current(gen) or not _is_qt_alive(self):
            return
        self.track_finished.emit()

    def _on_worker_gapless(self, gen: int, transition_id: str) -> None:
        if not self._is_generation_current(gen) or not _is_qt_alive(self):
            return
        self.gapless_transitioned.emit(transition_id)

    def _on_worker_error(self, gen: int, err_msg: str) -> None:
        if not self._is_generation_current(gen) or not _is_qt_alive(self):
            return
        self.error_occurred.emit(err_msg)

    def _emit_position_for_gen(self, gen: int, pos_ms: int) -> bool:
        with self._lock:
            if self._shut or self._session_gen != gen:
                return False
            self._position_ms = pos_ms
        if not _is_qt_alive(self):
            return False
        if self._should_queue_worker_signal():
            self._worker_position_signal.emit(gen, pos_ms)
        else:
            self.position_changed.emit(pos_ms)
        return True

    def _emit_duration_for_gen(self, gen: int, dur_ms: int) -> bool:
        if not self._is_generation_current(gen) or not _is_qt_alive(self):
            return False
        if self._should_queue_worker_signal():
            self._worker_duration_signal.emit(gen, dur_ms)
        else:
            self.duration_changed.emit(dur_ms)
        return True

    def _emit_telemetry_for_gen(self, gen: int, tel: HiFiPipelineTelemetry) -> bool:
        if not self._is_generation_current(gen) or not _is_qt_alive(self):
            return False
        if self._should_queue_worker_signal():
            self._worker_telemetry_signal.emit(gen, tel)
        else:
            self.telemetry_changed.emit(tel)
        return True

    def _emit_state_for_gen(self, gen: int, state: str) -> bool:
        if not self._is_generation_current(gen) or not _is_qt_alive(self):
            return False
        if self._should_queue_worker_signal():
            self._worker_state_signal.emit(gen, state)
        else:
            self.state_changed.emit(state)
        return True

    def _emit_track_finished_for_gen(self, gen: int) -> bool:
        if not self._is_generation_current(gen) or not _is_qt_alive(self):
            return False
        if self._should_queue_worker_signal():
            self._worker_track_finished_signal.emit(gen)
        else:
            self.track_finished.emit()
        return True

    def _emit_gapless_for_gen(self, gen: int, transition_id: str) -> bool:
        if not self._is_generation_current(gen) or not _is_qt_alive(self):
            return False
        if self._should_queue_worker_signal():
            self._worker_gapless_signal.emit(gen, transition_id)
        else:
            self.gapless_transitioned.emit(transition_id)
        return True

    def _emit_error_for_gen(self, gen: int, err_msg: str) -> bool:
        if not self._is_generation_current(gen) or not _is_qt_alive(self):
            return False
        if self._should_queue_worker_signal():
            self._worker_error_signal.emit(gen, err_msg)
        else:
            self.error_occurred.emit(err_msg)
        return True

    def telemetry(self) -> HiFiPipelineTelemetry:
        with self._lock:
            t = self._telemetry
            return HiFiPipelineTelemetry(
                transport_mode=t.transport_mode,
                bit_perfect=t.bit_perfect,
                device_label=t.device_label,
                source_sample_rate=t.source_sample_rate,
                output_sample_rate=t.output_sample_rate,
                bit_depth=t.bit_depth,
                channels=t.channels,
                dsp_active=t.dsp_active,
                dop_active=t.dop_active,
                gapless_ready=t.gapless_ready,
                fallback_reason=t.fallback_reason,
                active=t.active,
            )

    def is_playing(self) -> bool:
        with self._lock:
            return self._state == "playing"

    def _compute_bit_perfect_locked(
        self,
        *,
        sink: _ActiveSink | None,
        stream: _PreparedTrackStream | None,
    ) -> bool:
        if sink is None or stream is None or not self._active:
            return False
        if sink.transport_mode != "wasapi_exclusive" or not sink.bit_perfect_capable:
            return False
        if stream.dsp_active:
            return False
        if self._effective_volume_locked() <= _UNITY_EPSILON:
            return False
        if not stream.dop_active and stream.source_sample_rate != stream.output_sample_rate:
            return False
        if not stream.dop_active and self._effective_volume_locked() < 1.0 - _UNITY_EPSILON:
            return False
        return True

    def _refresh_telemetry_locked(self, *, reset_stream_specs: bool = False) -> HiFiPipelineTelemetry:
        sink = self._active_sink
        stream = self._active_stream
        gapless_ready = bool(self._next_stream is not None and self._next_stream.ready)
        if sink is not None and stream is not None and self._active:
            tel = HiFiPipelineTelemetry(
                transport_mode=sink.transport_mode,
                bit_perfect=self._compute_bit_perfect_locked(sink=sink, stream=stream),
                device_label=sink.device_label,
                source_sample_rate=stream.source_sample_rate,
                output_sample_rate=stream.output_sample_rate,
                bit_depth=stream.bit_depth,
                channels=stream.channels,
                dsp_active=stream.dsp_active,
                dop_active=stream.dop_active,
                gapless_ready=gapless_ready,
                fallback_reason=sink.fallback_reason,
                active=True,
            )
        else:
            tel = HiFiPipelineTelemetry(
                transport_mode=self._config.transport_mode,
                bit_perfect=False,
                device_label="",
                source_sample_rate=0 if reset_stream_specs else self._telemetry.source_sample_rate,
                output_sample_rate=0 if reset_stream_specs else self._telemetry.output_sample_rate,
                bit_depth=0 if reset_stream_specs else self._telemetry.bit_depth,
                channels=0 if reset_stream_specs else self._telemetry.channels,
                dsp_active=bool((self._config.filter_chain or "").strip()),
                dop_active=False,
                gapless_ready=gapless_ready,
                fallback_reason="" if reset_stream_specs else self._telemetry.fallback_reason,
                active=False,
            )
        self._telemetry = tel
        return tel

    def configure(self, config: HiFiPipelineConfig) -> None:
        """Apply updated pipeline configuration."""
        rewarm_next: HiFiTrackSource | None = None
        with self._lock:
            old_filter = (self._config.filter_chain or "").strip()
            old_target_rate = int(self._config.target_sample_rate or 0)
            old_dop = bool(self._config.dop_enabled)
            self._config = HiFiPipelineConfig(
                transport_mode=config.transport_mode or "wasapi_exclusive",
                preferred_device_id=config.preferred_device_id or "",
                dop_enabled=bool(config.dop_enabled),
                unity_volume_0db=bool(config.unity_volume_0db),
                filter_chain=config.filter_chain or "",
                target_sample_rate=max(0, int(config.target_sample_rate or 0)),
            )
            self._apply_sink_volume_locked(self._active_sink, self._active_stream)
            if self._next_source is not None and (
                (self._config.filter_chain or "").strip() != old_filter
                or self._config.target_sample_rate != old_target_rate
                or self._config.dop_enabled != old_dop
            ):
                rewarm_next = self._next_source
            tel = self._refresh_telemetry_locked()
        self.telemetry_changed.emit(tel)
        if rewarm_next is not None:
            self.set_next_gapless_source(rewarm_next)

    def _open_wasapi_sink(self, stream: _PreparedTrackStream) -> tuple[_ActiveSink | None, str]:
        """Attempt to open WASAPI exclusive backend via factory or lazy runtime import."""
        player = None
        if self._wasapi_factory is not None:
            try:
                player = self._wasapi_factory()
            except Exception as exc:  # noqa: BLE001
                return (None, f"WASAPI 独占初始化失败：{exc}")
        else:
            wasapi_mod = _lazy_import_wasapi_engine()
            player_cls = getattr(wasapi_mod, "WasapiExclusivePlayer", None) if wasapi_mod is not None else None
            if player_cls is None:
                return (None, "WASAPI 独占引擎暂不可用，已回退至共享高精度模式")
            try:
                player = player_cls()
            except Exception as exc:  # noqa: BLE001
                return (None, f"WASAPI 独占创建失败：{exc}")

        open_fn = getattr(player, "open", None)
        if not callable(open_fn):
            return (None, "WASAPI 独占后端缺少 open 接口")

        requested_bits = 24 if stream.dop_active else stream.bit_depth
        bit_depth_candidates: list[int] = [requested_bits]
        if (
            self._wasapi_factory is None
            and not stream.dop_active
            and not self._config.unity_volume_0db
            and requested_bits < 24
        ):
            # Prefer 24-in-32/32-bit container on Hi-Res DACs for higher digital volume headroom
            # while still falling back cleanly to 16-bit PCM (with exact s32le->s16le packing).
            bit_depth_candidates = [24, requested_bits]

        bit_depth_arg = bit_depth_candidates[0]
        opened = False
        reason = ""
        for cand_bits in bit_depth_candidates:
            bit_depth_arg = cand_bits
            reason = ""
            try:
                opened = bool(
                    open_fn(
                        self._config.preferred_device_id,
                        stream.output_sample_rate,
                        bit_depth_arg,
                        channels=stream.channels,
                        exclusive=True,
                        dop_mode=stream.dop_active,
                    )
                )
            except TypeError:
                try:
                    opened = bool(
                        open_fn(
                            self._config.preferred_device_id,
                            stream.output_sample_rate,
                            bit_depth_arg,
                            stream.channels,
                            True,
                            stream.dop_active,
                        )
                    )
                except Exception as exc:  # noqa: BLE001
                    opened = False
                    reason = f"WASAPI 独占打开失败：{exc}"
            except Exception as exc:  # noqa: BLE001
                opened = False
                reason = f"WASAPI 独占打开失败：{exc}"
            if opened:
                break

        wtel = None
        tel_fn = getattr(player, "telemetry", None)
        if callable(tel_fn):
            try:
                wtel = tel_fn()
            except Exception:  # noqa: BLE001
                wtel = None

        if not opened:
            if not reason and wtel is not None:
                reason = str(getattr(wtel, "fallback_reason", "") or "")
            if not reason:
                reason = "WASAPI 独占打开被拒绝，已自动回退至共享高精度模式"
            close_fn = getattr(player, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:  # noqa: BLE001
                    pass
            return (None, reason)

        device_label = str(getattr(wtel, "device_label", "") or "") if wtel is not None else ""
        bp_capable = bool(getattr(wtel, "bit_perfect", True)) if wtel is not None else True
        handles_vol = callable(getattr(player, "set_volume", None)) or callable(getattr(player, "setVolume", None))
        neg = getattr(player, "negotiated_format", None)
        if neg is not None:
            hw_container_bits = int(getattr(neg, "container_bits", 32) or 32)
            hw_valid_bits = int(getattr(neg, "bit_depth", hw_container_bits) or hw_container_bits)
            hw_is_float = bool(getattr(neg, "is_float", False))
        else:
            hw_container_bits = 32
            hw_valid_bits = 32
            hw_is_float = False
        sink = _ActiveSink(
            player,
            transport_mode="wasapi_exclusive",
            bit_perfect_capable=bp_capable,
            device_label=device_label,
            sample_rate=stream.output_sample_rate,
            bit_depth=hw_valid_bits if neg is not None else bit_depth_arg,
            channels=stream.channels,
            sample_format=stream.sample_format,
            dop_active=stream.dop_active,
            fallback_reason="",
            handles_volume_natively=handles_vol,
            hw_container_bits=hw_container_bits,
            hw_valid_bits=hw_valid_bits,
            hw_is_float=hw_is_float,
        )
        return (sink, "")

    def _open_shared_sink(
        self,
        stream: _PreparedTrackStream,
        *,
        transport_mode: str,
        fallback_reason: str = "",
    ) -> _ActiveSink | None:
        """Open injected ``sink_factory`` or Qt ``QAudioSink`` shared-HiFi fallback."""
        if self._sink_factory is not None:
            backend = None
            try:
                sig = inspect.signature(self._sink_factory)
                params = sig.parameters
                accepts_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
                kwargs: dict[str, Any] = {}
                all_args = {
                    "sample_rate": stream.output_sample_rate,
                    "bit_depth": stream.bit_depth,
                    "channels": stream.channels,
                    "sample_format": stream.sample_format,
                    "device_id": self._config.preferred_device_id,
                }
                for key, val in all_args.items():
                    if accepts_kwargs or key in params:
                        kwargs[key] = val
                backend = self._sink_factory(**kwargs)
            except TypeError:
                backend = self._sink_factory()
            except Exception:  # noqa: BLE001
                return None
            if backend is None:
                return None

            open_fn = getattr(backend, "open", None)
            if callable(open_fn):
                try:
                    sig_o = inspect.signature(open_fn)
                    if len(sig_o.parameters) == 0:
                        ok = bool(open_fn())
                    else:
                        ok = bool(
                            open_fn(
                                self._config.preferred_device_id,
                                stream.output_sample_rate,
                                stream.bit_depth,
                                channels=stream.channels,
                            )
                        )
                except TypeError:
                    ok = bool(open_fn())
                except Exception:  # noqa: BLE001
                    ok = False
                if not ok:
                    return None

            label_attr = getattr(backend, "device_label", "")
            device_label = str(label_attr() if callable(label_attr) else label_attr or "")
            handles_vol = callable(getattr(backend, "set_volume", None)) or callable(
                getattr(backend, "setVolume", None)
            )
            return _ActiveSink(
                backend,
                transport_mode=transport_mode,
                bit_perfect_capable=False,
                device_label=device_label,
                sample_rate=stream.output_sample_rate,
                bit_depth=stream.bit_depth,
                channels=stream.channels,
                sample_format=stream.sample_format,
                dop_active=False,
                fallback_reason=fallback_reason,
                handles_volume_natively=handles_vol,
                # Shared backends are opened in the stream's own sample format, so
                # float streams must stay float (never be repacked as int32).
                hw_is_float=stream.sample_format == "pcm_f32le",
            )

        # Production fallback: native-rate QAudioSink on Qt thread.
        app = QCoreApplication.instance()
        qt_backend = _QtAudioSinkBackend(
            sample_rate=stream.output_sample_rate,
            bit_depth=stream.bit_depth,
            channels=stream.channels,
            sample_format=stream.sample_format,
            device_id=self._config.preferred_device_id,
            parent=self if (app is not None and QThread.currentThread() == self.thread()) else None,
        )
        if not qt_backend.open():
            qt_backend.close()
            return None
        return _ActiveSink(
            qt_backend,
            transport_mode=transport_mode,
            bit_perfect_capable=False,
            device_label=qt_backend.device_label,
            sample_rate=stream.output_sample_rate,
            bit_depth=stream.bit_depth,
            channels=stream.channels,
            sample_format=stream.sample_format,
            dop_active=False,
            fallback_reason=fallback_reason,
            handles_volume_natively=True,
            hw_is_float=stream.sample_format == "pcm_f32le",
        )

    def _open_sink_for_stream(self, stream: _PreparedTrackStream) -> tuple[_ActiveSink | None, str]:
        mode = (self._config.transport_mode or "wasapi_exclusive").strip().lower()
        fallback_reason = ""

        if mode in ("wasapi_exclusive", "auto"):
            sink, reason = self._open_wasapi_sink(stream)
            if sink is not None:
                logger.debug(
                    "hifi_audio_pipeline: opened exclusive sink sr=%d bits=%d ch=%d dop=%s",
                    sink.sample_rate,
                    sink.bit_depth,
                    sink.channels,
                    sink.dop_active,
                )
                return (sink, "")
            fallback_reason = reason
            if stream.dop_active:
                stream.disable_dop_for_pcm_fallback()
            logger.info(
                "hifi_audio_pipeline: exclusive open failed, falling back to shared_hifi sr=%d ch=%d",
                stream.output_sample_rate,
                stream.channels,
            )
            shared = self._open_shared_sink(
                stream,
                transport_mode="wasapi_shared_hifi",
                fallback_reason=fallback_reason,
            )
            if shared is not None:
                return (shared, "")
            return (None, fallback_reason or "无法打开音频输出设备")

        shared_mode = "qt_multimedia" if mode == "qt_multimedia" else "wasapi_shared_hifi"
        if stream.dop_active:
            stream.disable_dop_for_pcm_fallback()
        shared = self._open_shared_sink(stream, transport_mode=shared_mode, fallback_reason="")
        if shared is None:
            return (None, "无法打开共享高精度音频输出设备")
        return (shared, "")

    def _build_stream(self, source: HiFiTrackSource, *, seek_offset_ms: int = 0) -> _PreparedTrackStream:
        mode = (self._config.transport_mode or "wasapi_exclusive").strip().lower()
        allow_dop = mode in ("wasapi_exclusive", "auto") and (
            self._config.unity_volume_0db or self._volume >= 1.0 - _UNITY_EPSILON
        )
        return _PreparedTrackStream(
            source=source,
            ffmpeg_exe=self._ffmpeg_exe,
            sample_format=self._sample_format,
            filter_chain=self._config.filter_chain,
            target_sample_rate=self._config.target_sample_rate,
            dop_enabled=self._config.dop_enabled,
            allow_dop=allow_dop,
            seek_offset_ms=seek_offset_ms,
        )

    def _teardown_playback_only(self, *, keep_sink: bool = False, clear_next: bool = False) -> None:
        """Stop active playback worker and decode stream cleanly."""
        with self._lock:
            self._session_gen += 1
            self._stop_event.set()
            self._pause_event.set()
            if not keep_sink:
                self._position_ms = 0
                self._duration_ms = 0
                self._active = False
            worker = self._worker_thread
            self._worker_thread = None
            active_stream = self._active_stream
            self._active_stream = None
            active_sink = None if keep_sink else self._active_sink
            if not keep_sink:
                self._active_sink = None
            next_stream = self._next_stream if clear_next else None
            if clear_next:
                self._next_stream = None
                self._next_source = None

        if active_stream is not None:
            active_stream.close()
        if next_stream is not None:
            next_stream.close()
        if worker is not None and worker.is_alive() and worker is not threading.current_thread():
            worker.join(timeout=3.0)
        if active_sink is not None:
            active_sink.close()

    def play(
        self,
        source: HiFiTrackSource | str | Path,
        *,
        http_headers: dict[str, str] | None = None,
        sample_rate: int = 0,
        bit_depth: int = 0,
        channels: int = 0,
        duration_ms: int = 0,
        start_ms: int = 0,
        end_ms: int = 0,
        is_dsd: bool = False,
        track_id: str = "",
    ) -> bool:
        """Play a ``HiFiTrackSource`` or URI/path with optional HTTP headers."""
        if isinstance(source, HiFiTrackSource):
            resolved = _with_http_headers(source, http_headers)
            return self.play_source(resolved)
        track_src = HiFiTrackSource(
            source_uri=os.fspath(source),
            sample_rate=int(sample_rate or 0),
            bit_depth=int(bit_depth or 0),
            channels=int(channels or 0),
            duration_ms=int(duration_ms or 0),
            start_ms=int(start_ms or 0),
            end_ms=int(end_ms or 0),
            is_dsd=bool(is_dsd),
            http_headers=dict(http_headers) if http_headers else None,
            track_id=str(track_id or ""),
        )
        return self.play_source(track_src)

    def play_source(
        self,
        source: HiFiTrackSource,
        *,
        http_headers: dict[str, str] | None = None,
    ) -> bool:
        """Start decoding and playing ``source``."""
        if self._shut:
            return False

        resolved_source = _with_http_headers(source, http_headers)

        was_active = False
        with self._lock:
            was_active = self._state in ("playing", "paused")
        self._teardown_playback_only(keep_sink=False, clear_next=was_active)
        with self._lock:
            gen = self._session_gen

        stream = self._build_stream(resolved_source, seek_offset_ms=0)
        sink, open_err = self._open_sink_for_stream(stream)
        if sink is None:
            stream.close()
            with self._lock:
                if self._session_gen != gen or self._shut:
                    return False
                self._active = False
                self._position_ms = 0
                self._duration_ms = 0
                self._state = "error"
                self._current_source = resolved_source
                tel = self._refresh_telemetry_locked()
            self.telemetry_changed.emit(tel)
            self.state_changed.emit("error")
            self.error_occurred.emit(open_err or "无法打开音频输出设备")
            return False

        with self._lock:
            if self._session_gen != gen or self._shut:
                stream.close()
                sink.close()
                return False
            self._apply_sink_volume_locked(sink, stream)
            self._current_source = resolved_source
            self._active_stream = stream
            self._active_sink = sink
            self._duration_ms = stream.duration_ms
            self._position_ms = 0
            self._active = True
            self._state = "playing"
            self._stop_event = threading.Event()
            self._pause_event = threading.Event()
            self._pause_event.set()
            dur_ms = self._duration_ms
            tel = self._refresh_telemetry_locked()

            worker = threading.Thread(
                target=self._playback_loop,
                args=(gen, stream, sink, 0),
                name="hifi-audio-playback",
                daemon=True,
            )
            self._worker_thread = worker

        self.duration_changed.emit(dur_ms)
        self.position_changed.emit(0)
        self.telemetry_changed.emit(tel)
        self.state_changed.emit("playing")
        worker.start()
        return True

    def set_next_gapless_source(
        self,
        source: HiFiTrackSource | None,
        *,
        http_headers: dict[str, str] | None = None,
    ) -> None:
        """Pre-spawn and pre-buffer the next track for sample-accurate gapless transition."""
        old_next: _PreparedTrackStream | None = None
        new_next: _PreparedTrackStream | None = None
        resolved_source = _with_http_headers(source, http_headers) if source is not None else None
        with self._lock:
            old_next = self._next_stream
            self._next_stream = None
            self._next_source = resolved_source
            if resolved_source is not None and not self._shut:
                new_next = self._build_stream(resolved_source, seek_offset_ms=0)
                self._next_stream = new_next
            tel = self._refresh_telemetry_locked()

        if old_next is not None:
            old_next.close()

        self.telemetry_changed.emit(tel)
        if new_next is not None:
            def _on_ready() -> None:
                with self._lock:
                    if self._next_stream is not new_next or self._shut:
                        return
                    ready_gen = self._session_gen
                    updated_tel = self._refresh_telemetry_locked()
                self._emit_telemetry_for_gen(ready_gen, updated_tel)

            new_next.start_prewarm(on_ready=_on_ready)

    def pause(self) -> None:
        with self._lock:
            if self._state != "playing":
                return
            self._pause_event.clear()
            sink = self._active_sink
            self._state = "paused"
        if sink is not None:
            sink.pause()
        self.state_changed.emit("paused")

    def resume(self) -> None:
        with self._lock:
            if self._state != "paused":
                return
            sink = self._active_sink
            self._state = "playing"
            self._pause_event.set()
        if sink is not None:
            sink.resume()
        self.state_changed.emit("playing")

    def seek_ms(self, ms: int) -> bool:
        """Seek within the current track (relative to CUE ``start_ms`` if applicable)."""
        with self._lock:
            source = self._current_source
            if source is None or self._shut:
                return False
            was_paused = self._state == "paused"
            dur = self._duration_ms
            clamped = max(0, int(ms))
            if dur > 0:
                clamped = min(clamped, dur)
            existing_sink = self._active_sink

        # Keep active sink open when format matches to avoid hardware click/reopen.
        self._teardown_playback_only(keep_sink=existing_sink is not None, clear_next=False)
        with self._lock:
            gen = self._session_gen
            if self._shut:
                return False

        stream = self._build_stream(source, seek_offset_ms=clamped)
        sink = existing_sink
        if sink is not None and sink.format_key() == stream.format_key():
            sink.flush()
        else:
            if sink is not None:
                sink.close()
            sink, open_err = self._open_sink_for_stream(stream)
            if sink is None:
                stream.close()
                with self._lock:
                    if self._session_gen != gen or self._shut:
                        return False
                    self._active_sink = None
                    self._active = False
                    self._state = "error"
                    tel = self._refresh_telemetry_locked()
                self.telemetry_changed.emit(tel)
                self.state_changed.emit("error")
                self.error_occurred.emit(open_err or "跳转时无法打开音频输出设备")
                return False

        with self._lock:
            if self._session_gen != gen or self._shut:
                stream.close()
                if sink is not existing_sink:
                    sink.close()
                return False
            self._active_stream = stream
            self._active_sink = sink
            if sink is not existing_sink:
                self._apply_sink_volume_locked(sink, stream)
            self._position_ms = clamped
            self._active = True
            self._state = "paused" if was_paused else "playing"
            self._stop_event = threading.Event()
            self._pause_event = threading.Event()
            if was_paused:
                self._pause_event.clear()
                sink.pause()
            else:
                self._pause_event.set()
                sink.resume()
            tel = self._refresh_telemetry_locked()
            worker = threading.Thread(
                target=self._playback_loop,
                args=(gen, stream, sink, clamped),
                name="hifi-audio-playback",
                daemon=True,
            )
            self._worker_thread = worker

        self.position_changed.emit(clamped)
        self.telemetry_changed.emit(tel)
        self.state_changed.emit("paused" if was_paused else "playing")
        worker.start()
        return True

    def set_volume(self, float_0_1: float) -> None:
        """Set linear volume in ``[0.0, 1.0]``.

        Under ``unity_volume_0db=True`` any non-zero value keeps 0 dB; ``0`` still mutes.
        Non-finite input is treated as silence.
        """
        value = float(float_0_1)
        if not math.isfinite(value):
            value = 0.0
        clamped = max(0.0, min(1.0, value))
        with self._lock:
            if self._config.unity_volume_0db:
                muted = clamped <= _UNITY_EPSILON
                if muted == self._unity_muted:
                    return
                self._unity_muted = muted
            else:
                self._volume = clamped
            self._apply_sink_volume_locked(self._active_sink, self._active_stream)
            tel = self._refresh_telemetry_locked()
        self.telemetry_changed.emit(tel)

    def stop(self) -> None:
        """Stop active playback, cancel gapless pre-buffer, and release audio hardware."""
        with self._lock:
            # Immediately advance generation token and reset all playback/telemetry
            # state before tearing down worker/streams so late callbacks are suppressed.
            self._session_gen += 1
            stop_gen = self._session_gen
            self._stop_event.set()
            self._pause_event.set()
            self._position_ms = 0
            self._duration_ms = 0
            self._active = False
            self._state = "stopped"
            self._current_source = None

            worker = self._worker_thread
            self._worker_thread = None
            active_stream = self._active_stream
            self._active_stream = None
            active_sink = self._active_sink
            self._active_sink = None
            next_stream = self._next_stream
            self._next_stream = None
            self._next_source = None
            tel = self._refresh_telemetry_locked(reset_stream_specs=True)

        if active_stream is not None:
            active_stream.close()
        if next_stream is not None:
            next_stream.close()
        if worker is not None and worker.is_alive() and worker is not threading.current_thread():
            worker.join(timeout=3.0)
        if active_sink is not None:
            active_sink.close()

        with self._lock:
            should_emit = self._session_gen == stop_gen
        if should_emit and _is_qt_alive(self):
            self.position_changed.emit(0)
            self.duration_changed.emit(0)
            self.telemetry_changed.emit(tel)
            self.state_changed.emit("stopped")

    def shutdown(self) -> None:
        """Permanently shut down controller and reap all child FFmpeg processes."""
        with self._lock:
            self._shut = True
        self.stop()

    def _write_chunk_to_sink(
        self,
        sink: _ActiveSink,
        stream: _PreparedTrackStream,
        chunk: bytes,
        stop_ev: threading.Event,
    ) -> int:
        """Write an entire frame-aligned chunk with ring-buffer backpressure and volume handling."""
        if not chunk:
            return 0
        with self._lock:
            eff_vol = self._effective_volume_locked()
        payload = chunk
        muted_at_output = sink.handles_mute and eff_vol <= _UNITY_EPSILON
        if (
            not stream.dop_active
            and not sink.handles_volume_natively
            and not muted_at_output
            and eff_vol < 1.0 - _UNITY_EPSILON
        ):
            payload = scale_pcm_buffer(chunk, eff_vol, stream.sample_format)

        offset = 0
        total = len(payload)
        while offset < total and not stop_ev.is_set():
            while not self._pause_event.is_set() and not stop_ev.is_set():
                time.sleep(0.01)
            if stop_ev.is_set():
                break
            written = sink.write_pcm(payload[offset:])
            if written > 0:
                offset += written
            else:
                lost = sink.lost_reason()
                if lost:
                    # Device vanished while we were waiting on backpressure.
                    raise _SinkLostError(lost)
                time.sleep(0.005)
        return offset

    @staticmethod
    def _rendered_position_ms(stream: _PreparedTrackStream, sink: _ActiveSink, frames_written: int) -> int:
        """Position of the audible output: frames written minus frames still queued in the sink."""
        rendered = max(0, frames_written - sink.pending_frames())
        return int(round(rendered * 1000.0 / max(1, stream.output_sample_rate)))

    def _drain_sink_at_eof(
        self,
        gen: int,
        stream: _PreparedTrackStream,
        sink: _ActiveSink,
        frames_written: int,
        last_emitted_pos: int,
        stop_ev: threading.Event,
    ) -> bool:
        """Wait until ``sink`` has rendered its queue. Returns False if playback was superseded."""
        stall_deadline = time.monotonic() + _EOF_DRAIN_STALL_TIMEOUT_S
        last_pending = -1
        while not stop_ev.is_set():
            if not self._pause_event.is_set():
                # Paused: the device holds its queue; never finish early.
                stall_deadline = time.monotonic() + _EOF_DRAIN_STALL_TIMEOUT_S
                time.sleep(0.01)
                continue
            lost = sink.lost_reason()
            if lost:
                raise _SinkLostError(lost)
            pending = sink.pending_frames()
            pos_ms = self._rendered_position_ms(stream, sink, frames_written)
            if pos_ms != last_emitted_pos:
                if not self._emit_position_for_gen(gen, pos_ms):
                    return False
                last_emitted_pos = pos_ms
            if sink.is_drained():
                break
            if pending != last_pending:
                last_pending = pending
                stall_deadline = time.monotonic() + _EOF_DRAIN_STALL_TIMEOUT_S
            elif time.monotonic() >= stall_deadline:
                logger.debug("hifi_audio_pipeline: output drain stalled; finishing track")
                break
            time.sleep(0.005)
        return not stop_ev.is_set() and self._is_generation_current(gen)

    def _playback_loop(
        self,
        gen: int,
        initial_stream: _PreparedTrackStream,
        initial_sink: _ActiveSink,
        initial_offset_ms: int,
    ) -> None:
        stream = initial_stream
        sink = initial_sink
        stop_ev = self._stop_event
        frames_written = int(round(initial_offset_ms * stream.output_sample_rate / 1000.0))
        last_emitted_pos = initial_offset_ms
        needs_soft_fade = (
            self._wasapi_factory is None
            and self._sink_factory is None
            and not stream.dop_active
            and not self._config.unity_volume_0db
        )

        try:
            while not stop_ev.is_set():
                while not self._pause_event.is_set() and not stop_ev.is_set():
                    time.sleep(0.01)
                if stop_ev.is_set():
                    break

                chunk = stream.read_chunk()
                if chunk:
                    if needs_soft_fade:
                        chunk = apply_soft_fade_in(
                            chunk,
                            sample_rate=stream.output_sample_rate,
                            channels=stream.channels,
                            sample_format=stream.sample_format,
                            ramp_ms=25.0,
                        )
                        needs_soft_fade = False
                    written = self._write_chunk_to_sink(sink, stream, chunk, stop_ev)
                    if stop_ev.is_set():
                        break
                    if written > 0:
                        frames_written += written // stream.frame_bytes
                        pos_ms = self._rendered_position_ms(stream, sink, frames_written)
                        if pos_ms - last_emitted_pos >= _POSITION_EMIT_STEP_MS:
                            last_emitted_pos = pos_ms
                            if not self._emit_position_for_gen(gen, pos_ms):
                                return
                    continue

                # Stream ended (either error or clean EOF).
                if stop_ev.is_set():
                    break

                if stream.error:
                    err_msg = stream.error
                    stream.close()
                    with self._lock:
                        if self._session_gen != gen or self._shut:
                            return
                        self._active_stream = None
                        old_sink = self._active_sink
                        self._active_sink = None
                        self._active = False
                        self._state = "error"
                        tel = self._refresh_telemetry_locked()
                    if old_sink is not None:
                        old_sink.close()
                    self._emit_telemetry_for_gen(gen, tel)
                    self._emit_state_for_gen(gen, "error")
                    self._emit_error_for_gen(gen, err_msg)
                    return

                # Clean EOF of current track: emit final position and check gapless next!
                final_pos = self._rendered_position_ms(stream, sink, frames_written)
                if final_pos != last_emitted_pos:
                    if not self._emit_position_for_gen(gen, final_pos):
                        stream.close()
                        return
                    last_emitted_pos = final_pos

                stream.close()

                with self._lock:
                    if self._session_gen != gen or self._shut:
                        return
                    next_stream = self._next_stream
                    next_source = self._next_source
                    self._next_stream = None
                    self._next_source = None

                if next_stream is None or next_source is None:
                    # End of queue: let the device play out every queued frame
                    # (honouring pause) before closing it and emitting track_finished.
                    if not self._drain_sink_at_eof(gen, stream, sink, frames_written, last_emitted_pos, stop_ev):
                        return
                    with self._lock:
                        if self._session_gen != gen or self._shut:
                            return
                        self._active_stream = None
                        old_sink = self._active_sink
                        self._active_sink = None
                        self._active = False
                        self._state = "stopped"
                        tel = self._refresh_telemetry_locked()
                    if old_sink is not None:
                        old_sink.close()
                    self._emit_telemetry_for_gen(gen, tel)
                    self._emit_state_for_gen(gen, "stopped")
                    self._emit_track_finished_for_gen(gen)
                    return

                # Gapless transition to next track!
                next_stream.handoff_from_prewarm()
                same_hw_format = sink.format_key() == next_stream.format_key()
                if not same_hw_format:
                    # Sample rate / channel / DoP changed: switch hardware clock cleanly.
                    sink.close()
                    new_sink, open_err = self._open_sink_for_stream(next_stream)
                    if new_sink is None:
                        next_stream.close()
                        with self._lock:
                            if self._session_gen != gen or self._shut:
                                return
                            self._active_stream = None
                            self._active_sink = None
                            self._active = False
                            self._state = "error"
                            tel = self._refresh_telemetry_locked()
                        self._emit_telemetry_for_gen(gen, tel)
                        self._emit_state_for_gen(gen, "error")
                        self._emit_error_for_gen(gen, open_err or "切歌时无法重新打开音频输出设备")
                        return
                    sink = new_sink
                    with self._lock:
                        self._apply_sink_volume_locked(sink, next_stream)

                stream = next_stream
                frames_written = 0
                last_emitted_pos = 0
                transition_id = next_source.track_id or next_source.source_uri
                with self._lock:
                    if self._session_gen != gen or self._shut:
                        stream.close()
                        return
                    self._current_source = next_source
                    self._active_stream = stream
                    self._active_sink = sink
                    self._duration_ms = stream.duration_ms
                    self._position_ms = 0
                    self._active = True
                    tel = self._refresh_telemetry_locked()

                self._emit_duration_for_gen(gen, stream.duration_ms)
                self._emit_position_for_gen(gen, 0)
                self._emit_telemetry_for_gen(gen, tel)
                self._emit_gapless_for_gen(gen, transition_id)
        except Exception as exc:  # noqa: BLE001
            logger.debug("hifi_audio_pipeline: playback loop terminated with error: %s", type(exc).__name__)
            stream.close()
            with self._lock:
                if self._session_gen != gen or self._shut:
                    return
                self._active_stream = None
                old_sink = self._active_sink
                self._active_sink = None
                self._active = False
                self._state = "error"
                tel = self._refresh_telemetry_locked()
            if old_sink is not None:
                old_sink.close()
            self._emit_telemetry_for_gen(gen, tel)
            self._emit_state_for_gen(gen, "error")
            self._emit_error_for_gen(gen, str(exc))


__all__ = [
    "DSD_EXTENSIONS",
    "HiFiPipelineConfig",
    "HiFiPipelineTelemetry",
    "HiFiPlaybackController",
    "HiFiTrackSource",
    "SUPPORTED_HIFI_EXTENSIONS",
    "VALID_SAMPLE_FORMATS",
    "active_ffmpeg_process_count",
    "apply_soft_fade_in",
    "build_ffmpeg_decode_command",
    "convert_pcm_for_wasapi_format",
    "format_ffmpeg_http_headers",
    "resolve_bundled_ffmpeg",
    "scale_pcm_buffer",
]
