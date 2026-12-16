"""Spectral lossless authenticity verifier, EBU R128 ReplayGain scanner & fast remote header probe.

Provides three independent, bounded capabilities:
1. ``inspect_header_bytes``: pure-Python audio header parser (FLAC, WAV, AIFF,
   DSF, DFF, ALAC/AAC-in-M4A, MP3, AAC ADTS, Ogg Opus/Vorbis/FLAC, APE).
2. ``probe_remote_stream_header``: SSRF-safe, DNS-pinned HTTP Range probe
   (<= 64 KiB) that extracts real container/codec/sample-rate/bit-depth/bitrate
   specs without downloading the full media file.
3. ``verify_lossless_authenticity``: bundled FFmpeg 7.1 single-pass multi-band
   FIR spectral analyzer (``sinc`` + ``afir`` + ``astats``) paired with
   ``ebur128=peak=true`` loudness & ReplayGain calculation.
"""
from __future__ import annotations

import base64
from collections.abc import Mapping
from dataclasses import dataclass
import http.client
import inspect
import ipaddress
import math
import os
from pathlib import Path
import re
import socket
import ssl
import stat
import struct
import subprocess
import tempfile
import time
from typing import Any
from urllib.parse import unquote, urljoin, urlsplit

from .alac_quality import sniff_alac_cookie_bytes
from .audio_quality import _check_cancel, _decode_ieee_extended80
from .live_catalog import PublicHTTPURLError, resolve_public_addresses, validate_public_http_url


MAX_REMOTE_PROBE_BYTES = 65536
DEFAULT_REMOTE_PROBE_TIMEOUT = 1.2
DEFAULT_SAMPLE_DURATION_S = 12.0
MAX_SAMPLE_DURATION_S = 120.0
REPLAYGAIN_REFERENCE_LUFS = -18.0
REPLAYGAIN_CLAMP_DB = 12.0
_MAX_REDIRECTS = 3
_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) COZONE-AudioProbe/1.0"
_CONTENT_RANGE_RE = re.compile(r"bytes\s+(\d+)-(\d+)/(\d+|\*)", re.IGNORECASE)
_STREAM_AUDIO_RE = re.compile(
    r"Stream\s+#\d+:\d+(?:\[[^\]]*\])?(?:\([^)]*\))?:\s*Audio:\s*([A-Za-z0-9_]+).*?,\s*(\d+)\s*Hz,\s*([^,]+),\s*([^,\r\n]+)",
    re.IGNORECASE,
)
_ASTATS_BAND_RE = re.compile(r"\[astats@band_([a-z0-9_]+)\s*@")
_RMS_DB_RE = re.compile(r"RMS level dB:\s*([+-]?\d+(?:\.\d+)?|-?inf|nan)", re.IGNORECASE)
_EBUR_SUMMARY_RE = re.compile(r"\[ebur128@eb\s*@[^\]]*\]\s*Summary:", re.IGNORECASE)
_EBUR_I_RE = re.compile(r"\bI:\s*([+-]?\d+(?:\.\d+)?|-?inf)\s*LUFS", re.IGNORECASE)
_EBUR_LRA_RE = re.compile(r"\bLRA:\s*([+-]?\d+(?:\.\d+)?|-?inf)\s*LU\b", re.IGNORECASE)
_EBUR_PEAK_RE = re.compile(r"\bPeak:\s*([+-]?\d+(?:\.\d+)?|-?inf)\s*dBFS", re.IGNORECASE)

_PCM_GUID = bytes.fromhex("0100000000001000800000aa00389b71")
_IEEE_FLOAT_GUID = bytes.fromhex("0300000000001000800000aa00389b71")

_ADTS_RATES = (
    96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050, 16000, 12000, 11025, 8000, 7350
)
_MPEG_RATES = {
    3: (44100, 48000, 32000),  # MPEG 1
    2: (22050, 24000, 16000),  # MPEG 2
    0: (11025, 12000, 8000),   # MPEG 2.5
}
# (is_mpeg1, layer_id) -> bitrate kbps indexed by bitrate_idx (0..15)
_MPEG_BITRATES = {
    (True, 3): (0, 32, 64, 96, 128, 160, 192, 224, 256, 288, 320, 352, 384, 416, 448, 0),   # V1 L1
    (True, 2): (0, 32, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384, 0),      # V1 L2
    (True, 1): (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0),       # V1 L3
    (False, 3): (0, 32, 48, 56, 64, 80, 96, 112, 128, 144, 160, 176, 192, 224, 256, 0),     # V2 L1
    (False, 2): (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0),          # V2 L2
    (False, 1): (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0),          # V2 L3
}
_LOSSY_CODECS = frozenset({
    "mp1", "mp2", "mp3", "aac", "opus", "vorbis", "wmav1", "wmav2", "wmapro",
    "amr_nb", "amr_wb", "ac3", "eac3", "pcm_alaw", "pcm_mulaw", "dts",
})
_LOSSLESS_CODECS = frozenset({
    "flac", "alac", "ape", "dsd", "dsd_lsbf", "dsd_msbf", "dsd_lsbf_planar", "dsd_msbf_planar",
    "wav", "aiff", "tta", "tak", "shorten", "mlp", "truehd",
})

AUTHENTICITY_VERDICTS: tuple[str, ...] = (
    "TRUE_HIRES_MASTER",
    "TRUE_CD_LOSSLESS",
    "UPSAMPLED_CD_IN_HIRES",
    "SUSPECT_TRANSCODED_LOSSY",
    "LOSSY_SOURCE",
    "UNVERIFIED",
)

_VERDICT_ZH: dict[str, str] = {
    "TRUE_HIRES_MASTER": "真 Hi-Res 高解析无损",
    "TRUE_CD_LOSSLESS": "真 CD 级无损",
    "UPSAMPLED_CD_IN_HIRES": "疑似升频高解析（有效频宽接近 CD 级）",
    "SUSPECT_TRANSCODED_LOSSY": "疑似有损转制假无损",
    "LOSSY_SOURCE": "有损音频编码",
    "UNVERIFIED": "未能完成频谱真伪核验",
}


@dataclass(frozen=True)
class StreamTechnicalSpec:
    codec: str
    container: str
    sample_rate: int
    bit_depth: int
    channels: int
    bitrate_kbps: int
    lossless: bool
    is_hires: bool
    is_dsd: bool
    dsd_rate_label: str = ""
    verified_header: bool = False
    badge_text: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "codec": self.codec,
            "container": self.container,
            "sample_rate": self.sample_rate,
            "bit_depth": self.bit_depth,
            "channels": self.channels,
            "bitrate_kbps": self.bitrate_kbps,
            "lossless": self.lossless,
            "is_hires": self.is_hires,
            "is_dsd": self.is_dsd,
            "dsd_rate_label": self.dsd_rate_label,
            "verified_header": self.verified_header,
            "badge_text": self.badge_text,
        }


@dataclass(frozen=True)
class AuthenticityReport:
    verdict: str
    verdict_zh: str
    confidence: float
    sample_rate: int
    bit_depth: int
    cutoff_khz: float
    band_db: dict[str, float]
    integrated_lufs: float | None
    true_peak_dbtp: float | None
    dynamic_range_lra: float | None
    replaygain_track_db: float | None
    summary_zh: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "verdict_zh": self.verdict_zh,
            "confidence": self.confidence,
            "sample_rate": self.sample_rate,
            "bit_depth": self.bit_depth,
            "cutoff_khz": self.cutoff_khz,
            "band_db": dict(self.band_db),
            "integrated_lufs": self.integrated_lufs,
            "true_peak_dbtp": self.true_peak_dbtp,
            "dynamic_range_lra": self.dynamic_range_lra,
            "replaygain_track_db": self.replaygain_track_db,
            "summary_zh": self.summary_zh,
        }


def _dsd_rate_label(sample_rate: int) -> str:
    if sample_rate >= 44_000_000:
        return "DSD1024"
    if sample_rate >= 22_000_000:
        return "DSD512"
    if sample_rate >= 11_000_000:
        return "DSD256"
    if sample_rate >= 5_500_000:
        return "DSD128"
    if sample_rate >= 2_700_000:
        return "DSD64"
    return "DSD" if sample_rate > 0 else ""


def _format_khz(sample_rate: int) -> str:
    khz = sample_rate / 1000.0
    if abs(khz - round(khz)) < 0.05:
        return f"{int(round(khz))}kHz"
    return f"{khz:.1f}kHz"


def _format_dsd_mhz(sample_rate: int) -> str:
    return f"{sample_rate / 1_000_000.0:.1f}MHz"


def format_spec_badge(
    *,
    codec: str,
    container: str,
    sample_rate: int,
    bit_depth: int,
    bitrate_kbps: int,
    lossless: bool,
    is_hires: bool,
    is_dsd: bool,
    dsd_rate_label: str = "",
    verified_header: bool = True,
) -> str:
    """Format a concise technical badge like ``Hi-Res · 24bit/96kHz`` or ``DSD64 · 1bit/2.8MHz``."""
    if not verified_header:
        return ""
    if is_dsd:
        label = dsd_rate_label or _dsd_rate_label(sample_rate) or "DSD"
        if sample_rate > 0:
            return f"{label} · 1bit/{_format_dsd_mhz(sample_rate)}"
        return label
    if lossless and is_hires:
        if bit_depth > 0 and sample_rate > 0:
            return f"Hi-Res · {bit_depth}bit/{_format_khz(sample_rate)}"
        if sample_rate > 0:
            return f"Hi-Res · {_format_khz(sample_rate)}"
        return "Hi-Res"
    if lossless:
        c_low = (codec or "").lower()
        if c_low.startswith("pcm_") and container:
            tag = container.upper()
        else:
            tag = (codec or container or "LOSSLESS").upper()
        if bit_depth > 0 and sample_rate > 0:
            return f"{tag} · {bit_depth}bit/{_format_khz(sample_rate)}"
        if sample_rate > 0:
            return f"{tag} · {_format_khz(sample_rate)}"
        return tag
    tag = (codec or container or "AUDIO").upper()
    if bitrate_kbps > 0:
        return f"{tag} · {bitrate_kbps}k"
    if sample_rate > 0:
        return f"{tag} · {_format_khz(sample_rate)}"
    return tag


