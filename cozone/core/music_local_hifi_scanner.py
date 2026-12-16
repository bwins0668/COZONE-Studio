"""Bounded-parallel local/NAS HiFi multi-format audio scanner with CUE sheet pairing.

Reads binary audio headers directly in pure Python stdlib (FLAC STREAMINFO, WAV fmt/ds64,
DSF fmt, DFF FRM8, AIFF COMM, ALAC/M4A moov, WavPack, APE, TTA, TAK, MP3, Ogg/Opus, AAC)
without spawning external FFmpeg subprocesses, pairs ``.cue`` sheets with their backing
whole-disc image files to prevent double-listing, and guards against symlink loops, broken
symlinks, permission errors, and corrupt files.
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import asdict, dataclass
import inspect
import math
import os
from pathlib import Path
import stat
import struct
from typing import Any

from .cue_sheet import CueSheet, compute_cue_track_windows, parse_cue_file

HIFI_AUDIO_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".dsf",
        ".dff",
        ".flac",
        ".wav",
        ".ape",
        ".wv",
        ".tta",
        ".tak",
        ".aiff",
        ".aif",
        ".m4a",
        ".alac",
        ".mp3",
        ".ogg",
        ".opus",
        ".aac",
    }
)

DSD_AUDIO_EXTENSIONS: frozenset[str] = frozenset({".dsf", ".dff"})
LOSSLESS_CODECS: frozenset[str] = frozenset(
    {"dsd", "flac", "wav", "ape", "wv", "tta", "tak", "aiff", "alac"}
)

_MAX_HEADER_READ = 65536
_MAX_MOOV_READ = 8 * 1024 * 1024
_MAX_CHUNKS = 256
_PCM_GUID = bytes.fromhex("0100000000001000800000aa00389b71")
_IEEE_FLOAT_GUID = bytes.fromhex("0300000000001000800000aa00389b71")
_AIFC_LOSSLESS_COMPR = frozenset({b"NONE", b"sowt", b"twos", b"fl32", b"fl64", b"FL32", b"FL64", b"raw "})
_WV_SAMPLE_RATES: tuple[int, ...] = (
    6000,
    8000,
    9600,
    11025,
    12000,
    16000,
    22050,
    24000,
    32000,
    44100,
    48000,
    64000,
    88200,
    96000,
    192000,
    0,
)
_ADTS_SAMPLE_RATES: tuple[int, ...] = (
    96000,
    88200,
    64000,
    48000,
    44100,
    32000,
    24000,
    22050,
    16000,
    12000,
    11025,
    8000,
    7350,
    0,
    0,
    0,
)
_MPEG_SR_TABLE: dict[int, tuple[int, int, int]] = {
    3: (44100, 48000, 32000),  # MPEG1
    2: (22050, 24000, 16000),  # MPEG2
    0: (11025, 12000, 8000),   # MPEG2.5
}
_MPEG1_L3_BITRATES: tuple[int, ...] = (
    0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0
)
_MPEG2_L3_BITRATES: tuple[int, ...] = (
    0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0
)


@dataclass(frozen=True)
class ScannedHiFiTrack:
    """Technical telemetry and metadata for a scanned local/NAS HiFi audio track or CUE chapter."""

    path: str
    title: str
    artist: str
    album: str
    codec: str
    sample_rate: int
    bit_depth: int
    channels: int
    duration_ms: int
    is_lossless: bool
    is_hires: bool
    is_dsd: bool
    dsd_rate_label: str
    spec_badge: str
    cue_path: str = ""
    cue_track_no: int = 0
    start_ms: int = 0
    end_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def classify_dsd_rate(sample_rate: int) -> str:
    """Return DSD tier label (``DSD64`` .. ``DSD1024``) for a DSD 1-bit sampling frequency."""
    sr = int(sample_rate or 0)
    if sr >= 44_000_000:
        return "DSD1024"
    if sr >= 22_000_000:
        return "DSD512"
    if sr >= 11_000_000:
        return "DSD256"
    if sr >= 5_000_000:
        return "DSD128"
    if sr >= 2_500_000:
        return "DSD64"
    return "DSD"


def format_spec_badge(
    codec: str,
    sample_rate: int,
    bit_depth: int,
    *,
    is_dsd: bool = False,
    dsd_rate_label: str = "",
) -> str:
    """Format a compact HiFi technical badge (e.g. ``FLAC 24bit/96kHz``, ``DSD128 / 5.6MHz``)."""
    sr = max(0, int(sample_rate or 0))
    bd = max(0, int(bit_depth or 0))
    if is_dsd or (codec or "").lower() in ("dsd", "dsf", "dff"):
        tier = dsd_rate_label or (classify_dsd_rate(sr) if sr > 0 else "DSD")
        if sr >= 1_000_000:
            return f"{tier} / {sr / 1_000_000.0:.1f}MHz"
        return tier

    fmt = (codec or "AUDIO").upper()
    rate_str = ""
    if sr >= 1_000_000:
        rate_str = f"{sr / 1_000_000.0:.1f}MHz"
    elif sr >= 1_000:
        khz = sr / 1000.0
        rate_str = f"{int(round(khz))}kHz" if abs(khz - round(khz)) < 0.05 else f"{khz:.1f}kHz"
    elif sr > 0:
        rate_str = f"{sr}Hz"

    if bd > 0 and rate_str:
        return f"{fmt} {bd}bit/{rate_str}"
    if rate_str:
        return f"{fmt} {rate_str}"
    if bd > 0:
        return f"{fmt} {bd}bit"
    return fmt


def _is_cancelled(cancel: Any) -> bool:
    if cancel is None:
        return False
    if isinstance(cancel, bool):
        return cancel
    is_set = getattr(cancel, "is_set", None)
    if callable(is_set):
        return bool(is_set())
    if callable(cancel):
        return bool(cancel())
    check = getattr(cancel, "check", None)
    if callable(check):
        try:
            return bool(check())
        except Exception:
            return True
    if hasattr(cancel, "cancelled"):
        return bool(getattr(cancel, "cancelled"))
    return False


def _build_progress_emitter(progress_cb: Callable | None) -> Callable[[int, int, str], None]:
    if not callable(progress_cb):
        return lambda _done, _total, _label="": None

    arity: int | None = None
    has_varargs = False
    try:
        sig = inspect.signature(progress_cb)
        pos_params = [
            p
            for p in sig.parameters.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
        arity = len(pos_params)
    except (TypeError, ValueError):
        arity = None

    def _emit(done: int, total: int, label: str = "") -> None:
        safe_done = max(0, int(done))
        safe_total = max(0, int(total))
        try:
            if has_varargs or (arity is not None and arity >= 3):
                progress_cb(safe_done, safe_total, label)
            elif arity == 2:
                progress_cb(safe_done, safe_total)
            elif arity == 1:
                progress_cb(safe_done)
            elif arity == 0:
                progress_cb()
            else:
                try:
                    progress_cb(safe_done, safe_total, label)
                except TypeError:
                    progress_cb(safe_done, safe_total)
        except Exception:
            pass

    return _emit


def _decode_ieee_extended_80(raw10: bytes) -> float:
    """Decode an 80-bit big-endian IEEE 754 extended float (used in AIFF COMM chunks)."""
    if len(raw10) != 10:
        return 0.0
    expon = ((raw10[0] & 0x7F) << 8) | raw10[1]
    hi_mant = struct.unpack_from(">I", raw10, 2)[0]
    lo_mant = struct.unpack_from(">I", raw10, 6)[0]
    if expon == 0 and hi_mant == 0 and lo_mant == 0:
        return 0.0
    if expon == 0x7FFF:
        return 0.0
    expon -= 16383
    val = math.ldexp(hi_mant, expon - 31) + math.ldexp(lo_mant, expon - 63)
    return -val if (raw10[0] & 0x80) else val


def _syncsafe_int(b4: bytes) -> int:
    return ((b4[0] & 0x7F) << 21) | ((b4[1] & 0x7F) << 14) | ((b4[2] & 0x7F) << 7) | (b4[3] & 0x7F)


def _decode_id3_text(payload: bytes) -> str:
    if not payload:
        return ""
    enc = payload[0]
    body = payload[1:]
    try:
        if enc == 0:
            return body.split(b"\x00", 1)[0].decode("latin-1", errors="replace").strip()
        if enc == 1:
            return body.decode("utf-16", errors="replace").split("\x00", 1)[0].strip()
        if enc == 2:
            return body.decode("utf-16-be", errors="replace").split("\x00", 1)[0].strip()
        if enc == 3:
            return body.split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip()
    except UnicodeError:
        pass
    return body.split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip()


def _parse_id3v2_tags(raw: bytes) -> dict[str, str]:
    """Extract TIT2/TPE1/TALB from a bounded ID3v2.3 or ID3v2.4 tag buffer."""
    tags: dict[str, str] = {}
    if len(raw) < 10 or raw[:3] != b"ID3":
        return tags
    ver_major = raw[3]
    if ver_major not in (3, 4):
        return tags
    flags = raw[5]
    tag_size = _syncsafe_int(raw[6:10])
    limit = min(len(raw), 10 + tag_size)
    pos = 10
    if flags & 0x40 and pos + 4 <= limit:
        ext_sz = _syncsafe_int(raw[pos : pos + 4]) if ver_major == 4 else struct.unpack_from(">I", raw, pos)[0]
        pos += ext_sz if ver_major == 4 else (4 + ext_sz)

    for _ in range(128):
        if pos + 10 > limit:
            break
        fid = raw[pos : pos + 4]
        if fid == b"\x00\x00\x00\x00" or not all(32 <= b <= 126 for b in fid):
            break
        fsz = _syncsafe_int(raw[pos + 4 : pos + 8]) if ver_major == 4 else struct.unpack_from(">I", raw, pos + 4)[0]
        pos += 10
        if fsz <= 0 or pos + fsz > limit:
            break
        if fid == b"TIT2" and "title" not in tags:
            val = _decode_id3_text(raw[pos : pos + fsz])
            if val:
                tags["title"] = val
        elif fid in (b"TPE1", b"TPE2") and "artist" not in tags:
            val = _decode_id3_text(raw[pos : pos + fsz])
            if val:
                tags["artist"] = val
        elif fid == b"TALB" and "album" not in tags:
            val = _decode_id3_text(raw[pos : pos + fsz])
            if val:
                tags["album"] = val
        pos += fsz
        if len(tags) >= 3:
            break
    return tags


def _parse_vorbis_comment_block(raw: bytes) -> dict[str, str]:
    tags: dict[str, str] = {}
    if len(raw) < 8:
        return tags
    pos = 0
    vendor_len = struct.unpack_from("<I", raw, pos)[0]
    pos += 4 + vendor_len
    if pos + 4 > len(raw):
        return tags
    count = min(256, struct.unpack_from("<I", raw, pos)[0])
    pos += 4
    for _ in range(count):
        if pos + 4 > len(raw):
            break
        clen = struct.unpack_from("<I", raw, pos)[0]
        pos += 4
        if clen <= 0 or pos + clen > len(raw):
            break
        entry = raw[pos : pos + clen].decode("utf-8", errors="replace")
        pos += clen
        if "=" not in entry:
            continue
        k, v = entry.split("=", 1)
        kl = k.strip().lower()
        vs = v.strip()
        if not vs:
            continue
        if kl == "title" and "title" not in tags:
            tags["title"] = vs
        elif kl in ("artist", "albumartist", "album_artist") and "artist" not in tags:
            tags["artist"] = vs
        elif kl == "album" and "album" not in tags:
            tags["album"] = vs
    return tags


def _parse_flac_stream(fh, file_size: int, head: bytes) -> dict[str, Any] | None:
    pos = 0
    tags: dict[str, str] = {}
    if len(head) >= 10 and head[:3] == b"ID3":
        id3_sz = _syncsafe_int(head[6:10])
        tags.update(_parse_id3v2_tags(head[: min(len(head), 10 + id3_sz)]))
        pos = 10 + id3_sz
        if pos + 42 > len(head):
            if pos >= file_size:
                return None
            fh.seek(pos)
            head = fh.read(_MAX_HEADER_READ)
            pos = 0

    if pos + 42 > len(head) or head[pos : pos + 4] != b"fLaC":
        return None

    out: dict[str, Any] = {
        "codec": "flac",
        "sample_rate": 0,
        "bit_depth": 0,
        "channels": 0,
        "duration_ms": 0,
        "is_lossless": True,
        "is_dsd": False,
        "tags": tags,
    }
    bpos = pos + 4
    got_streaminfo = False
    for _ in range(64):
        if bpos + 4 > len(head):
            break
        is_last = bool(head[bpos] & 0x80)
        btype = head[bpos] & 0x7F
        blen = (head[bpos + 1] << 16) | (head[bpos + 2] << 8) | head[bpos + 3]
        payload_start = bpos + 4
        if btype == 0 and blen >= 18 and payload_start + 18 <= len(head):
            packed = int.from_bytes(head[payload_start + 10 : payload_start + 18], "big")
            sr = (packed >> 44) & 0xFFFFF
            ch = ((packed >> 41) & 0x7) + 1
            bd = ((packed >> 36) & 0x1F) + 1
            total_samples = packed & 0xFFFFFFFFF
            if sr > 0:
                out["sample_rate"] = int(sr)
                out["channels"] = int(ch)
                out["bit_depth"] = int(bd)
                if total_samples > 0:
                    out["duration_ms"] = int(round((total_samples * 1000.0) / float(sr)))
                got_streaminfo = True
        elif btype == 4 and blen > 0 and payload_start + blen <= len(head):
            vc = _parse_vorbis_comment_block(head[payload_start : payload_start + blen])
            for k, v in vc.items():
                tags.setdefault(k, v)
        bpos = payload_start + blen
        if is_last:
            break
    return out if got_streaminfo else None


def _parse_wav_stream(fh, file_size: int, head: bytes) -> dict[str, Any] | None:
    if len(head) < 12 or head[:4] not in (b"RIFF", b"RIFX", b"RF64") or head[8:12] != b"WAVE":
        return None
    endian = ">" if head[:4] == b"RIFX" else "<"
    is_rf64 = head[:4] == b"RF64"

    sample_rate = 0
    bit_depth = 0
    channels = 0
    byte_rate = 0
    data_size = 0
    rf64_data_size = 0
    is_lossless = True
    got_fmt = False
    tags: dict[str, str] = {}

    # Walk chunks directly on file handle so large metadata chunks never require reading the whole file
    offset = 12
    for _ in range(_MAX_CHUNKS):
        if offset + 8 > file_size:
            break
        if offset + 8 <= len(head):
            hdr = head[offset : offset + 8]
        else:
            fh.seek(offset)
            hdr = fh.read(8)
            if len(hdr) < 8:
                break
        cid = hdr[:4]
        csz = struct.unpack_from(endian + "I", hdr, 4)[0]
        payload_off = offset + 8
        if cid == b"ds64" and is_rf64 and csz >= 24:
            if payload_off + 24 <= len(head):
                ds64 = head[payload_off : payload_off + 24]
            else:
                fh.seek(payload_off)
                ds64 = fh.read(24)
            if len(ds64) >= 16:
                rf64_data_size = struct.unpack_from("<Q", ds64, 8)[0]
        elif cid == b"fmt " and csz >= 16:
            read_len = min(csz, 64)
            if payload_off + read_len <= len(head):
                fmt = head[payload_off : payload_off + read_len]
            else:
                fh.seek(payload_off)
                fmt = fh.read(read_len)
            if len(fmt) >= 16:
                afmt, ch, sr, br, block_align, bps = struct.unpack_from(endian + "HHIIHH", fmt, 0)
                if sr > 0 and ch > 0:
                    channels = int(ch)
                    sample_rate = int(sr)
                    bit_depth = int(bps)
                    byte_rate = int(br) if br > 0 else int(sr * block_align)
                    if afmt in (1, 3):
                        is_lossless = True
                    elif afmt == 0xFFFE and len(fmt) >= 40:
                        valid_bits = struct.unpack_from(endian + "H", fmt, 18)[0]
                        if 1 <= valid_bits <= bps:
                            bit_depth = int(valid_bits)
                        guid = fmt[24:40]
                        is_lossless = guid in (_PCM_GUID, _IEEE_FLOAT_GUID)
                    else:
                        is_lossless = False
                    got_fmt = True
        elif cid == b"data":
            if is_rf64 and csz == 0xFFFFFFFF and rf64_data_size > 0:
                data_size = int(rf64_data_size)
            elif csz > 0:
                data_size = int(csz)
        elif cid == b"LIST" and 12 <= csz <= 65536:
            if payload_off + csz <= len(head):
                lbuf = head[payload_off : payload_off + csz]
            else:
                fh.seek(payload_off)
                lbuf = fh.read(csz)
            if lbuf[:4] == b"INFO":
                ipos = 4
                while ipos + 8 <= len(lbuf):
                    sub_id = lbuf[ipos : ipos + 4]
                    sub_sz = struct.unpack_from(endian + "I", lbuf, ipos + 4)[0]
                    ipos += 8
                    if ipos + sub_sz > len(lbuf):
                        break
                    val = lbuf[ipos : ipos + sub_sz].split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip()
                    if val:
                        if sub_id == b"INAM" and "title" not in tags:
                            tags["title"] = val
                        elif sub_id == b"IART" and "artist" not in tags:
                            tags["artist"] = val
                        elif sub_id == b"IPRD" and "album" not in tags:
                            tags["album"] = val
                    ipos += sub_sz + (sub_sz & 1)

        if got_fmt and data_size > 0:
            break
        step = 8 + csz + (csz & 1)
        if step <= 8 or offset + step > file_size:
            break
        offset += step

    if not got_fmt:
        return None
    dur_ms = int(round((data_size * 1000.0) / float(byte_rate))) if (byte_rate > 0 and data_size > 0) else 0
    return {
        "codec": "wav",
        "sample_rate": sample_rate,
        "bit_depth": bit_depth,
        "channels": channels,
        "duration_ms": dur_ms,
        "is_lossless": is_lossless,
        "is_dsd": False,
        "tags": tags,
    }


def _parse_dsf_stream(fh, file_size: int, head: bytes) -> dict[str, Any] | None:
    if len(head) < 72 or head[:4] != b"DSD " or head[28:32] != b"fmt ":
        return None
    meta_offset = struct.unpack_from("<Q", head, 20)[0]
    channels = int(struct.unpack_from("<I", head, 52)[0])
    sample_rate = int(struct.unpack_from("<I", head, 56)[0])
    sample_count = int(struct.unpack_from("<Q", head, 64)[0])
    if sample_rate <= 0:
        return None
    dur_ms = int(round((sample_count * 1000.0) / float(sample_rate))) if sample_count > 0 else 0
    tags: dict[str, str] = {}
    if 80 <= meta_offset < file_size:
        try:
            fh.seek(meta_offset)
            id3_raw = fh.read(min(32768, file_size - meta_offset))
            tags.update(_parse_id3v2_tags(id3_raw))
        except OSError:
            pass
    return {
        "codec": "dsd",
        "sample_rate": sample_rate,
        "bit_depth": 1,
        "channels": channels,
        "duration_ms": dur_ms,
        "is_lossless": True,
        "is_dsd": True,
        "tags": tags,
    }


def _parse_dff_stream(fh, file_size: int, head: bytes) -> dict[str, Any] | None:
    if len(head) < 16 or head[:4] != b"FRM8" or head[12:16] != b"DSD ":
        return None
    sample_rate = 0
    channels = 0
    dsd_data_bytes = 0
    dst_duration_ms = 0
    is_dst = False
    tags: dict[str, str] = {}

    def _parse_prop(buf: bytes) -> None:
        nonlocal sample_rate, channels, is_dst
        if len(buf) < 4 or buf[:4] != b"SND ":
            return
        p = 4
        for _ in range(64):
            if p + 12 > len(buf):
                break
            cid = buf[p : p + 4]
            csz = struct.unpack_from(">Q", buf, p + 4)[0]
            p += 12
            if p + csz > len(buf):
                break
            if cid == b"FS  " and csz >= 4:
                sample_rate = int(struct.unpack_from(">I", buf, p)[0])
            elif cid == b"CHNL" and csz >= 2:
                channels = int(struct.unpack_from(">H", buf, p)[0])
            elif cid == b"CMPR" and csz >= 4:
                is_dst = buf[p : p + 4] == b"DST "
            p += csz + (csz & 1)

    def _parse_diin(buf: bytes) -> None:
        p = 0
        for _ in range(32):
            if p + 12 > len(buf):
                break
            cid = buf[p : p + 4]
            csz = struct.unpack_from(">Q", buf, p + 4)[0]
            p += 12
            if p + csz > len(buf):
                break
            if cid in (b"DIAR", b"DITI") and csz >= 4:
                cnt = struct.unpack_from(">I", buf, p)[0]
                text = buf[p + 4 : p + 4 + min(cnt, csz - 4)].decode("utf-8", errors="replace").strip()
                if text:
                    if cid == b"DIAR" and "artist" not in tags:
                        tags["artist"] = text
                    elif cid == b"DITI" and "title" not in tags:
                        tags["title"] = text
            p += csz + (csz & 1)

    offset = 16
    for _ in range(_MAX_CHUNKS):
        if offset + 12 > file_size:
            break
        if offset + 12 <= len(head):
            chdr = head[offset : offset + 12]
        else:
            fh.seek(offset)
            chdr = fh.read(12)
            if len(chdr) < 12:
                break
        cid = chdr[:4]
        csz = struct.unpack_from(">Q", chdr, 4)[0]
        payload_off = offset + 12
        if cid == b"PROP" and 4 <= csz <= 65536:
            if payload_off + csz <= len(head):
                pbuf = head[payload_off : payload_off + csz]
            else:
                fh.seek(payload_off)
                pbuf = fh.read(csz)
            _parse_prop(pbuf)
        elif cid == b"DSD " and csz > 0:
            dsd_data_bytes = int(csz)
        elif cid == b"DST " and csz >= 18:
            # First subchunk of DST is FRTE (4-byte num_frames, 2-byte frame_rate)
            if payload_off + 18 <= len(head):
                fbuf = head[payload_off : payload_off + 18]
            else:
                fh.seek(payload_off)
                fbuf = fh.read(18)
            if len(fbuf) >= 18 and fbuf[:4] == b"FRTE":
                num_frames, frate = struct.unpack_from(">IH", fbuf, 12)
                if frate > 0 and num_frames > 0:
                    dst_duration_ms = int(round((num_frames * 1000.0) / float(frate)))
        elif cid == b"DIIN" and 12 <= csz <= 65536:
            if payload_off + csz <= len(head):
                dbuf = head[payload_off : payload_off + csz]
            else:
                fh.seek(payload_off)
                dbuf = fh.read(csz)
            _parse_diin(dbuf)

        step = 12 + csz + (csz & 1)
        if step <= 12 or offset + step > file_size:
            break
        offset += step

    # Fallback scan inside initial header for compact synthetic DFF headers
    if sample_rate == 0:
        fs_idx = head.find(b"FS  ", 16)
        if fs_idx >= 0 and fs_idx + 16 <= len(head):
            sample_rate = int(struct.unpack_from(">I", head, fs_idx + 12)[0])
    if channels == 0:
        ch_idx = head.find(b"CHNL", 16)
        if ch_idx >= 0 and ch_idx + 14 <= len(head):
            channels = int(struct.unpack_from(">H", head, ch_idx + 12)[0])

    dur_ms = 0
    if dst_duration_ms > 0:
        dur_ms = dst_duration_ms
    elif not is_dst and dsd_data_bytes > 0 and sample_rate > 0 and channels > 0:
        total_bits_per_ch = (dsd_data_bytes * 8) / float(channels)
        dur_ms = int(round((total_bits_per_ch * 1000.0) / float(sample_rate)))

    return {
        "codec": "dsd",
        "sample_rate": sample_rate,
        "bit_depth": 1,
        "channels": channels,
        "duration_ms": dur_ms,
        "is_lossless": True,
        "is_dsd": True,
        "tags": tags,
    }


def _parse_aiff_stream(fh, file_size: int, head: bytes) -> dict[str, Any] | None:
    if len(head) < 12 or head[:4] != b"FORM" or head[8:12] not in (b"AIFF", b"AIFC"):
        return None
    is_aifc = head[8:12] == b"AIFC"
    sample_rate = 0
    bit_depth = 0
    channels = 0
    dur_ms = 0
    is_lossless = True
    got_comm = False
    tags: dict[str, str] = {}

    offset = 12
    for _ in range(_MAX_CHUNKS):
        if offset + 8 > file_size:
            break
        if offset + 8 <= len(head):
            chdr = head[offset : offset + 8]
        else:
            fh.seek(offset)
            chdr = fh.read(8)
            if len(chdr) < 8:
                break
        cid = chdr[:4]
        csz = struct.unpack_from(">I", chdr, 4)[0]
        payload_off = offset + 8
        if cid == b"COMM" and csz >= 18:
            read_len = min(csz, 32)
            if payload_off + read_len <= len(head):
                cbuf = head[payload_off : payload_off + read_len]
            else:
                fh.seek(payload_off)
                cbuf = fh.read(read_len)
            if len(cbuf) >= 18:
                ch, num_frames, bps = struct.unpack_from(">hIh", cbuf, 0)
                sr_f = _decode_ieee_extended_80(cbuf[8:18])
                sr = int(round(sr_f)) if sr_f > 0 else 0
                if sr > 0 and ch > 0:
                    channels = int(ch)
                    sample_rate = sr
                    bit_depth = max(0, int(bps))
                    if num_frames > 0:
                        dur_ms = int(round((num_frames * 1000.0) / float(sr)))
                    if is_aifc and len(cbuf) >= 22:
                        is_lossless = cbuf[18:22] in _AIFC_LOSSLESS_COMPR
                    got_comm = True
        elif cid in (b"NAME", b"AUTH") and 1 <= csz <= 4096:
            if payload_off + csz <= len(head):
                tbuf = head[payload_off : payload_off + csz]
            else:
                fh.seek(payload_off)
                tbuf = fh.read(csz)
            txt = tbuf.split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip()
            if txt:
                if cid == b"NAME" and "title" not in tags:
                    tags["title"] = txt
                elif cid == b"AUTH" and "artist" not in tags:
                    tags["artist"] = txt

        step = 8 + csz + (csz & 1)
        if step <= 8 or offset + step > file_size:
            break
        offset += step

    if not got_comm:
        return None
    return {
        "codec": "aiff",
        "sample_rate": sample_rate,
        "bit_depth": bit_depth,
        "channels": channels,
        "duration_ms": dur_ms,
        "is_lossless": is_lossless,
        "is_dsd": False,
        "tags": tags,
    }


def _iter_mp4_boxes(buf: bytes | memoryview, start: int, end: int):
    pos = start
    limit = 0
    while pos + 8 <= end and limit < 512:
        limit += 1
        size, kind = struct.unpack_from(">I4s", buf, pos)
        hdr = 8
        if size == 1:
            if pos + 16 > end:
                break
            size = struct.unpack_from(">Q", buf, pos + 8)[0]
            hdr = 16
        elif size == 0:
            size = end - pos
        if size < hdr or pos + size > end:
            break
        yield kind, pos + hdr, pos + size
        pos += size


def _parse_mp4_ilst_tags(buf: bytes | memoryview, start: int, end: int) -> dict[str, str]:
    tags: dict[str, str] = {}
    for kind, b_start, b_end in _iter_mp4_boxes(buf, start, end):
        if kind not in (b"\xa9nam", b"\xa9ART", b"aART", b"\xa9alb"):
            continue
        for sub_kind, s_start, s_end in _iter_mp4_boxes(buf, b_start, b_end):
            if sub_kind == b"data" and s_end - s_start > 8:
                text = bytes(buf[s_start + 8 : s_end]).decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                if kind == b"\xa9nam" and "title" not in tags:
                    tags["title"] = text
                elif kind in (b"\xa9ART", b"aART") and "artist" not in tags:
                    tags["artist"] = text
                elif kind == b"\xa9alb" and "album" not in tags:
                    tags["album"] = text
    return tags


def _parse_mp4_alac_stream(fh, file_size: int, head: bytes) -> dict[str, Any] | None:
    if len(head) < 12 or head[4:8] != b"ftyp":
        return None

    # Locate the moov box without reading mdat
    moov_buf: bytes | None = None
    offset = 0
    for _ in range(_MAX_CHUNKS):
        if offset + 8 > file_size:
            break
        if offset + 16 <= len(head):
            bhdr = head[offset : offset + 16]
        else:
            fh.seek(offset)
            bhdr = fh.read(16)
            if len(bhdr) < 8:
                break
        size, kind = struct.unpack_from(">I4s", bhdr, 0)
        hdr = 8
        if size == 1:
            if len(bhdr) < 16:
                break
            size = struct.unpack_from(">Q", bhdr, 8)[0]
            hdr = 16
        elif size == 0:
            size = file_size - offset
        if size < hdr or offset + size > file_size:
            break
        if kind == b"moov":
            payload_sz = size - hdr
            if 8 <= payload_sz <= _MAX_MOOV_READ:
                if offset + size <= len(head):
                    moov_buf = head[offset + hdr : offset + size]
                else:
                    fh.seek(offset + hdr)
                    moov_buf = fh.read(payload_sz)
            break
        offset += size

    if not moov_buf:
        return None

    mv = memoryview(moov_buf)
    codec = ""
    sample_rate = 0
    bit_depth = 0
    channels = 0
    dur_ms = 0
    is_lossless = False
    tags: dict[str, str] = {}

    for kind, b_start, b_end in _iter_mp4_boxes(mv, 0, len(mv)):
        if kind == b"mvhd" and b_end - b_start >= 20:
            ver = mv[b_start]
            if ver == 0 and b_end - b_start >= 20:
                ts, dur = struct.unpack_from(">II", mv, b_start + 12)
                if ts > 0 and dur > 0 and dur_ms == 0:
                    dur_ms = int(round((dur * 1000.0) / float(ts)))
            elif ver == 1 and b_end - b_start >= 32:
                ts, dur = struct.unpack_from(">IQ", mv, b_start + 20)
                if ts > 0 and dur > 0 and dur_ms == 0:
                    dur_ms = int(round((dur * 1000.0) / float(ts)))
        elif kind == b"udta":
            for ukind, u_start, u_end in _iter_mp4_boxes(mv, b_start, b_end):
                if ukind == b"meta" and u_end - u_start > 4:
                    for mkind, m_start, m_end in _iter_mp4_boxes(mv, u_start + 4, u_end):
                        if mkind == b"ilst":
                            tags.update(_parse_mp4_ilst_tags(mv, m_start, m_end))
        elif kind == b"meta" and b_end - b_start > 4:
            for mkind, m_start, m_end in _iter_mp4_boxes(mv, b_start + 4, b_end):
                if mkind == b"ilst":
                    tags.update(_parse_mp4_ilst_tags(mv, m_start, m_end))
        elif kind == b"trak":
            for tkind, t_start, t_end in _iter_mp4_boxes(mv, b_start, b_end):
                if tkind != b"mdia":
                    continue
                mdia_dur_ms = 0
                for mkind, m_start, m_end in _iter_mp4_boxes(mv, t_start, t_end):
                    if mkind == b"mdhd" and m_end - m_start >= 20:
                        ver = mv[m_start]
                        if ver == 0 and m_end - m_start >= 20:
                            ts, dur = struct.unpack_from(">II", mv, m_start + 12)
                            if ts > 0 and dur > 0:
                                mdia_dur_ms = int(round((dur * 1000.0) / float(ts)))
                        elif ver == 1 and m_end - m_start >= 32:
                            ts, dur = struct.unpack_from(">IQ", mv, m_start + 20)
                            if ts > 0 and dur > 0:
                                mdia_dur_ms = int(round((dur * 1000.0) / float(ts)))
                    elif mkind == b"minf":
                        for nkind, n_start, n_end in _iter_mp4_boxes(mv, m_start, m_end):
                            if nkind != b"stbl":
                                continue
                            for skind, s_start, s_end in _iter_mp4_boxes(mv, n_start, n_end):
                                if skind != b"stsd" or s_end - s_start < 16:
                                    continue
                                for ekind, e_start, e_end in _iter_mp4_boxes(mv, s_start + 8, s_end):
                                    if ekind == b"alac" and e_end - e_start >= 28:
                                        codec = "alac"
                                        is_lossless = True
                                        ch_decl, bd_decl = struct.unpack_from(">HH", mv, e_start + 16)
                                        sr_decl = struct.unpack_from(">I", mv, e_start + 24)[0] >> 16
                                        channels = int(ch_decl)
                                        bit_depth = int(bd_decl)
                                        sample_rate = int(sr_decl)
                                        for ckind, c_start, c_end in _iter_mp4_boxes(mv, e_start + 28, e_end):
                                            if ckind == b"alac" and c_end - c_start >= 24:
                                                # Fullbox 4-byte version/flags + 24-byte ALACSpecificConfig (or raw 24-byte cookie)
                                                off = (
                                                    c_start + 4
                                                    if (
                                                        c_end - c_start >= 28
                                                        and bytes(mv[c_start : c_start + 4]) == b"\x00\x00\x00\x00"
                                                    )
                                                    else c_start
                                                )
                                                if off + 24 <= c_end:
                                                    _fl, _cv, bd_c, _pb, _mb, _kb, ch_c, _mr, _mfb, _br, sr_c = struct.unpack_from(
                                                        ">IBBBBBBHIII", mv, off
                                                    )
                                                    if sr_c > 0:
                                                        sample_rate = int(sr_c)
                                                    if bd_c > 0:
                                                        bit_depth = int(bd_c)
                                                    if ch_c > 0:
                                                        channels = int(ch_c)
                                                break
                                        if mdia_dur_ms > 0:
                                            dur_ms = mdia_dur_ms
                                    elif ekind == b"mp4a" and e_end - e_start >= 28 and not codec:
                                        codec = "aac"
                                        is_lossless = False
                                        ch_decl, _bd_decl = struct.unpack_from(">HH", mv, e_start + 16)
                                        sr_decl = struct.unpack_from(">I", mv, e_start + 24)[0] >> 16
                                        channels = int(ch_decl)
                                        sample_rate = int(sr_decl)
                                        bit_depth = 0
                                        if mdia_dur_ms > 0:
                                            dur_ms = mdia_dur_ms

    if not codec:
        return None
    return {
        "codec": codec,
        "sample_rate": sample_rate,
        "bit_depth": bit_depth,
        "channels": channels,
        "duration_ms": dur_ms,
        "is_lossless": is_lossless,
        "is_dsd": False,
        "tags": tags,
    }


def _has_wavpack_correction_file(path: Path) -> bool:
    if path.with_suffix(".wvc").is_file() or path.with_suffix(".WVC").is_file():
        return True
    try:
        want = f"{path.stem}.wvc".casefold()
        return any(p.is_file() and p.name.casefold() == want for p in path.parent.iterdir())
    except OSError:
        return False


def _parse_wavpack_head(path: Path, head: bytes) -> dict[str, Any] | None:
    if len(head) < 32 or head[:4] != b"wvpk":
        return None
    block_size = struct.unpack_from("<I", head, 4)[0]
    total_samples = struct.unpack_from("<I", head, 12)[0]
    flags = struct.unpack_from("<I", head, 24)[0]

    is_dsd = bool(flags & 0x80000000)
    sr_idx = (flags >> 23) & 0xF
    sample_rate = _WV_SAMPLE_RATES[sr_idx]
    channels = 1 if (flags & 0x4) else 2
    if is_dsd:
        bit_depth = 1
    else:
        raw_depth = ((flags & 0x3) + 1) * 8
        shift_bits = (flags >> 13) & 0x1F
        bit_depth = max(8, raw_depth - shift_bits) if shift_bits < raw_depth else raw_depth

    is_hybrid = bool(flags & 0x8)
    is_lossless = True if not is_hybrid else _has_wavpack_correction_file(path)

    # Scan WavPack metadata sub-blocks for custom sample rate (0x27) or channel info (0x0D)
    sub_end = min(len(head), 8 + block_size) if block_size >= 24 else len(head)
    pos = 32
    for _ in range(64):
        if pos + 2 > sub_end:
            break
        meta_id = head[pos]
        is_large = bool(meta_id & 0x80)
        is_odd = bool(meta_id & 0x40)
        func_id = meta_id & 0x3F
        if is_large:
            if pos + 4 > sub_end:
                break
            words = head[pos + 1] | (head[pos + 2] << 8) | (head[pos + 3] << 16)
            pos += 4
        else:
            words = head[pos + 1]
            pos += 2
        byte_len = words * 2
        actual_len = byte_len - (1 if is_odd else 0)
        if pos + byte_len > sub_end:
            break
        if func_id == 0x27 and actual_len in (3, 4):
            sample_rate = int.from_bytes(head[pos : pos + actual_len], "little")
        elif func_id == 0x0D and actual_len >= 1:
            channels = int(head[pos])
        elif func_id == 0x0E and actual_len >= 1 and is_dsd:
            # DSD block rate shift (multiplier = 1 << rate_byte * 8)
            shift = head[pos]
            if sample_rate > 0 and shift <= 8:
                sample_rate = sample_rate * (1 << shift) * 8
        pos += byte_len

    dur_ms = 0
    if sample_rate > 0 and 0 < total_samples < 0xFFFFFFFF:
        dur_ms = int(round((total_samples * 1000.0) / float(sample_rate)))

    return {
        "codec": "dsd" if is_dsd else "wv",
        "sample_rate": sample_rate,
        "bit_depth": bit_depth,
        "channels": channels,
        "duration_ms": dur_ms,
        "is_lossless": is_lossless,
        "is_dsd": is_dsd,
        "tags": {},
    }


def _parse_ape_head(head: bytes) -> dict[str, Any] | None:
    if len(head) < 32 or head[:4] != b"MAC ":
        return None
    ver = int(struct.unpack_from("<H", head, 4)[0])
    sample_rate = 0
    bit_depth = 0
    channels = 0
    dur_ms = 0
    if ver >= 3980 and len(head) >= 52:
        desc_bytes = int(struct.unpack_from("<I", head, 8)[0])
        hdr_off = desc_bytes if (32 <= desc_bytes <= len(head) - 24) else 52
        if hdr_off + 24 <= len(head):
            _comp, _flags, blocks_per_frame, final_blocks, total_frames, bps, ch, sr = struct.unpack_from(
                "<HHIIIHHI", head, hdr_off
            )
            bit_depth = int(bps)
            channels = int(ch)
            sample_rate = int(sr)
            if sr > 0 and total_frames > 0:
                total_samples = (total_frames - 1) * blocks_per_frame + final_blocks
                if total_samples > 0:
                    dur_ms = int(round((total_samples * 1000.0) / float(sr)))
    else:
        _comp, flags, ch, sr = struct.unpack_from("<HHHI", head, 6)
        channels = int(ch)
        sample_rate = int(sr)
        bit_depth = 24 if (flags & 0x08) else (8 if (flags & 0x01) else 16)
    return {
        "codec": "ape",
        "sample_rate": sample_rate,
        "bit_depth": bit_depth,
        "channels": channels,
        "duration_ms": dur_ms,
        "is_lossless": True,
        "is_dsd": False,
        "tags": {},
    }


def _parse_tta_head(head: bytes) -> dict[str, Any] | None:
    pos = 0
    tags: dict[str, str] = {}
    if len(head) >= 10 and head[:3] == b"ID3":
        id3_sz = _syncsafe_int(head[6:10])
        tags.update(_parse_id3v2_tags(head[: min(len(head), 10 + id3_sz)]))
        pos = 10 + id3_sz
    if pos + 22 > len(head) or head[pos : pos + 4] != b"TTA1":
        return None
    _fmt, channels, bit_depth, sample_rate, data_len = struct.unpack_from("<HHHII", head, pos + 4)
    if sample_rate <= 0:
        return None
    dur_ms = int(round((data_len * 1000.0) / float(sample_rate))) if data_len > 0 else 0
    return {
        "codec": "tta",
        "sample_rate": int(sample_rate),
        "bit_depth": int(bit_depth),
        "channels": int(channels),
        "duration_ms": dur_ms,
        "is_lossless": True,
        "is_dsd": False,
        "tags": tags,
    }


def _parse_tak_head(head: bytes) -> dict[str, Any] | None:
    if len(head) < 18 or head[:4] != b"tBaK":
        return None
    pos = 4
    for _ in range(16):
        if pos + 4 > len(head):
            break
        meta_id = head[pos] & 0x7F
        meta_sz = head[pos + 1] | (head[pos + 2] << 8) | (head[pos + 3] << 16)
        pos += 4
        if meta_id == 0:
            break
        if meta_id == 1 and meta_sz >= 10 and pos + 10 <= len(head):
            bits = int.from_bytes(head[pos : pos + 10], "little")
            sample_count = (bits >> 10) & ((1 << 35) - 1)
            sample_rate = ((bits >> 48) & ((1 << 18) - 1)) + 6000
            bit_depth = ((bits >> 66) & 0x1F) + 8
            channels = ((bits >> 71) & 0x0F) + 1
            dur_ms = int(round((sample_count * 1000.0) / float(sample_rate))) if (sample_rate > 0 and sample_count > 0) else 0
            return {
                "codec": "tak",
                "sample_rate": int(sample_rate),
                "bit_depth": int(bit_depth),
                "channels": int(channels),
                "duration_ms": dur_ms,
                "is_lossless": True,
                "is_dsd": False,
                "tags": {},
            }
        pos += meta_sz
    return None


def _parse_ogg_head(head: bytes) -> dict[str, Any] | None:
    if len(head) < 36 or head[:4] != b"OggS":
        return None
    num_seg = head[26]
    p_start = 27 + num_seg
    if p_start + 16 > len(head):
        return None
    payload = head[p_start:]
    if payload.startswith(b"OpusHead") and len(payload) >= 19:
        channels = int(payload[9])
        return {
            "codec": "opus",
            "sample_rate": 48000,
            "bit_depth": 0,
            "channels": channels,
            "duration_ms": 0,
            "is_lossless": False,
            "is_dsd": False,
            "tags": {},
        }
    if payload.startswith(b"\x01vorbis") and len(payload) >= 28:
        channels = int(payload[11])
        sample_rate = int(struct.unpack_from("<I", payload, 12)[0])
        return {
            "codec": "ogg",
            "sample_rate": sample_rate,
            "bit_depth": 0,
            "channels": channels,
            "duration_ms": 0,
            "is_lossless": False,
            "is_dsd": False,
            "tags": {},
        }
    return None


def _parse_mp3_head(fh, file_size: int, head: bytes) -> dict[str, Any] | None:
    pos = 0
    tags: dict[str, str] = {}
    if len(head) >= 10 and head[:3] == b"ID3":
        id3_sz = _syncsafe_int(head[6:10])
        tags.update(_parse_id3v2_tags(head[: min(len(head), 10 + id3_sz)]))
        pos = 10 + id3_sz
        if pos + 4 > len(head):
            if pos >= file_size:
                return None
            fh.seek(pos)
            head = fh.read(8192)
            pos = 0

    scan_end = min(len(head) - 4, pos + 4096)
    for off in range(pos, max(pos, scan_end)):
        b0, b1, b2, b3 = head[off], head[off + 1], head[off + 2], head[off + 3]
        if b0 != 0xFF or (b1 & 0xE0) != 0xE0:
            continue
        ver_id = (b1 >> 3) & 0x3
        layer_id = (b1 >> 1) & 0x3
        br_idx = (b2 >> 4) & 0xF
        sr_idx = (b2 >> 2) & 0x3
        if ver_id == 1 or layer_id == 0 or br_idx in (0, 15) or sr_idx == 3:
            continue
        sr = _MPEG_SR_TABLE[ver_id][sr_idx]
        ch = 1 if ((b3 >> 6) & 0x3) == 3 else 2
        kbps = _MPEG1_L3_BITRATES[br_idx] if ver_id == 3 else _MPEG2_L3_BITRATES[br_idx]
        audio_bytes = max(0, file_size - (pos if pos > 0 else off))
        dur_ms = int(round((audio_bytes * 8.0) / float(kbps))) if kbps > 0 else 0
        return {
            "codec": "mp3",
            "sample_rate": sr,
            "bit_depth": 0,
            "channels": ch,
            "duration_ms": dur_ms,
            "is_lossless": False,
            "is_dsd": False,
            "tags": tags,
        }
    return None


def _parse_adts_aac_head(head: bytes) -> dict[str, Any] | None:
    if len(head) < 7:
        return None
    if head[0] == 0xFF and (head[1] & 0xF6) == 0xF0:
        sr_idx = (head[2] >> 2) & 0xF
        sr = _ADTS_SAMPLE_RATES[sr_idx]
        ch = ((head[2] & 0x1) << 2) | ((head[3] >> 6) & 0x3)
        if sr > 0:
            return {
                "codec": "aac",
                "sample_rate": sr,
                "bit_depth": 0,
                "channels": ch or 2,
                "duration_ms": 0,
                "is_lossless": False,
                "is_dsd": False,
                "tags": {},
            }
    return None


def _fallback_codec_info(ext: str) -> dict[str, Any]:
    e = ext.lower()
    if e in DSD_AUDIO_EXTENSIONS:
        return {
            "codec": "dsd",
            "sample_rate": 0,
            "bit_depth": 1,
            "channels": 0,
            "duration_ms": 0,
            "is_lossless": True,
            "is_dsd": True,
            "tags": {},
        }
    if e in (".aiff", ".aif"):
        codec = "aiff"
    else:
        codec = e.lstrip(".") or "audio"
    is_lossless = codec in LOSSLESS_CODECS
    return {
        "codec": codec,
        "sample_rate": 0,
        "bit_depth": 0,
        "channels": 0,
        "duration_ms": 0,
        "is_lossless": is_lossless,
        "is_dsd": False,
        "tags": {},
    }


def probe_hifi_header(path: str | Path) -> dict[str, Any]:
    """Read pure-Python binary header metadata from a local HiFi audio file without FFmpeg."""
    p = Path(path)
    ext = p.suffix.lower()
    fallback = _fallback_codec_info(ext)
    parsed: dict[str, Any] | None = None
    try:
        st = p.stat()
        file_size = int(st.st_size)
        if file_size > 0:
            with p.open("rb") as fh:
                head = fh.read(_MAX_HEADER_READ)
                if head:
                    if head[:4] == b"fLaC" or (ext == ".flac" and head[:3] == b"ID3"):
                        parsed = _parse_flac_stream(fh, file_size, head)
                    elif head[:4] in (b"RIFF", b"RIFX", b"RF64") and len(head) >= 12 and head[8:12] == b"WAVE":
                        parsed = _parse_wav_stream(fh, file_size, head)
                    elif head[:4] == b"DSD ":
                        parsed = _parse_dsf_stream(fh, file_size, head)
                    elif head[:4] == b"FRM8" and len(head) >= 16 and head[12:16] == b"DSD ":
                        parsed = _parse_dff_stream(fh, file_size, head)
                    elif head[:4] == b"FORM" and len(head) >= 12 and head[8:12] in (b"AIFF", b"AIFC"):
                        parsed = _parse_aiff_stream(fh, file_size, head)
                    elif len(head) >= 12 and head[4:8] == b"ftyp":
                        parsed = _parse_mp4_alac_stream(fh, file_size, head)
                    elif head[:4] == b"wvpk":
                        parsed = _parse_wavpack_head(p, head)
                    elif head[:4] == b"MAC ":
                        parsed = _parse_ape_head(head)
                    elif head[:4] == b"TTA1" or (ext == ".tta" and head[:3] == b"ID3"):
                        parsed = _parse_tta_head(head)
                    elif head[:4] == b"tBaK":
                        parsed = _parse_tak_head(head)
                    elif head[:4] == b"OggS":
                        parsed = _parse_ogg_head(head)
                    elif ext == ".mp3":
                        parsed = _parse_mp3_head(fh, file_size, head)
                    elif ext == ".aac":
                        parsed = _parse_adts_aac_head(head)
    except (OSError, struct.error, ValueError, OverflowError):
        parsed = None

    info = parsed if parsed is not None else fallback
    codec = str(info.get("codec") or fallback["codec"]).lower()
    sr = max(0, int(info.get("sample_rate") or 0))
    bd = max(0, int(info.get("bit_depth") or 0))
    ch = max(0, int(info.get("channels") or 0))
    dur_ms = max(0, int(info.get("duration_ms") or 0))
    is_dsd = bool(info.get("is_dsd")) or codec == "dsd"
    is_lossless = bool(info.get("is_lossless")) or is_dsd
    if is_dsd and bd == 0:
        bd = 1
    is_hires = bool(is_dsd or (is_lossless and (bd >= 24 or sr > 48000)))
    dsd_rate_label = classify_dsd_rate(sr) if is_dsd else ""
    spec_badge = format_spec_badge(codec, sr, bd, is_dsd=is_dsd, dsd_rate_label=dsd_rate_label)
    return {
        "codec": codec,
        "sample_rate": sr,
        "bit_depth": bd,
        "channels": ch,
        "duration_ms": dur_ms,
        "is_lossless": is_lossless,
        "is_hires": is_hires,
        "is_dsd": is_dsd,
        "dsd_rate_label": dsd_rate_label,
        "spec_badge": spec_badge,
        "tags": dict(info.get("tags") or {}),
    }


def _derive_filename_metadata(path: Path) -> tuple[str, str, str]:
    stem = path.stem.strip() or path.name
    artist = ""
    title = stem
    parts = [part.strip() for part in stem.split(" - ") if part.strip()]
    if len(parts) >= 3 and parts[0].isdigit():
        artist = parts[1]
        title = " - ".join(parts[2:])
    elif len(parts) == 2:
        if parts[0].isdigit():
            title = parts[1]
        else:
            artist = parts[0]
            title = parts[1]
    album = path.parent.name if path.parent else ""
    return title, artist, album


def _dir_identity(path_str: str, st: os.stat_result) -> tuple[Any, ...]:
    if st.st_ino:
        return (int(st.st_dev), int(st.st_ino))
    return ("path", os.path.normcase(os.path.realpath(path_str)))


def _file_identity_keys(path: Path) -> set[tuple[Any, ...]]:
    keys: set[tuple[Any, ...]] = set()
    try:
        rp = path.resolve()
    except OSError:
        rp = path
    keys.add(("path", os.path.normcase(str(rp))))
    try:
        st = rp.stat()
        if st.st_ino:
            keys.add(("ino", int(st.st_dev), int(st.st_ino)))
    except OSError:
        pass
    return keys


def _scandir_one(dir_path: Path) -> tuple[list[Path], list[Path], list[tuple[Path, os.stat_result]]]:
    cues: list[Path] = []
    audios: list[Path] = []
    subdirs: list[tuple[Path, os.stat_result]] = []
    try:
        with os.scandir(dir_path) as it:
            for entry in it:
                try:
                    st = entry.stat(follow_symlinks=True)
                except OSError:
                    # Broken symlink, permission error, or vanished entry
                    continue
                mode = st.st_mode
                if stat.S_ISDIR(mode):
                    subdirs.append((Path(entry.path), st))
                elif stat.S_ISREG(mode):
                    if st.st_size <= 0:
                        continue
                    ext = os.path.splitext(entry.name)[1].lower()
                    if ext == ".cue":
                        cues.append(Path(entry.path))
                    elif ext in HIFI_AUDIO_EXTENSIONS:
                        audios.append(Path(entry.path))
    except OSError:
        pass
    return cues, audios, subdirs


def _build_standalone_track(audio_path: Path) -> ScannedHiFiTrack | None:
    try:
        rp = audio_path.resolve()
        st = rp.stat()
        if st.st_size <= 0:
            return None
    except OSError:
        return None
    info = probe_hifi_header(rp)
    fb_title, fb_artist, fb_album = _derive_filename_metadata(rp)
    tags = info.get("tags") or {}
    return ScannedHiFiTrack(
        path=str(rp),
        title=str(tags.get("title") or fb_title).strip() or rp.stem,
        artist=str(tags.get("artist") or fb_artist).strip(),
        album=str(tags.get("album") or fb_album).strip(),
        codec=str(info["codec"]),
        sample_rate=int(info["sample_rate"]),
        bit_depth=int(info["bit_depth"]),
        channels=int(info["channels"]),
        duration_ms=int(info["duration_ms"]),
        is_lossless=bool(info["is_lossless"]),
        is_hires=bool(info["is_hires"]),
        is_dsd=bool(info["is_dsd"]),
        dsd_rate_label=str(info["dsd_rate_label"]),
        spec_badge=str(info["spec_badge"]),
        cue_path="",
        cue_track_no=0,
        start_ms=0,
        end_ms=0,
    )


def _expand_cue_sheet(
    cue_path: Path,
    image_probe_cache: dict[str, dict[str, Any]],
) -> tuple[list[ScannedHiFiTrack], set[tuple[Any, ...]]]:
    try:
        cp = cue_path.resolve()
        sheet: CueSheet = parse_cue_file(cp)
    except (OSError, ValueError, UnicodeError):
        return [], set()

    valid_tracks = []
    for ct in sheet.tracks:
        if ct.audio_path is None:
            continue
        try:
            ap = ct.audio_path.resolve()
            st = ap.stat()
            if not stat.S_ISREG(st.st_mode) or st.st_size <= 0:
                continue
        except OSError:
            continue
        valid_tracks.append((ct, ap))

    if not valid_tracks:
        return [], set()

    covered_keys: set[tuple[Any, ...]] = set()
    # Group tracks by backing audio image (case-normalized) so multi-file CUE sheets get accurate per-image windows
    grouped: list[tuple[str, Path, list[Any]]] = []
    for ct, ap in valid_tracks:
        covered_keys.update(_file_identity_keys(ap))
        ap_norm = os.path.normcase(str(ap))
        if grouped and grouped[-1][0] == ap_norm:
            grouped[-1][2].append(ct)
        else:
            grouped.append((ap_norm, ap, [ct]))

    out_tracks: list[ScannedHiFiTrack] = []
    for ap_key, ap, grp_tracks in grouped:
        info = image_probe_cache.get(ap_key)
        if info is None:
            info = probe_hifi_header(ap)
            image_probe_cache[ap_key] = info
        img_dur_ms = max(0, int(info["duration_ms"] or 0))
        img_sr = int(info["sample_rate"]) or 44100
        img_tags = info.get("tags") or {}
        try:
            windows = compute_cue_track_windows(grp_tracks, total_duration_ms=img_dur_ms, sample_rate=img_sr)
        except (ValueError, TypeError):
            continue
        for ct, win in zip(grp_tracks, windows):
            w_start = max(0, int(win["start_ms"]))
            w_end = max(0, int(win["end_ms"]))
            if img_dur_ms > 0:
                w_start = min(w_start, img_dur_ms)
                w_end = min(max(w_start, w_end), img_dur_ms)
                w_dur = max(0, w_end - w_start)
            else:
                w_dur = max(0, int(win["duration_ms"]))
            out_tracks.append(
                ScannedHiFiTrack(
                    path=str(ap),
                    title=str(ct.title or f"Track {ct.index:02d}").strip(),
                    artist=str(ct.performer or sheet.performer or img_tags.get("artist") or "").strip(),
                    album=str(ct.album or sheet.title or img_tags.get("album") or ap.parent.name).strip(),
                    codec=str(info["codec"]),
                    sample_rate=int(info["sample_rate"]),
                    bit_depth=int(info["bit_depth"]),
                    channels=int(info["channels"]),
                    duration_ms=w_dur,
                    is_lossless=bool(info["is_lossless"]),
                    is_hires=bool(info["is_hires"]),
                    is_dsd=bool(info["is_dsd"]),
                    dsd_rate_label=str(info["dsd_rate_label"]),
                    spec_badge=str(info["spec_badge"]),
                    cue_path=str(cp),
                    cue_track_no=int(ct.index),
                    start_ms=w_start,
                    end_ms=w_end,
                )
            )
    return out_tracks, covered_keys


def scan_hifi_folders(
    folders: Sequence[str | Path],
    *,
    recursive: bool = True,
    cancel: Any = None,
    progress_cb: Callable | None = None,
    max_workers: int | None = None,
) -> list[ScannedHiFiTrack]:
    """Scan local or NAS folders in bounded parallel for HiFi audio & CUE sheets.

    - Safely skips broken symlinks, permission errors, and 0-byte/unreadable files.
    - Prevents symlink directory loops via a ``(st_dev, st_ino)`` visited set.
    - Pairs ``.cue`` sheets with their backing single-image audio files and deduplicates
      raw disc images so they are never double-listed alongside virtual CUE chapters.
    - Reads audio headers strictly in pure Python without spawning FFmpeg processes.
    """
    if _is_cancelled(cancel):
        return []

    emit_progress = _build_progress_emitter(progress_cb)
    cpu_cnt = os.cpu_count() or 4
    workers = max(1, min(24, int(max_workers) if max_workers is not None else min(16, max(4, cpu_cnt))))

    visited_dirs: set[tuple[Any, ...]] = set()
    initial_dirs: list[Path] = []
    for raw_folder in folders or ():
        if _is_cancelled(cancel):
            return []
        try:
            p = Path(raw_folder)
            st = os.stat(p, follow_symlinks=True)
        except (OSError, TypeError, ValueError):
            continue
        if not stat.S_ISDIR(st.st_mode):
            continue
        ident = _dir_identity(str(p), st)
        if ident in visited_dirs:
            continue
        visited_dirs.add(ident)
        initial_dirs.append(p)

    if not initial_dirs:
        return []

    discovered_cues: list[Path] = []
    discovered_audios: list[Path] = []
    seen_cue_keys: set[tuple[Any, ...]] = set()
    seen_audio_keys: set[tuple[Any, ...]] = set()

    # Stage 1: Bounded-parallel directory traversal with symlink-loop guard
    executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="cozone-hifi-scan")
    try:
        in_flight: dict[Future, Path] = {}
        for d in initial_dirs:
            if _is_cancelled(cancel):
                break
            in_flight[executor.submit(_scandir_one, d)] = d

        while in_flight:
            if _is_cancelled(cancel):
                for fut in in_flight:
                    fut.cancel()
                return []
            done_set, _ = wait(in_flight.keys(), return_when=FIRST_COMPLETED)
            for fut in done_set:
                in_flight.pop(fut, None)
                if _is_cancelled(cancel):
                    for rem in in_flight:
                        rem.cancel()
                    return []
                try:
                    cues, audios, subdirs = fut.result()
                except Exception:
                    continue
                for cp in cues:
                    ckeys = _file_identity_keys(cp)
                    if not (ckeys & seen_cue_keys):
                        seen_cue_keys.update(ckeys)
                        discovered_cues.append(cp)
                for ap in audios:
                    akeys = _file_identity_keys(ap)
                    if not (akeys & seen_audio_keys):
                        seen_audio_keys.update(akeys)
                        discovered_audios.append(ap)
                if recursive:
                    for sub_path, sub_st in subdirs:
                        ident = _dir_identity(str(sub_path), sub_st)
                        if ident in visited_dirs:
                            continue
                        visited_dirs.add(ident)
                        if not _is_cancelled(cancel):
                            in_flight[executor.submit(_scandir_one, sub_path)] = sub_path

        if _is_cancelled(cancel):
            return []

        discovered_cues.sort(key=lambda p: os.path.normcase(str(p)))
        discovered_audios.sort(key=lambda p: os.path.normcase(str(p)))

        results: list[ScannedHiFiTrack] = []
        cue_covered_keys: set[tuple[Any, ...]] = set()
        image_probe_cache: dict[str, dict[str, Any]] = {}

        # Stage 2a: Expand CUE sheets & collect covered backing-image identities
        total_work = len(discovered_cues) + len(discovered_audios)
        completed = 0
        for cp in discovered_cues:
            if _is_cancelled(cancel):
                return results
            cue_tracks, cov_keys = _expand_cue_sheet(cp, image_probe_cache)
            results.extend(cue_tracks)
            cue_covered_keys.update(cov_keys)
            completed += 1
            emit_progress(completed, total_work, str(cp))

        # Filter out raw disc images already represented by CUE tracks
        standalone_audios: list[Path] = []
        for ap in discovered_audios:
            if _file_identity_keys(ap) & cue_covered_keys:
                continue
            standalone_audios.append(ap)

        total_work = len(discovered_cues) + len(standalone_audios)
        if not standalone_audios and total_work > 0 and completed == total_work and not _is_cancelled(cancel):
            emit_progress(completed, total_work, "")

        # Stage 2b: Bounded-parallel pure-Python header probing of standalone audio files
        if standalone_audios and not _is_cancelled(cancel):
            batch_limit = max(workers * 4, 32)
            idx_iter = iter(standalone_audios)
            probe_futs: dict[Future, Path] = {}

            def _submit_more() -> None:
                while len(probe_futs) < batch_limit and not _is_cancelled(cancel):
                    try:
                        nxt = next(idx_iter)
                    except StopIteration:
                        break
                    probe_futs[executor.submit(_build_standalone_track, nxt)] = nxt

            _submit_more()
            while probe_futs:
                if _is_cancelled(cancel):
                    for fut in probe_futs:
                        fut.cancel()
                    break
                done_set, _ = wait(probe_futs.keys(), return_when=FIRST_COMPLETED)
                for fut in done_set:
                    src_p = probe_futs.pop(fut, None)
                    try:
                        tr = fut.result()
                    except Exception:
                        tr = None
                    if tr is not None:
                        results.append(tr)
                    completed += 1
                    emit_progress(completed, total_work, str(src_p or ""))
                    if _is_cancelled(cancel):
                        break
                if _is_cancelled(cancel):
                    for fut in probe_futs:
                        fut.cancel()
                    break
                _submit_more()
    finally:
        executor.shutdown(wait=True, cancel_futures=True)

    results.sort(
        key=lambda t: (
            os.path.normcase(t.path),
            os.path.normcase(t.cue_path),
            int(t.cue_track_no),
            int(t.start_ms),
        )
    )
    return results


__all__ = [
    "DSD_AUDIO_EXTENSIONS",
    "HIFI_AUDIO_EXTENSIONS",
    "LOSSLESS_CODECS",
    "ScannedHiFiTrack",
    "classify_dsd_rate",
    "format_spec_badge",
    "probe_hifi_header",
    "scan_hifi_folders",
]
