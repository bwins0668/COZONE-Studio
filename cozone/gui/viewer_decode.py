"""大图浏览的背景解码 (从 gui/viewer.py 拆出, v0.43)。

``_Decoder``: 在 GUI 线程外一次一个地解码图片/视频首帧，进一个小 LRU 缓存；每个任务是
无父对象的 :class:`qthreads.FnWorker`，``shutdown()`` 取消并释放它、杀掉其 ffmpeg，绝不阻塞。
``viewer.py`` 重新导出 ``_Decoder``，旧的 ``viewer._Decoder`` 访问保持不变。
"""
from __future__ import annotations

import threading
from collections import OrderedDict

from PySide6.QtCore import QObject, QSize, Signal
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

from . import thumbs, viewer_media
from .qthreads import FnWorker, disconnect_all, release
from .viewer_media import CACHE_MAX, VIDEO_FRAME_MAX, fit_size


class _Decoder(QObject):
    """Decodes pictures (and video frames) off the GUI thread, one job at a time, into a small LRU cache.

    ``request(path, kind, target, front)`` queues a job (the current picture goes to the front, neighbours to
    the back; ``retain`` drops queued neighbours that are no longer near); ``ready(path)`` fires on the GUI
    thread when a result - or a failure - is in; ``lookup`` answers from the cache.  Each job is a parentless
    :class:`FnWorker`; ``shutdown()`` cancels and releases it and kills its ffmpeg, never blocking."""

    ready = Signal(str)

    def __init__(self, parent=None, cache_max: int = CACHE_MAX):
        super().__init__(parent)
        self.cache_max = int(cache_max)
        self._cache: OrderedDict[str, tuple] = OrderedDict()    # path -> (image | None, native, shown, error)
        self._queue: list[tuple[str, str, QSize]] = []          # (path, kind, target)
        self._worker: FnWorker | None = None
        self._job: tuple[str, str, QSize] | None = None
        self._holder: dict = {}                                 # the running job's thread ident (ffmpeg kill)
        self._shut = False
        self.jobs = 0                                           # decodes started (tests: preloading / caching)

    # ---- cache
    def lookup(self, path: str, target: QSize) -> tuple[bool, QImage | None, bool, str]:
        """``(hit, image, native, error)`` - a hit when the cached picture is good for ``target`` (decoded at
        its own size, or at least as big as ``target`` needs) or the file failed before."""
        e = self._cache.get(path)
        if e is None:
            return False, None, False, ""
        img, native, shown, err = e
        if img is None:
            return True, None, False, err
        if not native:
            need = fit_size(shown, target)
            if need.width() > img.width() + 2 or need.height() > img.height() + 2:
                return False, img, False, ""              # usable meanwhile, but a sharper one is due
        self._cache.move_to_end(path)
        return True, img, native, ""

    def cached(self, path: str) -> bool:
        return path in self._cache

    def shown_size(self, path: str) -> QSize:
        """The picture's own size as displayed (EXIF orientation applied) once it was decoded, else invalid."""
        e = self._cache.get(path)
        return QSize(e[2]) if e is not None else QSize()

    @property
    def busy(self) -> bool:
        return self._worker is not None or bool(self._queue)

    # ---- queue
    def request(self, path: str, kind: str, target: QSize, front: bool = False) -> None:
        if self._shut or not path:
            return
        hit, _img, _n, _e = self.lookup(path, target)
        if hit:
            return
        job = self._job
        if job is not None and job[0] == path and job[2].width() >= target.width() and \
                job[2].height() >= target.height():
            return                                        # on its way already
        for i, (p, _k, t) in enumerate(self._queue):
            if p == path:
                self._queue.pop(i)
                target = QSize(max(t.width(), target.width()), max(t.height(), target.height()))
                break
        item = (path, kind, QSize(target))
        if front:
            self._queue.insert(0, item)
        else:
            self._queue.append(item)
        self._start_next()

    def retain(self, paths: set[str]) -> None:
        """Forget queued jobs whose picture is no longer wanted (the running one finishes and is cached)."""
        self._queue = [j for j in self._queue if j[0] in paths]

    def _start_next(self) -> None:
        if self._shut or self._worker is not None or not self._queue:
            return
        path, kind, target = self._queue.pop(0)
        holder: dict = {}

        def run(stop):
            ident = threading.get_ident()
            holder["ident"] = ident
            thumbs.allow_ffmpeg(ident)                    # thread idents are reused: start without a stop mark
            if stop():
                return path, None, False, QSize(), "已取消"
            if kind == "video":
                long_side = min(VIDEO_FRAME_MAX, max(target.width(), target.height(), 64))
                # late-bound through viewer_media so a test can slow/replace the decode at its home
                img = viewer_media.video_poster(path, long_side)   # (ffmpeg is looked up here, off the GUI thread)
                if img is None:
                    return path, None, True, QSize(), "无法读取视频画面"
                return path, img, True, img.size(), ""
            img, native, shown, err = viewer_media.read_image_fit(path, target)
            return path, img, native, shown, err

        w = FnWorker(run)                                 # no Qt parent: see qthreads.release
        self._worker, self._job, self._holder = w, (path, kind, QSize(target)), holder
        w.done.connect(self._done)
        self.jobs += 1
        w.start()

    def _done(self, result, error) -> None:
        w, job = self._worker, self._job
        self._worker, self._job, self._holder = None, None, {}
        if w is not None:
            release(w)                                    # ``done`` is its last statement: deleted once finished
        if self._shut or job is None:
            return
        if result is not None:
            path, img, native, shown, err = result
        else:
            path, img, native, shown, err = job[0], None, False, QSize(), str(error or "无法读取")
        if err == "已取消":
            self._start_next()
            return
        self._cache[path] = (img, bool(native), QSize(shown), err)
        self._cache.move_to_end(path)
        while len(self._cache) > self.cache_max:
            self._cache.popitem(last=False)
        self.ready.emit(path)
        self._start_next()

    def wait_idle(self, timeout: float = 10.0) -> bool:
        """Process events until nothing is queued or running (tests)."""
        import time

        t0 = time.monotonic()
        while self.busy and time.monotonic() - t0 < timeout:
            QApplication.processEvents()
            time.sleep(0.005)
        return not self.busy

    def shutdown(self) -> None:
        """Drop the queue, cancel the running job (its ffmpeg is killed), release its thread.  Never blocks."""
        if self._shut:
            return
        self._shut = True
        self._queue = []
        w, holder = self._worker, self._holder
        self._worker, self._job, self._holder = None, None, {}
        if w is not None:
            w.cancel()
            disconnect_all(w.done)
            try:
                running = w.isRunning()
            except RuntimeError:
                running = False
            if running:
                thumbs.kill_ffmpeg(holder.get("ident"))
            release(w)
        self._cache.clear()