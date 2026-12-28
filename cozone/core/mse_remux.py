"""MSE recording remux (P6): turn recorder runs into playable files, losslessly.

A recorded fMP4 run carries absolute tfdt timestamps (a mid-stream recording does not start at
zero); FFmpeg's mov muxer rebases them to zero on a stream copy (spike-verified: an offset-120s
run copies to start=0).  One video + one audio MP4 track merge with -c copy -shortest (the
overlap); a lone track is rebased; WebM tracks are saved as-is (no merge).  Only owned local
bytes are handed to FFmpeg -- never a remote URL.  Every output is staged into an owned
same-directory temporary container, validated (non-zero size + container header/streams), and
atomically committed via ``os.replace`` with non-conflicting naming unless ``overwrite=True``.
Original implementation.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import tempfile
import time
from typing import Callable, Optional
import uuid

from . import durable
from .mse_recorder import TrackResult

_EBML_MAGIC = b"\x1a\x45\xdf\xa3"
_STREAM_LINE_RE = re.compile(r"Stream #\d+:\d+(?:\[[^\]]+\])?(?:\([^)]+\))?:\s*(Video|Audio)\s*:", re.IGNORECASE)


def _ffmpeg_exe(ffmpeg: Optional[str]) -> str:
    if ffmpeg:
        return str(ffmpeg)
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


def _check_cancel(cancel: Optional[Callable]) -> None:
    if cancel is not None and cancel():
        raise RuntimeError("MSE 录制合成已取消")


def _input_args(track: TrackResult, path: Path) -> list[str]:
    args = ["-protocol_whitelist", "file,pipe"]
    if track.extension != "ts":
        args += ["-enable_drefs", "0", "-use_absolute_path", "0"]
    args += ["-i", str(path)]
    return args


def _run(
    ffmpeg: str,
    args: list,
    cwd: Path,
    cancel: Optional[Callable],
    timeout: float,
    *,
    loglevel: str = "error",
) -> str:
    _check_cancel(cancel)
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", loglevel, "-y", *args]
    stderr_path = cwd / f".stderr-{time.monotonic_ns()}-{uuid.uuid4().hex[:6]}.log"
    deadline = time.monotonic() + max(0.1, float(timeout))
    process = None
    try:
        with stderr_path.open("wb") as stderr_file:
            process = subprocess.Popen(
                cmd,
                cwd=str(cwd),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=stderr_file,
                creationflags=flags,
            )
            while process.poll() is None:
                _check_cancel(cancel)
                if time.monotonic() >= deadline:
                    raise TimeoutError("MSE 录制合成超时")
                time.sleep(0.05)
            process.wait()
        stderr_raw = stderr_path.read_bytes() if stderr_path.is_file() else b""
        stderr_text = stderr_raw[-16384:].decode("utf-8", "replace")
        if process.returncode != 0:
            raise RuntimeError("MSE 录制合成失败：" + stderr_text[-300:])
        return stderr_text
    finally:
        if process is not None:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    process.kill()
                    try:
                        process.wait(timeout=5.0)
                    except subprocess.TimeoutExpired:
                        pass
            else:
                try:
                    process.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    process.kill()
                    try:
                        process.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        pass
        try:
            stderr_path.unlink(missing_ok=True)
        except OSError:
            pass


def _is_video(mime: str) -> bool:
    low = (mime or "").lower()
    return low.startswith("video/") and "webm" not in low


def _is_audio(mime: str) -> bool:
    low = (mime or "").lower()
    return low.startswith("audio/") and "webm" not in low


def _staging_path(out_dir: Path, desired: Path) -> Path:
    nonce = uuid.uuid4().hex[:8]
    return out_dir / f".{desired.stem}.mse-{os.getpid()}-{nonce}.tmp{desired.suffix}"


def _resolve_output_path(desired: Path, *, overwrite: bool = False, reserved: set[Path] | None = None) -> Path:
    taken = reserved or set()
    if overwrite and desired not in taken:
        return desired
    if not desired.exists() and desired not in taken:
        return desired
    counter = 2
    while True:
        candidate = desired.with_name(f"{desired.stem} ({counter}){desired.suffix}")
        if not candidate.exists() and candidate not in taken:
            return candidate
        counter += 1


def _atomic_write_bytes(data: bytes, tmp_path: Path) -> None:
    if not data:
        raise RuntimeError("MSE 录制片段为空")
    try:
        with tmp_path.open("wb") as fh:
            fh.write(data)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _write_fragment_file(path: Path, data: bytes) -> None:
    if not data:
        raise RuntimeError("MSE 录制片段为空")
    try:
        with path.open("wb") as fh:
            fh.write(data)
            fh.flush()
    except BaseException:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _has_valid_mp4_boxes(path: Path) -> bool:
    try:
        file_size = path.stat().st_size
    except OSError:
        return False
    if file_size < 16:
        return False
    seen: set[bytes] = set()
    offset = 0
    boxes = 0
    try:
        with path.open("rb") as fh:
            while offset + 8 <= file_size and boxes < 64:
                fh.seek(offset)
                hdr = fh.read(8)
                if len(hdr) < 8:
                    return False
                box_size, box_type = struct.unpack(">I4s", hdr)
                if box_size == 1:
                    ext = fh.read(8)
                    if len(ext) < 8:
                        return False
                    (box_size,) = struct.unpack(">Q", ext)
                    if box_size < 16:
                        return False
                elif box_size == 0:
                    box_size = file_size - offset
                elif box_size < 8:
                    return False
                if offset + box_size > file_size:
                    return False
                seen.add(box_type)
                offset += box_size
                boxes += 1
    except OSError:
        return False
    return b"ftyp" in seen and b"moov" in seen


def _validate_webm_container(path: Path) -> None:
    try:
        st = path.stat()
    except OSError as exc:
        raise RuntimeError("WebM 输出文件不可读") from exc
    if st.st_size < len(_EBML_MAGIC):
        raise RuntimeError("WebM 输出文件为空或已截断")
    try:
        with path.open("rb") as fh:
            head = fh.read(len(_EBML_MAGIC))
    except OSError as exc:
        raise RuntimeError("WebM 输出文件不可读") from exc
    if head != _EBML_MAGIC:
        raise RuntimeError("WebM 输出容器头损坏")


def _validate_mp4_container(
    ffmpeg: str,
    path: Path,
    cwd: Path,
    *,
    expected_streams: set[str],
    cancel: Optional[Callable],
    timeout: float,
) -> None:
    try:
        st = path.stat()
    except OSError as exc:
        raise RuntimeError("MSE 合成输出文件不可读") from exc
    if st.st_size <= 0:
        raise RuntimeError("MSE 合成输出为空文件")
    if not _has_valid_mp4_boxes(path):
        raise RuntimeError("MSE 合成输出 MP4 容器头不完整")
    info = _run(
        ffmpeg,
        [
            "-protocol_whitelist", "file,pipe",
            "-enable_drefs", "0",
            "-use_absolute_path", "0",
            "-i", str(path),
            "-c", "copy",
            "-f", "null",
            "-",
        ],
        cwd,
        cancel,
        min(max(1.0, float(timeout)), 30.0),
        loglevel="info",
    )
    found = {m.group(1).lower() for m in _STREAM_LINE_RE.finditer(info)}
    if not found:
        raise RuntimeError("MSE 合成输出缺少可读音视频流")
    if expected_streams and not expected_streams.issubset(found):
        missing = ",".join(sorted(expected_streams - found))
        raise RuntimeError(f"MSE 合成输出缺少预期轨道：{missing}")


def _cleanup_work_dir(work: Path) -> None:
    if not work.exists():
        return
    shutil.rmtree(work, ignore_errors=True)
    if work.exists():
        for root, dirs, files in os.walk(work, topdown=False):
            for name in files:
                try:
                    (Path(root) / name).unlink(missing_ok=True)
                except OSError:
                    pass
            for name in dirs:
                try:
                    (Path(root) / name).rmdir()
                except OSError:
                    pass
        try:
            work.rmdir()
        except OSError:
            pass


def remux_recordings(
    results: list[TrackResult],
    out_dir,
    *,
    ffmpeg: Optional[str] = None,
    cancel: Optional[Callable] = None,
    timeout: float = 300.0,
    overwrite: bool = False,
) -> list[Path]:
    """Write each track's best run, validate container/streams, and atomically commit playable outputs."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    ffmpeg = _ffmpeg_exe(ffmpeg)
    work = Path(tempfile.mkdtemp(prefix=".mse-work-", dir=str(out_dir)))
    outputs: list[Path] = []
    reserved: set[Path] = set()
    written: dict[int, Path] = {}
    staged_temps: list[Path] = []

    def _commit_staged(tmp_path: Path, desired: Path) -> Path:
        _check_cancel(cancel)
        target = _resolve_output_path(desired, overwrite=overwrite, reserved=reserved)
        durable._replace(
            tmp_path,
            target,
            retries=durable.BACKGROUND_RETRIES,
            max_wait=durable.BACKGROUND_MAX_WAIT,
        )
        if tmp_path in staged_temps:
            staged_temps.remove(tmp_path)
        reserved.add(target)
        outputs.append(target)
        return target

    try:
        for index, track in enumerate(results):
            _check_cancel(cancel)
            if track.extension == "webm":
                desired = out_dir / f"recording-{index}.webm"
                tmp_webm = _staging_path(out_dir, desired)
                staged_temps.append(tmp_webm)
                _atomic_write_bytes(track.data, tmp_webm)
                _validate_webm_container(tmp_webm)
                _commit_staged(tmp_webm, desired)
                continue
            run_path = work / f"track{index}.{track.extension}"
            _write_fragment_file(run_path, track.data)
            written[index] = run_path

        video_entries = [(i, t) for i, t in enumerate(results) if _is_video(t.mime) and t.extension != "webm"]
        audio_entries = [(i, t) for i, t in enumerate(results) if _is_audio(t.mime) and t.extension != "webm"]
        merged_indices: set[int] = set()

        if len(video_entries) == 1 and len(audio_entries) == 1:
            vid_idx, video = video_entries[0]
            aud_idx, audio = audio_entries[0]
            desired = out_dir / "recording.mp4"
            tmp_out = _staging_path(out_dir, desired)
            staged_temps.append(tmp_out)
            _run(
                ffmpeg,
                [
                    *_input_args(video, written[vid_idx]),
                    *_input_args(audio, written[aud_idx]),
                    "-map", "0:v:0",
                    "-map", "1:a:0",
                    "-c", "copy",
                    "-movflags", "+faststart",
                    "-shortest",
                    "-f", "mp4",
                    str(tmp_out),
                ],
                work,
                cancel,
                timeout,
            )
            _validate_mp4_container(
                ffmpeg,
                tmp_out,
                work,
                expected_streams={"video", "audio"},
                cancel=cancel,
                timeout=timeout,
            )
            _commit_staged(tmp_out, desired)
            merged_indices.update({vid_idx, aud_idx})

        for index, track in enumerate(results):
            if track.extension == "webm" or index in merged_indices:
                continue
            desired = out_dir / f"recording-{index}.mp4"
            tmp_out = _staging_path(out_dir, desired)
            staged_temps.append(tmp_out)
            _run(
                ffmpeg,
                [
                    *_input_args(track, written[index]),
                    "-c", "copy",
                    "-movflags", "+faststart",
                    "-avoid_negative_ts", "make_zero",
                    "-f", "mp4",
                    str(tmp_out),
                ],
                work,
                cancel,
                timeout,
            )
            expected: set[str] = set()
            if _is_video(track.mime):
                expected.add("video")
            elif _is_audio(track.mime):
                expected.add("audio")
            _validate_mp4_container(
                ffmpeg,
                tmp_out,
                work,
                expected_streams=expected,
                cancel=cancel,
                timeout=timeout,
            )
            _commit_staged(tmp_out, desired)
    finally:
        for tmp_path in list(staged_temps):
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        _cleanup_work_dir(work)
    return outputs
