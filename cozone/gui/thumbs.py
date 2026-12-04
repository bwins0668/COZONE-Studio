"""Thumbnails for the 已下载内容 grid view: disk cache + background generator.

Cache: ``app_dir()/thumbs/<sha1(absolute path)>.jpg``, about :data:`THUMB_SIZE` px on the long side.
The source file's ``mtime`` and ``size`` are written into the JPEG's ``Description`` text
(``og|<mtime_ns>|<size>``), alongside its full SourceVersion identity. Both are checked on every read;
legacy entries without full identity are rebuilt once instead of binding unverifiable old pixels to
a new source version. No sidecar file is needed.

Generation never happens on the GUI thread: :class:`ThumbLoader` owns one worker :class:`QThread`
with a LIFO request list (the row that became visible last is served first), ``cancel_all`` drops
everything queued when the query changes, and results arrive through the ``ready`` signal
(a ``QImage`` - the GUI converts it to a ``QPixmap``).  A key that is being generated when ``cancel_all``
runs is not thrown away: asking for it again gets the result that is already on its way (no second
ffmpeg run while the index changes under a download).

Lifetime (v0.7.1): the worker has no Qt parent and ``shutdown()`` never blocks - it stops the loop, kills
a running ffmpeg and hands the thread to :mod:`.qthreads` (deleted once it has finished), so the owning
dialog can be closed / deleted with Esc or × at any moment.

* images: ``QImageReader`` with ``setScaledSize`` - the decoder downsamples a 20 MP JPEG instead of
  decoding it fully; EXIF orientation is applied.
* videos: ``ffmpeg -ss 1 -frames:v 1 -vf scale=...`` (imageio-ffmpeg's binary, the same one the
  engines use); a clip shorter than a second is retried at ``-ss 0``.  When ffmpeg is missing or
  fails the item is reported as failed and the view draws a placeholder.

Pure functions (:func:`make_thumbnail`, :func:`load_cached`, :func:`cache_path`) are usable without
a running event loop, so tests can exercise the cache offline.

v0.12: :func:`rename_cached` renames the cached thumbnails of files that moved (a renamed author folder, a moved
download directory) instead of letting them be generated again.
"""
from __future__ import annotations

import hashlib
import os
import stat
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QObject, QSize, Qt, QThread, Signal
from PySide6.QtGui import QImage, QImageReader

from ..core.library import kind_of

THUMB_SIZE = 192                  # long side of a cached thumbnail, px
JPEG_QUALITY = 82
_KEY_PREFIX = "og|"
FFMPEG_TIMEOUT = 25               # seconds per video frame extraction
CACHE_MAX_BYTES = 256 * 1024 * 1024
CACHE_PRUNE_EVERY = 32           # continuous workers converge after at most this many generated previews
_CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0


@dataclass(frozen=True)
class SourceVersion:
    """Worker-captured source identity.  Never stat a source from a paint handler."""

    state: str
    device: int = 0
    inode: int = 0
    size: int = 0
    mtime_ns: int = 0
    ctime_ns: int = 0

    def cache_text(self) -> str:
        return "|".join(str(v) for v in (self.state, self.device, self.inode, self.size,
                                        self.mtime_ns, self.ctime_ns))


