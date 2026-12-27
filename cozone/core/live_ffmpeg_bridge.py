"""Bounded FFmpeg zero-disk stream remuxer and fragmented-MP4 live/episode recorder."""
from __future__ import annotations

import atexit
from collections import deque
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass
from datetime import datetime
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
from typing import Iterator
from urllib.parse import unquote, urlsplit

from . import live_catalog

WIN_CREATE_NO_WINDOW = 0x08000000
_TS_PACKET_BYTES = 188
_MIN_RECORDING_BYTES = 1024
_MAX_AUDIO_OFFSET_MS = 30_000

_ACTIVE_PROCS_LOCK = threading.Lock()
_ACTIVE_PROCS: set[subprocess.Popen] = set()
_ACTIVE_RECORDERS: set["LiveMP4Recorder"] = set()

_REAPER_LOCK = threading.Lock()
_REAPER_DONE_COND = threading.Condition(_REAPER_LOCK)
_REAPER_MAX_THREADS = 8
_ACTIVE_REAPER_THREADS = 0
_PENDING_REAPS: set[subprocess.Popen] = set()
_REAPER_OVERFLOW: deque[tuple[subprocess.Popen, float]] = deque()


def ffmpeg_creationflags() -> int:
    """Return CREATE_NO_WINDOW (0x08000000) unconditionally on Windows; 0 elsewhere."""
    if os.name == "nt" or sys.platform == "win32":
        return int(getattr(subprocess, "CREATE_NO_WINDOW", 0) or WIN_CREATE_NO_WINDOW)
    return int(getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _track_proc(proc: subprocess.Popen) -> None:
    with _ACTIVE_PROCS_LOCK:
        _ACTIVE_PROCS.add(proc)


def _untrack_proc(proc: subprocess.Popen | None) -> None:
    if proc is None:
        return
    with _ACTIVE_PROCS_LOCK:
        _ACTIVE_PROCS.discard(proc)


def _track_recorder(rec: "LiveMP4Recorder") -> None:
    with _ACTIVE_PROCS_LOCK:
        _ACTIVE_RECORDERS.add(rec)


def _untrack_recorder(rec: "LiveMP4Recorder") -> None:
    with _ACTIVE_PROCS_LOCK:
        _ACTIVE_RECORDERS.discard(rec)


def _close_proc_handles(proc: subprocess.Popen | None) -> None:
    if proc is None:
        return
    for attr in ("stdin", "stdout", "stderr"):
        stream = getattr(proc, attr, None)
        if stream is not None:
            try:
                stream.close()
            except Exception:
                pass


def _reap_proc_worker(first_proc: subprocess.Popen, first_timeout: float) -> None:
    global _ACTIVE_REAPER_THREADS
    current: tuple[subprocess.Popen, float] | None = (first_proc, first_timeout)
    while current is not None:
        proc, timeout = current
        try:
            if proc.poll() is None:
                try:
                    proc.wait(timeout=timeout)
                except Exception:
                    pass
        except Exception:
            pass
        finally:
            _close_proc_handles(proc)
            _untrack_proc(proc)
            with _REAPER_LOCK:
                _PENDING_REAPS.discard(proc)
                if _REAPER_OVERFLOW:
                    current = _REAPER_OVERFLOW.popleft()
                else:
                    _ACTIVE_REAPER_THREADS = max(0, _ACTIVE_REAPER_THREADS - 1)
                    current = None
                _REAPER_DONE_COND.notify_all()


def _schedule_proc_reap(proc: subprocess.Popen, *, timeout: float = 1.5) -> None:
    global _ACTIVE_REAPER_THREADS
    eff_timeout = max(0.05, float(timeout))
    spawn = False
    with _REAPER_LOCK:
        if proc in _PENDING_REAPS:
            return
        _PENDING_REAPS.add(proc)
        if _ACTIVE_REAPER_THREADS < _REAPER_MAX_THREADS:
            _ACTIVE_REAPER_THREADS += 1
            spawn = True
        else:
            _REAPER_OVERFLOW.append((proc, eff_timeout))
    if spawn:
        worker = threading.Thread(
            target=_reap_proc_worker,
            args=(proc, eff_timeout),
            name="og-ffmpeg-reaper",
            daemon=True,
        )
        try:
            worker.start()
        except Exception:
            with _REAPER_LOCK:
                _PENDING_REAPS.discard(proc)
                _ACTIVE_REAPER_THREADS = max(0, _ACTIVE_REAPER_THREADS - 1)
                _REAPER_DONE_COND.notify_all()


def wait_pending_reapers(timeout: float = 2.0) -> bool:
    """Wait up to ``timeout`` seconds for asynchronous FFmpeg process reapers to drain."""
    deadline = time.monotonic() + max(0.0, float(timeout))
    with _REAPER_LOCK:
        while _PENDING_REAPS or _ACTIVE_REAPER_THREADS > 0:
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                return False
            _REAPER_DONE_COND.wait(timeout=remaining)
        return True


def _kill_proc(proc: subprocess.Popen | None) -> None:
    if proc is None:
        return
    needs_reap = False
    try:
        if proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass
            needs_reap = proc.poll() is None
    except Exception:
        pass
    finally:
        _close_proc_handles(proc)
        _untrack_proc(proc)
    if needs_reap:
        _schedule_proc_reap(proc, timeout=1.5)


def _terminate_proc(proc: subprocess.Popen | None, *, timeout: float = 1.5) -> None:
    """Terminate an FFmpeg subprocess cleanly and explicitly close stdin/stdout/stderr pipes."""
    if proc is None:
        return
    needs_reap = False
    try:
        if proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass
            wait_budget = max(0.0, float(timeout))
            if wait_budget > 0.0:
                try:
                    proc.wait(timeout=wait_budget)
                except Exception:
                    pass
            if proc.poll() is None:
                try:
                    proc.kill()
                except Exception:
                    pass
                needs_reap = proc.poll() is None
    except Exception:
        pass
    finally:
        for pipe in (getattr(proc, "stdin", None), getattr(proc, "stdout", None), getattr(proc, "stderr", None)):
            if pipe is not None:
                try:
                    pipe.close()
                except Exception:
                    pass
        _untrack_proc(proc)
    if needs_reap:
        _schedule_proc_reap(proc, timeout=1.5)


def _replace_atomic(src: Path, dst: Path) -> None:
    """Atomically replace ``dst`` with ``src``, retrying briefly only on transient Windows sharing locks."""
    for attempt in range(4):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt >= 3:
                raise
            time.sleep(0.025 * (attempt + 1))


def _graceful_stop_proc(proc: subprocess.Popen | None, *, grace_timeout: float = 2.5) -> bool:
    """Send 'q' to FFmpeg stdin to flush MP4/TS trailer index within bounded timeout, then reap handles."""
    if proc is None:
        return True
    flushed = False
    try:
        if proc.poll() is not None:
            flushed = True
        else:
            stdin = getattr(proc, "stdin", None)
            budget = max(0.0, float(grace_timeout))
            if stdin is not None and budget > 0.0:
                try:
                    stdin.write(b"q\n")
                    stdin.flush()
                except Exception:
                    pass
                try:
                    proc.wait(timeout=budget)
                except Exception:
                    pass
            flushed = proc.poll() is not None
            if not flushed:
                _kill_proc(proc)
                return False
    finally:
        _close_proc_handles(proc)
        _untrack_proc(proc)
    return flushed


def _recording_part_path(output_path: Path) -> Path:
    """Return the crash-safe capture path for ``output_path`` (``.part`` for MP4 targets)."""
    low = output_path.name.lower()
    if low.endswith((".ts", ".m2ts", ".part")):
        return output_path
    return output_path.with_name(f"{output_path.name}.part")


def inspect_mp4_boxes(path: str | Path) -> list[str]:
    """Return complete top-level ISO BMFF box 4CC types in ``path``."""
    p = Path(path)
    boxes: list[str] = []
    try:
        if not p.is_file():
            return boxes
        size = p.stat().st_size
        offset = 0
        with p.open("rb") as fh:
            while offset + 8 <= size:
                fh.seek(offset)
                hdr = fh.read(16)
                if len(hdr) < 8:
                    break
                raw_size, box_type = struct.unpack(">I4s", hdr[:8])
                if not all(32 <= b <= 126 for b in box_type):
                    break
                header_len = 8
                box_size = raw_size
                if raw_size == 1:
                    if len(hdr) < 16:
                        break
                    box_size = struct.unpack(">Q", hdr[8:16])[0]
                    header_len = 16
                elif raw_size == 0:
                    box_size = size - offset
                if box_size < header_len or offset + box_size > size:
                    break
                boxes.append(box_type.decode("latin1"))
                offset += box_size
    except OSError:
        return []
    return boxes


def is_faststart_mp4(path: str | Path) -> bool:
    """Return True when ``path`` is a non-fragmented MP4 whose ``moov`` box precedes ``mdat``."""
    boxes = inspect_mp4_boxes(path)
    if not boxes or boxes[0] != "ftyp":
        return False
    if "moof" in boxes or "moov" not in boxes or "mdat" not in boxes:
        return False
    return boxes.index("moov") < boxes.index("mdat")


def _validate_or_cleanup_recording_file(path: Path) -> int:
    """Verify container header & index boxes; trim incomplete tail or delete corrupt unindexed stubs."""
    try:
        if not path.is_file():
            return 0
        size = path.stat().st_size
    except OSError:
        return 0
    if size < _MIN_RECORDING_BYTES:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        return 0

    low_name = path.name.lower()
    if low_name.endswith((".ts", ".m2ts")):
        try:
            with path.open("rb") as fh:
                head = fh.read(_TS_PACKET_BYTES * 2)
            if len(head) < _TS_PACKET_BYTES * 2 or head[0] != 0x47 or head[_TS_PACKET_BYTES] != 0x47:
                path.unlink(missing_ok=True)
                return 0
            aligned = (size // _TS_PACKET_BYTES) * _TS_PACKET_BYTES
            if aligned < _MIN_RECORDING_BYTES:
                path.unlink(missing_ok=True)
                return 0
            if aligned < size:
                with path.open("r+b") as fh:
                    fh.truncate(aligned)
                size = aligned
        except OSError:
            return 0
        return size

    # ISO BMFF / fragmented MP4 (.mp4, .mp4.part): require ftyp + moov + >=1 complete mdat
    has_ftyp = False
    has_moov = False
    mdat_count = 0
    offset = 0
    last_safe_end = 0
    pending_moof_offset: int | None = None
    try:
        with path.open("rb") as fh:
            while offset + 8 <= size:
                fh.seek(offset)
                hdr = fh.read(16)
                if len(hdr) < 8:
                    break
                raw_size, box_type = struct.unpack(">I4s", hdr[:8])
                if not all(32 <= b <= 126 for b in box_type):
                    break
                header_len = 8
                box_size = raw_size
                if raw_size == 1:
                    if len(hdr) < 16:
                        break
                    box_size = struct.unpack(">Q", hdr[8:16])[0]
                    header_len = 16
                elif raw_size == 0:
                    # A fragmented mdat with unpatched size==0 was interrupted mid-write
                    if pending_moof_offset is not None and box_type == b"mdat":
                        break
                    box_size = size - offset
                if box_size < header_len or offset + box_size > size:
                    break
                if offset == 0:
                    if box_type != b"ftyp":
                        break
                    has_ftyp = True
                elif box_type == b"moov":
                    has_moov = True
                elif box_type == b"moof":
                    pending_moof_offset = offset
                elif box_type == b"mdat":
                    if box_size > header_len:
                        mdat_count += 1
                    pending_moof_offset = None
                offset += box_size
                if pending_moof_offset is None:
                    last_safe_end = offset
        if not (has_ftyp and has_moov and mdat_count >= 1) or last_safe_end < _MIN_RECORDING_BYTES:
            path.unlink(missing_ok=True)
            return 0
        if last_safe_end < size:
            with path.open("r+b") as fh:
                fh.truncate(last_safe_end)
            size = last_safe_end
    except OSError:
        return 0
    return size


def _remux_mp4_faststart(
    part_path: Path,
    target_path: Path,
    *,
    ffmpeg_exe: str,
    timeout_s: float = 30.0,
) -> tuple[bool, int, int]:
    """Zero-reencode remux fragmented MP4 into ``+faststart`` MP4 and atomically replace ``target_path``."""
    flags = ffmpeg_creationflags()
    if not ffmpeg_exe or not part_path.is_file():
        return False, 0, flags
    remux_tmp = target_path.with_name(f"{target_path.name}.faststart.tmp")
    try:
        remux_tmp.unlink(missing_ok=True)
    except OSError:
        pass
    cmd = [
        ffmpeg_exe,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(part_path),
        "-map",
        "0:v?",
        "-map",
        "0:a?",
        "-c",
        "copy",
        "-movflags",
        "+faststart",
        "-f",
        "mp4",
        str(remux_tmp),
    ]
    try:
        res = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=max(5.0, float(timeout_s)),
            creationflags=flags,
        )
    except Exception:
        try:
            remux_tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return False, 0, flags

    if res.returncode != 0:
        try:
            remux_tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return False, 0, flags

    remux_size = _validate_or_cleanup_recording_file(remux_tmp)
    if remux_size <= 0:
        try:
            remux_tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return False, 0, flags

    try:
        _replace_atomic(remux_tmp, target_path)
    except OSError:
        try:
            remux_tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return False, 0, flags

    if part_path != target_path:
        try:
            part_path.unlink(missing_ok=True)
        except OSError:
            pass
    return True, remux_size, flags


def salvage_partial_mp4(
    output_path: str | Path,
    *,
    part_path: str | Path | None = None,
    remux_faststart: bool = False,
    ffmpeg_exe: str | None = None,
    timeout_s: float = 30.0,
) -> tuple[Path, int]:
    """Recover a playable fragmented ``.part`` capture after crash/abrupt kill and atomically publish it."""
    target = Path(output_path)
    part = Path(part_path) if part_path is not None else _recording_part_path(target)
    part_size = _validate_or_cleanup_recording_file(part)
    if part_size <= 0:
        return target, 0
    if remux_faststart:
        exe = ffmpeg_exe or resolve_ffmpeg_exe()
        if exe:
            ok, remux_size, _flags = _remux_mp4_faststart(part, target, ffmpeg_exe=exe, timeout_s=timeout_s)
            if ok and remux_size > 0:
                return target, remux_size
    if part != target:
        try:
            _replace_atomic(part, target)
        except OSError:
            return target, 0
    return target, part_size


def cleanup_all_ffmpeg_processes(grace_timeout: float = 1.8) -> None:
    """Gracefully flush active recordings with 'q' and reap all active FFmpeg subprocesses."""
    with _ACTIVE_PROCS_LOCK:
        recorders = list(_ACTIVE_RECORDERS)
        _ACTIVE_RECORDERS.clear()
    for rec in recorders:
        try:
            rec.stop(cancel=False, grace_timeout=grace_timeout)
        except Exception:
            pass
    with _ACTIVE_PROCS_LOCK:
        procs = list(_ACTIVE_PROCS)
        _ACTIVE_PROCS.clear()
    proc_budget = min(0.5, max(0.05, float(grace_timeout)))
    for proc in procs:
        _graceful_stop_proc(proc, grace_timeout=proc_budget)


atexit.register(cleanup_all_ffmpeg_processes)


def resolve_ffmpeg_exe() -> str:
    """Locate candidate, bundled, or system ffmpeg executable without triggering network downloads."""
    env_override = os.environ.get("V104_FFMPEG")
    if env_override is not None and env_override.strip():
        env_path = Path(env_override.strip())
        try:
            return str(env_path) if env_path.is_file() else ""
        except OSError:
            return ""

    candidates: list[Path] = []
    try:
        exe_dir = Path(sys.executable).resolve().parent
        candidates.append(exe_dir / "_internal" / "ffmpeg" / "ffmpeg.exe")
        candidates.extend(sorted((exe_dir / "_internal" / "imageio_ffmpeg" / "binaries").glob("ffmpeg*.exe")))
        candidates.append(exe_dir / "ffmpeg" / "ffmpeg.exe")
        candidates.append(exe_dir / "ffmpeg.exe")
    except Exception:
        pass
    for cand in candidates:
        try:
            if cand.is_file():
                return str(cand)
        except OSError:
            pass
    try:
        import imageio_ffmpeg

        path = imageio_ffmpeg.get_ffmpeg_exe()
        if path and Path(path).is_file():
            return str(path)
    except Exception:
        pass
    found = shutil.which("ffmpeg")
    if found and "\\windowsapps\\" not in found.lower():
        return found
    return ""


@dataclass(frozen=True)
class MediaProbeResult:
    exists: bool
    size_bytes: int
    playable: bool
    intact: bool
    has_video: bool = False
    has_audio: bool = False
    duration_us: int = 0
    error: str = ""

    @property
    def ok(self) -> bool:
        return self.exists and self.size_bytes > 0 and self.playable and self.intact


def _parse_ffmpeg_probe_output(stdout_text: str, stderr_text: str) -> tuple[bool, bool, int, bool]:
    has_video = bool(re.search(r"Stream\s+#\d+:\d+.*Video:", stderr_text))
    has_audio = bool(re.search(r"Stream\s+#\d+:\d+.*Audio:", stderr_text))
    has_end = "progress=end" in stdout_text
    duration_us = 0
    for m in re.finditer(r"^out_time_us=(-?\d+)\s*$", stdout_text, flags=re.MULTILINE):
        try:
            val = int(m.group(1))
            if val > duration_us:
                duration_us = val
        except ValueError:
            pass
    return has_video, has_audio, duration_us, has_end


def probe_mp4_media(
    path: str | Path,
    *,
    ffmpeg_exe: str | None = None,
    timeout_s: float = 15.0,
) -> MediaProbeResult:
    """Verify MP4 container signature, audio/video stream presence, playability, and packet integrity."""
    p = Path(path)
    try:
        if not p.is_file():
            return MediaProbeResult(exists=False, size_bytes=0, playable=False, intact=False, error="missing")
        sz = p.stat().st_size
        if sz <= 0:
            return MediaProbeResult(exists=True, size_bytes=0, playable=False, intact=False, error="empty")
        with p.open("rb") as fh:
            head = fh.read(12)
    except OSError as exc:
        return MediaProbeResult(exists=False, size_bytes=0, playable=False, intact=False, error=str(exc))

    if len(head) < 12 or head[4:8] != b"ftyp":
        return MediaProbeResult(
            exists=True,
            size_bytes=sz,
            playable=False,
            intact=False,
            error="invalid_mp4_header",
        )

    exe = ffmpeg_exe or resolve_ffmpeg_exe()
    if not exe:
        return MediaProbeResult(
            exists=True,
            size_bytes=sz,
            playable=False,
            intact=False,
            error="missing_ffmpeg",
        )

    flags = ffmpeg_creationflags()
    strict_cmd = [
        exe,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "info",
        "-xerror",
        "-err_detect",
        "explode",
        "-f",
        "mov",
        "-i",
        str(p),
        "-map",
        "0:v:0?",
        "-map",
        "0:a:0?",
        "-abort_on",
        "empty_output_stream",
        "-progress",
        "pipe:1",
        "-f",
        "null",
        "-",
    ]
    try:
        strict_res = subprocess.run(
            strict_cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            creationflags=flags,
        )
    except Exception as exc:
        return MediaProbeResult(
            exists=True,
            size_bytes=sz,
            playable=False,
            intact=False,
            error=f"probe_failed:{exc}",
        )

    has_v, has_a, dur_us, has_end = _parse_ffmpeg_probe_output(strict_res.stdout, strict_res.stderr)
    if strict_res.returncode == 0 and has_end and (has_v or has_a) and dur_us > 0:
        return MediaProbeResult(
            exists=True,
            size_bytes=sz,
            playable=True,
            intact=True,
            has_video=has_v,
            has_audio=has_a,
            duration_us=dur_us,
        )

    relaxed_cmd = [
        exe,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "info",
        "-f",
        "mov",
        "-i",
        str(p),
        "-map",
        "0:v:0?",
        "-map",
        "0:a:0?",
        "-abort_on",
        "empty_output_stream",
        "-progress",
        "pipe:1",
        "-f",
        "null",
        "-",
    ]
    try:
        rel_res = subprocess.run(
            relaxed_cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            creationflags=flags,
        )
    except Exception as exc:
        return MediaProbeResult(
            exists=True,
            size_bytes=sz,
            playable=False,
            intact=False,
            error=f"relaxed_probe_failed:{exc}",
        )

    r_v, r_a, r_dur, r_end = _parse_ffmpeg_probe_output(rel_res.stdout, rel_res.stderr)
    if rel_res.returncode == 0 and r_end and (r_v or r_a) and r_dur > 0:
        return MediaProbeResult(
            exists=True,
            size_bytes=sz,
            playable=True,
            intact=False,
            has_video=r_v,
            has_audio=r_a,
            duration_us=r_dur,
            error="incomplete_stream",
        )

    return MediaProbeResult(
        exists=True,
        size_bytes=sz,
        playable=False,
        intact=False,
        has_video=r_v or has_v,
        has_audio=r_a or has_a,
        duration_us=max(dur_us, r_dur),
        error="unplayable_media",
    )


def _safe_headers_arg(headers: dict[str, str] | None) -> list[str]:
    if not headers:
        return []
    lines: list[str] = []
    for k, v in headers.items():
        ks = str(k or "").strip()
        vs = str(v or "").strip()
        if not ks or not vs or "\r" in ks or "\n" in ks or "\r" in vs or "\n" in vs:
            continue
        if ks.lower() in {"referer", "user-agent", "origin"}:
            lines.append(f"{ks}: {vs}")
    if not lines:
        return []
    return ["-headers", "\r\n".join(lines) + "\r\n"]


def _safe_filename(name: str, fallback: str = "live") -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", str(name or "")).strip(" ._")
    return cleaned[:64] or fallback


def build_itsoffset_remux_args(
    src_url: str,
    *,
    audio_offset_ms: int = 0,
    start_sec: float = 0.0,
    headers: dict[str, str] | None = None,
    http_proxy: str | None = None,
) -> list[str]:
    """Build zero-transcode FFmpeg MPEG-TS remux arguments with optional ``-itsoffset`` audio sync delay.

    When ``audio_offset_ms != 0``, constructs a dual-input stream-copy pipeline::

        -i <src> -itsoffset <sec> -i <src> -map 0:v? -map 1:a? -c copy

    Positive ``audio_offset_ms`` delays audio relative to video; negative values advance audio
    relative to video (FFmpeg shifts timestamps cleanly without re-encoding video or audio).
    """
    src = _normalize_ffmpeg_input(src_url)
    if not src or any(ch in src for ch in ("\r", "\n", "\x00")):
        raise ValueError("Invalid remux input URL")
    try:
        raw_off = float(audio_offset_ms or 0)
        offset_ms = int(round(raw_off)) if math.isfinite(raw_off) else 0
    except (TypeError, ValueError, OverflowError):
        offset_ms = 0
    offset_ms = max(-_MAX_AUDIO_OFFSET_MS, min(_MAX_AUDIO_OFFSET_MS, offset_ms))

    try:
        raw_ss = float(start_sec or 0.0)
        ss = max(0.0, raw_ss) if math.isfinite(raw_ss) else 0.0
    except (TypeError, ValueError, OverflowError):
        ss = 0.0

    scheme = (urlsplit(src).scheme or "").lower()
    http_opts: list[str] = []
    if scheme in ("http", "https"):
        proxy_args: list[str] = []
        proxy_text = str(http_proxy or "").strip()
        if (
            proxy_text
            and proxy_text.startswith(("http://", "https://"))
            and not any(c in proxy_text for c in "\r\n")
        ):
            proxy_args = ["-http_proxy", proxy_text]
        http_opts = [
            "-reconnect",
            "1",
            "-reconnect_streamed",
            "1",
            "-reconnect_delay_max",
            "3",
            "-rw_timeout",
            "8000000",
            *proxy_args,
            *_safe_headers_arg(headers),
        ]

    seek_args = ["-ss", f"{ss:.3f}"] if ss > 0.0 else []
    base_args = [
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
    ]
    if offset_ms != 0:
        offset_sec_str = f"{offset_ms / 1000.0:.3f}"
        return [
            *base_args,
            *http_opts,
            *seek_args,
            "-i",
            src,
            *http_opts,
            *seek_args,
            "-itsoffset",
            offset_sec_str,
            "-i",
            src,
            "-map",
            "0:v?",
            "-map",
            "1:a?",
            "-c",
            "copy",
            "-f",
            "mpegts",
            "pipe:1",
        ]
    return [
        *base_args,
        *http_opts,
        *seek_args,
        "-i",
        src,
        "-map",
        "0:v?",
        "-map",
        "0:a?",
        "-c",
        "copy",
        "-f",
        "mpegts",
        "pipe:1",
    ]


class LiveFFmpegRemuxSession:
    """Zero-disk FFmpeg MPEG-TS remux pipe for streams QMediaPlayer cannot demux natively."""

    def __init__(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        public_only: bool = True,
        ffmpeg_exe: str | None = None,
        http_proxy: str | None = None,
        start_sec: float = 0.0,
        audio_offset_ms: int = 0,
    ) -> None:
        if public_only:
            live_catalog.validate_public_http_url(url)
        exe = ffmpeg_exe or resolve_ffmpeg_exe()
        if not exe:
            raise RuntimeError("未找到内置 FFmpeg 组件")
        self._url = str(url).strip()
        self._closed = False
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None

        try:
            raw_off = float(audio_offset_ms or 0)
            offset_ms = int(round(raw_off)) if math.isfinite(raw_off) else 0
        except (TypeError, ValueError, OverflowError):
            offset_ms = 0
        offset_ms = max(-_MAX_AUDIO_OFFSET_MS, min(_MAX_AUDIO_OFFSET_MS, offset_ms))
        self._audio_offset_ms = offset_ms

        try:
            raw_ss = float(start_sec or 0.0)
            ss = max(0.0, raw_ss) if math.isfinite(raw_ss) else 0.0
        except (TypeError, ValueError, OverflowError):
            ss = 0.0

        if offset_ms != 0:
            remux_args = build_itsoffset_remux_args(
                self._url,
                audio_offset_ms=offset_ms,
                start_sec=ss,
                headers=headers,
                http_proxy=http_proxy,
            )
            cmd = [exe, *remux_args]
        else:
            ffmpeg_input = _normalize_ffmpeg_input(self._url)
            if not ffmpeg_input or any(ch in ffmpeg_input for ch in ("\r", "\n", "\x00")):
                raise ValueError("Invalid remux input URL")
            scheme = (urlsplit(ffmpeg_input).scheme or "").lower()
            http_opts: list[str] = []
            if scheme in ("http", "https"):
                proxy_args: list[str] = []
                proxy_text = str(http_proxy or "").strip()
                if (
                    proxy_text
                    and proxy_text.startswith(("http://", "https://"))
                    and not any(c in proxy_text for c in "\r\n")
                ):
                    proxy_args = ["-http_proxy", proxy_text]
                http_opts = [
                    "-reconnect",
                    "1",
                    "-reconnect_streamed",
                    "1",
                    "-reconnect_delay_max",
                    "3",
                    "-rw_timeout",
                    "8000000",
                    *proxy_args,
                    *_safe_headers_arg(headers),
                ]
            seek_args = ["-ss", f"{ss:.3f}"] if ss > 2.0 else []
            cmd = [
                exe,
                "-hide_banner",
                "-nostdin",
                "-loglevel",
                "error",
                *http_opts,
                *seek_args,
                "-i",
                ffmpeg_input,
                "-map",
                "0:v:0?",
                "-map",
                "0:a:0?",
                "-c:v",
                "copy",
                "-c:a",
                "aac",
                "-b:a",
                "128k",
                "-f",
                "mpegts",
                "pipe:1",
            ]
        self._cmd = tuple(cmd)
        flags = ffmpeg_creationflags()
        self._creationflags = flags
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
        self._proc = proc
        try:
            _track_proc(proc)
        except BaseException:
            self.close()
            raise

    @property
    def audio_offset_ms(self) -> int:
        return self._audio_offset_ms

    @property
    def creationflags_used(self) -> int:
        return self._creationflags

    @property
    def cmd(self) -> tuple[str, ...]:
        return self._cmd

    def iter_chunks(self, chunk_size: int = 32768) -> Iterator[bytes]:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        try:
            while not self._closed:
                data = proc.stdout.read(chunk_size)
                if not data:
                    break
                yield data
        finally:
            self.close()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            proc = self._proc
            self._proc = None
        _kill_proc(proc)


def _is_loopback_proxy_url(url: str) -> bool:
    """Return True only for a LocalCinemaProxy loopback URL on 127.0.0.1."""
    try:
        sp = urlsplit(str(url or "").strip())
    except ValueError:
        return False
    if (sp.scheme or "").lower() != "http":
        return False
    if (sp.hostname or "").strip().lower() != "127.0.0.1":
        return False
    if sp.username is not None or sp.password is not None:
        return False
    try:
        port = sp.port
    except ValueError:
        return False
    if port is None or not (1 <= port <= 65535):
        return False
    return (sp.path or "").startswith(("/stream/", "/seg/", "/remux/", "/audio/"))


def _normalize_ffmpeg_input(url: str) -> str:
    """Normalize file:// URIs to native paths so Windows FFmpeg opens drive-letter paths cleanly."""
    cleaned = str(url or "").strip()
    try:
        sp = urlsplit(cleaned)
    except ValueError:
        return cleaned
    if (sp.scheme or "").lower() == "file":
        raw_path = unquote(sp.path or "")
        if (os.name == "nt" or sys.platform == "win32") and len(raw_path) >= 3 and raw_path[0] == "/" and raw_path[2] == ":":
            raw_path = raw_path[1:]
        if sp.netloc and sp.netloc.lower() != "localhost":
            raw_path = f"//{sp.netloc}{raw_path}"
        return raw_path or cleaned
    return cleaned


class LiveMP4Recorder:
    """Crash-safe fragmented-MP4 recorder with ``.part`` staging, ``+faststart`` remux, and crash salvage."""

    def __init__(
        self,
        url: str,
        output_path: Path | str,
        *,
        headers: dict[str, str] | None = None,
        ffmpeg_exe: str | None = None,
    ) -> None:
        cleaned_url = _normalize_ffmpeg_input(url)
        sp = urlsplit(cleaned_url)
        if (sp.scheme or "").lower() in ("http", "https") and not _is_loopback_proxy_url(cleaned_url):
            live_catalog.validate_public_http_url(cleaned_url)
        exe = ffmpeg_exe or resolve_ffmpeg_exe()
        if not exe:
            raise RuntimeError("未找到内置 FFmpeg 组件")
        self.url = str(url or "").strip()
        self._ffmpeg_input = cleaned_url
        self.output_path = Path(output_path)
        self.output_path.parent.mkdir(parents=True, exist_ok=True)
        low_name = self.output_path.name.lower()
        self._is_ts = low_name.endswith((".ts", ".m2ts"))
        self._caller_managed_part = low_name.endswith(".part")
        self.part_path = _recording_part_path(self.output_path)
        self._faststart_tmp_path = self.output_path.with_name(f"{self.output_path.name}.faststart.tmp")
        self._exe = exe
        self._headers = dict(headers) if headers else None
        self._lock = threading.Lock()
        self._finalize_lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._started_at: float = 0.0
        self._stopping = False
        self._stopped = False
        self._finalized = False
        self._final_dur: float = 0.0
        self._cancelled = False
        self._exited_before_stop = False
        self._flushed_cleanly = False
        self._faststart_remuxed = False
        self._salvaged_partial = False
        self._finalization_mode = ""
        self._creationflags = 0
        self._remux_creationflags = 0
        self._returncode: int | None = None
        self._stop_future: Future[tuple[Path, int, float]] | None = None
        self._last_probe: MediaProbeResult | None = None

    @property
    def flushed_cleanly(self) -> bool:
        with self._lock:
            return self._flushed_cleanly

    @property
    def creationflags_used(self) -> int:
        with self._lock:
            return self._creationflags

    @property
    def remux_creationflags_used(self) -> int:
        with self._lock:
            return self._remux_creationflags

    @property
    def faststart_remuxed(self) -> bool:
        with self._lock:
            return self._faststart_remuxed

    @property
    def salvaged_partial(self) -> bool:
        with self._lock:
            return self._salvaged_partial

    @property
    def finalization_mode(self) -> str:
        with self._lock:
            return self._finalization_mode

    @property
    def cancelled(self) -> bool:
        with self._lock:
            return self._cancelled

    @property
    def exited_before_stop(self) -> bool:
        with self._lock:
            return self._exited_before_stop

    @property
    def returncode(self) -> int | None:
        with self._lock:
            if self._proc is not None:
                rc = self._proc.poll()
                if rc is not None:
                    self._returncode = rc
            return self._returncode

    @property
    def active(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None and not self._stopping

    @property
    def stop_in_progress(self) -> bool:
        with self._lock:
            return self._stop_future is not None and not self._stop_future.done()

    @property
    def last_probe(self) -> MediaProbeResult | None:
        with self._lock:
            return self._last_probe

    @property
    def elapsed_seconds(self) -> float:
        if not self._started_at:
            return 0.0
        return max(0.0, time.monotonic() - self._started_at)

    def start(self) -> Path:
        with self._finalize_lock:
            with self._lock:
                existing = self._proc
                if existing is not None and existing.poll() is None and not self._stopping:
                    return self.output_path
                self._proc = None
            if existing is not None:
                _kill_proc(existing)

            scheme = (urlsplit(self.url).scheme or "").lower()
            http_opts: list[str] = []
            if scheme in ("http", "https"):
                http_opts = [
                    "-reconnect",
                    "1",
                    "-reconnect_streamed",
                    "1",
                    "-reconnect_delay_max",
                    "2",
                    "-rw_timeout",
                    "8000000",
                    *_safe_headers_arg(self._headers),
                ]
            if not self._is_ts and not self._caller_managed_part:
                for stale in (self.part_path, self._faststart_tmp_path):
                    try:
                        stale.unlink(missing_ok=True)
                    except OSError:
                        pass
            mux_opts = (
                ["-mpegts_flags", "+resend_headers", "-f", "mpegts"]
                if self._is_ts
                else [
                    "-flush_packets",
                    "1",
                    "-movflags",
                    "+frag_keyframe+empty_moov+default_base_moof",
                    "-f",
                    "mp4",
                ]
            )
            capture_target = self.output_path if self._is_ts else self.part_path
            cmd = [
                self._exe,
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                *http_opts,
                "-i",
                self._ffmpeg_input,
                "-map",
                "0:v:0?",
                "-map",
                "0:a:0?",
                "-c:v",
                "copy",
                "-c:a",
                "aac",
                "-b:a",
                "128k",
                *mux_opts,
                str(capture_target),
            ]
            flags = ffmpeg_creationflags()
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=flags,
            )
            with self._lock:
                self._proc = proc
                self._started_at = time.monotonic()
                self._stopping = False
                self._stopped = False
                self._finalized = False
                self._final_dur = 0.0
                self._cancelled = False
                self._exited_before_stop = False
                self._flushed_cleanly = False
                self._faststart_remuxed = False
                self._salvaged_partial = False
                self._finalization_mode = ""
                self._creationflags = flags
                self._remux_creationflags = 0
                self._returncode = None
                self._stop_future = None
                self._last_probe = None
            try:
                _track_proc(proc)
                _track_recorder(self)
            except BaseException:
                with self._lock:
                    if self._proc is proc:
                        self._proc = None
                _kill_proc(proc)
                raise
            return self.output_path

    def wait_finished(self, timeout: float | None = None) -> tuple[Path, int, float] | bool:
        with self._lock:
            proc = self._proc
        if proc is not None:
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                return False
            except (OSError, ValueError):
                pass
        return self.stop()

    def stop(self, *, cancel: bool = False, grace_timeout: float | None = None) -> tuple[Path, int, float]:
        with self._finalize_lock:
            try:
                return self._stop_locked(cancel=cancel, grace_timeout=grace_timeout)
            finally:
                with self._lock:
                    self._stopping = False
                _untrack_recorder(self)

    def _stop_locked(self, *, cancel: bool = False, grace_timeout: float | None = None) -> tuple[Path, int, float]:
        with self._lock:
            proc = self._proc
            self._proc = None
            if proc is None and self._finalized:
                try:
                    existing_sz = self.output_path.stat().st_size if self.output_path.is_file() else 0
                except OSError:
                    existing_sz = 0
                return self.output_path, existing_sz, self._final_dur
            dur = max(0.0, time.monotonic() - self._started_at) if self._started_at else 0.0
            self._final_dur = dur
            self._stopping = True
            self._stopped = True
            if cancel:
                self._cancelled = True
            exited_early = self._exited_before_stop
            flushed = self._flushed_cleanly
            rc = self._returncode

        if proc is not None:
            was_running = proc.poll() is None
            if not was_running:
                exited_early = True
            eff_grace = float(grace_timeout) if grace_timeout is not None else (0.6 if cancel else 2.5)
            flushed = _graceful_stop_proc(proc, grace_timeout=eff_grace)
            rc = proc.returncode
            with self._lock:
                self._exited_before_stop = exited_early
                self._flushed_cleanly = flushed
                self._returncode = rc

        if self._is_ts:
            size = _validate_or_cleanup_recording_file(self.output_path)
            with self._lock:
                self._finalization_mode = "cancelled" if cancel else ("direct_ts" if size > 0 else "empty")
                self._finalized = True
            return self.output_path, size, dur

        if cancel:
            try:
                self._faststart_tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            if self.part_path != self.output_path:
                try:
                    self.part_path.unlink(missing_ok=True)
                except OSError:
                    pass
                size = 0
            else:
                size = _validate_or_cleanup_recording_file(self.part_path)
            with self._lock:
                self._finalization_mode = "cancelled"
                self._finalized = True
            return self.output_path, size, dur

        part_size = _validate_or_cleanup_recording_file(self.part_path)
        if part_size <= 0:
            try:
                self._faststart_tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            # Remove any pre-existing corrupt/unindexed stub at target path without touching valid MP4s
            if self.part_path != self.output_path and self.output_path.is_file():
                _validate_or_cleanup_recording_file(self.output_path)
            with self._lock:
                self._finalization_mode = "empty"
                self._finalized = True
            return self.output_path, 0, dur

        scheme = (urlsplit(self.url).scheme or "").lower()
        upstream_dropped = exited_early and scheme in ("http", "https") and not self._caller_managed_part
        abrupt_termination = (not flushed) or (rc is not None and rc != 0) or upstream_dropped

        if not abrupt_termination:
            ok, remux_size, remux_flags = _remux_mp4_faststart(
                self.part_path,
                self.output_path,
                ffmpeg_exe=self._exe,
            )
            with self._lock:
                self._remux_creationflags = remux_flags
            if ok and remux_size > 0:
                with self._lock:
                    self._faststart_remuxed = True
                    self._salvaged_partial = False
                    self._finalization_mode = "faststart_remux"
                    self._finalized = True
                return self.output_path, remux_size, dur

        # Abrupt kill, mid-stream upstream drop, or remux failure -> salvage playable fragmented .part atomically
        salvaged_path, salvaged_size = salvage_partial_mp4(
            self.output_path,
            part_path=self.part_path,
            remux_faststart=False,
        )
        with self._lock:
            self._faststart_remuxed = False
            self._salvaged_partial = salvaged_size > 0
            self._finalization_mode = "salvaged_part" if salvaged_size > 0 else "empty"
            self._finalized = True
        return salvaged_path, salvaged_size, dur

    def stop_recording_async(
        self,
        on_done: Callable[[tuple[Path, int, float]], object] | None = None,
        *,
        cancel: bool = False,
        grace_timeout: float | None = None,
        verify_integrity: bool = False,
    ) -> Future[tuple[Path, int, float]]:
        """Stop recording, run ``+faststart`` remux & file integrity checks off the caller thread.

        Returns a :class:`concurrent.futures.Future` immediately without blocking the caller/UI thread.
        When provided, ``on_done(result)`` is invoked once finalization completes with ``(path, size, duration)``.
        """
        def _attach_callback(target_fut: Future[tuple[Path, int, float]]) -> None:
            if not callable(on_done):
                return

            def _dispatch(done_fut: Future[tuple[Path, int, float]]) -> None:
                if done_fut.cancelled():
                    return
                if done_fut.exception() is not None:
                    return
                try:
                    on_done(done_fut.result())
                except Exception:
                    pass

            target_fut.add_done_callback(_dispatch)

        with self._lock:
            existing = self._stop_future
            if existing is not None:
                fut = existing
                spawn = False
            elif self._proc is None and self._finalized:
                try:
                    existing_sz = self.output_path.stat().st_size if self.output_path.is_file() else 0
                except OSError:
                    existing_sz = 0
                fut = Future()
                fut.set_result((self.output_path, existing_sz, self._final_dur))
                self._stop_future = fut
                spawn = False
            else:
                fut = Future()
                self._stop_future = fut
                self._stopping = True
                spawn = True

        _attach_callback(fut)
        if not spawn:
            return fut

        def _worker() -> None:
            try:
                result = self.stop(cancel=cancel, grace_timeout=grace_timeout)
                if verify_integrity and not cancel and result[1] > 0 and not self._is_ts:
                    probe = self.verify_output()
                    with self._lock:
                        self._last_probe = probe
            except BaseException as exc:  # noqa: BLE001 - forwarded to Future
                fut.set_exception(exc)
            else:
                fut.set_result(result)

        worker = threading.Thread(target=_worker, name="og-rec-stop", daemon=True)
        worker.start()
        return fut

    stop_async = stop_recording_async

    def verify_output(self) -> MediaProbeResult:
        return probe_mp4_media(self.output_path, ffmpeg_exe=self._exe)


def stop_recording_async(
    recorder: LiveMP4Recorder,
    on_done: Callable[[tuple[Path, int, float]], object] | None = None,
    *,
    cancel: bool = False,
    grace_timeout: float | None = None,
    verify_integrity: bool = False,
) -> Future[tuple[Path, int, float]]:
    """Module-level bridge wrapper delegating to ``recorder.stop_recording_async(...)`` with legacy fallback."""
    async_fn = getattr(recorder, "stop_recording_async", None)
    if callable(async_fn):
        return async_fn(
            on_done=on_done,
            cancel=cancel,
            grace_timeout=grace_timeout,
            verify_integrity=verify_integrity,
        )
    fut: Future[tuple[Path, int, float]] = Future()

    def _run_legacy() -> None:
        try:
            try:
                res = recorder.stop(cancel=cancel)
            except TypeError:
                res = recorder.stop()
            fut.set_result(res)
            if callable(on_done):
                on_done(res)
        except Exception as exc:  # noqa: BLE001
            fut.set_exception(exc)

    threading.Thread(target=_run_legacy, name="live-rec-stop-legacy", daemon=True).start()
    return fut


stop_async = stop_recording_async


def make_live_recording_path(base_out_dir: str | Path, title: str) -> Path:
    root = Path(base_out_dir) if base_out_dir else (Path.home() / "Videos" / "COZONE")
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    return root / "LiveRecordings" / f"{_safe_filename(title, 'live')}_{ts}.mp4"


def make_cinema_cache_path(base_out_dir: str | Path, series_title: str, episode_name: str) -> Path:
    root = Path(base_out_dir) if base_out_dir else (Path.home() / "Videos" / "COZONE")
    return root / "CinemaCache" / _safe_filename(series_title, "cinema") / f"{_safe_filename(episode_name, 'ep')}.mp4"