def _make_spec(
    *,
    codec: str,
    container: str,
    sample_rate: int,
    bit_depth: int,
    channels: int,
    bitrate_kbps: int,
    lossless: bool,
    is_dsd: bool = False,
    dsd_rate_label: str = "",
    verified_header: bool = True,
) -> StreamTechnicalSpec:
    eff_dsd_label = dsd_rate_label or (_dsd_rate_label(sample_rate) if is_dsd else "")
    is_hires = bool(is_dsd or (lossless and (bit_depth >= 24 or sample_rate > 48000)))
    badge = format_spec_badge(
        codec=codec,
        container=container,
        sample_rate=sample_rate,
        bit_depth=bit_depth,
        bitrate_kbps=bitrate_kbps,
        lossless=lossless,
        is_hires=is_hires,
        is_dsd=is_dsd,
        dsd_rate_label=eff_dsd_label,
        verified_header=verified_header,
    )
    return StreamTechnicalSpec(
        codec=codec,
        container=container,
        sample_rate=int(sample_rate),
        bit_depth=int(bit_depth),
        channels=int(channels),
        bitrate_kbps=max(0, int(bitrate_kbps)),
        lossless=bool(lossless),
        is_hires=is_hires,
        is_dsd=bool(is_dsd),
        dsd_rate_label=eff_dsd_label,
        verified_header=bool(verified_header),
        badge_text=badge,
    )


def _container_hint_from_url(url_hint: str) -> str:
    if not url_hint:
        return ""
    try:
        path = urlsplit(str(url_hint)).path or str(url_hint)
    except ValueError:
        path = str(url_hint)
    ext = Path(path).suffix.lstrip(".").lower()
    if ext in {"flac", "wav", "aiff", "aif", "dsf", "dff", "m4a", "mp4", "mp3", "aac", "ogg", "opus", "ape"}:
        return "aiff" if ext == "aif" else ("m4a" if ext == "mp4" else ext)
    return ""


def _skip_id3v2(raw: bytes) -> int:
    if len(raw) >= 10 and raw[:3] == b"ID3" and raw[3] < 0xFF and raw[4] < 0xFF:
        if all((b & 0x80) == 0 for b in raw[6:10]):
            tag_size = (
                ((raw[6] & 0x7F) << 21)
                | ((raw[7] & 0x7F) << 14)
                | ((raw[8] & 0x7F) << 7)
                | (raw[9] & 0x7F)
            )
            footer = 10 if (raw[5] & 0x10) else 0
            return 10 + tag_size + footer
    return 0


def _compute_bitrate_kbps(
    *,
    content_length: int,
    buffer_len: int,
    sample_rate: int,
    total_samples: int,
    channels: int = 2,
    bit_depth: int = 16,
) -> int:
    if sample_rate <= 0 or total_samples <= 0:
        return 0
    duration_s = total_samples / float(sample_rate)
    if duration_s <= 0.0:
        return 0
    if content_length > 0:
        return int(round((content_length * 8.0) / (duration_s * 1000.0)))
    # When caller passes a complete local file without content_length, estimate
    # only if the ratio is physically plausible for an entire stream.
    if buffer_len > 0:
        candidate = (buffer_len * 8.0) / (duration_s * 1000.0)
        uncompressed_kbps = (sample_rate * max(channels, 1) * max(bit_depth, 1)) / 1000.0
        if 64.0 <= candidate <= max(uncompressed_kbps * 1.25, 16000.0):
            return int(round(candidate))
    return 0


def _parse_flac_streaminfo(
    info: bytes,
    *,
    container: str,
    content_length: int,
    buffer_len: int,
) -> StreamTechnicalSpec | None:
    if len(info) < 34:
        return None
    min_block, max_block = struct.unpack_from(">HH", info, 0)
    packed = int.from_bytes(info[10:18], "big")
    sample_rate = (packed >> 44) & 0xFFFFF
    channels = ((packed >> 41) & 0x7) + 1
    bit_depth = ((packed >> 36) & 0x1F) + 1
    total_samples = packed & 0xFFFFFFFFF
    if not (16 <= min_block <= max_block <= 65535) or sample_rate <= 0 or not (4 <= bit_depth <= 32):
        return None
    bitrate_kbps = _compute_bitrate_kbps(
        content_length=content_length,
        buffer_len=buffer_len,
        sample_rate=sample_rate,
        total_samples=total_samples,
        channels=channels,
        bit_depth=bit_depth,
    )
    return _make_spec(
        codec="flac",
        container=container,
        sample_rate=sample_rate,
        bit_depth=bit_depth,
        channels=channels,
        bitrate_kbps=bitrate_kbps,
        lossless=True,
        verified_header=True,
    )


def _parse_flac_bytes(raw: bytes, pos: int, content_length: int) -> StreamTechnicalSpec | None:
    if pos + 42 > len(raw) or raw[pos : pos + 4] != b"fLaC":
        return None
    btype = raw[pos + 4] & 0x7F
    blen = int.from_bytes(raw[pos + 5 : pos + 8], "big")
    if btype != 0 or blen != 34:
        return None
    return _parse_flac_streaminfo(
        raw[pos + 8 : pos + 42],
        container="flac",
        content_length=content_length,
        buffer_len=len(raw) - pos,
    )


def _parse_wave_bytes(raw: bytes) -> StreamTechnicalSpec | None:
    if len(raw) < 28 or raw[:4] not in (b"RIFF", b"RIFX") or raw[8:12] != b"WAVE":
        return None
    order = "<" if raw[:4] == b"RIFF" else ">"
    offset = 12
    for _ in range(64):
        if offset + 8 > len(raw):
            break
        cid = raw[offset : offset + 4]
        csz = struct.unpack_from(order + "I", raw, offset + 4)[0]
        body_start = offset + 8
        if cid == b"fmt ":
            if csz < 16 or body_start + 16 > len(raw):
                return None
            fmt = raw[body_start : min(body_start + csz, len(raw))]
            tag, channels, sample_rate, byte_rate, block_align, storage = struct.unpack_from(
                order + "HHIIHH", fmt, 0
            )
            if not (1 <= channels <= 256 and 1 <= sample_rate <= 1_048_575):
                return None
            depth = storage
            if tag == 0xFFFE:
                if order != "<" or len(fmt) < 40:
                    return None
                extra, valid_bits = struct.unpack_from("<HH", fmt, 16)
                guid = fmt[24:40]
                if extra < 22 or not (1 <= valid_bits <= storage):
                    return None
                depth = valid_bits
                if guid == _PCM_GUID:
                    tag = 1
                elif guid == _IEEE_FLOAT_GUID:
                    tag = 3
                else:
                    return None
            bitrate_kbps = (
                int(round((byte_rate * 8.0) / 1000.0))
                if byte_rate > 0
                else int(round((sample_rate * channels * max(storage, 1)) / 1000.0))
            )
            if tag == 1:
                if storage not in (8, 16, 24, 32):
                    return None
                codec = "pcm_u8" if storage == 8 else f"pcm_s{storage}{'le' if order == '<' else 'be'}"
                return _make_spec(
                    codec=codec,
                    container="wav",
                    sample_rate=sample_rate,
                    bit_depth=depth,
                    channels=channels,
                    bitrate_kbps=bitrate_kbps,
                    lossless=True,
                    verified_header=True,
                )
            if tag == 3 and storage in (32, 64):
                codec = f"pcm_f{storage}{'le' if order == '<' else 'be'}"
                return _make_spec(
                    codec=codec,
                    container="wav",
                    sample_rate=sample_rate,
                    bit_depth=depth,
                    channels=channels,
                    bitrate_kbps=bitrate_kbps,
                    lossless=True,
                    verified_header=True,
                )
            if tag in (6, 7):
                codec = "pcm_alaw" if tag == 6 else "pcm_mulaw"
                return _make_spec(
                    codec=codec,
                    container="wav",
                    sample_rate=sample_rate,
                    bit_depth=storage,
                    channels=channels,
                    bitrate_kbps=bitrate_kbps,
                    lossless=False,
                    verified_header=True,
                )
            return None
        next_off = body_start + csz + (csz & 1)
        if next_off <= offset or next_off > len(raw):
            break
        offset = next_off
    return None


def _parse_aiff_bytes(raw: bytes) -> StreamTechnicalSpec | None:
    if len(raw) < 38 or raw[:4] != b"FORM" or raw[8:12] not in (b"AIFF", b"AIFC"):
        return None
    form_type = raw[8:12]
    offset = 12
    for _ in range(64):
        if offset + 8 > len(raw):
            break
        cid = raw[offset : offset + 4]
        csz = struct.unpack_from(">I", raw, offset + 4)[0]
        body_start = offset + 8
        if cid == b"COMM":
            if csz < 18 or body_start + 18 > len(raw):
                return None
            comm = raw[body_start : min(body_start + csz, len(raw))]
            channels, _num_frames, bits = struct.unpack_from(">HIH", comm, 0)
            try:
                sample_rate = _decode_ieee_extended80(comm[8:18])
            except ValueError:
                return None
            if not (1 <= channels <= 256 and 1 <= sample_rate <= 1_048_575):
                return None
            compression = b"NONE"
            if form_type == b"AIFC":
                if len(comm) < 22:
                    return None
                compression = comm[18:22]
            if compression in (b"ulaw", b"ULAW", b"alaw", b"ALAW"):
                codec = "pcm_mulaw" if compression.lower() == b"ulaw" else "pcm_alaw"
                return _make_spec(
                    codec=codec,
                    container="aiff",
                    sample_rate=sample_rate,
                    bit_depth=8,
                    channels=channels,
                    bitrate_kbps=int(round((sample_rate * channels * 8) / 1000.0)),
                    lossless=False,
                    verified_header=True,
                )
            if compression in (b"fl32", b"FL32", b"fl64", b"FL64"):
                depth = 64 if compression.lower() == b"fl64" else 32
                return _make_spec(
                    codec=f"pcm_f{depth}be",
                    container="aiff",
                    sample_rate=sample_rate,
                    bit_depth=depth,
                    channels=channels,
                    bitrate_kbps=int(round((sample_rate * channels * depth) / 1000.0)),
                    lossless=True,
                    verified_header=True,
                )
            if compression not in (b"NONE", b"sowt") or bits not in (8, 16, 24, 32):
                return None
            endian = "le" if compression == b"sowt" else "be"
            codec = "pcm_s8" if bits == 8 else f"pcm_s{bits}{endian}"
            return _make_spec(
                codec=codec,
                container="aiff",
                sample_rate=sample_rate,
                bit_depth=bits,
                channels=channels,
                bitrate_kbps=int(round((sample_rate * channels * bits) / 1000.0)),
                lossless=True,
                verified_header=True,
            )
        next_off = body_start + csz + (csz & 1)
        if next_off <= offset or next_off > len(raw):
            break
        offset = next_off
    return None