def capture_source_version(path: str | os.PathLike) -> SourceVersion:
    """Capture identity off the GUI thread, including explicit unavailable states."""
    try:
        st = os.stat(path)
        if not stat.S_ISREG(st.st_mode):
            return SourceVersion("kind_changed")
        return SourceVersion("ok", st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    except FileNotFoundError:
        return SourceVersion("missing")
    except (OSError, ValueError, TypeError):
        return SourceVersion("unreadable")


@dataclass(frozen=True)
class PreviewResult:
    key: str
    path: str
    version: SourceVersion
    state: str
    image: object
    long_side: int


# ---------------------------------------------------------------- paths / keys
def cache_dir() -> Path:
    """``%APPDATA%\\COZONE\\thumbs`` (through the settings app-dir helper, so test redirects apply)."""
    from ..core import settings

    d = settings.app_dir() / "thumbs"
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return d


def _cache_name(src: str | os.PathLike) -> str:
    ab = os.path.abspath(str(src))
    return hashlib.sha1(ab.encode("utf-8", "surrogatepass")).hexdigest() + ".jpg"


def cache_path(src: str | os.PathLike) -> Path:
    """Where the thumbnail of ``src`` lives (whether or not it exists yet)."""
    return cache_dir() / _cache_name(src)


def source_key(src: str | os.PathLike) -> str | None:
    """``og|<mtime_ns>|<size>`` of the source file, or None when it cannot be stat'ed."""
    try:
        st = os.stat(src)
    except OSError:
        return None
    return f"{_KEY_PREFIX}{st.st_mtime_ns}|{st.st_size}"


def find_ffmpeg() -> str | None:
    """The bundled ffmpeg (imageio-ffmpeg), the same binary the download engines resolve."""
    try:
        import imageio_ffmpeg

        exe = imageio_ffmpeg.get_ffmpeg_exe()
        return exe if exe and os.path.exists(exe) else None
    except Exception:  # noqa: BLE001 - optional dependency / broken wheel
        return None


# ---------------------------------------------------------------- generation
def _scaled_size(size: QSize, long_side: int = THUMB_SIZE) -> QSize:
    if not size.isValid() or size.isEmpty():
        return QSize()
    if max(size.width(), size.height()) <= long_side:
        return size
    return size.scaled(long_side, long_side, Qt.KeepAspectRatio)


def read_image_scaled(path: str | os.PathLike, long_side: int = THUMB_SIZE) -> QImage | None:
    """Decode ``path`` down-scaled to ``long_side`` (no full-size decode), EXIF orientation applied."""
    r = QImageReader(str(path))
    r.setAutoTransform(True)
    sz = _scaled_size(r.size(), long_side)
    if sz.isValid():
        r.setScaledSize(sz)
    img = r.read()
    if img.isNull():
        return None
    if max(img.width(), img.height()) > long_side:        # format without header size (reader could not pre-scale)
        img = img.scaled(long_side, long_side, Qt.KeepAspectRatio, Qt.SmoothTransformation)
    return img


def _ffmpeg_cmd(exe: str, ss: str, path: str, vf: str, out: str) -> list[str]:
    return [exe, "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-ss", ss, "-i", path,
            "-frames:v", "1", "-an", "-vf", vf, "-q:v", "4", "-f", "image2", out]


# ffmpeg processes started by video_frame, keyed by the ident of the thread waiting on them: kill_ffmpeg
# (from _Worker.stop) terminates the one a worker is blocked on, so shutdown never waits FFMPEG_TIMEOUT
_PROCS: dict[int, subprocess.Popen] = {}
_STOPPED: set[int] = set()        # thread idents told to stop: video_frame starts no (further) ffmpeg for them
_PROCS_LOCK = threading.Lock()


def kill_ffmpeg(ident: int | None) -> bool:
    """Tell thread ``ident`` to run no more ffmpeg and kill the process it is waiting on (if any).  True when
    one was killed.  The marker is cleared by :func:`allow_ffmpeg` when a new worker starts on that ident."""
    if ident is None:
        return False
    with _PROCS_LOCK:
        _STOPPED.add(ident)
        p = _PROCS.get(ident)
    if p is None:
        return False
    try:
        p.kill()
    except OSError:
        return False
    return True


def allow_ffmpeg(ident: int) -> None:
    """Forget a stop marker (thread idents are reused by the OS; a new worker must start clean)."""
    with _PROCS_LOCK:
        _STOPPED.discard(ident)


def video_frame(path: str | os.PathLike, out: Path, long_side: int = THUMB_SIZE,
                ffmpeg: str | None = None, timeout: float = FFMPEG_TIMEOUT) -> bool:
    """Write one representative frame of the video to ``out`` (JPEG) with ffmpeg.  False on failure,
    on ``timeout`` and when the process was killed through :func:`kill_ffmpeg`."""
    exe = ffmpeg or find_ffmpeg()
    if not exe:
        return False
    vf = f"scale=w={long_side}:h={long_side}:force_original_aspect_ratio=decrease"
    me = threading.get_ident()
    for ss in ("1", "0"):
        cmd = _ffmpeg_cmd(exe, ss, str(path), vf, str(out))
        with _PROCS_LOCK:
            if me in _STOPPED:
                return False                   # the owner gave up on this thread: no (second) ffmpeg run
        try:
            p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, creationflags=_CREATE_NO_WINDOW)
        except (OSError, subprocess.SubprocessError):
            return False
        with _PROCS_LOCK:
            _PROCS[me] = p
            if me in _STOPPED:                 # stop() raced with the start: kill it ourselves
                try:
                    p.kill()
                except OSError:
                    pass
        killed = False
        try:
            try:
                rc = p.wait(timeout)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
                rc, killed = -1, True
        finally:
            with _PROCS_LOCK:
                _PROCS.pop(me, None)
        if rc == 0 and out.is_file() and out.stat().st_size > 0:
            return True
        try:
            out.unlink()
        except OSError:
            pass
        if killed or rc < 0:                   # timed out / killed from outside: no second attempt at -ss 0
            return False
    return False


