"""Post-download utilities: takeover auto-categorization, SHA-256 checksum, FFmpeg remux/audio, episode batch rename."""
from __future__ import annotations

from collections import deque
import hashlib
import inspect
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Callable, Iterable

from . import durable

_WIN32_CREATE_NO_WINDOW = 0x08000000


def _win32_creationflags(existing_flags: int = 0) -> int:
    """Bitwise-merge CREATE_NO_WINDOW into *existing_flags* on win32 without overwriting existing flags."""
    flags = int(existing_flags or 0)
    if sys.platform == "win32":
        flags |= int(getattr(subprocess, "CREATE_NO_WINDOW", _WIN32_CREATE_NO_WINDOW))
    return flags


def _accepts_creationflags(fn) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return True
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD or param.name == "creationflags":
            return True
    return False


def _subprocess_nowindow_kwargs(kwargs: dict | None = None, *, existing_flags: int = 0, target_fn=None) -> dict:
    """Return subprocess kwargs with CREATE_NO_WINDOW merged on win32 while remaining compatible with narrow mocks."""
    out = dict(kwargs or {})
    merged = int(out.pop("creationflags", 0) or 0) | int(existing_flags or 0)
    if sys.platform == "win32":
        merged = _win32_creationflags(merged)
        if target_fn is None or _accepts_creationflags(target_fn):
            out["creationflags"] = merged
    elif merged and (target_fn is None or _accepts_creationflags(target_fn)):
        out["creationflags"] = merged
    return out


def _run_no_window(cmd, *args, **kwargs):
    fn = subprocess.run
    return fn(cmd, *args, **_subprocess_nowindow_kwargs(kwargs, target_fn=fn))


def _popen_no_window(cmd, *args, **kwargs):
    fn = subprocess.Popen
    return fn(cmd, *args, **_subprocess_nowindow_kwargs(kwargs, target_fn=fn))


def _check_output_no_window(cmd, *args, **kwargs):
    fn = subprocess.check_output
    return fn(cmd, *args, **_subprocess_nowindow_kwargs(kwargs, target_fn=fn))

_CATEGORY_EXTS: tuple[tuple[str, frozenset[str]], ...] = (
    ("videos", frozenset({".mp4", ".mkv", ".avi", ".mov", ".flv", ".ts", ".webm", ".wmv", ".m4v"})),
    ("audio", frozenset({".mp3", ".flac", ".m4a", ".wav", ".ogg", ".opus", ".aac", ".alac", ".aiff"})),
    ("archives", frozenset({".zip", ".7z", ".rar", ".tar", ".gz", ".xz", ".bz2"})),
    ("software", frozenset({".exe", ".msi", ".msix", ".apk", ".dmg", ".deb", ".appimage"})),
    ("documents", frozenset({".pdf", ".epub", ".mobi", ".azw3", ".txt", ".docx", ".xlsx", ".pptx", ".md"})),
    ("images", frozenset({".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif", ".heic", ".svg"})),
)


def categorize_takeover_subdir(filename: str) -> str:
    """Return a clean subfolder name (videos/software/archives/documents/audio/images/media) by extension."""
    suf = Path(str(filename or "").strip()).suffix.lower()
    for folder, exts in _CATEGORY_EXTS:
        if suf in exts:
            return folder
    return "media"


def compute_file_sha256(path: str | Path, *, chunk_size: int = 256 * 1024) -> str:
    """Compute lowercase SHA-256 hex digest of a local file."""
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"文件不存在：{p}")
    h = hashlib.sha256()
    with open(p, "rb") as fp:
        while True:
            buf = fp.read(chunk_size)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def resolve_ffmpeg_binary(explicit: str | None = None) -> str:
    if explicit and os.path.isfile(explicit):
        return explicit
    try:
        from .settings import find_ffmpeg

        found = find_ffmpeg()
        if found and os.path.isfile(found):
            return found
    except Exception:
        pass
    return shutil.which("ffmpeg") or ""


