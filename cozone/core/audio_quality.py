"""Bounded audio quality values and local, read-only encoding-header inspection.

``verified`` means the supported file header and its declared layout were checked.
It does not mean that every compressed frame decoded, or that a master was never
lossy or upsampled. Publication may additionally require a bounded local decode.
No network, application settings, aggregation models or media binaries are used.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, fields
import os
import re
import stat
import struct

from .alac_quality import AlacFormatError, AlacHeader, read_alac_header


MAX_SAMPLE_RATE = 1_048_575
MAX_DSD_SAMPLE_RATE = 49_152_000
MAX_BIT_DEPTH = 64
MAX_CHANNELS = 256
MAX_BITRATE = 10_000_000_000
MAX_HEADER_BYTES = 16 * 1024 * 1024
MAX_FILE_BYTES = 64 * 1024 * 1024 * 1024
MAX_CHUNKS = 128
_TOKEN = re.compile(r"[a-z0-9_.+,-]*", re.ASCII)
_DSD_CODECS = frozenset({"dsd", "dsf", "dff"})
_LOSSY = frozenset({"mp1", "mp2", "mp3", "aac", "opus", "vorbis", "wmav1", "wmav2",
                    "wmapro", "amr_nb", "amr_wb", "ac3", "eac3", "pcm_alaw", "pcm_mulaw"})
_PCM_GUID = bytes.fromhex("0100000000001000800000aa00389b71")
_RATE_CODES = {1: 88200, 2: 176400, 3: 192000, 4: 8000, 5: 16000,
               6: 22050, 7: 24000, 8: 32000, 9: 44100, 10: 48000, 11: 96000}
_DEPTH_CODES = {1: 8, 2: 12, 4: 16, 5: 20, 6: 24, 7: 32}


def _text(value, name: str, limit: int, *, token=False) -> str:
    if not isinstance(value, str) or len(value) > limit or any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError(f"音质{name}必须为有界单行文本")
    try:
        if len(value.encode("utf-8")) > limit * 4:
            raise ValueError(f"音质{name}过长")
    except UnicodeError as exc:
        raise ValueError(f"音质{name}编码无效") from exc
    value = value.strip()
    if token:
        value = value.lower()
        if not _TOKEN.fullmatch(value):
            raise ValueError(f"音质{name}含无效字符")
    return value


def _number(value, name: str, maximum: int) -> None:
    if value is not None and (type(value) is not int or not 1 <= value <= maximum):
        raise ValueError(f"音质{name}必须为有效整数或null")


@dataclass(frozen=True)
class AudioQuality:
    codec: str = ""
    container: str = ""
    sample_rate: int | None = None
    bit_depth: int | None = None
    channels: int | None = None
    bitrate: int | None = None
    lossless: bool | None = None
    verified: bool = False
    label: str = ""

    def __post_init__(self):
        object.__setattr__(self, "codec", _text(self.codec, "编码", 64, token=True))
        object.__setattr__(self, "container", _text(self.container, "容器", 128, token=True))
        object.__setattr__(self, "label", _text(self.label, "说明", 256))
        sample_rate_max = MAX_DSD_SAMPLE_RATE if self.codec in _DSD_CODECS else MAX_SAMPLE_RATE
        for name, maximum in (("sample_rate", sample_rate_max), ("bit_depth", MAX_BIT_DEPTH),
                              ("channels", MAX_CHANNELS), ("bitrate", MAX_BITRATE)):
            _number(getattr(self, name), name, maximum)
        if self.lossless is not None and type(self.lossless) is not bool:
            raise ValueError("音质lossless必须为布尔或null")
        if type(self.verified) is not bool:
            raise ValueError("音质verified必须为布尔")
        if self.lossless is True and (self.codec in _LOSSY or self.codec.startswith("adpcm_")):
            raise ValueError("已知有损编码不能声明为无损")
        if self.verified and self.lossless is True and self.codec == "wavpack":
            raise ValueError("WavPack可能使用hybrid模式，编码名不足以验证无损")

    def to_dict(self) -> dict:
        return {field.name: getattr(self, field.name) for field in fields(self)}

    @classmethod
    def from_dict(cls, value) -> AudioQuality:
        if value is None:
            return cls()
        if not isinstance(value, Mapping) or len(value) > 64:
            raise ValueError("音质必须为有界对象")
        return cls(**{field.name: value[field.name] for field in fields(cls) if field.name in value})


def _quality(value) -> AudioQuality:
    if value is None:
        return AudioQuality()
    if not isinstance(value, AudioQuality):
        raise ValueError("音质必须为AudioQuality或null")
    return value


def quality_rank(quality: AudioQuality | None) -> tuple[int, int, int, int]:
    """A parameter preference, not an acoustic score or cross-codec bitrate rank.

    Pre-download source claims remain selectable; the eventual publication must
    inspect the actual file. More channels and weaker FLAC compression are not
    higher quality. Caller supplies stable item/option identity for equal ranks.
    """
    value = _quality(quality)
    lossless = 2 if value.lossless is True else 1 if value.lossless is False else 0
    return (lossless, (value.bit_depth or 0) if value.lossless is True else 0,
            (value.sample_rate or 0) if value.lossless is True else 0, int(value.verified))


def bitrate_comparison_group(quality: AudioQuality | None) -> tuple[str, int, int] | None:
    """Return a declared, comparable lossy layout, never an acoustic score.

    Unknown codec/layout/bitrate facts cannot be treated as equal or as zero.
    A lossless container's compressed bitrate is deliberately not comparable.
    """
    value = _quality(quality)
    if (value.lossless is not False or value.codec not in _LOSSY or value.bitrate is None
            or value.sample_rate is None or value.channels is None):
        return None
    return value.codec, value.sample_rate, value.channels


def quality_text(quality: AudioQuality | None) -> str:
    value = _quality(quality)
    parts = [value.codec.upper() if value.codec else "编码未提供"]
    parts.append("无损编码" if value.lossless is True else "有损编码" if value.lossless is False else "无损状态未知")
    if value.bit_depth is not None:
        parts.append(f"{value.bit_depth} bit")
    if value.sample_rate is not None:
        parts.append(f"{value.sample_rate / 1000:g} kHz")
    if value.channels is not None:
        parts.append(f"{value.channels} 声道")
    if value.bitrate is not None:
        parts.append(f"{value.bitrate / 1000:g} kbps")
    parts.append("文件头参数已核实" if value.verified else "来源信息，未核实文件")
    if value.label:
        parts.append(value.label)
    if value.lossless is True:
        parts.append("母带来源未验证")
    return " · ".join(parts)


class _Unsupported(ValueError):
    pass


def _check_cancel(cancel) -> None:
    if cancel is None:
        return
    check = getattr(cancel, "check", None)
    if callable(check):
        check()
        return
    is_set = getattr(cancel, "is_set", None)
    if callable(is_set):
        stopped = is_set()
    elif callable(cancel):
        stopped = cancel()
    else:
        raise ValueError("取消令牌无效")
    if stopped:
        from .events import StopRequested
        raise StopRequested("cancel")


class _Reader:
    def __init__(self, stream, size: int, budget: int, cancel):
        self.stream, self.size, self.budget, self.cancel = stream, size, budget, cancel
        self.read_bytes = 0

    def read(self, count: int) -> bytes:
        _check_cancel(self.cancel)
        if count < 0 or self.read_bytes + count > self.budget:
            raise _Unsupported("音频头检查超过字节预算")
        if self.stream.tell() + count > self.size:
            raise _Unsupported("音频头或载荷已截断")
        raw = self.stream.read(count)
        self.read_bytes += len(raw)
        if len(raw) != count:
            raise _Unsupported("音频文件在检查时被截断")
        return raw

    def seek(self, offset: int) -> None:
        _check_cancel(self.cancel)
        if not 0 <= offset <= self.size:
            raise _Unsupported("音频块越过文件边界")
        self.stream.seek(offset)

    def tell(self) -> int:
        return self.stream.tell()


def _crc8(raw: bytes) -> int:
    value = 0
    for byte in raw:
        value ^= byte
        for _ in range(8):
            value = ((value << 1) ^ 7) & 255 if value & 128 else (value << 1) & 255
    return value


def _flac_frame(raw: bytes, rate: int, depth: int, channels: int, maximum_block: int) -> None:
    if len(raw) < 8 or raw[0] != 255 or raw[1] & 254 != 248 or raw[3] & 1:
        raise _Unsupported("FLAC首帧头无效或缺失")
    block_code, rate_code, channel_code, depth_code = raw[2] >> 4, raw[2] & 15, raw[3] >> 4, (raw[3] >> 1) & 7
    if block_code == 0 or rate_code == 15 or channel_code > 10 or depth_code == 3:
        raise _Unsupported("FLAC首帧使用保留参数")
    if (channel_code + 1 if channel_code < 8 else 2) != channels:
        raise _Unsupported("FLAC声道参数不一致")
    if depth_code and _DEPTH_CODES[depth_code] != depth:
        raise _Unsupported("FLAC有效位深不一致")
    first = raw[4]
    if first < 128:
        width, number = 1, first
    else:
        width = 0
        while width < 8 and first & (128 >> width):
            width += 1
        if not 2 <= width <= 7 or 4 + width >= len(raw):
            raise _Unsupported("FLAC帧序号编码无效")
        number = first & ((1 << (7 - width)) - 1)
        for byte in raw[5:4 + width]:
            if byte & 192 != 128:
                raise _Unsupported("FLAC帧序号编码无效")
            number = (number << 6) | (byte & 63)
        if number < (0x80, 0x800, 0x10000, 0x200000, 0x4000000, 0x80000000)[width - 2]:
            raise _Unsupported("FLAC帧序号不是最短编码")
    if number >= (1 << (36 if raw[1] & 1 else 31)):
        raise _Unsupported("FLAC帧序号越界")
    offset = 4 + width

    def extra(count):
        nonlocal offset
        if offset + count >= len(raw):
            raise _Unsupported("FLAC首帧头已截断")
        value = int.from_bytes(raw[offset:offset + count], "big")
        offset += count
        return value

    if block_code == 6:
        block = extra(1) + 1
    elif block_code == 7:
        block = extra(2) + 1
    else:
        block = 192 if block_code == 1 else 576 << (block_code - 2) if block_code <= 5 else 256 << (block_code - 8)
    if block > maximum_block:
        raise _Unsupported("FLAC帧块大小越过STREAMINFO")
    frame_rate = (extra(1) * 1000 if rate_code == 12 else extra(2) if rate_code == 13
                  else extra(2) * 10 if rate_code == 14 else _RATE_CODES.get(rate_code, rate))
    if frame_rate != rate or offset >= len(raw) or _crc8(raw[:offset]) != raw[offset]:
        raise _Unsupported("FLAC首帧参数或CRC无效")


def _flac(reader: _Reader) -> AudioQuality:
    info = None
    for index in range(MAX_CHUNKS):
        header = reader.read(4)
        kind, last = header[0] & 127, bool(header[0] & 128)
        length = int.from_bytes(header[1:], "big")
        if kind == 127 or (index == 0 and (kind != 0 or length != 34)) or (index > 0 and kind == 0):
            raise _Unsupported("FLAC STREAMINFO或元数据顺序无效")
        if index == 0:
            info = reader.read(34)
        else:
            reader.seek(reader.tell() + length)
        if last:
            break
    else:
        raise _Unsupported("FLAC元数据块超过检查上限")
    if info is None:
        raise _Unsupported("FLAC缺少STREAMINFO")
    minimum, maximum = int.from_bytes(info[:2], "big"), int.from_bytes(info[2:4], "big")
    small_frame, large_frame = int.from_bytes(info[4:7], "big"), int.from_bytes(info[7:10], "big")
    packed = int.from_bytes(info[10:18], "big")
    rate, channels, depth = (packed >> 44) & ((1 << 20) - 1), ((packed >> 41) & 7) + 1, ((packed >> 36) & 31) + 1
    if not 16 <= minimum <= maximum <= 65535 or not rate or not 4 <= depth <= 32:
        raise _Unsupported("FLAC STREAMINFO参数无效")
    if small_frame and large_frame and small_frame > large_frame:
        raise _Unsupported("FLAC帧大小声明无效")
    remaining = reader.size - reader.tell()
    if remaining < 8:
        raise _Unsupported("FLAC缺少实际音频帧")
    _flac_frame(reader.read(min(32, remaining)), rate, depth, channels, maximum)
    return AudioQuality("flac", "flac", rate, depth, channels, lossless=True, verified=True,
                        label="文件头参数已核实；未完整解码")


def _wave(reader: _Reader, signature: bytes) -> AudioQuality:
    order = "<" if signature == b"RIFF" else ">"
    declared = struct.unpack(order + "I", reader.read(4))[0] + 8
    if reader.read(4) != b"WAVE" or declared != reader.size or declared < 44:
        raise _Unsupported("WAVE容器大小或签名无效")
    fmt, data_size = None, None
    for _ in range(MAX_CHUNKS):
        if reader.tell() == declared:
            break
        chunk, size = reader.read(4), struct.unpack(order + "I", reader.read(4))[0]
        start = reader.tell()
        end = start + size + (size & 1)
        if end > declared:
            raise _Unsupported("WAVE块越过容器边界")
        if chunk == b"fmt ":
            if fmt is not None or not 16 <= size <= 4096:
                raise _Unsupported("WAVE格式块重复或大小无效")
            fmt = reader.read(size)
        elif chunk == b"data":
            if data_size is not None or not size:
                raise _Unsupported("WAVE音频块重复或为空")
            data_size = size
        reader.seek(end)
    else:
        raise _Unsupported("WAVE元数据块超过检查上限")
    if reader.tell() != declared or fmt is None or data_size is None:
        raise _Unsupported("WAVE缺少完整格式或音频块")
    tag, channels, rate, byte_rate, alignment, storage = struct.unpack(order + "HHIIHH", fmt[:16])
    if not 1 <= channels <= MAX_CHANNELS or not 1 <= rate <= MAX_SAMPLE_RATE or not byte_rate or not alignment:
        raise _Unsupported("WAVE音频参数无效")
    depth = storage
    if tag == 0xFFFE:
        if order != "<" or len(fmt) < 40:
            raise _Unsupported("WAVE扩展格式暂不能可靠验证")
        extra, depth = struct.unpack("<HH", fmt[16:20])
        if extra < 22 or extra + 18 > len(fmt) or fmt[24:40] != _PCM_GUID or not 1 <= depth <= storage:
            raise _Unsupported("WAVE有效位深或子编码未验证")
        mask = int.from_bytes(fmt[20:24], "little")
        if mask and mask.bit_count() != channels:
            raise _Unsupported("WAVE声道布局不一致")
        tag = 1
    if tag in (6, 7):
        if storage != 8 or alignment != channels or byte_rate != rate * channels or data_size % channels:
            raise _Unsupported("压扩WAVE存储位宽、对齐或码率不一致")
        return AudioQuality("pcm_alaw" if tag == 6 else "pcm_mulaw", "wav", rate,
                            channels=channels, bitrate=byte_rate * 8, lossless=False, verified=True,
                            label="压扩编码，不是线性PCM无损")
    if tag != 1:
        return AudioQuality(container="wav", sample_rate=rate, channels=channels,
                            label="WAVE子编码尚未可靠验证")
    if storage not in (8, 16, 24, 32) or alignment != channels * (storage // 8) or byte_rate != rate * alignment:
        raise _Unsupported("PCM存储位宽、对齐或码率不一致")
    if data_size % alignment:
        raise _Unsupported("PCM音频数据未按完整样本对齐")
    codec = "pcm_u8" if storage == 8 else f"pcm_s{storage}{'le' if order == '<' else 'be'}"
    return AudioQuality(codec, "wav", rate, depth, channels, byte_rate * 8, True, True,
                        "线性PCM文件头与载荷布局已核实；未完整解码")


def _decode_ieee_extended80(raw: bytes) -> int:
    """Decode big-endian 80-bit IEEE 754 extended float sample rate used by AIFF COMM."""
    if len(raw) != 10:
        raise _Unsupported("AIFF采样率字段长度无效")
    sign = raw[0] & 0x80
    expon = ((raw[0] & 0x7F) << 8) | raw[1]
    mantissa = int.from_bytes(raw[2:10], "big")
    if sign or expon in (0, 0x7FFF) or mantissa == 0:
        raise _Unsupported("AIFF采样率编码无效")
    shift = expon - 16383 - 63
    if shift >= 0:
        if shift > 32:
            raise _Unsupported("AIFF采样率越界")
        return mantissa << shift
    rshift = -shift
    if rshift > 128:
        raise _Unsupported("AIFF采样率过小")
    return (mantissa + (1 << (rshift - 1))) >> rshift


def _aiff(reader: _Reader) -> AudioQuality:
    declared = struct.unpack(">I", reader.read(4))[0] + 8
    form_type = reader.read(4)
    if form_type not in (b"AIFF", b"AIFC") or declared != reader.size or declared < 46:
        raise _Unsupported("AIFF容器大小或签名无效")
    comm, ssnd_payload = None, None
    for _ in range(MAX_CHUNKS):
        if reader.tell() == declared:
            break
        chunk = reader.read(4)
        size = struct.unpack(">I", reader.read(4))[0]
        start = reader.tell()
        end = start + size + (size & 1)
        if end > declared:
            raise _Unsupported("AIFF块越过容器边界")
        if chunk == b"COMM":
            if comm is not None or not (18 <= size <= 4096):
                raise _Unsupported("AIFF格式块重复或大小无效")
            comm = reader.read(size)
        elif chunk == b"SSND":
            if ssnd_payload is not None or size < 8:
                raise _Unsupported("AIFF音频块重复或为空")
            ssnd_offset, _block_size = struct.unpack(">II", reader.read(8))
            payload_bytes = size - 8 - ssnd_offset
            if payload_bytes <= 0:
                raise _Unsupported("AIFF音频载荷为空或偏移无效")
            ssnd_payload = payload_bytes
        reader.seek(end)
    else:
        raise _Unsupported("AIFF元数据块超过检查上限")
    if reader.tell() != declared or comm is None or ssnd_payload is None:
        raise _Unsupported("AIFF缺少完整格式或音频块")
    channels, num_frames, bits = struct.unpack(">HIH", comm[:8])
    rate = _decode_ieee_extended80(comm[8:18])
    if not 1 <= channels <= MAX_CHANNELS or not 1 <= rate <= MAX_SAMPLE_RATE or num_frames == 0:
        raise _Unsupported("AIFF音频参数无效")
    compression = b"NONE"
    if form_type == b"AIFC":
        if len(comm) < 22:
            raise _Unsupported("AIFC缺少压缩类型声明")
        compression = comm[18:22]
        if compression in (b"ulaw", b"ULAW", b"alaw", b"ALAW"):
            if bits not in (8, 16) or ssnd_payload < num_frames * channels or ssnd_payload % channels:
                raise _Unsupported("压扩AIFC存储位宽或载荷对齐不一致")
            codec = "pcm_mulaw" if compression.lower() == b"ulaw" else "pcm_alaw"
            return AudioQuality(codec, "aiff", rate, channels=channels, bitrate=rate * channels * 8,
                                lossless=False, verified=True, label="压扩编码，不是线性PCM无损")
        if compression not in (b"NONE", b"sowt"):
            return AudioQuality(container="aiff", sample_rate=rate, channels=channels,
                                label="AIFC子编码尚未可靠验证")
    elif len(comm) != 18:
        raise _Unsupported("AIFF COMM块大小无效")
    if bits not in (8, 16, 24, 32):
        raise _Unsupported("AIFF线性PCM位深不受支持")
    frame_bytes = channels * (bits // 8)
    if ssnd_payload < num_frames * frame_bytes or ssnd_payload % frame_bytes:
        raise _Unsupported("AIFF音频载荷与声明样本数或对齐不一致")
    endian = "le" if compression == b"sowt" else "be"
    codec = "pcm_s8" if bits == 8 else f"pcm_s{bits}{endian}"
    return AudioQuality(codec, "aiff", rate, bits, channels, rate * frame_bytes * 8, True, True,
                        "AIFF线性PCM文件头与载荷布局已核实；未完整解码")


def _dsf(reader: _Reader) -> AudioQuality:
    if reader.size < 92:
        raise _Unsupported("DSF文件长度不足")
    chunk_size, total_size, metadata_offset = struct.unpack("<QQQ", reader.read(24))
    if chunk_size != 28 or total_size != reader.size:
        raise _Unsupported("DSF容器大小声明无效")
    if metadata_offset and not (92 <= metadata_offset <= reader.size):
        raise _Unsupported("DSF元数据偏移越界")
    fmt_id = reader.read(4)
    fmt_size = struct.unpack("<Q", reader.read(8))[0]
    if fmt_id != b"fmt " or fmt_size != 52:
        raise _Unsupported("DSF格式块签名或大小无效")
    fmt_ver, fmt_kind, ch_type, channels, rate, bits, sample_count, block_size, reserved = struct.unpack(
        "<IIIIIIQII", reader.read(40)
    )
    if (
        fmt_ver != 1
        or fmt_kind != 0
        or not 1 <= ch_type <= 7
        or not 1 <= channels <= MAX_CHANNELS
        or not 2_000_000 <= rate <= MAX_DSD_SAMPLE_RATE
        or bits not in (1, 8)
        or sample_count == 0
        or block_size == 0
        or reserved != 0
    ):
        raise _Unsupported("DSF格式参数无效")
    data_id = reader.read(4)
    data_size = struct.unpack("<Q", reader.read(8))[0]
    if data_id != b"data" or data_size <= 12 or 80 + data_size > reader.size:
        raise _Unsupported("DSF音频数据块无效或越界")
    if metadata_offset and 80 + data_size > metadata_offset:
        raise _Unsupported("DSF音频数据块与元数据区重叠")
    return AudioQuality("dsd", "dsf", rate, 1, channels, rate * channels, True, True,
                        "DSF文件头与载荷布局已核实；未完整解码")


def _dff(reader: _Reader) -> AudioQuality:
    if reader.size < 40:
        raise _Unsupported("DSDIFF文件长度不足")
    form_size = struct.unpack(">Q", reader.read(8))[0]
    declared = form_size + 12
    if reader.read(4) != b"DSD " or declared != reader.size:
        raise _Unsupported("DSDIFF容器大小或签名无效")
    rate = None
    channels = None
    audio_bytes = None
    for _ in range(MAX_CHUNKS):
        if reader.tell() == declared:
            break
        chunk = reader.read(4)
        size = struct.unpack(">Q", reader.read(8))[0]
        start = reader.tell()
        end = start + size + (size & 1)
        if end > declared:
            raise _Unsupported("DSDIFF块越过容器边界")
        if chunk == b"PROP":
            if size < 4 or reader.read(4) != b"SND ":
                raise _Unsupported("DSDIFF PROP块类型无效")
            prop_end = start + size
            for _sub in range(MAX_CHUNKS):
                if reader.tell() >= prop_end:
                    break
                if prop_end - reader.tell() < 12:
                    raise _Unsupported("DSDIFF PROP子块截断")
                sub_id = reader.read(4)
                sub_size = struct.unpack(">Q", reader.read(8))[0]
                sub_start = reader.tell()
                sub_end = sub_start + sub_size + (sub_size & 1)
                if sub_end > prop_end:
                    raise _Unsupported("DSDIFF PROP子块越界")
                if sub_id == b"FS  " and sub_size == 4:
                    rate = struct.unpack(">I", reader.read(4))[0]
                elif sub_id == b"CHNL" and sub_size >= 2:
                    channels = struct.unpack(">H", reader.read(2))[0]
                elif sub_id == b"CMPR" and sub_size >= 4:
                    cmpr = reader.read(4)
                    if cmpr not in (b"DSD ", b"DST "):
                        raise _Unsupported("DSDIFF压缩类型不受支持")
                reader.seek(sub_end)
        elif chunk in (b"DSD ", b"DST "):
            if audio_bytes is not None or size == 0:
                raise _Unsupported("DSDIFF音频块重复或为空")
            audio_bytes = size
        reader.seek(end)
    else:
        raise _Unsupported("DSDIFF元数据块超过检查上限")
    if (
        reader.tell() != declared
        or rate is None
        or channels is None
        or audio_bytes is None
        or not 1 <= channels <= MAX_CHANNELS
        or not 2_000_000 <= rate <= MAX_DSD_SAMPLE_RATE
    ):
        raise _Unsupported("DSDIFF缺少有效采样率、声道或音频块")
    return AudioQuality("dsd", "dff", rate, 1, channels, rate * channels, True, True,
                        "DSDIFF文件头与载荷布局已核实；未完整解码")


def _inspect_audio_file(path, *, max_header_bytes, max_file_bytes, cancel):
    """Share the regular-local-file identity and byte-budget boundary."""
    for value, maximum in ((max_header_bytes, MAX_HEADER_BYTES), (max_file_bytes, MAX_FILE_BYTES)):
        if type(value) is not int or not 1 <= value <= maximum:
            raise ValueError("音频检查预算必须为有效整数")
    _check_cancel(cancel)
    try:
        local = os.fspath(path)
        if not isinstance(local, str) or not local or "\x00" in local:
            raise _Unsupported("本地音频文件路径无效")
        # Reject explicit SMB/device namespaces before even stat() can access
        # them. Extended drive-local Windows paths still support long names.
        normalized = local.replace("\\", "/")
        if normalized.startswith("//") and re.match(r"^//\?/[a-zA-Z]:/", normalized) is None:
            raise _Unsupported("音频检查不接受网络或设备命名空间")
        before = os.stat(local, follow_symlinks=False)
        if not stat.S_ISREG(before.st_mode):
            raise _Unsupported("音频检查仅接受普通本地文件")
        if not 1 <= before.st_size <= max_file_bytes:
            raise _Unsupported("音频文件为空或超过检查大小上限")
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        descriptor = os.open(local, flags)
        try:
            stream = os.fdopen(descriptor, "rb")
        except BaseException:
            os.close(descriptor)
            raise
        with stream:
            opened = os.fstat(stream.fileno())
            def identity(row):
                return row.st_size, row.st_mtime_ns, row.st_dev, row.st_ino

            if not stat.S_ISREG(opened.st_mode) or identity(before) != identity(opened):
                raise _Unsupported("音频文件在检查前被替换")
            reader = _Reader(stream, opened.st_size, max_header_bytes, cancel)
            magic = reader.read(4)
            alac = None
            if magic == b"fLaC":
                quality = _flac(reader)
            elif magic in (b"RIFF", b"RIFX"):
                quality = _wave(reader, magic)
            elif magic == b"FORM":
                quality = _aiff(reader)
            elif magic == b"DSD ":
                quality = _dsf(reader)
            elif magic == b"FRM8":
                quality = _dff(reader)
            elif reader.size >= 8 and reader.read(4) == b"ftyp":
                reader.seek(0)
                try:
                    alac = read_alac_header(reader)
                except AlacFormatError as error:
                    raise _Unsupported(str(error)) from error
                quality = AudioQuality("alac", "m4a", alac.sample_rate, alac.bit_depth, alac.channels,
                                       lossless=True, verified=True,
                                       label="ALAC配置与样本布局已核实；未完整解码")
            else:
                quality = AudioQuality(label="此音频编码尚未可靠验证")
            _check_cancel(cancel)
            if identity(opened) != identity(os.fstat(stream.fileno())):
                raise _Unsupported("音频文件在检查过程中发生变化")
            return quality, alac
    except _Unsupported as exc:
        return AudioQuality(label=str(exc)), None
    except OSError as exc:
        return AudioQuality(label=f"无法读取本地音频文件（{type(exc).__name__}），编码未验证"), None
    except (TypeError, ValueError) as exc:
        # Malformed local header values cannot become a trusted quality claim.
        return AudioQuality(label=f"音频头参数无效（{type(exc).__name__}），编码未验证"), None


def inspect_audio_file(path, *, max_header_bytes=65536, max_file_bytes=MAX_FILE_BYTES, cancel=None) -> AudioQuality:
    """Inspect only a caller-owned newly downloaded regular local file.

    Header reads and chunk count are bounded. Large metadata/audio blocks are
    skipped using validated local offsets, never allocated or sent to a codec.
    Unknown/invalid headers and OS failures are explicit unverified results.
    Cancellation propagates, including the worker's existing StopRequested.
    The caller, not this helper, owns output-root admission and final publishing.
    """
    return _inspect_audio_file(path, max_header_bytes=max_header_bytes, max_file_bytes=max_file_bytes,
                               cancel=cancel)[0]


def inspect_alac_file(path, *, max_header_bytes=MAX_HEADER_BYTES, max_file_bytes=MAX_FILE_BYTES,
                      cancel=None) -> AlacHeader | None:
    """Return bounded ALAC layout facts, not a full-decode or master verdict.

    It uses the same local-path, opened-file identity and cancellation boundary
    as ``inspect_audio_file``. Unknown, unsupported or invalid files return None.
    """
    return _inspect_audio_file(path, max_header_bytes=max_header_bytes, max_file_bytes=max_file_bytes,
                               cancel=cancel)[1]