def make_thumbnail(src: str | os.PathLike, long_side: int = THUMB_SIZE, ffmpeg: str | None = None) -> QImage | None:
    """Generate the thumbnail of ``src`` (image or video) and store it in the cache.  None when the file
    cannot be decoded / ffmpeg failed (nothing is cached in that case, so a later ffmpeg install helps)."""
    version = capture_source_version(src)
    key = source_key(src)
    if key is None:
        return None
    dest = cache_path(src)
    kind = kind_of(src)
    img: QImage | None
    if kind == "video":
        tmp = dest.with_name(dest.stem + f".{os.getpid()}.{threading.get_ident()}.part.jpg")
        img = read_image_scaled(tmp, long_side) if video_frame(src, tmp, long_side, ffmpeg) else None
        try:
            tmp.unlink()
        except OSError:
            pass
    else:
        img = read_image_scaled(src, long_side)
    if img is None:
        return None
    if img.hasAlphaChannel():
        flat = QImage(img.size(), QImage.Format_RGB32)
        flat.fill(Qt.white)
        from PySide6.QtGui import QPainter

        p = QPainter(flat)
        p.drawImage(0, 0, img)
        p.end()
        img = flat
    img.setText("Description", key)
    img.setText("RequestedSize", str(long_side))
    img.setText("SourceVersion", version.cache_text())
    if capture_source_version(src) != version:
        return img                         # never stamp changing bytes as a valid persistent cache entry
    tmp_out = dest.with_name(dest.stem + f".{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        if not img.save(str(tmp_out), "JPEG", JPEG_QUALITY):
            return img                     # unusable cache dir: still return the image for this session
        os.replace(tmp_out, dest)
    except OSError:
        try:
            tmp_out.unlink()
        except OSError:
            pass
    return img


def load_cached(src: str | os.PathLike) -> QImage | None:
    """The cached thumbnail of ``src`` when it exists *and* matches the file's current mtime / size."""
    key = source_key(src)
    if key is None:
        return None
    dest = cache_path(src)
    if not dest.is_file():
        return None
    r = QImageReader(str(dest))
    if r.text("Description") != key:
        return None
    full_version = r.text("SourceVersion")
    if not full_version or full_version != capture_source_version(src).cache_text():
        return None
    img = r.read()
    return None if img.isNull() else img


def get_thumbnail(src: str | os.PathLike, ffmpeg: str | None = None,
                  long_side: int = THUMB_SIZE, *, force: bool = False) -> QImage | None:
    """Cached thumbnail, or a freshly generated one."""
    img = None if force else load_cached(src)
    if img is not None:
        try:
            cached_size = int(img.text("RequestedSize") or THUMB_SIZE)
        except ValueError:
            cached_size = THUMB_SIZE
        if cached_size >= long_side:
            return img
    return make_thumbnail(src, long_side=long_side, ffmpeg=ffmpeg)


def prune_cache(max_bytes: int = CACHE_MAX_BYTES) -> int:
    """Delete the oldest cached thumbnails until the cache is below ``max_bytes``.  Returns files removed."""
    try:
        entries = []
        with os.scandir(cache_dir()) as it:
            for e in it:
                try:
                    if e.is_file() and e.name.endswith(".jpg"):
                        st = e.stat()
                        entries.append((st.st_mtime, st.st_size, e.path))
                except OSError:
                    continue
    except OSError:
        return 0
    total = sum(s for _, s, _ in entries)
    removed = 0
    for _, size, path in sorted(entries):
        if total <= max_bytes:
            break
        try:
            os.unlink(path)
            total -= size
            removed += 1
        except OSError:
            continue
    return removed


def rename_cached(pairs) -> int:
    """v0.12: files moved from ``old`` to ``new`` (``[(old, new)]``, e.g. a renamed author folder): their cached
    thumbnails are renamed along (a move keeps mtime and size, so they stay valid).  One listing of the cache, no
    stat per file.  Returns how many were renamed; never raises."""
    d = cache_dir()
    try:
        with os.scandir(d) as it:
            have = {e.name for e in it if e.name.endswith(".jpg")}
    except OSError:
        return 0
    n = 0
    for old, new in pairs:
        name = _cache_name(old)
        if name not in have:
            continue
        try:
            os.replace(d / name, d / _cache_name(new))
            n += 1
        except (OSError, ValueError):
            continue
    return n


# ---------------------------------------------------------------- background loader
class _Worker(QThread):
    ready = Signal(str, object)               # key, QImage or None
    completed = Signal(object)               # PreviewResult; the old ready contract is unchanged

    def __init__(self, parent=None, long_side: int = THUMB_SIZE):
        super().__init__(parent)
        self.long_side = int(long_side)
        self._cv = threading.Condition()
        self._pending: list[tuple[str, str, bool]] = []   # (key, path, force); served from the end
        self._current: str | None = None                  # key being generated right now
        self._stop = False
        self._ident: int | None = None                    # thread ident while running (kill_ffmpeg)
        self._ffmpeg: str | None = None
        self._ffmpeg_checked = False
        self.processed = 0

    def push(self, key: str, path: str, *, force: bool = False) -> bool:
        """Queue ``key`` unless it is the item being generated right now (its result is still coming).
        Returns False in that case."""
        with self._cv:
            if self._current == key:
                return False
            self._pending.append((key, path, force))
            self._cv.notify()
            return True

    def clear(self) -> None:
        with self._cv:
            self._pending.clear()

    def stop(self) -> None:
        """Ask the loop to end: drops the queue, kills a running ffmpeg.  Never blocks."""
        with self._cv:
            self._stop = True
            self._pending.clear()
            self._cv.notify_all()
            ident = self._ident
        kill_ffmpeg(ident)

    def run(self) -> None:
        with self._cv:
            self._ident = threading.get_ident()
        allow_ffmpeg(self._ident)
        try:
            prune_cache(max_bytes=CACHE_MAX_BYTES)
        except Exception:  # noqa: BLE001
            pass
        cache_dirty = False
        while True:
            idle_prune = False
            with self._cv:
                while not self._pending and not self._stop:
                    if cache_dirty:
                        cache_dirty = False
                        idle_prune = True
                        break
                    self._cv.wait(0.5)
                if self._stop:
                    return
                if not idle_prune:
                    key, path, force = self._pending.pop()
                    self._current = key
            if idle_prune:
                # Drain the remainder below CACHE_PRUNE_EVERY once per batch.
                # Filesystem work is outside _cv, so cancel/request/shutdown do
                # not wait on a scan, and an idle wakeup cannot repeat it.
                try:
                    prune_cache(max_bytes=CACHE_MAX_BYTES)
                except Exception:  # noqa: BLE001 - maintenance is best-effort
                    pass
                continue
            img = None
            before = capture_source_version(path)
            try:
                if kind_of(path) == "video" and not self._ffmpeg_checked:
                    self._ffmpeg, self._ffmpeg_checked = find_ffmpeg(), True
                if force:
                    img = get_thumbnail(path, ffmpeg=self._ffmpeg, long_side=self.long_side, force=True)
                elif self.long_side == THUMB_SIZE:
                    img = get_thumbnail(path, ffmpeg=self._ffmpeg)
                else:
                    img = get_thumbnail(path, ffmpeg=self._ffmpeg, long_side=self.long_side)
            except Exception:  # noqa: BLE001 - one bad file must not kill the worker
                img = None
            self.processed += 1
            cache_dirty = True
            after = capture_source_version(path)
            if self.processed % max(1, CACHE_PRUNE_EVERY) == 0:
                try:
                    prune_cache(max_bytes=CACHE_MAX_BYTES)
                except Exception:  # noqa: BLE001 - cache maintenance cannot kill the loader
                    pass
                cache_dirty = False
            with self._cv:
                stopped = self._stop
            if not stopped:                   # after stop() the receiver may be a dialog being deleted
                state = ("changed" if before != after else after.state if after.state != "ok"
                         else "ok" if img is not None else "decode_failed")
                if state == "decode_failed":
                    try:
                        with open(path, "rb") as source:
                            source.read(1)
                    except (OSError, ValueError, TypeError):
                        state = "unreadable"
                self.completed.emit(PreviewResult(key, path, after, state, img, self.long_side))
                self.ready.emit(key, img)
            with self._cv:
                self._current = None


class ThumbLoader(QObject):
    """GUI-side handle: ``request(key, path)`` queues work, ``ready(key, QImage|None)`` delivers it on the
    GUI thread.  ``cancel_all()`` drops queued requests; a result for a key nobody wants any more is
    dropped, one that is asked for again before it arrives is delivered once."""

    ready = Signal(str, object)
    result = Signal(object)

    def __init__(self, parent=None, long_side: int = THUMB_SIZE):
        super().__init__(parent)
        self.long_side = max(THUMB_SIZE, int(long_side))
        self._queued: set[str] = set()
        self._worker: _Worker | None = None
        self.workers_started = 0

    @property
    def pending(self) -> int:
        return len(self._queued)

    @property
    def running(self) -> bool:
        """The worker thread is alive (tests)."""
        w = self._worker
        try:
            return w is not None and w.isRunning()
        except RuntimeError:
            return False

    def _ensure_worker(self) -> _Worker:
        w = self._worker
        if w is None:
            w = self._worker = _Worker(long_side=self.long_side)  # no Qt parent: see qthreads.release
            w.ready.connect(self._on_ready)                # queued: emitted from the worker thread
            w.completed.connect(self._on_result)
            w.start()
            self.workers_started += 1
        return w

    def request(self, key: str, path: str) -> None:
        if key in self._queued:
            return
        self._queued.add(key)
        self._ensure_worker().push(key, path)

    def request_preview(self, key: str, path: str, *, force: bool = False) -> None:
        """Version-aware callers use opaque keys; legacy callers retain request/ready."""
        if key in self._queued:
            return
        self._queued.add(key)
        self._ensure_worker().push(key, path, force=force)

    def _on_result(self, result: PreviewResult) -> None:
        if result.key in self._queued:
            self.result.emit(result)

    def cancel_all(self) -> None:
        self._queued.clear()
        if self._worker is not None:
            self._worker.clear()

    def _on_ready(self, key: str, img) -> None:
        if key not in self._queued:
            return                                         # cancelled, or from a retired worker
        self._queued.discard(key)
        self.ready.emit(key, img)

    def wait_idle(self, timeout: float = 10.0) -> bool:
        """Process events until nothing is queued (tests)."""
        from PySide6.QtWidgets import QApplication

        t0 = time.monotonic()
        while self._queued and time.monotonic() - t0 < timeout:
            QApplication.processEvents()
            time.sleep(0.005)
        return not self._queued

    def shutdown(self, wait_ms: int = 0) -> None:
        """Stop the worker without blocking: the thread ends on its own (a running ffmpeg is killed) and is
        deleted when finished; a later ``request`` starts a fresh worker.  ``wait_ms`` > 0 waits that long
        first (tests)."""
        from .qthreads import release

        self.cancel_all()
        w, self._worker = self._worker, None
        if w is None:
            return
        w.stop()
        try:
            w.ready.disconnect(self._on_ready)
            w.completed.disconnect(self._on_result)
        except (RuntimeError, TypeError):
            pass
        if wait_ms > 0:
            w.wait(wait_ms)
        release(w)
