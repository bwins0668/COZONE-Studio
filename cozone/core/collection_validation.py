"""Validate new owned collection payloads before the transport publishes them."""
from __future__ import annotations

from dataclasses import dataclass, fields, replace
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import tempfile
import threading
import time

from .errors import LocalError, TransientError, UnsupportedError, local_kind
from .audio_quality import AudioQuality

MAX_DECODE_SECONDS = 120.0
MAX_STDERR_BYTES = 1024 * 1024
MAX_DECODE_METADATA_BYTES = 64 * 1024 * 1024
MAX_DECODE_PCM_BYTES = 8 * 1024 ** 3
_DECODER_FAULT = threading.Event()
_RETAINED_DECODER_CLEANUPS = []


@dataclass(frozen=True, slots=True)
class CollectionPayloadDescriptor:
    """Content parameters only; never evidence of source access or consent.

    The caller separately owns admission and authorization. A descriptor has no
    URL, account, availability, DRM, header, destination or scheduling fields.
    """

    kind: str
    format: str
    quality: AudioQuality | None = None
    lossless_only: bool = False

    def __post_init__(self):
        from .collection_intent import supports_collection_format

        if type(self.kind) is not str or self.kind not in ("music", "ebooks"):
            raise ValueError("聚合文件描述符类型无效")
        if type(self.format) is not str or not supports_collection_format(self.kind, self.format):
            raise ValueError("聚合文件描述符格式必须为当前支持的标准格式")
        if type(self.lossless_only) is not bool:
            raise ValueError("聚合文件描述符无损选择必须为布尔")
        if self.quality is not None:
            if type(self.quality) is not AudioQuality:
                raise ValueError("聚合文件描述符音质必须为 AudioQuality 或空")
            # Recheck the exact typed values without carrying any additional
            # dynamic instance attributes into this narrow content boundary.
            values = {field.name: getattr(self.quality, field.name) for field in fields(AudioQuality)}
            object.__setattr__(self, "quality", AudioQuality(**values))
        if self.kind == "ebooks" and (self.quality is not None or self.lossless_only):
            raise ValueError("电子书文件描述符不接受音乐音质或无损选择")
        if self.lossless_only and (self.quality is None or self.quality.lossless is not True):
            raise ValueError("来源没有声明可用的无损版本；未降级为有损或试听")


def _cancelled(cancel):
    if cancel is not None and cancel():
        raise TransientError("音乐文件核验已取消，未发布新文件")


def _finish_decoder(process, path, identity, operation_error):
    """Retain uncertain ownership rather than deleting a possibly live input."""
    from .media_transport import MediaCleanupError

    errors = []
    dead = False
    try:
        running = process.poll() is None
    except OSError as error:
        errors.append(error)
        running = True
    if running:
        try:
            process.kill()
        except OSError as error:
            errors.append(error)
    try:
        process.wait(timeout=3)
        dead = process.returncode is not None
    except (OSError, subprocess.TimeoutExpired) as error:
        errors.append(error)
    handle_closed = True
    handle = getattr(process, "_handle", None)
    if dead and handle is not None and not getattr(handle, "closed", False):
        try:
            handle.Close()
        except OSError as error:
            errors.append(error)
            handle_closed = False
    if dead and handle_closed:
        if errors and operation_error is not None:
            operation_error.decode_cleanup_notes = tuple(errors)
        return
    # Keep an unknown-live process's control handle available. The transport's
    # existing typed cleanup protocol recognizes this exact temp identity and
    # will not unlink it behind a possibly still-reading decoder.
    failure = MediaCleanupError("音乐核验进程清理未确认，已停止新的解码核验", ownership=dict(
        process=process, temporary=Path(path), temp_identity=identity, operation_error=operation_error,
        cleanup_errors=tuple(errors), process_reaped=dead, control_handle_retained=not dead))
    _RETAINED_DECODER_CLEANUPS.append(failure)
    _DECODER_FAULT.set()
    raise failure from (operation_error or (errors[0] if errors else None))