def _parse_dsf_bytes(raw: bytes) -> StreamTechnicalSpec | None:
    if len(raw) < 72 or raw[:4] != b"DSD ":
        return None
    dsd_chunk_size = struct.unpack_from("<Q", raw, 4)[0]
    fmt_off = int(dsd_chunk_size) if dsd_chunk_size == 28 else 28
    if fmt_off + 44 > len(raw) or raw[fmt_off : fmt_off + 4] != b"fmt ":
        return None
    fmt_size = struct.unpack_from("<Q", raw, fmt_off + 4)[0]
    if fmt_size < 52:
        return None
    fmt_ver, fmt_kind, _ch_type, channels, sample_rate, bits = struct.unpack_from("<IIIIII", raw, fmt_off + 12)
    if fmt_ver != 1 or fmt_kind != 0 or not (1 <= channels <= 256) or not (1_000_000 <= sample_rate <= 49_152_000):
        return None
    if bits not in (1, 8):
        return None
    bitrate_kbps = int(round((sample_rate * channels) / 1000.0))
    return _make_spec(
        codec="dsd",
        container="dsf",
        sample_rate=sample_rate,
        bit_depth=1,
        channels=channels,
        bitrate_kbps=bitrate_kbps,
        lossless=True,
        is_dsd=True,
        verified_header=True,
    )


def _parse_dff_bytes(raw: bytes) -> StreamTechnicalSpec | None:
    if len(raw) < 24 or raw[:4] != b"FRM8" or raw[12:16] != b"DSD ":
        return None
    sample_rate = 0
    channels = 0
    offset = 16
    for _ in range(64):
        if offset + 12 > len(raw):
            break
        cid = raw[offset : offset + 4]
        csz = struct.unpack_from(">Q", raw, offset + 4)[0]
        body_start = offset + 12
        body_end = min(body_start + csz, len(raw))
        if cid == b"PROP" and body_start + 4 <= body_end and raw[body_start : body_start + 4] == b"SND ":
            sub = body_start + 4
            for _s in range(64):
                if sub + 12 > body_end:
                    break
                sid = raw[sub : sub + 4]
                ssz = struct.unpack_from(">Q", raw, sub + 4)[0]
                sbody = sub + 12
                if sid == b"FS  " and ssz == 4 and sbody + 4 <= body_end:
                    sample_rate = struct.unpack_from(">I", raw, sbody)[0]
                elif sid == b"CHNL" and ssz >= 2 and sbody + 2 <= body_end:
                    channels = struct.unpack_from(">H", raw, sbody)[0]
                next_sub = sbody + ssz + (ssz & 1)
                if next_sub <= sub or next_sub > body_end:
                    break
                sub = next_sub
        elif cid == b"FS  " and csz == 4 and body_start + 4 <= body_end:
            sample_rate = struct.unpack_from(">I", raw, body_start)[0]
        elif cid == b"CHNL" and csz >= 2 and body_start + 2 <= body_end:
            channels = struct.unpack_from(">H", raw, body_start)[0]
        next_off = body_start + csz + (csz & 1)
        if next_off <= offset or next_off > len(raw):
            break
        offset = next_off
    if not (1_000_000 <= sample_rate <= 49_152_000):
        return None
    bitrate_kbps = int(round((sample_rate * channels) / 1000.0)) if channels > 0 else 0
    return _make_spec(
        codec="dsd",
        container="dff",
        sample_rate=sample_rate,
        bit_depth=1,
        channels=channels,
        bitrate_kbps=bitrate_kbps,
        lossless=True,
        is_dsd=True,
        verified_header=True,
    )


def _iter_bmff_boxes(data: bytes, start: int, end: int, budget: list[int]):
    offset = start
    limit = min(end, len(data))
    while offset + 8 <= limit and budget[0] > 0:
        budget[0] -= 1
        size, kind = struct.unpack_from(">I4s", data, offset)
        header = 8
        if size == 1:
            if offset + 16 > limit:
                break
            size = struct.unpack_from(">Q", data, offset + 8)[0]
            header = 16
        elif size == 0:
            size = limit - offset
        if size < header:
            break
        box_end = offset + size
        truncated = box_end > limit
        yield kind, offset + header, min(box_end, limit), truncated
        if truncated or box_end <= offset:
            break
        offset = box_end


def _parse_esds_aac(raw: bytes) -> tuple[int, int, int]:
    """Extract (sample_rate, channels, avg_bitrate_bps) from an MP4 ``esds`` box body."""
    sample_rate = 0
    channels = 0
    avg_bitrate = 0
    # Skip 4-byte version/flags
    pos = 4
    limit = len(raw)

    def _read_len(idx: int) -> tuple[int, int]:
        val = 0
        for _ in range(4):
            if idx >= limit:
                return val, idx
            b = raw[idx]
            idx += 1
            val = (val << 7) | (b & 0x7F)
            if not (b & 0x80):
                break
        return val, idx

    while pos + 2 < limit:
        tag = raw[pos]
        pos += 1
        length, pos = _read_len(pos)
        if tag == 0x03:  # ES_DescrTag
            if pos + 3 > limit:
                break
            flags = raw[pos + 2]
            pos += 3
            if flags & 0x80:
                pos += 2
            if flags & 0x40:
                if pos >= limit:
                    break
                pos += 1 + raw[pos]
            if flags & 0x20:
                pos += 2
        elif tag == 0x04:  # DecoderConfigDescrTag
            if pos + 13 > limit:
                break
            _obj_type = raw[pos]
            max_br, avg_br = struct.unpack_from(">II", raw, pos + 5)
            avg_bitrate = avg_br or max_br
            pos += 13
        elif tag == 0x05:  # DecSpecificInfoTag (AudioSpecificConfig)
            if pos + 2 <= limit:
                b0, b1 = raw[pos], raw[pos + 1]
                obj = (b0 >> 3) & 0x1F
                if obj != 31:
                    sr_idx = ((b0 & 0x07) << 1) | ((b1 >> 7) & 0x01)
                    ch_cfg = (b1 >> 3) & 0x0F
                    if 0 <= sr_idx < len(_ADTS_RATES):
                        sample_rate = _ADTS_RATES[sr_idx]
                    if 1 <= ch_cfg <= 7:
                        channels = 8 if ch_cfg == 7 else ch_cfg
            break
        else:
            pos += max(length, 1)
    return sample_rate, channels, avg_bitrate


def _parse_mp4_bytes(raw: bytes, content_length: int) -> StreamTechnicalSpec | None:
    if len(raw) < 16 or raw[4:8] != b"ftyp":
        return None
    # Extract duration from mvhd / mdhd if available for bitrate calculation
    duration_s = 0.0
    budget = [300]
    for kind, body, box_end, _trunc in _iter_bmff_boxes(raw, 0, len(raw), budget):
        if kind != b"moov":
            continue
        for ckind, cbody, cend, ctrunc in _iter_bmff_boxes(raw, body, box_end, budget):
            if ckind == b"mvhd" and not ctrunc and cend - cbody >= 24:
                ver = raw[cbody]
                if ver == 0 and cend - cbody >= 20:
                    scale, dur = struct.unpack_from(">II", raw, cbody + 12)
                    if scale > 0 and dur > 0:
                        duration_s = dur / float(scale)
                elif ver == 1 and cend - cbody >= 32:
                    scale = struct.unpack_from(">I", raw, cbody + 20)[0]
                    dur = struct.unpack_from(">Q", raw, cbody + 24)[0]
                    if scale > 0 and dur > 0:
                        duration_s = dur / float(scale)

    # 1. ALAC (faststart M4A/MP4) via bounded cookie walk
    alac = sniff_alac_cookie_bytes(raw)
    if alac is not None:
        sr = alac["sample_rate"]
        depth = alac["bit_depth"]
        ch = alac["channels"]
        br_kbps = int(round(alac["avg_bitrate"] / 1000.0)) if alac["avg_bitrate"] > 0 else 0
        if br_kbps == 0 and duration_s > 0.0 and content_length > 0:
            br_kbps = int(round((content_length * 8.0) / (duration_s * 1000.0)))
        return _make_spec(
            codec="alac",
            container="m4a",
            sample_rate=sr,
            bit_depth=depth,
            channels=ch,
            bitrate_kbps=br_kbps,
            lossless=True,
            verified_header=True,
        )

    # 2. Walk moov -> trak -> mdia -> minf -> stbl -> stsd for fLaC or mp4a (AAC)
    budget = [300]

    def _find_stsd(start: int, end: int, path: tuple[bytes, ...]):
        if not path:
            return None
        target, rest = path[0], path[1:]
        for k, b, e, _t in _iter_bmff_boxes(raw, start, end, budget):
            if k != target:
                continue
            if rest:
                res = _find_stsd(b, e, rest)
                if res is not None:
                    return res
            else:
                return (b, e)
        return None

    stsd_span = _find_stsd(0, len(raw), (b"moov", b"trak", b"mdia", b"minf", b"stbl", b"stsd"))
    if stsd_span is not None:
        sb, se = stsd_span
        if se - sb >= 16:
            for e_kind, e_body, e_end, _et in _iter_bmff_boxes(raw, sb + 8, se, budget):
                if e_kind == b"fLaC" and e_end - e_body >= 28:
                    for ck, cb, ce, ct in _iter_bmff_boxes(raw, e_body + 28, e_end, budget):
                        if ck == b"dfLa" and not ct and ce - cb >= 42:
                            spec = _parse_flac_streaminfo(
                                raw[cb + 8 : cb + 42],
                                container="m4a",
                                content_length=content_length,
                                buffer_len=len(raw),
                            )
                            if spec is not None:
                                return spec
                elif e_kind == b"mp4a" and e_end - e_body >= 28:
                    ch_outer = struct.unpack_from(">H", raw, e_body + 16)[0]
                    sr_outer = struct.unpack_from(">H", raw, e_body + 24)[0]
                    es_sr, es_ch, es_br = 0, 0, 0
                    for ck, cb, ce, ct in _iter_bmff_boxes(raw, e_body + 28, e_end, budget):
                        if ck == b"esds" and not ct:
                            es_sr, es_ch, es_br = _parse_esds_aac(raw[cb:ce])
                        elif ck == b"btrt" and not ct and ce - cb == 12 and es_br == 0:
                            _buf, max_br, avg_br = struct.unpack_from(">III", raw, cb)
                            es_br = avg_br or max_br
                    sr = es_sr or sr_outer
                    ch = es_ch or ch_outer
                    br_kbps = int(round(es_br / 1000.0)) if es_br > 0 else 0
                    if br_kbps == 0 and duration_s > 0.0 and content_length > 0:
                        br_kbps = int(round((content_length * 8.0) / (duration_s * 1000.0)))
                    if sr > 0 and ch > 0:
                        return _make_spec(
                            codec="aac",
                            container="m4a",
                            sample_rate=sr,
                            bit_depth=0,
                            channels=ch,
                            bitrate_kbps=br_kbps,
                            lossless=False,
                            verified_header=True,
                        )
    # Non-faststart MP4/M4A where moov lies past the 64 KiB prefix
    return _make_spec(
        codec="",
        container="m4a",
        sample_rate=0,
        bit_depth=0,
        channels=0,
        bitrate_kbps=0,
        lossless=False,
        verified_header=False,
    )


