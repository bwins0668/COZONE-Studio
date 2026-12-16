"""Native DoP v1.1 (DSD over PCM) stream parser, packer, and 64-bit DSD->PCM fallback.

Pure Python 3.12 stdlib implementation (`struct`, `bytearray`, `memoryview`) with zero
third-party runtime dependencies:

- Sony `.dsf` (DSD Stream File v1.01) inspection & block-interleaved streaming.
- Philips `.dff` (DSDIFF v1.5, uncompressed `DSD ` and lossless `DST `) inspection &
  byte-interleaved streaming.
- High-throughput DoP v1.1 stereo packing (`0x05` / `0xFA` alternating markers,
  precomputed 256-entry LSB->MSB bit-reversal LUT, WASAPI `24-in-32` LE and 24-bit
  packed LE container layouts).
- 64-bit double-precision (`dblp`) FFmpeg DSD-to-PCM fallback command builder for
  Shared mode, DST streams, or active DSP/EQ chains.
"""
from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
import io
import os
from pathlib import Path
import stat
import struct
from typing import Any, BinaryIO

__all__ = [
    "BIT_REVERSE_LUT",
    "DOP_MARKER_0",
    "DOP_MARKER_1",
    "DSD_RATE_MAP",
    "DSD_SILENCE_BYTE",
    "DsdStreamInfo",
    "build_dsd_to_pcm_ffmpeg_args",
    "inspect_dsd_source",
    "iter_dop_frames_from_file",
    "pack_dsd_to_dop24_le",
]

# Standard 44.1 kHz-family DSD rates -> (rate_label, DoP PCM frame rate = bit_rate / 16)
DSD_RATE_MAP: dict[int, tuple[str, int]] = {
    2_822_400: ("DSD64", 176_400),
    5_644_800: ("DSD128", 352_800),
    11_289_600: ("DSD256", 705_600),
    22_579_200: ("DSD512", 1_411_200),
}

# DoP v1.1 alternating 8-bit markers placed in bits 23..16 of each 24-bit PCM sample.
DOP_MARKER_0: int = 0x05
DOP_MARKER_1: int = 0xFA

# Balanced 1-bit DSD silence byte (0b01101001, zero DC offset) for odd-tail padding.
DSD_SILENCE_BYTE: int = 0x69

# Precomputed 256-entry bit-reversal lookup table for LSB-first `.dsf` streams.
# Compatible with both indexing (`BIT_REVERSE_LUT[b]`) and C-speed `bytes.translate()`.
BIT_REVERSE_LUT: bytes = bytes(int(f"{i:08b}"[::-1], 2) for i in range(256))

# Safety bounds preventing OOM / runaway parsing on corrupted or crafted inputs.
_MAX_DSD_FILE_BYTES: int = 64 * 1024 * 1024 * 1024  # 64 GiB
_MAX_FMT_CHUNK_BYTES: int = 65_536
_MAX_PROP_CHUNK_BYTES: int = 1 * 1024 * 1024  # 1 MiB
_MAX_BLOCK_SIZE_BYTES: int = 16 * 1024 * 1024  # 16 MiB
_MAX_CHANNELS: int = 16
_MAX_CHUNKS: int = 256

_PCM_CODEC_TO_MUXER: dict[str, str] = {
    "pcm_s16le": "s16le",
    "pcm_s16be": "s16be",
    "pcm_s24le": "s24le",
    "pcm_s24be": "s24be",
    "pcm_s32le": "s32le",
    "pcm_s32be": "s32be",
    "pcm_f32le": "f32le",
    "pcm_f32be": "f32be",
    "pcm_f64le": "f64le",
    "pcm_f64be": "f64be",
}
_RAW_MUXER_TO_CODEC: dict[str, str] = {v: k for k, v in _PCM_CODEC_TO_MUXER.items()}


