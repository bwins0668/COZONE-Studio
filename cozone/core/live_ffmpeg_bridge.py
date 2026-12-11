"""Bounded FFmpeg zero-disk stream remuxer and fragmented-MP4 live/episode recorder."""
from __future__ import annotations

import atexit
from datetime import datetime
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Iterator
from urllib.parse import urlsplit

from . import live_catalog

_ACTIVE_PROCS_LOCK = threading.Lock()
_ACTIVE_PROCS: set[subprocess.Popen] = set()


def _track_proc(proc: subprocess.Popen) -> None:
    with _ACTIVE_PROCS_LOCK:
        _ACTIVE_PROCS.add(proc)


def _untrack_proc(proc: subprocess.Popen) -> None:
    with _ACTIVE_PROCS_LOCK:
        _ACTIVE_PROCS.discard(proc)


def _kill_proc(proc: subprocess.Popen | None) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=1.0)
    except Exception:
        pass
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None:
            try:
                stream.close()
            except Exception:
                pass
    _untrack_proc(proc)


def cleanup_all_ffmpeg_processes() -> None:
    """Terminate all active remux/recording FFmpeg subprocesses immediately."""
    with _ACTIVE_PROCS_LOCK:
        procs = list(_ACTIVE_PROCS)
        _ACTIVE_PROCS.clear()
    for proc in procs:
        _kill_proc(proc)


atexit.register(cleanup_all_ffmpeg_processes)


def resolve_ffmpeg_exe() -> str:
    """Locate bundled or system ffmpeg executable without triggering network downloads."""
    candidates: list[Path] = []
    try:
        exe_dir = Path(sys.executable).resolve().parent
        candidates.append(exe_dir / "_internal" / "ffmpeg" / "ffmpeg.exe")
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
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg

        path = imageio_ffmpeg.get_ffmpeg_exe()
        if path and Path(path).is_file():
            return str(path)
    except Exception:
        pass
    return ""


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

        proxy_args: list[str] = []
        proxy_text = str(http_proxy or "").strip()
        if proxy_text and proxy_text.startswith(("http://", "https://")) and not any(c in proxy_text for c in "\r\n"):
            proxy_args = ["-http_proxy", proxy_text]
        cmd = [
            exe,
            "-hide_banner",
            "-nostdin",
            "-loglevel",
            "error",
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
            "-i",
            self._url,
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
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
        self._proc = proc
        _track_proc(proc)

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


class LiveMP4Recorder:
    """Fragmented-MP4 stream recorder: always produces a playable MP4 even on immediate stop."""

    def __init__(
        self,
        url: str,
        output_path: Path | str,
        *,
        headers: dict[str, str] | None = None,
        ffmpeg_exe: str | None = None,
    ) -> None:
        cleaned_url = str(url or "").strip()
        sp = urlsplit(cleaned_url)
        if (sp.scheme or "").lower() in ("http", "https") and not _is_loopback_proxy_url(cleaned_url):
            live_catalog.validate_public_http_url(cleaned_url)
        exe = ffmpeg_exe or resolve_ffmpeg_exe()
        if not exe:
            raise RuntimeError("未找到内置 FFmpeg 组件")
        self.url = cleaned_url
        self.output_path = Path(output_path)
        self.output_path.parent.mkdir(parents=True, exist_ok=True)
        self._exe = exe
        self._headers = dict(headers) if headers else None
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._started_at: float = 0.0
        self._stopped = False
        self._returncode: int | None = None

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
            return self._proc is not None and self._proc.poll() is None

    @property
    def elapsed_seconds(self) -> float:
        if not self._started_at:
            return 0.0
        return max(0.0, time.monotonic() - self._started_at)

    def start(self) -> Path:
        cmd = [
            self._exe,
            "-hide_banner",
            "-nostdin",
            "-loglevel",
            "error",
            "-y",
            "-reconnect",
            "1",
            "-reconnect_streamed",
            "1",
            "-rw_timeout",
            "8000000",
            *_safe_headers_arg(self._headers),
            "-i",
            self.url,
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
            "-movflags",
            "+frag_keyframe+empty_moov+default_base_moof",
            str(self.output_path),
        ]
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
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
            self._stopped = False
        _track_proc(proc)
        return self.output_path

    def wait_finished(self, timeout: float | None = None) -> tuple[Path, int, float]:
        proc = self._proc
        if proc is not None:
            try:
                proc.wait(timeout=timeout)
            except Exception:
                pass
        return self.stop()

    def stop(self) -> tuple[Path, int, float]:
        with self._lock:
            proc = self._proc
            self._proc = None
            dur = max(0.0, time.monotonic() - self._started_at) if self._started_at else 0.0
            self._stopped = True
        if proc is not None:
            try:
                if proc.poll() is None and proc.stdin is not None:
                    proc.stdin.write(b"q\n")
                    proc.stdin.flush()
                    proc.wait(timeout=0.8)
            except Exception:
                pass
            _kill_proc(proc)
            with self._lock:
                self._returncode = proc.returncode
        size = 0
        try:
            if self.output_path.is_file():
                size = self.output_path.stat().st_size
                if size < 1024:
                    self.output_path.unlink(missing_ok=True)
                    size = 0
        except OSError:
            size = 0
        return self.output_path, size, dur


def make_live_recording_path(base_out_dir: str | Path, title: str) -> Path:
    root = Path(base_out_dir) if base_out_dir else (Path.home() / "Videos" / "COZONE")
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    return root / "LiveRecordings" / f"{_safe_filename(title, 'live')}_{ts}.mp4"


def make_cinema_cache_path(base_out_dir: str | Path, series_title: str, episode_name: str) -> Path:
    root = Path(base_out_dir) if base_out_dir else (Path.home() / "Videos" / "COZONE")
    return root / "CinemaCache" / _safe_filename(series_title, "cinema") / f"{_safe_filename(episode_name, 'ep')}.mp4"