def _declared_samples(path, quality, *, cancel=None):
    """A known total is required to detect clean-boundary FLAC truncation."""
    if quality.codec == "alac" and quality.container == "m4a":
        from .audio_quality import inspect_alac_file

        # Recheck the self-contained sample tables rather than trusting a source
        # claim, file suffix, container duration or the decoder's exit status.
        header = inspect_alac_file(path, cancel=lambda: _cancelled(cancel))
        if header is None or any(getattr(header, field) != getattr(quality, field)
                                 for field in ("sample_rate", "bit_depth", "channels")):
            raise UnsupportedError("ALAC完整本地样本布局或参数声明无效")
        samples = header.total_samples
        if not samples or not quality.channels or samples * quality.channels * 4 > MAX_DECODE_PCM_BYTES:
            raise UnsupportedError("音频未提供可核验的完整样本总数或超过解码预算")
        return samples
    with Path(path).open("rb") as stream:
        header = stream.read(42)
        if quality.container == "flac":
            if (len(header) != 42 or header[:4] != b"fLaC" or header[4] & 127
                    or header[5:8] != b"\x00\x00\x22"):
                raise UnsupportedError("FLAC样本总数声明无效")
            samples = int.from_bytes(header[18:26], "big") & ((1 << 36) - 1)
        else:
            order = "<" if header[:4] == b"RIFF" else ">" if header[:4] == b"RIFX" else ""
            if not order:
                raise UnsupportedError("WAV样本总数声明无效")
            stream.seek(12)
            alignment = data = None
            for _index in range(128):
                chunk = stream.read(8)
                if not chunk:
                    break
                if len(chunk) != 8:
                    raise UnsupportedError("WAV音频块声明不完整")
                size = struct.unpack(order + "I", chunk[4:])[0]
                start = stream.tell()
                if chunk[:4] == b"fmt ":
                    raw = stream.read(16)
                    if len(raw) != 16:
                        raise UnsupportedError("WAV格式块声明不完整")
                    alignment = struct.unpack(order + "H", raw[12:14])[0]
                elif chunk[:4] == b"data":
                    data = size
                stream.seek(start + size + (size & 1))
            if not alignment or not data or data % alignment:
                raise UnsupportedError("WAV样本总数声明无效")
            samples = data // alignment
    if not samples or not quality.channels or samples * quality.channels * 4 > MAX_DECODE_PCM_BYTES:
        raise UnsupportedError("音频未提供可核验的完整样本总数或超过解码预算")
    return samples


def _check_decoded_frames(stream, quality, expected_samples, cancel, deadline):
    stream.seek(0)
    samples = total_bytes = records = 0
    timebase = codec = False
    while True:
        _cancelled(cancel)
        if time.monotonic() >= deadline:
            raise TransientError("本地无损解码核验超过时间预算")
        line = stream.readline(1025)
        if not line:
            break
        if len(line) > 1024 or not line.endswith(b"\n"):
            raise UnsupportedError("音频解码核验输出无效")
        if line.startswith(b"#"):
            match = re.fullmatch(rb"#tb\s+0:\s+1/([0-9]{1,10})\s*", line)
            if match:
                timebase = int(match.group(1)) == quality.sample_rate
            match = re.fullmatch(rb"#codec_id\s+0:\s+pcm_s32le\s*", line)
            codec = codec or match is not None
            continue
        fields = [part.strip() for part in line.split(b",")]
        if (len(fields) != 6 or fields[0] != b"0" or not re.fullmatch(rb"[0-9]{1,12}", fields[3])
                or not re.fullmatch(rb"[0-9]{1,12}", fields[4]) or not re.fullmatch(rb"[0-9a-f]{32}", fields[5])):
            raise UnsupportedError("音频解码帧核验输出无效")
        count, size = int(fields[3]), int(fields[4])
        if not count or size != count * quality.channels * 4:
            raise UnsupportedError("实际解码声道或样本宽度与文件声明不一致")
        samples += count
        total_bytes += size
        records += 1
        if samples > expected_samples or total_bytes > MAX_DECODE_PCM_BYTES:
            raise UnsupportedError("实际解码样本超过文件声明或预算")
    if not timebase or not codec or not records or samples != expected_samples:
        raise UnsupportedError("实际解码样本总数或参数与文件声明不一致，未发布缺片文件")


