"""Parts shared by portal sections (v0.93): a bounded picture queue, a state line and a pager."""
from __future__ import annotations

from collections import OrderedDict, deque
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
import threading
import weakref

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QObject, QSize, Qt, Signal
from PySide6.QtGui import QImage, QImageReader
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QWidget

from ...core.comic_models import ComicError, check_image, sideways
from ..qthreads import disconnect_all
from .theme import mono_font, studio_theme


_READ = QIODevice.ReadOnly              # (looked up once, in the importing thread)
_DECODE_LOCK = threading.Lock()         # serialize QBuffer/QImageReader across pool threads (PySide6/Shiboken safety)


def error_text(error: object, fallback: str) -> str:
    """The message of a ComicError a worker reported as 'Type: text'; anything else gets the fallback."""
    text = str(error or "")
    return text[len("ComicError: "):] if text.startswith("ComicError: ") else fallback


def decode(data: bytes, width: int = 0, height: int = 0, max_pixels: int = 40_000_000) -> QImage:
    """Decode a checked picture, scaled down to fit ``width`` x ``height`` (0 = no limit); the first frame only."""
    w, h = check_image(data)
    sw, sh = (h, w) if sideways(data) else (w, h)
    scale = min(1.0, width / sw if width else 1.0, height / sh if height else 1.0, (max_pixels / (sw * sh)) ** 0.5)
    scaled_dims = (max(1, int(w * scale)), max(1, int(h * scale))) if scale < 1.0 else None
    with _DECODE_LOCK:
        raw = QByteArray(data)
        buffer = QBuffer(raw)
        buffer.open(_READ)
        reader = QImageReader(buffer)
        reader.setAutoTransform(True)
        # not reader.transformation(): building a PySide flag value in several threads at once crashes the process
        if scaled_dims is not None:
            reader.setScaledSize(QSize(scaled_dims[0], scaled_dims[1]))
        image = reader.read()
        is_null = image.isNull()
    if is_null:
        raise ComicError("这页已损坏", "unsupported")
    return image


class _PictureJob:
    __slots__ = ("stop_event", "future")

    def __init__(self, stop_event: threading.Event) -> None:
        self.stop_event = stop_event
        self.future: Future | None = None


class _WakeRelay(QObject):
    """Zero-arg queued wake relay avoiding cross-thread PySide6 object marshaling during teardown."""

    wake = Signal()