def _parse_ogg_bytes(raw: bytes, content_length: int) -> StreamTechnicalSpec | None:
    if len(raw) < 28 or raw[:4] != b"OggS":
        return None
    nseg = raw[26]
    payload_start = 27 + nseg
    if payload_start >= len(raw):
        return None
    payload = raw[payload_start:]
    if len(payload) >= 19 and payload[:8] == b"OpusHead":
        channels = payload[9]
        if not (1 <= channels <= 255):
            return None
        return _make_spec(
            codec="opus",
            container="ogg",
            sample_rate=48000,
            bit_depth=0,
            channels=channels,
            bitrate_kbps=0,
            lossless=False,
            verified_header=True,
        )
    if len(payload) >= 30 and payload[:7] == b"\x01vorbis":
        channels = payload[11]
        sample_rate = struct.unpack_from("<I", payload, 12)[0]
        bitrate_nom = struct.unpack_from("<i", payload, 20)[0]
        if not (1 <= channels <= 255 and 1 <= sample_rate <= 1_048_575):
            return None
        br_kbps = int(round(bitrate_nom / 1000.0)) if bitrate_nom > 0 else 0
        return _make_spec(
            codec="vorbis",
            container="ogg",
            sample_rate=sample_rate,
            bit_depth=0,
            channels=channels,
            bitrate_kbps=br_kbps,
            lossless=False,
            verified_header=True,
        )
    if len(payload) >= 51 and payload[:5] == b"\x7fFLAC" and payload[9:13] == b"fLaC":
        btype = payload[13] & 0x7F
        blen = int.from_bytes(payload[14:17], "big")
        if btype == 0 and blen == 34:
            return _parse_flac_streaminfo(
                payload[17:51],
                container="ogg",
                content_length=content_length,
                buffer_len=len(raw),
            )
    return None


def _parse_ape_bytes(raw: bytes, content_length: int) -> StreamTechnicalSpec | None:
    if len(raw) < 32 or raw[:4] != b"MAC ":
        return None
    ver = struct.unpack_from("<H", raw, 4)[0]
    if ver >= 3980 and len(raw) >= 52:
        desc_bytes = struct.unpack_from("<I", raw, 8)[0]
        hdr_off = desc_bytes if (32 <= desc_bytes <= len(raw) - 24) else 52
        if hdr_off + 24 > len(raw):
            return None
        _comp, _flags, blocks_per_frame, final_blocks, total_frames, bps, ch, sr = struct.unpack_from(
            "<HHIIIHHI", raw, hdr_off
        )
        total_samples = (total_frames - 1) * blocks_per_frame + final_blocks if total_frames > 0 else 0
    else:
        _comp, flags, ch, sr = struct.unpack_from("<HHHI", raw, 6)
        bps = 24 if (flags & 0x08) else (8 if (flags & 0x01) else 16)
        total_samples = 0
    if not (1 <= ch <= 32 and 1 <= sr <= 1_048_575 and bps in (8, 16, 24, 32)):
        return None
    br_kbps = _compute_bitrate_kbps(
        content_length=content_length,
        buffer_len=len(raw),
        sample_rate=sr,
        total_samples=total_samples,
        channels=ch,
        bit_depth=bps,
    )
    return _make_spec(
        codec="ape",
        container="ape",
        sample_rate=sr,
        bit_depth=bps,
        channels=ch,
        bitrate_kbps=br_kbps,
        lossless=True,
        verified_header=True,
    )


def _decode_adts_frame(raw: bytes, pos: int) -> tuple[int, int, int] | None:
    """Return ``(sample_rate, channels, frame_len)`` if an ADTS header begins at ``pos``."""
    if pos + 7 > len(raw):
        return None
    b0, b1, b2, b3, b4, b5 = raw[pos], raw[pos + 1], raw[pos + 2], raw[pos + 3], raw[pos + 4], raw[pos + 5]
    if b0 != 0xFF or (b1 & 0xF6) != 0xF0:
        return None
    sr_idx = (b2 >> 2) & 0x0F
    if sr_idx >= len(_ADTS_RATES):
        return None
    ch_cfg = ((b2 & 0x01) << 2) | ((b3 >> 6) & 0x03)
    if ch_cfg == 0:
        return None
    channels = 8 if ch_cfg == 7 else ch_cfg
    frame_len = ((b3 & 0x03) << 11) | (b4 << 3) | ((b5 >> 5) & 0x07)
    if frame_len < 7:
        return None
    return _ADTS_RATES[sr_idx], channels, frame_len


def _parse_adts_bytes(raw: bytes, start: int) -> StreamTechnicalSpec | None:
    scan_end = min(len(raw) - 7, start + 2048)
    first_single = None
    for pos in range(start, scan_end + 1):
        if raw[pos] != 0xFF or (raw[pos + 1] & 0xF6) != 0xF0:
            continue
        parsed = _decode_adts_frame(raw, pos)
        if parsed is None:
            continue
        sr, ch, flen = parsed
        if pos + flen + 7 <= len(raw):
            nxt = _decode_adts_frame(raw, pos + flen)
            if nxt is not None and nxt[0] == sr and nxt[1] == ch:
                # Average across up to 8 frames for stable bitrate estimate
                cur = pos
                total_bytes = 0
                frames = 0
                while frames < 8 and cur + 7 <= len(raw):
                    f = _decode_adts_frame(raw, cur)
                    if f is None or f[0] != sr or f[1] != ch:
                        break
                    total_bytes += f[2]
                    frames += 1
                    cur += f[2]
                avg_len = total_bytes / float(max(frames, 1))
                br_kbps = int(round((avg_len * 8.0 * sr) / (1024.0 * 1000.0)))
                return _make_spec(
                    codec="aac",
                    container="aac",
                    sample_rate=sr,
                    bit_depth=0,
                    channels=ch,
                    bitrate_kbps=br_kbps,
                    lossless=False,
                    verified_header=True,
                )
        elif pos == start and first_single is None:
            br_kbps = int(round((flen * 8.0 * sr) / (1024.0 * 1000.0)))
            first_single = _make_spec(
                codec="aac",
                container="aac",
                sample_rate=sr,
                bit_depth=0,
                channels=ch,
                bitrate_kbps=br_kbps,
                lossless=False,
                verified_header=True,
            )
    return first_single


