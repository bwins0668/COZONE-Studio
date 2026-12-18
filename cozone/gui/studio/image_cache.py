"""Bounded worker-safe RAM + disk LRU image cache with negative caching and zero GUI-thread disk I/O."""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
import hashlib
import os
from pathlib import Path
import tempfile
import threading
import time
from typing import Any

from PySide6.QtGui import QImage, QPixmap

__all__ = [
    "BoundedImageDiskCache",
    "DEFAULT_MAX_DISK_BYTES",
    "DEFAULT_PRUNE_EVERY_WRITES",
]

DEFAULT_MAX_DISK_BYTES = 128 * 1024 * 1024
DEFAULT_PRUNE_EVERY_WRITES = 25


class BoundedImageDiskCache:
    """Memory LRU + atomic worker-safe disk LRU image cache with negative-failure TTL.

    Design invariants:
    - ``get()`` / ``peek()`` / ``has_mem()`` are pure O(1) RAM operations: ZERO disk I/O and ZERO
      synchronous ``QImage`` decoding or scaling on the GUI thread.
    - ``load_disk_bytes()``, ``decode_image_bytes()``, ``load_disk_image()``, and ``save_disk_bytes()``
      are safe to invoke on background worker threads.
    - ``save_disk_bytes()`` writes atomically via a same-directory ``mkstemp`` file + ``os.fsync`` +
      ``os.replace``, cleans up only its own temp file on ENOSPC/OSError, and periodically prunes
      the oldest disk cache files when total size exceeds ``max_disk_bytes``.
    """

    def __init__(
        self,
        disk_dir: Path | None = None,
        max_items: int = 240,
        *,
        max_disk_bytes: int = DEFAULT_MAX_DISK_BYTES,
        prune_every_writes: int = DEFAULT_PRUNE_EVERY_WRITES,
        failure_ttl_s: float = 600.0,
        max_failed_entries: int = 400,
        validate_bytes: Callable[[bytes], bool] | None = None,
        quarantine_corrupt: Callable[[Path], Any] | None = None,
        scale_image: Callable[[QImage, float], QImage] | None = None,
        verify_written_header: bool = True,
    ) -> None:
        self._disk: Path | None = disk_dir
        self._max: int = max(1, int(max_items))
        self._max_disk_bytes: int = max(1024, int(max_disk_bytes))
        self._prune_every_writes: int = max(1, int(prune_every_writes))
        self._failure_ttl_s: float = max(1.0, float(failure_ttl_s))
        self._max_failed_entries: int = max(16, int(max_failed_entries))
        self._validate_bytes = validate_bytes
        self._quarantine_corrupt = quarantine_corrupt
        self._scale_image = scale_image
        self._verify_written_header: bool = bool(verify_written_header)

        self._mem: OrderedDict[str, QPixmap] = OrderedDict()
        self._data: OrderedDict[str, QPixmap] = self._mem
        self._failed: dict[str, float] = {}
        self._writes_since_prune: int = 0
        self._disk_lock = threading.Lock()

    def _disk_path(self, url: str) -> Path | None:
        if self._disk is None or not url:
            return None
        h = hashlib.sha1(url.encode("utf-8", errors="ignore")).hexdigest()
        return self._disk / f"{h}.img"

    def has_disk_dir(self) -> bool:
        return self._disk is not None and self._disk.is_dir()

    def has_mem(self, url: str) -> bool:
        """Pure O(1) in-memory membership check (zero disk I/O)."""
        if not url:
            return True
        return url in self._mem

    def has_cached(self, url: str) -> bool:
        """Check RAM first, then disk file existence (worker helper)."""
        if not url:
            return True
        if url in self._mem:
            return True
        dp = self._disk_path(url)
        return dp is not None and dp.is_file()

    def is_failed(self, url: str) -> bool:
        """Return True when ``url`` is inside the active negative-failure TTL window."""
        ts = self._failed.get(url)
        if ts is None:
            return False
        if time.monotonic() - ts > self._failure_ttl_s:
            self._failed.pop(url, None)
            return False
        return True

    def mark_failed(self, url: str) -> None:
        if not url:
            return
        now = time.monotonic()
        if len(self._failed) >= self._max_failed_entries:
            cutoff = now - self._failure_ttl_s
            self._failed = {k: v for k, v in self._failed.items() if v > cutoff}
            if len(self._failed) >= self._max_failed_entries:
                self._failed.clear()
        self._failed[url] = now

    def clear_memory(self) -> None:
        self._mem.clear()
        self._failed.clear()

    def get(self, url: str, *, dpr: float = 1.0) -> QPixmap | None:
        """Pure O(1) RAM LRU lookup — never performs disk I/O or QImage scaling on the GUI thread."""
        _ = dpr
        if not url:
            return None
        pix = self._mem.get(url)
        if pix is not None:
            self._mem.move_to_end(url)
            return pix
        return None

    def peek(self, url: str) -> QPixmap | None:
        """Pure O(1) RAM-only LRU lookup alias (zero disk I/O — safe during paint())."""
        return self.get(url)

    def _bytes_valid(self, data: bytes) -> bool:
        if not data:
            return False
        if callable(self._validate_bytes):
            return bool(self._validate_bytes(data))
        return True

    def load_disk_bytes(self, url: str) -> bytes:
        """Worker-safe disk read with optional validation and corrupt-file quarantine."""
        dp = self._disk_path(url)
        if dp is None or not dp.is_file():
            return b""
        try:
            raw = dp.read_bytes()
        except OSError:
            return b""
        if not self._bytes_valid(raw):
            if callable(self._quarantine_corrupt):
                try:
                    self._quarantine_corrupt(dp)
                except OSError:
                    pass
            return b""
        return raw

    def decode_image_bytes(self, raw_bytes: bytes, *, dpr: float = 1.0) -> QImage | None:
        """Worker-safe decode and optional HiDPI scaling from raw image bytes."""
        if not raw_bytes:
            return None
        img = QImage.fromData(raw_bytes)
        if img.isNull():
            return None
        clamped_dpr = max(1.0, min(2.0, float(dpr or 1.0)))
        if callable(self._scale_image):
            return self._scale_image(img, clamped_dpr)
        return img

    def load_disk_image(self, url: str, *, dpr: float = 1.0) -> QImage | None:
        """Worker-safe disk cache lookup and HiDPI QImage decode/scaling."""
        raw = self.load_disk_bytes(url)
        if not raw:
            return None
        img = self.decode_image_bytes(raw, dpr=dpr)
        if (img is None or img.isNull()) and callable(self._quarantine_corrupt):
            dp = self._disk_path(url)
            if dp is not None and dp.is_file():
                try:
                    self._quarantine_corrupt(dp)
                except OSError:
                    pass
            return None
        return img

    def save_disk_bytes(self, url: str, raw_bytes: bytes) -> bool:
        """Worker-safe atomic write via same-dir owned temp file + fsync + os.replace + disk LRU prune."""
        if not url or not raw_bytes or self._disk is None:
            return False
        data = bytes(raw_bytes)
        if not self._bytes_valid(data):
            return False
        dp = self._disk_path(url)
        if dp is None:
            return False

        tmp_path: Path | None = None
        fd_owned = False
        fd = -1
        try:
            self._disk.mkdir(parents=True, exist_ok=True)
            if dp.is_file():
                if callable(self._validate_bytes):
                    try:
                        existing = dp.read_bytes()
                    except OSError:
                        existing = b""
                    if self._bytes_valid(existing):
                        return True
                else:
                    try:
                        if dp.stat().st_size > 0:
                            return True
                    except OSError:
                        pass

            fd, tmp_name = tempfile.mkstemp(prefix=f".{dp.name}.", suffix=".tmp", dir=str(dp.parent))
            tmp_path = Path(tmp_name)
            fd_owned = True
            with os.fdopen(fd, "wb") as fh:
                fd_owned = False
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())

            if tmp_path.stat().st_size != len(data):
                raise OSError("Image cache temp file size mismatch")
            if self._verify_written_header:
                with tmp_path.open("rb") as verify_fh:
                    head = verify_fh.read(min(len(data), 64))
                if head != data[: len(head)]:
                    raise OSError("Image cache temp header verification failed")

            os.replace(tmp_path, dp)
            tmp_path = None
            with self._disk_lock:
                self._writes_since_prune += 1
                should_prune = self._writes_since_prune >= self._prune_every_writes
                if should_prune:
                    self._writes_since_prune = 0
            if should_prune:
                self._prune_disk()
            return True
        except OSError:
            if fd_owned and fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
            return False

    def put_image(
        self,
        url: str,
        img: QImage | None,
        *,
        dpr: float = 1.0,
        raw_bytes: bytes | None = None,
    ) -> QPixmap | None:
        """Store a pre-scaled QImage into the in-memory QPixmap LRU cache (GUI thread)."""
        if not url or img is None or img.isNull():
            return None
        clamped_dpr = max(1.0, min(2.0, float(dpr or 1.0)))
        pix = QPixmap.fromImage(img)
        if pix.isNull():
            return None
        pix.setDevicePixelRatio(clamped_dpr)
        self.put(url, pix, raw_bytes=raw_bytes)
        return pix

    def put_bytes(self, url: str, raw_bytes: bytes, *, dpr: float = 1.0) -> QPixmap | None:
        if not url or not raw_bytes:
            return None
        scaled = self.decode_image_bytes(raw_bytes, dpr=dpr)
        if scaled is None:
            return None
        return self.put_image(url, scaled, dpr=dpr, raw_bytes=raw_bytes)

    def put(self, url: str, pix: QPixmap, raw_bytes: bytes | None = None) -> None:
        if not url or pix.isNull():
            return
        self._failed.pop(url, None)
        self._mem[url] = pix
        self._mem.move_to_end(url)
        while len(self._mem) > self._max:
            self._mem.popitem(last=False)
        if raw_bytes and self._disk is not None:
            self.save_disk_bytes(url, raw_bytes)

    def _prune_disk(self) -> None:
        """Evict oldest cached ``.img`` files when total directory usage exceeds ``max_disk_bytes``."""
        if self._disk is None or not self._disk.is_dir():
            return
        if not self._disk_lock.acquire(blocking=False):
            return
        try:
            entries: list[tuple[float, int, Path]] = []
            total = 0
            for p in self._disk.iterdir():
                if not p.is_file() or p.name.endswith((".tmp", ".bak")):
                    continue
                try:
                    st = p.stat()
                except OSError:
                    continue
                total += st.st_size
                entries.append((st.st_mtime, st.st_size, p))
            if total <= self._max_disk_bytes:
                return
            target = int(self._max_disk_bytes * 0.8)
            entries.sort(key=lambda x: x[0])
            for _mt, sz, p in entries:
                try:
                    p.unlink(missing_ok=True)
                    total -= sz
                except OSError:
                    pass
                if total <= target:
                    break
        except OSError:
            pass
        finally:
            self._disk_lock.release()