class PictureQueue(QObject):
    """Fetch off the GUI thread on a reusable bounded ThreadPoolExecutor (cancellable, at most ``limit`` at once),
    decode, keep the result by bytes.

    ``want`` replaces the waiting list: what is no longer wanted is dropped, also when it is already running."""

    ready = Signal(object)                              # key
    failed = Signal(object, str)                        # key, text

    MAX_WORKERS = 12

    def __init__(self, fetch: Callable[[object, Callable[[], bool]], bytes], *, limit: int = 3, budget: int = 64 << 20,
                 size: tuple[int, int] = (0, 0), raw_budget: int = 0, parent: QObject | None = None):
        super().__init__(parent)
        self._fetch = fetch
        self._limit = max(1, int(limit))
        self._budget = budget
        self._raw_budget = raw_budget
        self.size = size
        self._images: OrderedDict[object, QImage] = OrderedDict()
        self._raw: OrderedDict[object, bytes] = OrderedDict()
        self._running: dict[object, _PictureJob] = {}
        self._waiting: list[object] = []
        self._errors: dict[object, str] = {}
        self._kept: set = set()
        self._pool: ThreadPoolExecutor | None = None
        self._closed = False
        self._lock = threading.Lock()
        self._inbox: deque[tuple[object, _PictureJob, object, object]] = deque()
        self._wake_pending = False
        self._relay: _WakeRelay | None = _WakeRelay(None)
        self._relay.wake.connect(self._drain_inbox, Qt.QueuedConnection)

    def _ensure_pool(self) -> ThreadPoolExecutor:
        if self._pool is None:
            workers = max(self.MAX_WORKERS, self._limit)
            self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="pic-pool")
        return self._pool

    def image(self, key) -> QImage | None:
        found = self._images.get(key)
        if found is not None:
            self._images.move_to_end(key)
        return found

    def error(self, key) -> str:
        return self._errors.get(key, "")

    def used(self) -> int:
        return sum(i.sizeInBytes() for i in self._images.values())

    def want(self, keys: list, keep: set | None = None) -> None:
        """``keys`` in order of need; ``keep``: never evicted (what is on the screen)."""
        if self._closed:
            return
        self._kept = set(keep or ())
        wanted = set(keys)
        for key in [k for k in self._running if k not in wanted]:
            self._stop(key)
        self._waiting = [k for k in dict.fromkeys(keys) if k not in self._images and k not in self._running and k not in self._errors]
        self._pump()

    def retry(self, key) -> None:
        if self._closed:
            return
        self._errors.pop(key, None)
        self._waiting.insert(0, key)
        self._pump()

    def forget_images(self) -> None:
        """The wanted size changed: decode again, from the kept bytes where there are any."""
        for key in list(self._running):
            self._stop(key)
        self._images.clear()

    def clear(self) -> None:
        """Cancel pending/in-flight jobs and clear cached images without permanently closing the queue."""
        self._waiting.clear()
        for key in list(self._running):
            self._stop(key)
        with self._lock:
            self._inbox.clear()
            self._wake_pending = False
        self._images.clear()
        self._raw.clear()
        self._errors.clear()
        self._kept.clear()

    def _stop(self, key) -> None:
        job = self._running.pop(key, None)
        if job is None:
            return
        job.stop_event.set()
        if job.future is not None:
            job.future.cancel()

    def _pump(self) -> None:
        while not self._closed and self._waiting and len(self._running) < self._limit:
            key = self._waiting.pop(0)
            if key in self._images or key in self._running:
                continue
            self._start(key)

    def _start(self, key) -> None:
        fetch, raw, (w, h) = self._fetch, self._raw.get(key), self.size
        stop_ev = threading.Event()
        job = _PictureJob(stop_ev)
        self._running[key] = job
        lock = self._lock

        def _run() -> None:
            if stop_ev.is_set():
                return
            result = None
            err = None
            try:
                data = raw if raw is not None else fetch(key, stop_ev.is_set)
                if stop_ev.is_set():
                    return
                result = (data, decode(data, w, h))
            except Exception as exc:  # noqa: BLE001 - reported back to GUI thread safely
                if stop_ev.is_set():
                    return
                err = f"{type(exc).__name__}: {exc}"[:300]
            if stop_ev.is_set():
                return
            should_wake = False
            with lock:
                relay = self._relay
                if self._closed or relay is None or stop_ev.is_set():
                    return
                self._inbox.append((key, job, result, err))
                if not self._wake_pending:
                    self._wake_pending = True
                    should_wake = True
            if should_wake and not self._closed:
                try:
                    relay.wake.emit()
                except RuntimeError:
                    with lock:
                        self._wake_pending = False

        try:
            job.future = self._ensure_pool().submit(_run)
        except RuntimeError:
            self._running.pop(key, None)

    def _drain_inbox(self) -> None:
        while not self._closed:
            with self._lock:
                if not self._inbox:
                    self._wake_pending = False
                    return
                batch = list(self._inbox)
                self._inbox.clear()
                self._wake_pending = False
            for key, job, result, error in batch:
                if self._closed:
                    return
                self._done(key, job, result, error)

    def _done(self, key, job, result, error) -> None:
        if self._closed or self._running.get(key) is not job:
            return
        del self._running[key]
        if error is not None:
            self._errors[key] = error_text(error, "读取失败，可重试")
            self.failed.emit(key, self._errors[key])
        else:
            data, image = result
            self._images[key] = image
            if self._raw_budget:
                self._raw[key] = data
                self._raw.move_to_end(key)
                while sum(map(len, self._raw.values())) > self._raw_budget and len(self._raw) > 1:
                    self._raw.popitem(last=False)
            total = self.used()
            for old in list(self._images):
                if total <= self._budget:
                    break
                if old != key and old not in self._kept:
                    total -= self._images.pop(old).sizeInBytes()
            self.ready.emit(key)
        self._pump()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._inbox.clear()
            self._wake_pending = False
            relay = self._relay
            self._relay = None
        self._waiting.clear()
        for key in list(self._running):
            self._stop(key)
        self._images.clear()
        self._raw.clear()
        self._errors.clear()
        self._kept.clear()
        if relay is not None:
            disconnect_all(relay.wake)
            relay.deleteLater()
        pool = self._pool
        self._pool = None
        if pool is not None:
            pool.shutdown(wait=False, cancel_futures=True)

    shutdown = close