def run_ffmpeg_with_progress(
    cmd: list[str],
    *,
    duration_s: float = 0.0,
    progress_cb: Callable[[float], None] | None = None,
    timeout: int | float = 600,
    creationflags: int = 0,
) -> subprocess.CompletedProcess[str]:
    """Run an FFmpeg command while reporting normalized [0.0, 1.0] progress when progress_cb is supplied."""
    if progress_cb is None:
        no_stdin_cmd = [cmd[0], "-nostdin", *cmd[1:]] if (cmd and "-nostdin" not in cmd) else list(cmd)
        return _run_no_window(
            no_stdin_cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            creationflags=creationflags,
        )

    # Inject -nostdin and -progress pipe:1 right after binary path so stdout emits key=value progress lines cleanly.
    extra_flags = [] if "-nostdin" in cmd else ["-nostdin"]
    prog_cmd = [cmd[0], *extra_flags, "-progress", "pipe:1", "-nostats", *cmd[1:]]
    proc = _popen_no_window(
        prog_cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="ignore",
        creationflags=creationflags,
    )
    stderr_lines: deque[str] = deque(maxlen=64)
    stdout_lines: deque[str] = deque(maxlen=256)

    def _drain_stderr() -> None:
        err_stream = getattr(proc, "stderr", None)
        if err_stream is None:
            return
        try:
            readline = getattr(err_stream, "readline", None)
            if callable(readline):
                use_sized = True
                while True:
                    try:
                        chunk = readline(4096) if use_sized else readline()
                    except TypeError:
                        use_sized = False
                        chunk = readline()
                    if not chunk:
                        break
                    stderr_lines.append(chunk.rstrip("\r\n"))
            elif hasattr(err_stream, "__iter__"):
                for chunk in err_stream:
                    stderr_lines.append(str(chunk).rstrip("\r\n"))
            else:
                read_fn = getattr(err_stream, "read", None)
                if callable(read_fn):
                    blob = read_fn()
                    if blob:
                        for s in str(blob).splitlines():
                            stderr_lines.append(s)
        except Exception:
            pass

    stderr_thread = threading.Thread(target=_drain_stderr, name="og-ffmpeg-stderr", daemon=True)
    stderr_thread.start()

    has_timeout = timeout is not None and float(timeout) > 0
    deadline = (time.monotonic() + float(timeout)) if has_timeout else None
    waited = False
    rc = -1
    try:
        if proc.stdout is not None:
            for raw_line in proc.stdout:
                if deadline is not None and time.monotonic() > deadline:
                    raise subprocess.TimeoutExpired(prog_cmd, timeout)
                line = raw_line.strip()
                stdout_lines.append(line)
                if line.startswith("out_time_us=") and duration_s > 0:
                    try:
                        us = int(line.split("=", 1)[1] or 0)
                        frac: float | None = max(0.0, min(0.99, (us / 1_000_000.0) / float(duration_s)))
                    except ValueError:
                        frac = None
                    if frac is not None:
                        progress_cb(frac)
                elif line == "progress=end":
                    progress_cb(1.0)
                if deadline is not None and time.monotonic() > deadline:
                    raise subprocess.TimeoutExpired(prog_cmd, timeout)
        if deadline is not None:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise subprocess.TimeoutExpired(prog_cmd, timeout)
            rc = proc.wait(timeout=rem)
        else:
            rc = proc.wait(timeout=timeout)
        waited = True
        stderr_thread.join(timeout=1.0)
    finally:
        poll_fn = getattr(proc, "poll", None)
        still_alive = (poll_fn() is None) if callable(poll_fn) else (not waited)
        if still_alive:
            kill_fn = getattr(proc, "kill", None)
            if callable(kill_fn):
                try:
                    kill_fn()
                except Exception:
                    pass
            wait_fn = getattr(proc, "wait", None)
            if callable(wait_fn):
                try:
                    wait_fn(timeout=5)
                except TypeError:
                    try:
                        wait_fn()
                    except Exception:
                        pass
                except Exception:
                    pass
        for stream_name in ("stdout", "stderr"):
            stream = getattr(proc, stream_name, None)
            close_fn = getattr(stream, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass
        stderr_thread.join(timeout=1.0)
    return subprocess.CompletedProcess(prog_cmd, rc, "\n".join(stdout_lines), "\n".join(stderr_lines))


def remux_to_mp4(
    src_path: str | Path,
    *,
    ffmpeg_bin: str | None = None,
    duration_s: float = 0.0,
    progress_cb: Callable[[float], None] | None = None,
) -> Path:
    """Losslessly remux .mkv/.ts/.flv/.webm into a faststart .mp4 sibling via FFmpeg (-c copy)."""
    src = Path(src_path)
    if not src.is_file():
        raise FileNotFoundError(f"源视频文件不存在：{src}")
    ff = resolve_ffmpeg_binary(ffmpeg_bin)
    if not ff:
        raise RuntimeError("未找到可用的 FFmpeg 可执行文件")
    dst = src.with_suffix(".mp4")
    if dst == src or dst.exists():
        dst = src.with_name(f"{src.stem}_remux.mp4")
    cmd = [ff, "-y", "-i", str(src), "-c", "copy", "-movflags", "+faststart", str(dst)]
    proc = run_ffmpeg_with_progress(cmd, duration_s=duration_s, progress_cb=progress_cb)
    if proc.returncode != 0 or not dst.is_file():
        raise RuntimeError("FFmpeg 无损封装失败，源轨道编码可能与 MP4 容器不兼容")
    return dst


def extract_audio_track(
    src_path: str | Path,
    *,
    fmt: str = "mp3",
    ffmpeg_bin: str | None = None,
    duration_s: float = 0.0,
    progress_cb: Callable[[float], None] | None = None,
) -> Path:
    """Extract an audio track (.mp3 or .m4a) from a video file using bundled FFmpeg."""
    src = Path(src_path)
    if not src.is_file():
        raise FileNotFoundError(f"源媒体文件不存在：{src}")
    ff = resolve_ffmpeg_binary(ffmpeg_bin)
    if not ff:
        raise RuntimeError("未找到可用的 FFmpeg 可执行文件")
    ext = ".m4a" if str(fmt).lower() == "m4a" else ".mp3"
    dst = src.with_suffix(ext)
    if dst == src or dst.exists():
        dst = src.with_name(f"{src.stem}_audio{ext}")
    if ext == ".m4a":
        cmd = [ff, "-y", "-i", str(src), "-vn", "-c:a", "aac", "-b:a", "192k", str(dst)]
    else:
        cmd = [ff, "-y", "-i", str(src), "-vn", "-c:a", "libmp3lame", "-q:a", "2", str(dst)]
    proc = run_ffmpeg_with_progress(cmd, duration_s=duration_s, progress_cb=progress_cb)
    if proc.returncode != 0 or not dst.is_file():
        raise RuntimeError("FFmpeg 音轨提取失败")
    return dst


_AUDIO_MUXER_BY_EXT: dict[str, str] = {
    ".mp3": "mp3",
    ".m4a": "ipod",
    ".mp4": "mp4",
    ".flac": "flac",
    ".ogg": "ogg",
    ".oga": "ogg",
    ".opus": "opus",
    ".wav": "wav",
    ".aac": "adts",
    ".mka": "matroska",
}


def embed_audio_metadata(
    src_path: str | Path,
    *,
    title: str = "",
    artist: str = "",
    album: str = "",
    cover_path: str | Path | None = None,
    ffmpeg_bin: str | None = None,
    progress_cb: Callable[[float], None] | None = None,
) -> Path:
    """Embed title/artist/album tags (and optional cover art) into .mp3/.m4a/.flac atomically via FFmpeg."""
    src = Path(src_path)
    if not src.is_file():
        raise FileNotFoundError(f"目标音频文件不存在：{src}")
    ff = resolve_ffmpeg_binary(ffmpeg_bin)
    if not ff:
        raise RuntimeError("未找到可用的 FFmpeg 可执行文件")
    tmp = durable.tmp_path(src)
    cmd = [ff, "-y", "-i", str(src)]
    has_cover = cover_path is not None and Path(cover_path).is_file() and src.suffix.lower() in (".mp3", ".m4a")
    if has_cover:
        cmd.extend(["-i", str(cover_path), "-map", "0:a", "-map", "1:v", "-c:a", "copy", "-c:v", "copy", "-disposition:v", "attached_pic"])
    else:
        cmd.extend(["-c", "copy"])
    for key, val in (("title", title), ("artist", artist), ("album", album)):
        if str(val or "").strip():
            cmd.extend(["-metadata", f"{key}={str(val).strip()}"])
    muxer = _AUDIO_MUXER_BY_EXT.get(src.suffix.lower())
    if muxer:
        cmd.extend(["-f", muxer])
    cmd.append(str(tmp))
    try:
        proc = run_ffmpeg_with_progress(cmd, progress_cb=progress_cb)
        if proc.returncode != 0 or not tmp.is_file():
            raise RuntimeError("FFmpeg 元数据写入失败")
        durable._replace(tmp, src, retries=durable.BACKGROUND_RETRIES, max_wait=durable.BACKGROUND_MAX_WAIT)
    finally:
        try:
            if tmp.exists():
                tmp.unlink(missing_ok=True)
        except OSError:
            pass
    return src


_EP_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:S(\d{1,2})\s*)?[Ee][Pp]?(\d{1,4})\b"),
    re.compile(r"第\s*(\d{1,4})\s*[集话話回期]"),
    re.compile(r"[\[\(【（]\s*(\d{1,4})\s*[\]\)】）]"),
    re.compile(r"(?:^|[\s._-])(\d{2,4})(?=\s*(?:\[|\(|1080|720|2160|4[kK]|$))"),
)
_VIDEO_EXTS = frozenset({".mp4", ".mkv", ".avi", ".mov", ".flv", ".ts", ".webm", ".m4v"})