@dataclass(frozen=True)
class DsdStreamInfo:
    """Parsed metadata and payload layout for a Sony `.dsf` or Philips `.dff` stream."""

    format_name: str
    dsd_rate_label: str
    bit_rate_hz: int
    dop_pcm_rate_hz: int
    channels: int
    total_samples: int
    duration_s: float
    lsb_first: bool
    data_offset: int
    data_size: int
    block_size_per_channel: int = 0
    is_compressed: bool = False
    compression: str = "DSD"

    @property
    def supports_native_dop(self) -> bool:
        """True when raw uncompressed stereo DSD can be packed directly into DoP v1.1."""
        return (not self.is_compressed) and self.channels == 2 and self.data_size > 0


def _read_exact(stream: BinaryIO, count: int) -> bytes | None:
    if count < 0:
        return None
    if count == 0:
        return b""
    data = stream.read(count)
    if len(data) != count:
        return None
    return data


def _parse_dsf(stream: BinaryIO, available_size: int, *, verify_payload_size: bool) -> DsdStreamInfo | None:
    """Parse Sony `.dsf` headers (`DSD ` + `fmt ` + `data` chunks)."""
    if available_size < 92:
        return None
    stream.seek(0)
    dsd_hdr = _read_exact(stream, 28)
    if dsd_hdr is None or dsd_hdr[:4] != b"DSD ":
        return None

    dsd_chunk_size, total_file_size, metadata_offset = struct.unpack("<QQQ", dsd_hdr[4:28])
    if dsd_chunk_size != 28:
        return None
    if not (92 <= total_file_size <= _MAX_DSD_FILE_BYTES):
        return None
    if metadata_offset > _MAX_DSD_FILE_BYTES:
        return None

    # Parse `fmt ` chunk immediately following the 28-byte DSD chunk.
    fmt_prefix = _read_exact(stream, 12)
    if fmt_prefix is None or fmt_prefix[:4] != b"fmt ":
        return None
    (fmt_chunk_size,) = struct.unpack("<Q", fmt_prefix[4:12])
    if not (52 <= fmt_chunk_size <= _MAX_FMT_CHUNK_BYTES):
        return None
    if 28 + fmt_chunk_size + 12 > available_size:
        return None

    fmt_body = _read_exact(stream, fmt_chunk_size - 12)
    if fmt_body is None or len(fmt_body) < 40:
        return None

    (
        format_version,
        format_id,
        channel_type,
        channel_num,
        sampling_frequency,
        bits_per_sample,
        sample_count,
        block_size_per_channel,
        _reserved,
    ) = struct.unpack("<IIIIIIQII", fmt_body[:40])

    if format_version != 1 or format_id != 0:
        return None
    if not (1 <= channel_type <= 7) or not (1 <= channel_num <= _MAX_CHANNELS):
        return None
    rate_entry = DSD_RATE_MAP.get(sampling_frequency)
    if rate_entry is None:
        return None
    if bits_per_sample == 1:
        lsb_first = True
    elif bits_per_sample == 8:
        lsb_first = False
    else:
        return None
    if not (1 <= block_size_per_channel <= _MAX_BLOCK_SIZE_BYTES):
        return None

    # Parse `data` chunk header immediately following `fmt ` chunk.
    data_hdr_pos = 28 + fmt_chunk_size
    stream.seek(data_hdr_pos)
    data_hdr = _read_exact(stream, 12)
    if data_hdr is None or data_hdr[:4] != b"data":
        return None
    (data_chunk_size,) = struct.unpack("<Q", data_hdr[4:12])
    if data_chunk_size < 12:
        return None

    data_offset = data_hdr_pos + 12
    data_size = data_chunk_size - 12
    if data_size <= 0 or data_size < channel_num:
        return None
    if data_offset + data_size > total_file_size:
        return None
    if verify_payload_size and data_offset + data_size > available_size:
        return None

    if sample_count == 0:
        total_samples = (data_size // channel_num) * 8
    else:
        min_required_bytes = ((sample_count + 7) // 8) * channel_num
        if min_required_bytes > data_size:
            return None
        total_samples = sample_count

    if total_samples <= 0:
        return None

    dsd_rate_label, dop_pcm_rate_hz = rate_entry
    duration_s = total_samples / float(sampling_frequency)
    return DsdStreamInfo(
        format_name="DSF",
        dsd_rate_label=dsd_rate_label,
        bit_rate_hz=sampling_frequency,
        dop_pcm_rate_hz=dop_pcm_rate_hz,
        channels=channel_num,
        total_samples=total_samples,
        duration_s=duration_s,
        lsb_first=lsb_first,
        data_offset=data_offset,
        data_size=data_size,
        block_size_per_channel=block_size_per_channel,
        is_compressed=False,
        compression="DSD",
    )


def _parse_dff_prop(prop_data: bytes) -> tuple[int, int, str] | None:
    """Parse local chunks inside a DSDIFF `PROP` (`SND `) container."""
    if len(prop_data) < 4 or prop_data[:4] != b"SND ":
        return None

    sample_rate: int | None = None
    channels: int | None = None
    compression: str = "DSD"

    pos = 4
    prop_len = len(prop_data)
    for _ in range(_MAX_CHUNKS):
        if pos >= prop_len:
            break
        if pos + 12 > prop_len:
            return None
        ck_id = prop_data[pos : pos + 4]
        (ck_size,) = struct.unpack(">Q", prop_data[pos + 4 : pos + 12])
        data_start = pos + 12
        data_end = data_start + ck_size
        if data_end > prop_len:
            return None

        if ck_id == b"FS  ":
            if ck_size != 4:
                return None
            (sample_rate,) = struct.unpack(">I", prop_data[data_start:data_end])
        elif ck_id == b"CHNL":
            if ck_size < 2:
                return None
            (channels,) = struct.unpack(">H", prop_data[data_start : data_start + 2])
            if not (1 <= channels <= _MAX_CHANNELS):
                return None
            if ck_size > 2 and (ck_size - 2) < channels * 4:
                return None
        elif ck_id == b"CMPR":
            if ck_size < 4:
                return None
            cmpr_id = prop_data[data_start : data_start + 4]
            if cmpr_id == b"DSD ":
                compression = "DSD"
            elif cmpr_id == b"DST ":
                compression = "DST"
            else:
                return None

        pos = data_end
        if (ck_size & 1) and pos < prop_len:
            pos += 1
    else:
        return None

    if sample_rate is None or channels is None:
        return None
    if sample_rate not in DSD_RATE_MAP:
        return None
    return sample_rate, channels, compression


def _parse_dff(stream: BinaryIO, available_size: int, *, verify_payload_size: bool) -> DsdStreamInfo | None:
    """Parse Philips `.dff` DSDIFF (`FRM8` + `DSD ` + `PROP` + `DSD `/`DST `)."""
    if available_size < 16:
        return None
    stream.seek(0)
    frm8_hdr = _read_exact(stream, 16)
    if frm8_hdr is None or frm8_hdr[:4] != b"FRM8" or frm8_hdr[12:16] != b"DSD ":
        return None

    (frm8_size,) = struct.unpack(">Q", frm8_hdr[4:12])
    if not (4 <= frm8_size <= _MAX_DSD_FILE_BYTES):
        return None
    frm8_end = 12 + frm8_size

    prop_parsed: tuple[int, int, str] | None = None
    audio_kind: str | None = None
    data_offset = 0
    data_size = 0
    dst_num_frames = 0
    dst_frame_rate = 0

    pos = 16
    for _ in range(_MAX_CHUNKS):
        if pos >= frm8_end or pos + 12 > available_size:
            break
        stream.seek(pos)
        ck_hdr = _read_exact(stream, 12)
        if ck_hdr is None:
            return None
        ck_id = ck_hdr[:4]
        (ck_size,) = struct.unpack(">Q", ck_hdr[4:12])
        if ck_size > _MAX_DSD_FILE_BYTES:
            return None
        data_start = pos + 12
        data_end = data_start + ck_size
        if data_end > frm8_end:
            return None

        if ck_id == b"PROP":
            if not (4 <= ck_size <= _MAX_PROP_CHUNK_BYTES):
                return None
            if data_end > available_size:
                return None
            prop_bytes = _read_exact(stream, ck_size)
            if prop_bytes is None:
                return None
            prop_parsed = _parse_dff_prop(prop_bytes)
            if prop_parsed is None:
                return None
            if audio_kind is not None:
                break
        elif ck_id == b"DSD ":
            audio_kind = "DSD"
            data_offset = data_start
            data_size = ck_size
            if prop_parsed is not None:
                break
        elif ck_id == b"DST ":
            audio_kind = "DST"
            data_offset = data_start
            data_size = ck_size
            # Standard DSDIFF DST chunks start with an 18-byte `FRTE` chunk (12B hdr + 6B body).
            if ck_size >= 18 and data_start + 18 <= available_size:
                frte_raw = _read_exact(stream, 18)
                if frte_raw is not None and frte_raw[:4] == b"FRTE":
                    (frte_size,) = struct.unpack(">Q", frte_raw[4:12])
                    if frte_size == 6:
                        dst_num_frames, dst_frame_rate = struct.unpack(">IH", frte_raw[12:18])
            if prop_parsed is not None:
                break

        next_pos = data_end
        if (ck_size & 1) and next_pos < frm8_end:
            next_pos += 1
        if next_pos > available_size:
            # Header buffer cannot seek past an unbuffered intermediate chunk.
            break
        pos = next_pos
    else:
        return None

    if prop_parsed is None or audio_kind is None:
        return None

    sample_rate, channels, compression = prop_parsed
    if compression != audio_kind:
        return None
    if data_size <= 0:
        return None
    if verify_payload_size and data_offset + data_size > available_size:
        return None

    dsd_rate_label, dop_pcm_rate_hz = DSD_RATE_MAP[sample_rate]
    if compression == "DSD":
        if data_size < channels:
            return None
        total_samples = (data_size // channels) * 8
        duration_s = total_samples / float(sample_rate)
        return DsdStreamInfo(
            format_name="DFF",
            dsd_rate_label=dsd_rate_label,
            bit_rate_hz=sample_rate,
            dop_pcm_rate_hz=dop_pcm_rate_hz,
            channels=channels,
            total_samples=total_samples,
            duration_s=duration_s,
            lsb_first=False,
            data_offset=data_offset,
            data_size=data_size,
            block_size_per_channel=0,
            is_compressed=False,
            compression="DSD",
        )

    # Lossless DST-compressed DSDIFF
    if dst_frame_rate > 0:
        total_samples = (dst_num_frames * sample_rate) // dst_frame_rate
        duration_s = dst_num_frames / float(dst_frame_rate)
    else:
        total_samples = 0
        duration_s = 0.0
    return DsdStreamInfo(
        format_name="DFF-DST",
        dsd_rate_label=dsd_rate_label,
        bit_rate_hz=sample_rate,
        dop_pcm_rate_hz=dop_pcm_rate_hz,
        channels=channels,
        total_samples=total_samples,
        duration_s=duration_s,
        lsb_first=False,
        data_offset=data_offset,
        data_size=data_size,
        block_size_per_channel=0,
        is_compressed=True,
        compression="DST",
    )


def _inspect_stream(stream: BinaryIO, available_size: int, *, verify_payload_size: bool) -> DsdStreamInfo | None:
    if available_size < 16:
        return None
    stream.seek(0)
    magic = _read_exact(stream, 4)
    if magic == b"DSD ":
        return _parse_dsf(stream, available_size, verify_payload_size=verify_payload_size)
    if magic == b"FRM8":
        return _parse_dff(stream, available_size, verify_payload_size=verify_payload_size)
    return None


def inspect_dsd_source(path_or_header: Path | str | bytes | bytearray) -> DsdStreamInfo | None:
    """Inspect a `.dsf` or `.dff` file path or raw header bytes safely.

    Returns a populated :class:`DsdStreamInfo` on valid Sony DSF or Philips DSDIFF
    sources, or ``None`` for non-DSD, truncated, malformed, or unreadable inputs.
    Never allocates unbounded memory or raises on corrupt files.
    """
    try:
        if isinstance(path_or_header, (bytes, bytearray, memoryview)):
            raw = bytes(path_or_header)
            if len(raw) < 16:
                return None
            return _inspect_stream(io.BytesIO(raw), len(raw), verify_payload_size=False)

        if not isinstance(path_or_header, (str, Path, os.PathLike)):
            return None

        local_path = os.fspath(path_or_header)
        if not isinstance(local_path, str) or not local_path or "\x00" in local_path:
            return None

        st = os.stat(local_path)
        if not stat.S_ISREG(st.st_mode):
            return None
        if not (16 <= st.st_size <= _MAX_DSD_FILE_BYTES):
            return None

        with open(local_path, "rb") as fh:
            opened = os.fstat(fh.fileno())
            if not stat.S_ISREG(opened.st_mode) or opened.st_size < 16:
                return None
            return _inspect_stream(fh, opened.st_size, verify_payload_size=True)
    except (OSError, ValueError, TypeError, OverflowError, struct.error):
        return None


def pack_dsd_to_dop24_le(
    left_dsd_bytes: bytes | bytearray | memoryview,
    right_dsd_bytes: bytes | bytearray | memoryview,
    *,
    lsb_first: bool,
    marker_toggle: bool = False,
    container_32bit: bool = True,
) -> tuple[bytes, bool]:
    """Pack stereo raw DSD byte streams into DoP v1.1 little-endian PCM frames.

    Each stereo DoP frame carries 16 consecutive 1-bit DSD samples (2 bytes) per
    channel in the lower 16 bits of a 24-bit PCM word, with the chronological
    earliest 8 DSD bits in bits 15..8 (`dsd_hi`, MSB = earliest bit) and the next
    8 DSD bits in bits 7..0 (`dsd_lo`), topped by an alternating `0x05` / `0xFA`
    DoP marker in bits 23..16:

    - `container_32bit=True` (WASAPI `24-in-32` LE, 8 bytes/frame):
      ``[0x00, L_dsd_lo, L_dsd_hi, marker, 0x00, R_dsd_lo, R_dsd_hi, marker]``
    - `container_32bit=False` (24-bit packed LE, 6 bytes/frame):
      ``[L_dsd_lo, L_dsd_hi, marker, R_dsd_lo, R_dsd_hi, marker]``

    If the channel buffers have an odd byte count, a single balanced DSD silence
    byte (`0x69` MSB-first) is appended to form the final frame cleanly.

    Returns ``(packed_bytes, next_marker_toggle)``.
    """
    left = bytes(left_dsd_bytes) if isinstance(left_dsd_bytes, memoryview) else left_dsd_bytes
    right = bytes(right_dsd_bytes) if isinstance(right_dsd_bytes, memoryview) else right_dsd_bytes

    if not isinstance(left, (bytes, bytearray)) or not isinstance(right, (bytes, bytearray)):
        raise TypeError("left_dsd_bytes and right_dsd_bytes must be bytes-like")
    if len(left) != len(right):
        raise ValueError(
            f"Left and right DSD channel lengths must match ({len(left)} != {len(right)})"
        )

    n_bytes = len(left)
    if n_bytes == 0:
        return b"", bool(marker_toggle)

    # Normalize bit order so MSB (bit 7) is always the earliest DSD bit in time.
    if lsb_first:
        left = left.translate(BIT_REVERSE_LUT)
        right = right.translate(BIT_REVERSE_LUT)

    # Pad an odd trailing byte with balanced MSB-first DSD silence (`0x69`).
    if n_bytes & 1:
        pad = bytes((DSD_SILENCE_BYTE,))
        left = bytes(left) + pad
        right = bytes(right) + pad
        n_bytes += 1

    n_frames = n_bytes >> 1
    even_frames = (n_frames + 1) >> 1
    odd_frames = n_frames >> 1

    m0 = DOP_MARKER_1 if marker_toggle else DOP_MARKER_0
    m1 = DOP_MARKER_0 if marker_toggle else DOP_MARKER_1
    m0_even = bytes((m0,)) * even_frames
    m1_odd = bytes((m1,)) * odd_frames if odd_frames else b""

    l_mv = memoryview(left)
    r_mv = memoryview(right)

    if container_32bit:
        # bytearray is zero-initialized, so pad bytes out[0::8] and out[4::8] are already 0x00.
        out = bytearray(n_frames * 8)
        out[1::8] = l_mv[1::2]
        out[2::8] = l_mv[0::2]
        out[3::16] = m0_even
        out[5::8] = r_mv[1::2]
        out[6::8] = r_mv[0::2]
        out[7::16] = m0_even
        if odd_frames:
            out[11::16] = m1_odd
            out[15::16] = m1_odd
    else:
        out = bytearray(n_frames * 6)
        out[0::6] = l_mv[1::2]
        out[1::6] = l_mv[0::2]
        out[2::12] = m0_even
        out[3::6] = r_mv[1::2]
        out[4::6] = r_mv[0::2]
        out[5::12] = m0_even
        if odd_frames:
            out[8::12] = m1_odd
            out[11::12] = m1_odd

    next_toggle = bool(marker_toggle) ^ bool(n_frames & 1)
    return bytes(out), next_toggle


def _is_cancelled(cancel: Any) -> bool:
    if cancel is None:
        return False
    is_set = getattr(cancel, "is_set", None)
    if callable(is_set):
        return bool(is_set())
    stopped = getattr(cancel, "stopped", None)
    if isinstance(stopped, bool):
        return stopped
    if callable(cancel):
        return bool(cancel())
    return False


def _iter_dsf_dop_chunks(
    fh: BinaryIO,
    info: DsdStreamInfo,
    *,
    chunk_frames: int,
    container_32bit: bool,
    start_byte_per_ch: int,
    valid_bytes_per_ch: int,
    cancel: Any,
) -> Iterator[tuple[bytes, DsdStreamInfo]]:
    block_size = info.block_size_per_channel
    pair_block_bytes = block_size * 2
    chunk_bytes_per_ch = chunk_frames * 2

    start_block = start_byte_per_ch // block_size
    skip_in_block = start_byte_per_ch % block_size
    remaining = valid_bytes_per_ch - start_byte_per_ch

    file_offset = info.data_offset + start_block * pair_block_bytes
    data_end = info.data_offset + info.data_size
    if file_offset >= data_end or remaining <= 0:
        return
    fh.seek(file_offset)

    left_buf = bytearray()
    right_buf = bytearray()
    buf_pos = 0
    marker_toggle = False

    while True:
        if _is_cancelled(cancel):
            return

        # Fill per-channel staging buffers until we have a full chunk or reach EOF.
        while (len(left_buf) - buf_pos) < chunk_bytes_per_ch and remaining > 0:
            if _is_cancelled(cancel):
                return
            avail_on_disk = data_end - fh.tell()
            if avail_on_disk <= 0:
                remaining = 0
                break
            to_read = min(pair_block_bytes, avail_on_disk)
            raw_block = fh.read(to_read)
            if not raw_block:
                remaining = 0
                break

            if len(raw_block) == pair_block_bytes:
                blk_len = block_size
            else:
                blk_len = len(raw_block) // 2
                if blk_len <= skip_in_block:
                    remaining = 0
                    break

            l_slice = raw_block[skip_in_block:blk_len]
            r_slice = raw_block[blk_len + skip_in_block : blk_len * 2]
            skip_in_block = 0

            take = min(len(l_slice), remaining)
            if take > 0:
                left_buf.extend(l_slice[:take])
                right_buf.extend(r_slice[:take])
                remaining -= take

        buffered = len(left_buf) - buf_pos
        if buffered >= chunk_bytes_per_ch:
            end_pos = buf_pos + chunk_bytes_per_ch
            l_view = memoryview(left_buf)[buf_pos:end_pos]
            r_view = memoryview(right_buf)[buf_pos:end_pos]
            packed, marker_toggle = pack_dsd_to_dop24_le(
                l_view,
                r_view,
                lsb_first=info.lsb_first,
                marker_toggle=marker_toggle,
                container_32bit=container_32bit,
            )
            l_view.release()
            r_view.release()
            buf_pos = end_pos
            if buf_pos >= len(left_buf):
                left_buf.clear()
                right_buf.clear()
                buf_pos = 0
            elif buf_pos >= max(chunk_bytes_per_ch, 65_536):
                del left_buf[:buf_pos]
                del right_buf[:buf_pos]
                buf_pos = 0
            yield packed, info
        else:
            if buffered > 0:
                l_view = memoryview(left_buf)[buf_pos:]
                r_view = memoryview(right_buf)[buf_pos:]
                packed, marker_toggle = pack_dsd_to_dop24_le(
                    l_view,
                    r_view,
                    lsb_first=info.lsb_first,
                    marker_toggle=marker_toggle,
                    container_32bit=container_32bit,
                )
                l_view.release()
                r_view.release()
                yield packed, info
            return


def _iter_dff_dop_chunks(
    fh: BinaryIO,
    info: DsdStreamInfo,
    *,
    chunk_frames: int,
    container_32bit: bool,
    start_byte_per_ch: int,
    valid_bytes_per_ch: int,
    cancel: Any,
) -> Iterator[tuple[bytes, DsdStreamInfo]]:
    remaining = valid_bytes_per_ch - start_byte_per_ch
    if remaining <= 0:
        return

    file_offset = info.data_offset + start_byte_per_ch * 2
    data_end = info.data_offset + info.data_size
    if file_offset >= data_end:
        return
    fh.seek(file_offset)

    chunk_interleaved_bytes = chunk_frames * 4  # 2 bytes/frame * 2 channels
    marker_toggle = False

    while remaining > 0:
        if _is_cancelled(cancel):
            return
        max_bytes = min(chunk_interleaved_bytes, remaining * 2, data_end - fh.tell())
        if max_bytes < 2:
            return
        raw = fh.read(max_bytes)
        if len(raw) < 2:
            return

        n_pairs = len(raw) // 2
        if len(raw) & 1:
            raw = raw[: n_pairs * 2]
        left_bytes = raw[0::2]
        right_bytes = raw[1::2]

        remaining -= n_pairs
        packed, marker_toggle = pack_dsd_to_dop24_le(
            left_bytes,
            right_bytes,
            lsb_first=False,
            marker_toggle=marker_toggle,
            container_32bit=container_32bit,
        )
        yield packed, info


def iter_dop_frames_from_file(
    path: Path | str,
    *,
    chunk_frames: int = 4096,
    container_32bit: bool = True,
    start_ms: int = 0,
    cancel: Any = None,
) -> Iterator[tuple[bytes, DsdStreamInfo]]:
    """Stream DoP v1.1 packed PCM chunks from a stereo uncompressed `.dsf` or `.dff` file.

    Yields ``(packed_dop_bytes, info)`` tuples until EOF or cancellation.
    Raises ``ValueError`` for invalid/non-DSD files, DST-compressed `.dff` streams
    (which require FFmpeg PCM decoding), non-stereo streams, or invalid ``chunk_frames``.
    """
    if type(chunk_frames) is not int or chunk_frames <= 0:
        raise ValueError("chunk_frames must be a positive integer")

    info = inspect_dsd_source(path)
    if info is None:
        raise ValueError(f"Unsupported or invalid DSD source: {path}")
    if info.is_compressed:
        raise ValueError(
            "DST-compressed DSDIFF cannot be packed directly to DoP; use build_dsd_to_pcm_ffmpeg_args"
        )
    if info.channels != 2:
        raise ValueError(f"Native stereo DoP requires 2 channels, got {info.channels}")

    if _is_cancelled(cancel):
        return iter(())

    seek_ms = max(0, int(start_ms))
    start_dop_frame = (seek_ms * info.dop_pcm_rate_hz) // 1000
    start_byte_per_ch = start_dop_frame * 2
    valid_bytes_per_ch = min((info.total_samples + 7) // 8, info.data_size // info.channels)
    if start_byte_per_ch >= valid_bytes_per_ch:
        return iter(())

    file_path = os.fspath(path)

    def _generator() -> Iterator[tuple[bytes, DsdStreamInfo]]:
        if _is_cancelled(cancel):
            return
        with open(file_path, "rb") as fh:
            if info.format_name == "DSF":
                yield from _iter_dsf_dop_chunks(
                    fh,
                    info,
                    chunk_frames=chunk_frames,
                    container_32bit=container_32bit,
                    start_byte_per_ch=start_byte_per_ch,
                    valid_bytes_per_ch=valid_bytes_per_ch,
                    cancel=cancel,
                )
            else:
                yield from _iter_dff_dop_chunks(
                    fh,
                    info,
                    chunk_frames=chunk_frames,
                    container_32bit=container_32bit,
                    start_byte_per_ch=start_byte_per_ch,
                    valid_bytes_per_ch=valid_bytes_per_ch,
                    cancel=cancel,
                )

    return _generator()


def build_dsd_to_pcm_ffmpeg_args(
    ffmpeg_exe: str,
    source_path: str | Path,
    *,
    target_rate: int = 176_400,
    sample_fmt: str = "pcm_s32le",
    filter_chain: str = "",
    start_ms: int = 0,
    duration_ms: int = 0,
) -> list[str]:
    """Build 64-bit double-precision DSD->PCM FFmpeg arguments for Shared/DSP playback.

    Uses FFmpeg's 64-bit planar double (`dblp`) internal resampling pipeline with a
    high-order Kaiser windowed-sinc filter and triangular TPDF dither for integer PCM
    outputs, compatible with standard FFmpeg 7.x builds (no external `libsoxr` required).
    """
    exe = str(ffmpeg_exe or "").strip()
    if not exe or "\x00" in exe:
        raise ValueError("ffmpeg_exe must be a non-empty path")

    src = os.fspath(source_path)
    if not isinstance(src, str) or not src.strip() or "\x00" in src:
        raise ValueError("source_path must be a non-empty path or URI")

    if type(target_rate) is not int or not (8_000 <= target_rate <= 1_411_200):
        raise ValueError(f"target_rate out of valid range: {target_rate}")

    fmt_key = str(sample_fmt or "").strip().lower()
    if fmt_key in _PCM_CODEC_TO_MUXER:
        codec = fmt_key
        muxer = _PCM_CODEC_TO_MUXER[fmt_key]
    elif fmt_key in _RAW_MUXER_TO_CODEC:
        muxer = fmt_key
        codec = _RAW_MUXER_TO_CODEC[fmt_key]
    else:
        raise ValueError(f"Unsupported PCM sample_fmt: {sample_fmt!r}")

    extra_filter = str(filter_chain or "").strip()
    if any(ch in extra_filter for ch in ("\r", "\n", "\x00")):
        raise ValueError("filter_chain must not contain control characters")

    is_float_pcm = codec.startswith("pcm_f")
    aresample_opts = [
        f"osr={target_rate}",
        "internal_sample_fmt=dblp",
        "filter_type=kaiser",
        "kaiser_beta=14",
        "filter_size=64",
        "phase_shift=12",
        "cutoff=0.95",
    ]
    if not is_float_pcm:
        aresample_opts.append("dither_method=triangular")

    af_stages = [
        "aformat=sample_fmts=dblp",
        "aresample=" + ":".join(aresample_opts),
    ]
    if extra_filter:
        af_stages.append(extra_filter)
    af_expr = ",".join(af_stages)

    args: list[str] = [
        exe,
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
    ]

    seek_ms = int(start_ms)
    if seek_ms < 0:
        raise ValueError("start_ms must be >= 0")
    if seek_ms > 0:
        args.extend(["-ss", f"{seek_ms / 1000.0:.6f}"])

    args.extend(["-i", src])

    dur_ms = int(duration_ms)
    if dur_ms < 0:
        raise ValueError("duration_ms must be >= 0")
    if dur_ms > 0:
        args.extend(["-t", f"{dur_ms / 1000.0:.6f}"])

    args.extend(
        [
            "-vn",
            "-sn",
            "-dn",
            "-af",
            af_expr,
            "-ar",
            str(target_rate),
            "-c:a",
            codec,
            "-f",
            muxer,
            "pipe:1",
        ]
    )
    return args