def _decode_mpeg_frame(raw: bytes, pos: int) -> tuple[int, int, int, int, int, int] | None:
    """Return ``(version_id, layer_id, sample_rate, channels, bitrate_kbps, frame_size)``."""
    if pos + 4 > len(raw):
        return None
    b0, b1, b2, b3 = raw[pos], raw[pos + 1], raw[pos + 2], raw[pos + 3]
    if b0 != 0xFF or (b1 & 0xE0) != 0xE0:
        return None
    ver = (b1 >> 3) & 0x03
    layer = (b1 >> 1) & 0x03
    br_idx = (b2 >> 4) & 0x0F
    sr_idx = (b2 >> 2) & 0x03
    padding = (b2 >> 1) & 0x01
    ch_mode = (b3 >> 6) & 0x03
    if ver == 1 or layer == 0 or br_idx in (0, 15) or sr_idx == 3:
        return None
    is_mpeg1 = ver == 3
    sr = _MPEG_RATES[ver][sr_idx]
    br_kbps = _MPEG_BITRATES[(is_mpeg1, layer)][br_idx]
    if br_kbps <= 0 or sr <= 0:
        return None
    channels = 1 if ch_mode == 3 else 2
    if layer == 3:  # Layer I
        frame_size = ((12000 * br_kbps) // sr + padding) * 4
    elif layer == 1 and not is_mpeg1:  # MPEG 2/2.5 Layer III
        frame_size = (72000 * br_kbps) // sr + padding
    else:  # Layer II or MPEG 1 Layer III
        frame_size = (144000 * br_kbps) // sr + padding
    if frame_size < 16:
        return None
    return ver, layer, sr, channels, br_kbps, frame_size


def _mp3_xing_vbr_bitrate(
    raw: bytes,
    pos: int,
    *,
    ver: int,
    layer: int,
    sample_rate: int,
    channels: int,
    content_length: int,
) -> int:
    if layer != 1:
        return 0
    side_info = (32 if channels == 2 else 17) if ver == 3 else (17 if channels == 2 else 9)
    tag_pos = pos + 4 + side_info
    if tag_pos + 16 > len(raw):
        return 0
    tag = raw[tag_pos : tag_pos + 4]
    # LAME writes "Info" for CBR streams (frame header bitrate is exact) and
    # "Xing" for VBR streams where average bitrate comes from frames & bytes.
    if tag != b"Xing":
        return 0
    flags = struct.unpack_from(">I", raw, tag_pos + 4)[0]
    cursor = tag_pos + 8
    total_frames = 0
    total_bytes = 0
    if flags & 0x01:
        if cursor + 4 > len(raw):
            return 0
        total_frames = struct.unpack_from(">I", raw, cursor)[0]
        cursor += 4
    if flags & 0x02:
        if cursor + 4 > len(raw):
            return 0
        total_bytes = struct.unpack_from(">I", raw, cursor)[0]
    eff_bytes = total_bytes or max(0, content_length - pos)
    if total_frames > 0 and eff_bytes > 0:
        samples_per_frame = 1152 if ver == 3 else 576
        duration_s = (total_frames * samples_per_frame) / float(sample_rate)
        if duration_s > 0.0:
            return int(round((eff_bytes * 8.0) / (duration_s * 1000.0)))
    return 0


def _parse_mpeg_bytes(raw: bytes, start: int, content_length: int) -> StreamTechnicalSpec | None:
    scan_end = min(len(raw) - 4, start + 4096)
    first_single = None
    codec_map = {1: "mp3", 2: "mp2", 3: "mp1"}
    for pos in range(start, scan_end + 1):
        if raw[pos] != 0xFF or (raw[pos + 1] & 0xE0) != 0xE0:
            continue
        parsed = _decode_mpeg_frame(raw, pos)
        if parsed is None:
            continue
        ver, layer, sr, ch, br_kbps, fsize = parsed
        codec = codec_map[layer]
        vbr_kbps = _mp3_xing_vbr_bitrate(
            raw, pos, ver=ver, layer=layer, sample_rate=sr, channels=ch, content_length=content_length
        )
        eff_br = vbr_kbps or br_kbps
        if pos + fsize + 4 <= len(raw):
            nxt = _decode_mpeg_frame(raw, pos + fsize)
            if nxt is not None and nxt[0] == ver and nxt[1] == layer and nxt[2] == sr:
                return _make_spec(
                    codec=codec,
                    container=codec,
                    sample_rate=sr,
                    bit_depth=0,
                    channels=ch,
                    bitrate_kbps=eff_br,
                    lossless=False,
                    verified_header=True,
                )
        elif pos == start and first_single is None:
            first_single = _make_spec(
                codec=codec,
                container=codec,
                sample_rate=sr,
                bit_depth=0,
                channels=ch,
                bitrate_kbps=eff_br,
                lossless=False,
                verified_header=True,
            )
    return first_single


def inspect_header_bytes(
    header_bytes: bytes,
    *,
    content_length: int = 0,
    url_hint: str = "",
) -> StreamTechnicalSpec:
    """Parse real audio stream technical specs from bounded header bytes (pure Python).

    Supports FLAC, WAV, AIFF, DSF, DFF, ALAC/AAC/FLAC-in-MP4, Ogg Opus/Vorbis/FLAC,
    APE, AAC ADTS, and MP3/MP2/MP1 frames. Unknown or HTML/text responses return an
    unverified spec without fabricating codec parameters from ``url_hint``.
    """
    raw = bytes(header_bytes or b"")
    cl = max(0, int(content_length or 0))
    hint_container = _container_hint_from_url(url_hint)
    if len(raw) < 4:
        return _make_spec(
            codec="",
            container=hint_container,
            sample_rate=0,
            bit_depth=0,
            channels=0,
            bitrate_kbps=0,
            lossless=False,
            verified_header=False,
        )

    # Reject obvious HTML/JSON/XML error payloads immediately
    lead = raw[:64].lstrip().lower()
    if lead.startswith((b"<!doctype", b"<html", b"<?xml", b'{"error"', b'{"code"', b'{"message"')):
        return _make_spec(
            codec="",
            container=hint_container,
            sample_rate=0,
            bit_depth=0,
            channels=0,
            bitrate_kbps=0,
            lossless=False,
            verified_header=False,
        )

    # Container-anchored magic parsers at offset 0
    for parser in (
        lambda: _parse_flac_bytes(raw, 0, cl),
        lambda: _parse_wave_bytes(raw),
        lambda: _parse_aiff_bytes(raw),
        lambda: _parse_dsf_bytes(raw),
        lambda: _parse_dff_bytes(raw),
        lambda: _parse_mp4_bytes(raw, cl),
        lambda: _parse_ogg_bytes(raw, cl),
        lambda: _parse_ape_bytes(raw, cl),
    ):
        spec = parser()
        if spec is not None:
            return spec

    # Skip optional leading ID3v2 tag (common on MP3, AAC ADTS, and some FLAC files)
    pos = _skip_id3v2(raw)
    if pos >= len(raw):
        return _make_spec(
            codec="",
            container=hint_container,
            sample_rate=0,
            bit_depth=0,
            channels=0,
            bitrate_kbps=0,
            lossless=False,
            verified_header=False,
        )
    if pos > 0:
        flac_after_id3 = _parse_flac_bytes(raw, pos, cl)
        if flac_after_id3 is not None:
            return flac_after_id3

    # Frame-synced streams: ADTS (layer=0) and MPEG Layer I/II/III (layer!=0) are disjoint
    adts = _parse_adts_bytes(raw, pos)
    if adts is not None:
        return adts
    mpeg = _parse_mpeg_bytes(raw, pos, cl)
    if mpeg is not None:
        return mpeg

    return _make_spec(
        codec="",
        container=hint_container,
        sample_rate=0,
        bit_depth=0,
        channels=0,
        bitrate_kbps=0,
        lossless=False,
        verified_header=False,
    )


def _parse_local_proxy(proxy: str | None) -> dict[str, Any] | None:
    if not proxy or not isinstance(proxy, str):
        return None
    text = proxy.strip()
    if not text or len(text) > 2048 or "\\" in text or any(ord(c) <= 32 or ord(c) == 127 for c in text):
        return None
    try:
        parsed = urlsplit(text)
        if parsed.scheme.lower() != "http" or not parsed.hostname:
            return None
        port = parsed.port or 80
        if not 1 <= port <= 65535:
            return None
        addr = ipaddress.ip_address(parsed.hostname)
        if not addr.is_loopback:
            return None
        auth = None
        if parsed.username is not None:
            user = unquote(parsed.username, errors="strict")
            pw = unquote(parsed.password or "", errors="strict")
            auth = "Basic " + base64.b64encode(f"{user}:{pw}".encode("utf-8")).decode("ascii")
        family = socket.AF_INET6 if addr.version == 6 else socket.AF_INET
        sockaddr = (str(addr), port, 0, 0) if family == socket.AF_INET6 else (str(addr), port)
        return {"family": family, "sockaddr": sockaddr, "auth": auth}
    except (ValueError, UnicodeError):
        return None


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host: str, port: int, addresses: tuple, deadline: float, proxy_info: dict | None = None):
        rem = max(0.05, deadline - time.monotonic())
        super().__init__(host, port, timeout=rem)
        self._addresses = addresses
        self._deadline = deadline
        self._proxy_info = proxy_info

    def connect(self) -> None:
        last_err: Exception | None = None
        endpoints = (
            [(self._proxy_info["family"], socket.SOCK_STREAM, socket.IPPROTO_TCP, self._proxy_info["sockaddr"])]
            if self._proxy_info
            else list(self._addresses)
        )
        for family, kind, proto, sockaddr in endpoints:
            rem = self._deadline - time.monotonic()
            if rem <= 0.02:
                raise TimeoutError("remote audio header probe timed out")
            sock = None
            try:
                sock = socket.socket(family, kind, proto)
                sock.settimeout(rem)
                sock.connect(sockaddr)
                self.sock = sock
                return
            except OSError as exc:
                last_err = exc
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
        raise last_err or OSError("failed to connect to pinned HTTP address")


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, port: int, addresses: tuple, deadline: float, proxy_info: dict | None = None):
        rem = max(0.05, deadline - time.monotonic())
        super().__init__(host, port, timeout=rem, context=ssl.create_default_context())
        self._addresses = addresses
        self._deadline = deadline
        self._proxy_info = proxy_info

    def connect(self) -> None:
        last_err: Exception | None = None
        if self._proxy_info:
            for _fam, _kind, _proto, dest_addr in self._addresses:
                rem = self._deadline - time.monotonic()
                if rem <= 0.02:
                    raise TimeoutError("remote audio header probe timed out")
                sock = None
                try:
                    tunnel_headers = {}
                    if self._proxy_info["auth"]:
                        tunnel_headers["Proxy-Authorization"] = self._proxy_info["auth"]
                    self.set_tunnel(dest_addr[0], self.port, headers=tunnel_headers)
                    sock = socket.socket(self._proxy_info["family"], socket.SOCK_STREAM, socket.IPPROTO_TCP)
                    sock.settimeout(rem)
                    sock.connect(self._proxy_info["sockaddr"])
                    self.sock = sock
                    self._tunnel()
                    self.sock = self._context.wrap_socket(self.sock, server_hostname=self.host)
                    return
                except (OSError, http.client.HTTPException) as exc:
                    last_err = exc
                    self.close()
                    if sock is not None:
                        try:
                            sock.close()
                        except OSError:
                            pass
            raise last_err or OSError("failed to connect via proxy")

        for family, kind, proto, sockaddr in self._addresses:
            rem = self._deadline - time.monotonic()
            if rem <= 0.02:
                raise TimeoutError("remote audio header probe timed out")
            sock = None
            try:
                sock = socket.socket(family, kind, proto)
                sock.settimeout(rem)
                sock.connect(sockaddr)
                self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
                return
            except (OSError, ssl.SSLError) as exc:
                last_err = exc
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
        raise last_err or OSError("failed to connect to pinned HTTPS address")


def _sanitize_headers(headers: Mapping[str, str] | None) -> dict[str, str]:
    clean: dict[str, str] = {}
    if not headers:
        return clean
    for key, value in headers.items():
        if value is None:
            continue
        k = str(key or "").strip()
        v = str(value).strip()
        if not k or ":" in k or any(ch in k or ch in v for ch in ("\r", "\n", "\x00")):
            continue
        clean[k] = v
    return clean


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


def _build_ffmpeg_header_args(
    source_is_url: bool,
    http_headers: Mapping[str, str] | None,
) -> list[str]:
    if not source_is_url or not http_headers:
        return []
    blob = format_ffmpeg_http_headers(http_headers)
    return ["-headers", blob] if blob else []


def _parse_total_length(status: int, resp_headers: Mapping[str, str]) -> int:
    lowered = {str(k).lower(): str(v) for k, v in (resp_headers or {}).items()}
    cr = lowered.get("content-range", "")
    if cr:
        m = _CONTENT_RANGE_RE.search(cr)
        if m and m.group(3).isdigit():
            return int(m.group(3))
    if status == 200:
        cl = lowered.get("content-length", "").strip()
        if cl.isdigit():
            return int(cl)
    return 0


