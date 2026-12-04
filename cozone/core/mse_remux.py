"""MSE recording remux (P6): turn recorder runs into playable files, losslessly.

A recorded fMP4 run carries absolute tfdt timestamps (a mid-stream recording does not start at
zero); FFmpeg's mov muxer rebases them to zero on a stream copy (spike-verified: an offset-120s
run copies to start=0).  One video + one audio MP4 track merge with -c copy -shortest (the
overlap); a lone track is rebased; WebM tracks are saved as-is (no merge).  Only owned local
bytes are handed to FFmpeg -- never a remote URL.  Original implementation.
"""
from __future__ import annotations

import subprocess
import time
from pathlib import Path
from typing import Callable, Optional

from .mse_recorder import TrackResult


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


def _run(ffmpeg: str, args: list, cwd: Path, cancel: Optional[Callable], timeout: float) -> None:
    _check_cancel(cancel)
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-y", *args]
    stderr_path = cwd / f".stderr-{time.monotonic_ns()}.log"
    deadline = time.monotonic() + max(0.1, float(timeout))
    process = None
    try:
        with stderr_path.open("wb") as stderr_file:
            process = subprocess.Popen(cmd, cwd=str(cwd), stdin=subprocess.DEVNULL,
                                       stdout=subprocess.DEVNULL, stderr=stderr_file,
                                       creationflags=flags)
            while process.poll() is None:
                _check_cancel(cancel)
                if time.monotonic() >= deadline:
                    raise TimeoutError("MSE 录制合成超时")
                time.sleep(0.05)
            process.wait()
        if process.returncode != 0:
            err_text = stderr_path.read_bytes()[-4096:].decode("utf-8", "replace")[-300:]
            raise RuntimeError("MSE 录制合成失败：" + err_text)
    finally:
        if process is not None:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            else:
                process.wait()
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


def remux_recordings(results: list[TrackResult], out_dir, *, ffmpeg: Optional[str] = None,
                     cancel: Optional[Callable] = None, timeout: float = 300.0) -> list[Path]:
    """Write each track's best run and remux; returns the playable output paths in track order."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    ffmpeg = _ffmpeg_exe(ffmpeg)
    work = out_dir / ".mse-work"
    work.mkdir(exist_ok=True)
    outputs: list[Path] = []
    written: dict[str, Path] = {}
    try:
        for index, track in enumerate(results):
            _check_cancel(cancel)
            if track.extension == "webm":
                target = out_dir / f"recording-{index}.webm"
                target.write_bytes(track.data)
                outputs.append(target)
                continue
            run_path = work / f"track{index}.{track.extension}"
            run_path.write_bytes(track.data)
            written[track.sb] = run_path
        videos = [t for t in results if _is_video(t.mime) and t.extension != "webm"]
        audios = [t for t in results if _is_audio(t.mime) and t.extension != "webm"]
        merged = False
        if len(videos) == 1 and len(audios) == 1:
            video, audio = videos[0], audios[0]
            target = out_dir / "recording.mp4"
            _run(ffmpeg, [*_input_args(video, written[video.sb]), *_input_args(audio, written[audio.sb]),
                          "-map", "0:v:0", "-map", "1:a:0", "-c", "copy",
                          "-movflags", "+faststart", "-shortest", str(target)], work, cancel, timeout)
            outputs.append(target)
            merged = True
        for index, track in enumerate(results):
            if track.extension == "webm":
                continue
            if merged and (track is videos[0] or track is audios[0]):
                continue
            target = out_dir / f"recording-{index}.mp4"
            _run(ffmpeg, [*_input_args(track, written[track.sb]), "-c", "copy",
                          "-movflags", "+faststart", "-avoid_negative_ts", "make_zero", str(target)],
                 work, cancel, timeout)
            outputs.append(target)
    finally:
        for path in written.values():
            try:
                path.unlink()
            except OSError:
                pass
        try:
            work.rmdir()
        except OSError:
            pass
    return outputs