def _extract_episode_number(stem: str, default_season: int) -> tuple[int, int] | None:
    for idx, pat in enumerate(_EP_PATTERNS):
        m = pat.search(stem)
        if not m:
            continue
        if idx == 0:
            season = int(m.group(1)) if m.group(1) else default_season
            ep = int(m.group(2))
            return season, ep
        return default_season, int(m.group(1))
    return None


def plan_episode_renames(
    folder: str | Path,
    *,
    series_name: str = "",
    season: int = 1,
    extensions: frozenset[str] = _VIDEO_EXTS,
) -> list[tuple[Path, Path]]:
    """Build a collision-safe list of ``(src_path, dst_path)`` episode renames (e.g. ``Series S01E01.mp4``)."""
    root = Path(folder)
    if not root.is_dir():
        return []
    label = (series_name or root.name).strip()
    label = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", label).strip(" .") or "Series"
    files = sorted(p for p in root.iterdir() if p.is_file() and p.suffix.lower() in extensions)
    plan: list[tuple[Path, Path]] = []
    reserved: set[Path] = set()
    for f in files:
        parsed = _extract_episode_number(f.stem, max(1, int(season)))
        if parsed is None:
            continue
        s_num, e_num = parsed
        ep_pad = f"{e_num:03d}" if e_num >= 100 else f"{e_num:02d}"
        dst = root / f"{label} S{s_num:02d}E{ep_pad}{f.suffix.lower()}"
        if dst == f or dst in reserved or (dst.exists() and dst != f):
            continue
        reserved.add(dst)
        plan.append((f, dst))
    return plan


def apply_episode_renames(pairs: Iterable[tuple[Path, Path]]) -> list[tuple[Path, Path]]:
    """Execute planned renames safely; returns the list of actually completed ``(old, new)`` pairs for undo."""
    done: list[tuple[Path, Path]] = []
    for src, dst in pairs:
        if not src.is_file() or dst.exists():
            continue
        src.rename(dst)
        done.append((src, dst))
    return done


def undo_episode_renames(completed: Iterable[tuple[Path, Path]]) -> int:
    """Revert completed ``(old, new)`` renames in reverse order; returns count restored."""
    restored = 0
    for old_path, new_path in reversed(list(completed)):
        if new_path.is_file() and not old_path.exists():
            new_path.rename(old_path)
            restored += 1
    return restored