def _default_pinned_range_get(
    url: str,
    *,
    headers: dict[str, str],
    proxy: str,
    timeout: float,
) -> tuple[int, dict[str, str], bytes, str]:
    deadline = time.monotonic() + timeout
    proxy_info = _parse_local_proxy(proxy)
    current_url = url
    for _hop in range(_MAX_REDIRECTS + 1):
        if time.monotonic() >= deadline - 0.02:
            return 0, {}, b"", current_url
        validated = validate_public_http_url(current_url, resolve_dns=False)
        parsed = urlsplit(validated)
        scheme = parsed.scheme.lower()
        host = parsed.hostname or ""
        port = parsed.port or (443 if scheme == "https" else 80)
        addresses = resolve_public_addresses(host, port, deadline=deadline)
        path_and_query = parsed.path or "/"
        if parsed.query:
            path_and_query = f"{path_and_query}?{parsed.query}"
        default_port = 443 if scheme == "https" else 80
        host_header = f"[{host}]" if ":" in host else host
        if port != default_port:
            host_header = f"{host_header}:{port}"
        req_headers = dict(headers)
        req_headers["Host"] = host_header
        req_headers.setdefault("User-Agent", _USER_AGENT)
        req_headers["Accept-Encoding"] = "identity"
        req_headers["Connection"] = "close"
        request_target = path_and_query
        if proxy_info and scheme == "http":
            dest_ip = addresses[0][3][0]
            dest_auth = f"[{dest_ip}]" if ":" in dest_ip else dest_ip
            if port != 80:
                dest_auth = f"{dest_auth}:{port}"
            request_target = f"http://{dest_auth}{path_and_query}"
            if proxy_info["auth"]:
                req_headers["Proxy-Authorization"] = proxy_info["auth"]
        conn: http.client.HTTPConnection | None = None
        try:
            if scheme == "https":
                conn = _PinnedHTTPSConnection(host, port, addresses, deadline, proxy_info=proxy_info)
            else:
                conn = _PinnedHTTPConnection(host, port, addresses, deadline, proxy_info=proxy_info)
            conn.request("GET", request_target, headers=req_headers)
            resp = conn.getresponse()
            status = int(resp.status)
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            if status in (301, 302, 303, 307, 308):
                loc = resp_headers.get("location", "").strip()
                if not loc:
                    return status, resp_headers, b"", current_url
                next_url = urljoin(validated, loc)
                if scheme == "https" and urlsplit(next_url).scheme.lower() == "http":
                    raise PublicHTTPURLError("拒绝从 HTTPS 降级重定向到 HTTP")
                # Validate redirect destination against SSRF before next hop
                validate_public_http_url(next_url, resolve_dns=False)
                current_url = next_url
                continue
            if status not in (200, 206):
                return status, resp_headers, b"", current_url
            chunks: list[bytes] = []
            total = 0
            while total < MAX_REMOTE_PROBE_BYTES:
                rem = deadline - time.monotonic()
                if rem <= 0.01:
                    break
                if conn.sock is not None:
                    try:
                        conn.sock.settimeout(rem)
                    except OSError:
                        pass
                piece = resp.read(min(16384, MAX_REMOTE_PROBE_BYTES - total))
                if not piece:
                    break
                chunks.append(piece)
                total += len(piece)
            return status, resp_headers, b"".join(chunks), current_url
        finally:
            if conn is not None:
                try:
                    conn.close()
                except OSError:
                    pass
    return 0, {}, b"", current_url


def _invoke_range_getter(
    http_range_get: Any,
    url: str,
    req_headers: dict[str, str],
    timeout: float,
    proxy: str,
) -> tuple[int, dict[str, str], bytes]:
    try:
        sig = inspect.signature(http_range_get)
        params = sig.parameters
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        kwargs: dict[str, Any] = {}
        if has_var_kw or "headers" in params:
            kwargs["headers"] = req_headers
        if has_var_kw or "timeout" in params:
            kwargs["timeout"] = timeout
        if has_var_kw or "proxy" in params:
            kwargs["proxy"] = proxy
        if kwargs:
            result = http_range_get(url, **kwargs)
        else:
            pos_count = sum(
                1 for p in params.values()
                if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
            )
            if pos_count >= 2:
                result = http_range_get(url, req_headers)
            else:
                result = http_range_get(url)
    except (TypeError, ValueError):
        result = http_range_get(url, headers=req_headers, timeout=timeout)

    if isinstance(result, (bytes, bytearray, memoryview)):
        return 206, {}, bytes(result)[:MAX_REMOTE_PROBE_BYTES]
    if isinstance(result, Mapping):
        status = int(result.get("status", result.get("status_code", 206)))
        rheaders = dict(result.get("headers") or {})
        body = bytes(result.get("body", result.get("content", result.get("data", b""))) or b"")
        return status, rheaders, body[:MAX_REMOTE_PROBE_BYTES]
    if isinstance(result, tuple):
        if len(result) >= 3:
            a, b, c = result[0], result[1], result[2]
            if isinstance(a, int) and isinstance(b, Mapping):
                return a, dict(b), bytes(c or b"")[:MAX_REMOTE_PROBE_BYTES]
            if isinstance(a, int) and isinstance(c, Mapping):
                return a, dict(c), bytes(b or b"")[:MAX_REMOTE_PROBE_BYTES]
        if len(result) == 2:
            a, b = result
            if isinstance(a, int):
                return a, {}, bytes(b or b"")[:MAX_REMOTE_PROBE_BYTES]
            if isinstance(a, (bytes, bytearray, memoryview)) and isinstance(b, Mapping):
                return 206, dict(b), bytes(a)[:MAX_REMOTE_PROBE_BYTES]
    status = int(getattr(result, "status_code", getattr(result, "status", 206)))
    rheaders = dict(getattr(result, "headers", None) or {})
    body = bytes(getattr(result, "content", getattr(result, "body", b"")) or b"")
    return status, rheaders, body[:MAX_REMOTE_PROBE_BYTES]


def probe_remote_stream_header(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    http_headers: dict[str, str] | None = None,
    proxy: str = "",
    timeout: float = DEFAULT_REMOTE_PROBE_TIMEOUT,
    http_range_get=None,
) -> StreamTechnicalSpec:
    """Probe the first <= 64 KiB of a public HTTP(S) audio URL via ``Range: bytes=0-65535``.

    Rejects private/loopback/link-local/non-HTTP(S) URLs via
    :func:`validate_public_http_url` (raising :class:`PublicHTTPURLError`, a
    ``ValueError`` subclass) before issuing any network request.
    """
    eff_timeout = max(0.05, min(float(timeout or DEFAULT_REMOTE_PROBE_TIMEOUT), 10.0))
    deadline = time.monotonic() + eff_timeout
    validated_url = validate_public_http_url(
        url,
        resolve_dns=(http_range_get is None),
        deadline=deadline if http_range_get is None else None,
    )

    merged_headers: dict[str, str] = {}
    if headers:
        merged_headers.update(headers)
    if http_headers:
        merged_headers.update(http_headers)
    req_headers = _sanitize_headers(merged_headers)
    req_headers["Range"] = f"bytes=0-{MAX_REMOTE_PROBE_BYTES - 1}"
    req_headers.setdefault("User-Agent", _USER_AGENT)
    req_headers["Accept-Encoding"] = "identity"

    final_url = validated_url
    try:
        if http_range_get is not None:
            status, resp_headers, body = _invoke_range_getter(
                http_range_get, validated_url, req_headers, eff_timeout, str(proxy or "")
            )
        else:
            status, resp_headers, body, final_url = _default_pinned_range_get(
                validated_url, headers=req_headers, proxy=str(proxy or ""), timeout=eff_timeout
            )
    except PublicHTTPURLError:
        raise
    except (OSError, http.client.HTTPException, ssl.SSLError, TimeoutError):
        return inspect_header_bytes(b"", content_length=0, url_hint=final_url)

    if status not in (200, 206) or not body:
        return inspect_header_bytes(b"", content_length=0, url_hint=final_url)
    total_length = _parse_total_length(status, resp_headers)
    return inspect_header_bytes(
        body[:MAX_REMOTE_PROBE_BYTES],
        content_length=total_length,
        url_hint=final_url,
    )


def _resolve_bundled_ffmpeg() -> str:
    try:
        import imageio_ffmpeg

        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and Path(exe).is_file():
            return str(Path(exe).resolve())
    except Exception:
        pass
    try:
        from .live_ffmpeg_bridge import resolve_ffmpeg_exe

        return resolve_ffmpeg_exe()
    except Exception:
        return ""


def _run_ffmpeg_cancellable(
    argv: list[str],
    *,
    timeout: float,
    cancel=None,
) -> tuple[int, str]:
    _check_cancel(cancel)
    env = {k: v for k, v in os.environ.items() if k.upper() != "FFREPORT"}
    deadline = time.monotonic() + max(1.0, float(timeout))
    process: subprocess.Popen | None = None
    with tempfile.TemporaryFile(prefix="cozone-auth-", suffix=".stderr") as stderr_file:
        try:
            process = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=stderr_file,
                env=env,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            while process.poll() is None:
                _check_cancel(cancel)
                if time.monotonic() >= deadline:
                    process.kill()
                    process.wait(timeout=3)
                    return -1, "ffmpeg timeout"
                time.sleep(0.025)
            rc = process.wait(timeout=3)
            _check_cancel(cancel)
            stderr_file.seek(0)
            raw = stderr_file.read(2 * 1024 * 1024)
            return int(rc), raw.decode("utf-8", "replace")
        except BaseException:
            if process is not None:
                try:
                    if process.poll() is None:
                        process.kill()
                    process.wait(timeout=3)
                except OSError:
                    pass
            raise
        finally:
            if process is not None:
                handle = getattr(process, "_handle", None)
                if handle is not None and not getattr(handle, "closed", False):
                    try:
                        handle.Close()
                    except OSError:
                        pass


def _parse_ffmpeg_stream_info(stderr_text: str) -> tuple[str, int, int]:
    """Extract ``(codec, sample_rate, bit_depth)`` from FFmpeg stderr stream summary."""
    m = _STREAM_AUDIO_RE.search(stderr_text)
    if not m:
        return "", 0, 0
    codec = m.group(1).strip().lower()
    sr = int(m.group(2))
    fmt = m.group(4).strip().lower()
    depth = 0
    if "(24 bit)" in fmt or "s24" in fmt:
        depth = 24
    elif "s32" in fmt or "flt" in fmt:
        depth = 32
    elif "s16" in fmt:
        depth = 16
    elif "u8" in fmt or "s8" in fmt:
        depth = 8
    elif "dsd" in codec:
        depth = 1
    return codec, sr, depth