class ElidedLabel(QLabel):
    """One plain line that ends in … instead of being cut; the whole text is the tool tip."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__("", parent)
        self._full = ""
        self.setTextFormat(Qt.PlainText)
        self.setMinimumWidth(40)

    def set_full(self, text: str) -> None:
        self._full = text
        self.setToolTip(text)
        self.setAccessibleName(text)
        self._fit()

    def _fit(self) -> None:
        self.setText(self.fontMetrics().elidedText(self._full, Qt.ElideRight, max(20, self.width() - 4)))

    def resizeEvent(self, e) -> None:  # noqa: N802
        super().resizeEvent(e)
        self._fit()


class StateLine(QWidget):
    """One line under a toolbar: loading, a notice, or an error with 重试."""

    retry = Signal()

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(2, 0, 2, 0)
        self.label = QLabel("", self)
        self.label.setTextFormat(Qt.PlainText)
        self.label.setWordWrap(True)
        self.label.setProperty("role", "muted")
        lay.addWidget(self.label, 1)
        self.button = QPushButton("重试", self)
        self.button.setProperty("tier", "ghost")
        self.button.clicked.connect(self.retry)
        lay.addWidget(self.button)
        self.set("")

    def set(self, text: str, *, retry: bool = False) -> None:
        self.label.setText(text)
        self.button.setVisible(retry)
        self.setVisible(bool(text))


class Pager(QWidget):
    changed = Signal(int)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.page = 1
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 2, 0, 2)
        lay.setSpacing(6)
        lay.addStretch(1)
        self.prev = QPushButton("上一页", self)
        self.label = QLabel("", self)
        self.next = QPushButton("下一页", self)
        self.next.setLayoutDirection(Qt.RightToLeft)
        self.label.setFont(mono_font(9.0))
        self.label.setProperty("mono", True)
        self.label.setProperty("role", "muted")
        self.label.setAlignment(Qt.AlignCenter)
        self.label.setMinimumWidth(68)
        for w in (self.prev, self.label, self.next):
            lay.addWidget(w)
        for b in (self.prev, self.next):
            b.setProperty("tier", "ghost")
            b.setAutoDefault(False)
            b.setCursor(Qt.PointingHandCursor)
            b.setFixedHeight(30)
            b.setIconSize(QSize(14, 14))
        lay.addStretch(1)
        self.prev.clicked.connect(lambda: self.changed.emit(self.page - 1))
        self.next.clicked.connect(lambda: self.changed.emit(self.page + 1))
        self._bind_theme()
        self._refresh_icons()
        self.set(1, False)

    def _bind_theme(self) -> None:
        ref = weakref.ref(self)
        bound = [True]

        def _unbind(*_args) -> None:
            if not bound[0]:
                return
            bound[0] = False
            try:
                studio_theme.theme_changed.disconnect(_on_theme)
            except (RuntimeError, TypeError):
                pass

        def _on_theme(_name: str = "") -> None:
            w = ref()
            if w is None:
                _unbind()
                return
            try:
                _ = w.objectName()
                w._refresh_icons()
            except RuntimeError:
                _unbind()

        studio_theme.theme_changed.connect(_on_theme)
        try:
            self.destroyed.connect(_unbind)
        except (AttributeError, RuntimeError, TypeError):
            pass

    def _refresh_icons(self) -> None:
        self.prev.setIcon(studio_theme.icon("chevron_left", "muted", 14))
        self.next.setIcon(studio_theme.icon("chevron_right", "muted", 14))

    def set(self, page: int, has_next: bool) -> None:
        self.page = page
        self.label.setText(f"第 {page} 页")
        self.prev.setEnabled(page > 1)
        self.next.setEnabled(has_next)
        self.setVisible(page > 1 or has_next)