def _decode_audio(path, quality, ffmpeg, *, cancel=None, timeout=MAX_DECODE_SECONDS):
    """Decode native FLAC, linear WAV or validated ALAC, never a source URL."""
    _cancelled(cancel)
    if _DECODER_FAULT.is_set():
        from .media_transport import MediaCleanupError

        retained = _RETAINED_DECODER_CLEANUPS[-1].ownership if _RETAINED_DECODER_CLEANUPS else {}
        raise MediaCleanupError("音乐核验后台仍有未确认的清理，未启动新解码", ownership=retained)
    if not isinstance(ffmpeg, str) or not ffmpeg or not Path(ffmpeg).is_file():
        raise UnsupportedError("缺少本地 FFmpeg，无法完成无损文件解码核验")
    demuxer = ("flac" if quality.container == "flac" else "wav" if quality.container in ("wav", "wave")
               else "mov" if quality.codec == "alac" and quality.container == "m4a" else "")
    if not demuxer:
        raise UnsupportedError("当前不能可靠核验这个无损容器，未降级保存")
    expected_samples = _declared_samples(path, quality, cancel=cancel)
    before = Path(path).stat()
    identity = before.st_dev, before.st_ino
    command = [ffmpeg, "-nostdin", "-hide_banner", "-v", "error", "-xerror", "-max_alloc", "134217728",
               "-err_detect", "crccheck+bitstream+buffer+explode", "-protocol_whitelist", "file,pipe",
               "-f", demuxer, *(["-enable_drefs", "0", "-use_absolute_path", "0", "-c:a", "alac", "-threads", "1"]
                                if demuxer == "mov" else []),
               "-i", str(path), "-map", "0:a:0", "-vn", "-sn", "-dn", "-threads", "1",
               "-c:a", "pcm_s32le", "-f", "framemd5", "-"]
    environment = dict(os.environ)
    # FFREPORT can write an arbitrary report path even for a strictly local
    # decode. It is not part of a user's selected music-source configuration.
    environment.pop("FFREPORT", None)
    process = None
    deadline = time.monotonic() + min(MAX_DECODE_SECONDS, max(0.1, float(timeout)))
    with (tempfile.TemporaryFile(prefix=".ogverify-", suffix=".stderr", dir=Path(path).parent) as stderr,
          tempfile.TemporaryFile(prefix=".ogverify-", suffix=".framemd5", dir=Path(path).parent) as frames):
        try:
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=frames, stderr=stderr,
                                       env=environment, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            while process.poll() is None:
                _cancelled(cancel)
                if (time.monotonic() >= deadline or os.fstat(stderr.fileno()).st_size > MAX_STDERR_BYTES
                        or os.fstat(frames.fileno()).st_size > MAX_DECODE_METADATA_BYTES):
                    raise TransientError("本地无损解码核验超时或错误输出超过限制")
                time.sleep(0.05)
            process.wait()
            _cancelled(cancel)
            if (process.returncode != 0 or os.fstat(stderr.fileno()).st_size
                    or os.fstat(frames.fileno()).st_size > MAX_DECODE_METADATA_BYTES):
                raise UnsupportedError("音乐文件未通过完整本地解码核验，未发布为无损文件")
            _check_decoded_frames(frames, quality, expected_samples, cancel, deadline)
        except OSError as error:
            raise LocalError("无法完成音乐文件核验，请检查本地文件与组件", local=local_kind(error) or "root") from None
        finally:
            if process is not None:
                _finish_decoder(process, path, identity, sys.exc_info()[1])


def validate_collection_file(path, intent, *, ffmpeg=None, cancel=None):
    """Recheck the complete anonymous/public intent before inspecting a file."""
    from .collection_intent import validate_collection

    intent = validate_collection(intent)
    source = AudioQuality.from_dict(intent["quality"]) if intent["quality"] is not None else None
    descriptor = CollectionPayloadDescriptor(intent["kind"], intent["format"], source, intent["lossless_only"])
    return validate_collection_payload(path, descriptor, ffmpeg=ffmpeg, cancel=cancel)


def validate_collection_payload(path, descriptor, *, ffmpeg=None, cancel=None):
    """Validate an owned payload without judging how its source was admitted.

    Return the same observed AudioQuality/None and preserve the existing decoder,
    cancellation and uncertain-cleanup errors. This does not grant source access,
    create tasks or publish files; the calling pipeline must do those checks.
    """
    if type(descriptor) is not CollectionPayloadDescriptor:
        raise ValueError("聚合文件核验必须使用类型化的载荷描述符")
    # Frozen slots prevent accidental extra fields. Reconstruct to validate even
    # values that another trusted Python caller changed using object.__setattr__.
    descriptor = CollectionPayloadDescriptor(descriptor.kind, descriptor.format,
                                            descriptor.quality, descriptor.lossless_only)
    _cancelled(cancel)
    if descriptor.kind == "ebooks":
        from .ebook_validation import validate_ebook_file

        try:
            validate_ebook_file(path, descriptor.format, cancel=cancel)
        except ValueError as error:
            _cancelled(cancel)
            raise UnsupportedError(str(error)) from None
        return None
    from .audio_quality import MAX_HEADER_BYTES, inspect_audio_file

    observed = inspect_audio_file(path, max_header_bytes=MAX_HEADER_BYTES, cancel=lambda: _cancelled(cancel))
    source = descriptor.quality
    strict = descriptor.lossless_only or (source is not None and source.lossless is True)
    if strict:
        if observed.lossless is not True or observed.verified is not True:
            raise UnsupportedError("实际文件未能确认无损参数，未降级为有损或未知音质")
        if source is not None:
            if source.codec and source.codec not in ("pcm", "wav", "wave") and source.codec != observed.codec:
                raise UnsupportedError("实际文件编码与所选来源版本不符，未发布新文件")
            expected_container = "wav" if source.container == "wave" else source.container
            if expected_container and expected_container != observed.container:
                raise UnsupportedError("实际文件容器与所选来源版本不符，未发布新文件")
            for field, label in (("sample_rate", "采样率"), ("bit_depth", "有效位深"), ("channels", "声道数")):
                expected, actual = getattr(source, field), getattr(observed, field)
                if expected is not None and expected != actual:
                    raise UnsupportedError("实际文件" + label + "与所选来源版本不符，未发布新文件")
        _decode_audio(path, observed, ffmpeg, cancel=cancel)
        observed = replace(observed, label="完整本地解码及声明样本总数已核验；母带来源未知")
    _cancelled(cancel)
    return observed


__all__ = ["CollectionPayloadDescriptor", "validate_collection_payload", "validate_collection_file",
           "MAX_DECODE_SECONDS"]