def _parse_analysis_stderr(
    stderr_text: str,
) -> tuple[dict[str, float], float | None, float | None, float | None]:
    band_db: dict[str, float] = {}
    current_band: str | None = None
    for line in stderr_text.splitlines():
        m_band = _ASTATS_BAND_RE.search(line)
        if m_band:
            current_band = m_band.group(1)
        m_rms = _RMS_DB_RE.search(line)
        if m_rms and current_band is not None:
            token = m_rms.group(1).lower()
            if "inf" in token or "nan" in token:
                band_db[current_band] = -120.0
            else:
                band_db[current_band] = round(max(-120.0, float(token)), 2)

    integrated_lufs: float | None = None
    true_peak_dbtp: float | None = None
    dynamic_range_lra: float | None = None

    m_sum = _EBUR_SUMMARY_RE.search(stderr_text)
    summary_slice = stderr_text[m_sum.end() :] if m_sum else ""
    if summary_slice:
        m_i = _EBUR_I_RE.search(summary_slice)
        if m_i and "inf" not in m_i.group(1).lower():
            val = float(m_i.group(1))
            if math.isfinite(val):
                integrated_lufs = round(val, 2)
        m_lra = _EBUR_LRA_RE.search(summary_slice)
        if m_lra and "inf" not in m_lra.group(1).lower():
            val = float(m_lra.group(1))
            if math.isfinite(val):
                dynamic_range_lra = round(val, 2)
        m_pk = _EBUR_PEAK_RE.search(summary_slice)
        if m_pk and "inf" not in m_pk.group(1).lower():
            val = float(m_pk.group(1))
            if math.isfinite(val):
                true_peak_dbtp = round(val, 2)

    return band_db, integrated_lufs, true_peak_dbtp, dynamic_range_lra


def _compute_replaygain_db(integrated_lufs: float | None) -> float | None:
    if integrated_lufs is None or not math.isfinite(integrated_lufs):
        return None
    raw_gain = REPLAYGAIN_REFERENCE_LUFS - integrated_lufs
    clamped = max(-REPLAYGAIN_CLAMP_DB, min(REPLAYGAIN_CLAMP_DB, raw_gain))
    return round(clamped, 2)


def _unverified_report(
    *,
    sample_rate: int = 0,
    bit_depth: int = 0,
    band_db: dict[str, float] | None = None,
    integrated_lufs: float | None = None,
    true_peak_dbtp: float | None = None,
    dynamic_range_lra: float | None = None,
    reason: str = "音频文件无法读取或缺少有效信号",
) -> AuthenticityReport:
    return AuthenticityReport(
        verdict="UNVERIFIED",
        verdict_zh=_VERDICT_ZH["UNVERIFIED"],
        confidence=0.0,
        sample_rate=sample_rate,
        bit_depth=bit_depth,
        cutoff_khz=0.0,
        band_db=dict(band_db or {}),
        integrated_lufs=integrated_lufs,
        true_peak_dbtp=true_peak_dbtp,
        dynamic_range_lra=dynamic_range_lra,
        replaygain_track_db=_compute_replaygain_db(integrated_lufs),
        summary_zh=reason,
    )


def _build_spectral_filtergraph(analysis_sr: int, *, need_resample: bool) -> tuple[str, list[str], list[str]]:
    nyquist = analysis_sr / 2.0
    bands: list[tuple[str, int, int]] = []
    if analysis_sr >= 26000:
        bands.append(("low_mid", 1000, min(12000, int(nyquist * 0.90))))
    else:
        bands.append(("low_mid", 200, max(400, int(nyquist * 0.85))))
    if analysis_sr >= 38000:
        bands.append(("lossy_edge", 15500, min(17500, int(nyquist * 0.95))))
    if analysis_sr >= 40000:
        bands.append(("cd_top", 18500, min(21500, int(nyquist * 0.98))))
    if analysis_sr >= 88200:
        bands.append(("ultrasonic", 23000, min(40000, int(nyquist * 0.96))))

    taps = 1023 if analysis_sr >= 88200 else 511
    mono_chain = f"aformat=channel_layouts=mono,aresample={analysis_sr}" if need_resample else "aformat=channel_layouts=mono"
    split_labels = "".join(f"[s{i}]" for i in range(len(bands)))
    parts = [
        "[0:a:0]asplit=2[eb_in][m_in]",
        "[eb_in]ebur128@eb=peak=true:framelog=quiet[eb_out]",
        f"[m_in]{mono_chain},asplit={len(bands)}{split_labels}",
    ]
    maps = ["-map", "[eb_out]"]
    band_names: list[str] = []
    for idx, (name, lo, hi) in enumerate(bands):
        band_names.append(name)
        parts.append(f"sinc=r={analysis_sr}:hp={lo}:lp={hi}:att=100:hptaps={taps}:lptaps={taps}[ir{idx}]")
        parts.append(
            f"[s{idx}][ir{idx}]afir=gtype=none:irnorm=-1,"
            f"astats@band_{name}=measure_perchannel=0:measure_overall=RMS_level[b{idx}]"
        )
        maps.extend(["-map", f"[b{idx}]"])
    return ";".join(parts), maps, band_names


def _classify_spectrum(
    *,
    codec: str,
    lossless: bool,
    is_dsd: bool,
    sample_rate: int,
    bit_depth: int,
    band_db: dict[str, float],
    integrated_lufs: float | None,
    true_peak_dbtp: float | None,
    dynamic_range_lra: float | None,
) -> AuthenticityReport:
    rg_db = _compute_replaygain_db(integrated_lufs)
    low_mid = band_db.get("low_mid", -120.0)
    lossy_edge = band_db.get("lossy_edge", -120.0)
    cd_top = band_db.get("cd_top", -120.0)
    ultrasonic = band_db.get("ultrasonic")

    if low_mid <= -95.0 and (ultrasonic is None or ultrasonic <= -95.0):
        return _unverified_report(
            sample_rate=sample_rate,
            bit_depth=bit_depth,
            band_db=band_db,
            integrated_lufs=integrated_lufs,
            true_peak_dbtp=true_peak_dbtp,
            dynamic_range_lra=dynamic_range_lra,
            reason="采样片段几乎为静音，无法进行有效频谱真伪核验",
        )

    drop_edge = low_mid - lossy_edge
    drop_cd = low_mid - cd_top
    cliff_cd = lossy_edge - cd_top

    # Helper to estimate cutoff frequency in kHz from measured band energies
    def _estimate_lossy_or_cd_cutoff() -> float:
        nyq_khz = min(22.05, sample_rate / 2000.0) if sample_rate > 0 else 22.05
        if drop_edge >= 28.0 or lossy_edge <= -62.0:
            return round(max(13.5, min(15.5, 16.0 - max(0.0, (drop_edge - 25.0) * 0.08))), 1)
        if cd_top <= -75.0 or (drop_cd >= 40.0 and cd_top <= -65.0) or (cliff_cd >= 18.0 and drop_cd >= 30.0):
            return round(max(15.5, min(17.2, 17.0 - max(0.0, (cliff_cd - 20.0) * 0.02))), 1)
        return round(min(nyq_khz, max(19.5, 22.0 - max(0.0, (drop_cd - 12.0) * 0.06))), 1)

    lufs_note = (
        f"，响度 {integrated_lufs:.1f} LUFS / ReplayGain {rg_db:+.2f} dB"
        if (integrated_lufs is not None and rg_db is not None)
        else ""
    )

    if not lossless:
        cutoff = _estimate_lossy_or_cd_cutoff()
        return AuthenticityReport(
            verdict="LOSSY_SOURCE",
            verdict_zh=_VERDICT_ZH["LOSSY_SOURCE"],
            confidence=0.98,
            sample_rate=sample_rate,
            bit_depth=bit_depth,
            cutoff_khz=cutoff,
            band_db=band_db,
            integrated_lufs=integrated_lufs,
            true_peak_dbtp=true_peak_dbtp,
            dynamic_range_lra=dynamic_range_lra,
            replaygain_track_db=rg_db,
            summary_zh=f"源文件编码为有损格式（{(codec or 'LOSSY').upper()}），有效截止约 {cutoff:.1f} kHz{lufs_note}。",
        )

    if sample_rate < 40000:
        cutoff = round(sample_rate / 2000.0, 1)
        return _unverified_report(
            sample_rate=sample_rate,
            bit_depth=bit_depth,
            band_db=band_db,
            integrated_lufs=integrated_lufs,
            true_peak_dbtp=true_peak_dbtp,
            dynamic_range_lra=dynamic_range_lra,
            reason=f"采样率（{sample_rate} Hz）低于 CD 基准（44.1 kHz），有效频宽上限约 {cutoff:.1f} kHz",
        )

    # Check genuine ultrasonic content first for >= 88.2 kHz / DSD sources
    has_hires_container = is_dsd or sample_rate >= 88200
    if has_hires_container and ultrasonic is not None:
        drop_ultra = low_mid - ultrasonic
        ultra_vs_cd = cd_top - ultrasonic
        if ultrasonic > -60.0 and (drop_ultra <= 28.0 or ultra_vs_cd <= 14.0):
            # True Hi-Res ultrasonic signal present (>23 kHz)
            max_khz = min(40.0, (sample_rate / 2000.0) * 0.92 if not is_dsd else 40.0)
            cutoff = round(max(26.0, min(max_khz, 38.0 - max(0.0, (drop_ultra - 10.0) * 0.45))), 1)
            conf = round(min(0.99, max(0.80, 0.96 - max(0.0, (drop_ultra - 14.0) * 0.01))), 2)
            return AuthenticityReport(
                verdict="TRUE_HIRES_MASTER",
                verdict_zh=_VERDICT_ZH["TRUE_HIRES_MASTER"],
                confidence=conf,
                sample_rate=sample_rate,
                bit_depth=bit_depth,
                cutoff_khz=cutoff,
                band_db=band_db,
                integrated_lufs=integrated_lufs,
                true_peak_dbtp=true_peak_dbtp,
                dynamic_range_lra=dynamic_range_lra,
                replaygain_track_db=rg_db,
                summary_zh=(
                    f"检测到 23–40 kHz 超声频段有效能量（{ultrasonic:.1f} dB），"
                    f"有效频宽延展至约 {cutoff:.1f} kHz{lufs_note}。"
                ),
            )

    # Detect brickwall lossy transcode (e.g. 128k MP3 -> FLAC or <=16.5kHz lowpass)
    is_brickwall_fake = (
        cd_top <= -75.0
        or (drop_cd >= 40.0 and cd_top <= -65.0)
        or (drop_edge >= 28.0 and drop_cd >= 35.0)
        or (cliff_cd >= 18.0 and drop_cd >= 30.0)
    )
    if is_brickwall_fake:
        cutoff = _estimate_lossy_or_cd_cutoff()
        severity = max(drop_cd - 30.0, cliff_cd - 15.0, drop_edge - 25.0)
        conf = round(min(0.98, max(0.75, 0.78 + severity * 0.005)), 2)
        return AuthenticityReport(
            verdict="SUSPECT_TRANSCODED_LOSSY",
            verdict_zh=_VERDICT_ZH["SUSPECT_TRANSCODED_LOSSY"],
            confidence=conf,
            sample_rate=sample_rate,
            bit_depth=bit_depth,
            cutoff_khz=cutoff,
            band_db=band_db,
            integrated_lufs=integrated_lufs,
            true_peak_dbtp=true_peak_dbtp,
            dynamic_range_lra=dynamic_range_lra,
            replaygain_track_db=rg_db,
            summary_zh=(
                f"高频在约 {cutoff:.1f} kHz 处出现陡峭截断（18.5–21.5 kHz 仅 {cd_top:.1f} dB），"
                f"疑似由有损音频转制{lufs_note}。"
            ),
        )

    # Hi-Res container with healthy CD top but empty ultrasonic band => upsampled CD
    if has_hires_container and ultrasonic is not None:
        cutoff = _estimate_lossy_or_cd_cutoff()
        drop_ultra = low_mid - ultrasonic
        conf = round(min(0.95, max(0.76, 0.78 + max(0.0, drop_ultra - 28.0) * 0.006)), 2)
        return AuthenticityReport(
            verdict="UPSAMPLED_CD_IN_HIRES",
            verdict_zh=_VERDICT_ZH["UPSAMPLED_CD_IN_HIRES"],
            confidence=conf,
            sample_rate=sample_rate,
            bit_depth=bit_depth,
            cutoff_khz=cutoff,
            band_db=band_db,
            integrated_lufs=integrated_lufs,
            true_peak_dbtp=true_peak_dbtp,
            dynamic_range_lra=dynamic_range_lra,
            replaygain_track_db=rg_db,
            summary_zh=(
                f"20 kHz 以内频谱完整（截止约 {cutoff:.1f} kHz），但 23–40 kHz 超声频段衰减至 "
                f"{ultrasonic:.1f} dB，疑似由 CD 规格升频封装{lufs_note}。"
            ),
        )

    # Genuine CD-grade (44.1 / 48 kHz) lossless
    cutoff = _estimate_lossy_or_cd_cutoff()
    conf = round(min(0.97, max(0.78, 0.95 - max(0.0, (drop_cd - 15.0) * 0.008))), 2)
    return AuthenticityReport(
        verdict="TRUE_CD_LOSSLESS",
        verdict_zh=_VERDICT_ZH["TRUE_CD_LOSSLESS"],
        confidence=conf,
        sample_rate=sample_rate,
        bit_depth=bit_depth,
        cutoff_khz=cutoff,
        band_db=band_db,
        integrated_lufs=integrated_lufs,
        true_peak_dbtp=true_peak_dbtp,
        dynamic_range_lra=dynamic_range_lra,
        replaygain_track_db=rg_db,
        summary_zh=(
            f"高频频谱平滑延展至约 {cutoff:.1f} kHz（18.5–21.5 kHz 为 {cd_top:.1f} dB），"
            f"符合真无损音频特征{lufs_note}。"
        ),
    )


def verify_lossless_authenticity(
    source: str | Path,
    *,
    sample_duration_s: float = DEFAULT_SAMPLE_DURATION_S,
    cancel=None,
    http_headers: dict[str, str] | None = None,
) -> AuthenticityReport:
    """Measure multi-band spectral energy and EBU R128 loudness via bundled FFmpeg 7.1.

    Distinguishes ``TRUE_HIRES_MASTER``, ``TRUE_CD_LOSSLESS``,
    ``UPSAMPLED_CD_IN_HIRES``, ``SUSPECT_TRANSCODED_LOSSY``, ``LOSSY_SOURCE``,
    and ``UNVERIFIED``, while computing ``integrated_lufs``, ``true_peak_dbtp``,
    ``dynamic_range_lra``, and ReplayGain track offset (``-18.0 - integrated_lufs``
    clamped to ``[-12.0, +12.0]``).
    """
    _check_cancel(cancel)
    duration = max(0.5, min(float(sample_duration_s or DEFAULT_SAMPLE_DURATION_S), MAX_SAMPLE_DURATION_S))
    raw_source = os.fspath(source)
    if not isinstance(raw_source, str) or not raw_source.strip() or "\x00" in raw_source:
        return _unverified_report(reason="音频来源路径无效")
    src_text = raw_source.strip()
    is_url = src_text.lower().startswith(("http://", "https://"))

    spec: StreamTechnicalSpec
    if is_url:
        validated_url = validate_public_http_url(src_text, resolve_dns=True)
        src_arg = validated_url
        if http_headers:
            spec = probe_remote_stream_header(
                validated_url,
                headers=http_headers,
                timeout=DEFAULT_REMOTE_PROBE_TIMEOUT,
            )
        else:
            spec = probe_remote_stream_header(validated_url, timeout=DEFAULT_REMOTE_PROBE_TIMEOUT)
    else:
        normalized = src_text.replace("\\", "/")
        if normalized.startswith("//") and re.match(r"^//\?/[a-zA-Z]:/", normalized) is None:
            return _unverified_report(reason="不接受网络共享或设备路径")
        try:
            st = os.stat(src_text, follow_symlinks=False)
        except OSError:
            return _unverified_report(reason="本地音频文件不存在或无法读取")
        if not stat.S_ISREG(st.st_mode) or st.st_size <= 0:
            return _unverified_report(reason="音频文件为空或不是普通本地文件")
        try:
            with open(src_text, "rb") as fh:
                head = fh.read(MAX_REMOTE_PROBE_BYTES)
        except OSError:
            return _unverified_report(reason="无法读取本地音频文件头")
        spec = inspect_header_bytes(head, content_length=st.st_size, url_hint=src_text)
        src_arg = src_text

    ffmpeg_exe = _resolve_bundled_ffmpeg()
    if not ffmpeg_exe:
        return _unverified_report(
            sample_rate=spec.sample_rate,
            bit_depth=spec.bit_depth,
            reason="未找到本地 FFmpeg 组件，无法执行频谱核验",
        )

    codec = spec.codec
    sample_rate = spec.sample_rate
    bit_depth = spec.bit_depth
    lossless = spec.lossless
    is_dsd = spec.is_dsd

    proto_args = ["-protocol_whitelist", "http,https,tcp,tls,crypto"] if is_url else ["-protocol_whitelist", "file,pipe"]
    header_args = _build_ffmpeg_header_args(is_url, http_headers)

    # If header parser didn't learn sample_rate/codec (e.g. non-faststart M4A or rare container),
    # do a tiny FFmpeg stream-header probe first.
    if sample_rate <= 0 or not codec:
        probe_cmd = [
            ffmpeg_exe, "-hide_banner", "-nostdin", "-v", "info",
            *proto_args, *header_args, "-t", "0.05", "-i", src_arg, "-vn", "-sn", "-dn", "-f", "null", "-",
        ]
        rc_p, stderr_p = _run_ffmpeg_cancellable(probe_cmd, timeout=10.0, cancel=cancel)
        ff_codec, ff_sr, ff_depth = _parse_ffmpeg_stream_info(stderr_p)
        if not codec and ff_codec:
            codec = ff_codec
        if sample_rate <= 0 and ff_sr > 0:
            sample_rate = ff_sr
        if bit_depth <= 0 and ff_depth > 0:
            bit_depth = ff_depth
        if not spec.verified_header and codec:
            if codec in _LOSSY_CODECS or codec.startswith("adpcm_"):
                lossless = False
            elif codec in _LOSSLESS_CODECS or codec.startswith("pcm_"):
                lossless = True
            if codec.startswith("dsd"):
                is_dsd = True
        if rc_p != 0 and sample_rate <= 0:
            return _unverified_report(reason="FFmpeg 无法解析音频流参数")

    if sample_rate <= 0:
        return _unverified_report(reason="无法确认音频采样率")

    if is_dsd:
        analysis_sr = min(192000, max(96000, sample_rate // 16 if sample_rate >= 2_822_400 else 96000))
        need_resample = True
    elif sample_rate > 192000:
        analysis_sr = 192000
        need_resample = True
    else:
        analysis_sr = sample_rate
        need_resample = False

    filter_complex, maps, _band_names = _build_spectral_filtergraph(analysis_sr, need_resample=need_resample)
    cmd = [
        ffmpeg_exe, "-hide_banner", "-nostdin", "-v", "info",
        *proto_args,
        *header_args,
        "-t", f"{duration:.3f}",
        "-i", src_arg,
        "-vn", "-sn", "-dn",
        "-filter_complex", filter_complex,
        *maps,
        "-f", "null", "-",
    ]
    rc, stderr_text = _run_ffmpeg_cancellable(cmd, timeout=max(20.0, duration * 3.0), cancel=cancel)
    if rc != 0:
        return _unverified_report(
            sample_rate=sample_rate,
            bit_depth=bit_depth,
            reason="FFmpeg 频谱分析执行失败，文件可能已损坏",
        )

    if bit_depth <= 0 and lossless:
        _ff_codec, _ff_sr, ff_depth = _parse_ffmpeg_stream_info(stderr_text)
        if ff_depth > 0:
            bit_depth = ff_depth

    band_db, integrated_lufs, true_peak_dbtp, dynamic_range_lra = _parse_analysis_stderr(stderr_text)
    if not band_db:
        return _unverified_report(
            sample_rate=sample_rate,
            bit_depth=bit_depth,
            integrated_lufs=integrated_lufs,
            true_peak_dbtp=true_peak_dbtp,
            dynamic_range_lra=dynamic_range_lra,
            reason="未提取到有效频段能量统计",
        )

    return _classify_spectrum(
        codec=codec,
        lossless=lossless,
        is_dsd=is_dsd,
        sample_rate=sample_rate,
        bit_depth=bit_depth,
        band_db=band_db,
        integrated_lufs=integrated_lufs,
        true_peak_dbtp=true_peak_dbtp,
        dynamic_range_lra=dynamic_range_lra,
    )


__all__ = [
    "AUTHENTICITY_VERDICTS",
    "AuthenticityReport",
    "DEFAULT_REMOTE_PROBE_TIMEOUT",
    "DEFAULT_SAMPLE_DURATION_S",
    "MAX_REMOTE_PROBE_BYTES",
    "REPLAYGAIN_CLAMP_DB",
    "REPLAYGAIN_REFERENCE_LUFS",
    "StreamTechnicalSpec",
    "format_ffmpeg_http_headers",
    "format_spec_badge",
    "inspect_header_bytes",
    "probe_remote_stream_header",
    "verify_lossless_authenticity",
]
