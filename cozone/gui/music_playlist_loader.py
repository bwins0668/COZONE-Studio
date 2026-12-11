"""在后台线程里解析 QQ音乐 / 网易云 歌单或专辑，界面只收结果。"""
from __future__ import annotations

from collections import deque

from PySide6.QtCore import QObject, Qt, SIGNAL, Signal

from ..core.music_playback import resolve_download_option
from ..core.music_playlists import fetch_playlist
from ..core.qing_gateway import shared_gateway
from .qthreads import FnWorker, disconnect_all, release


class PlaylistLoader(QObject):
    """一次只解析一个链接；新请求取消旧请求。"""

    loaded = Signal(int, object)
    failed = Signal(int, str)

    def __init__(self, *, proxy=None, parent=None, fetcher=None):
        super().__init__(parent)
        self._proxy = proxy if isinstance(proxy, str) and proxy.strip() else None
        self._fetcher = fetcher or fetch_playlist
        self._request = 0
        self._worker = None
        self._closed = False

    def set_proxy(self, proxy):
        """Update proxy used for playlist lookups after network settings change."""
        if self._closed:
            return
        normalized = proxy if isinstance(proxy, str) and proxy.strip() else None
        if normalized == self._proxy:
            return
        if self._worker is not None:
            self.cancel()
        self._proxy = normalized

    def load(self, text, *, timeout=25):
        if self._closed:
            raise RuntimeError('playlist loader is closed')
        self._cancel()
        self._request += 1
        request = self._request
        fetcher, proxy = self._fetcher, self._proxy

        def job(stop):
            return fetcher(text, proxy=proxy, timeout=timeout, cancel=stop)

        worker = self._worker = FnWorker(job, abandon=True)
        QObject.connect(
            worker,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda result, error, request=request: self._done(request, result, error),
            Qt.QueuedConnection,
        )
        worker.start()
        return request

    def _done(self, request, result, error):
        if self._closed or request != self._request:
            return
        worker, self._worker = self._worker, None
        if worker is not None:
            # done 发出于 run() 末尾，QThread 可能还没结束：交给 release 而不是丢引用。
            disconnect_all(worker.done, worker.finished)
            release(worker)
        if error is not None:
            self.failed.emit(request, _short_error(error))
            return
        if result is None or not getattr(result, 'tracks', None):
            self.failed.emit(request, '歌单/专辑里没有可解析的歌曲')
            return
        self.loaded.emit(request, result)

    def cancel(self):
        self._request += 1
        self._cancel()

    def _cancel(self):
        worker, self._worker = self._worker, None
        if worker is None:
            return
        disconnect_all(worker.done, worker.finished)
        try:
            worker.cancel()
        except RuntimeError:
            pass
        release(worker)

    def close(self):
        if self._closed:
            return
        self._closed = True
        self.cancel()


def _short_error(text):
    message = str(text or '').strip()
    for prefix in ('PlaylistCancelled: ', 'PlaylistError: ', 'PlaybackError: ', 'ValueError: ', 'OSError: '):
        if message.startswith(prefix):
            message = message[len(prefix):]
            break
    return message[:200] or '无法解析这个歌单/专辑'


class BatchDownloadResolver(QObject):
    """批量下载：逐首向匿名网关要一个直链，最多两首并行。"""

    resolved = Signal(object, object)      # CatalogItem, DownloadOption
    failed = Signal(object, str)           # CatalogItem, reason
    progress = Signal(int, int)            # done, total
    finished = Signal(int, int)            # ok, failed

    def __init__(self, *, proxy=None, parent=None, gateway_factory=None, max_workers=2):
        super().__init__(parent)
        self._proxy = proxy if isinstance(proxy, str) and proxy.strip() else None
        self._gateway_factory = gateway_factory or shared_gateway
        self._gateway = None
        self._preference = 'lossless'
        self._max = max(1, min(int(max_workers), 3))
        self._active = {}
        self._queue = deque()
        self._buffer = {}
        self._emitted = 0
        self._ok = self._failed = 0
        self._generation = 0
        self._closed = False

    @property
    def active(self):
        return bool(self._active or self._queue)

    @property
    def _total(self):
        return self._emitted + len(self._buffer) + len(self._active) + len(self._queue)

    def set_proxy(self, proxy):
        """Update proxy used by future batch downloads after settings change."""
        if self._closed:
            return
        self.cancel()
        self._proxy = proxy if isinstance(proxy, str) and proxy.strip() else None
        self._gateway = None

    def start(self, items, *, preference='lossless'):
        if self._closed:
            raise RuntimeError('batch resolver is closed')
        self.cancel()
        self._generation += 1
        self._queue = deque(enumerate(items))
        self._buffer.clear()
        self._emitted = self._ok = self._failed = 0
        self._preference = preference
        self._gateway = self._gateway_factory(self._proxy)
        if not self._queue:
            self.finished.emit(0, 0)
            return
        self._start_more()

    def _start_more(self):
        generation = self._generation
        while self._queue and len(self._active) < self._max and not self._closed:
            index, item = self._queue.popleft()
            gateway, preference = self._gateway, self._preference
            worker = FnWorker(
                lambda stop, item=item, gateway=gateway, preference=preference:
                resolve_download_option(item, preference, gateway, stop=stop, timeout=12),
                abandon=True)
            key = (generation, id(worker))
            self._active[key] = (worker, item, index)
            QObject.connect(
                worker,
                SIGNAL("done(PyObject,PyObject)"),
                self,
                lambda result, error, key=key: self._worker_done(key, result, error),
                Qt.QueuedConnection,
            )
            worker.start()

    def _worker_done(self, key, result, error):
        record = self._active.pop(key, None)
        if record is None or self._closed or key[0] != self._generation:
            return
        worker, item, index = record
        # 与 cancel() 同一套生命周期契约：先断开信号，再 release（运行中则进 orphan）。
        disconnect_all(worker.done, worker.finished)
        release(worker)
        self._buffer[index] = (item, result, error)
        self._drain()

    def _drain(self):
        """按选择顺序发结果；两个并行线程完成次序不同也不会打乱队列。"""
        while self._emitted in self._buffer:
            item, result, error = self._buffer.pop(self._emitted)
            if error is not None or result is None:
                self._failed += 1
                self.failed.emit(item, _short_error(error or '网关没有返回可下载的完整文件'))
            else:
                self._ok += 1
                self.resolved.emit(item, result)
            self._emitted += 1
            self.progress.emit(self._emitted, self._total)
        if not self._queue and not self._active and not self._buffer:
            self.finished.emit(self._ok, self._failed)
        else:
            self._start_more()

    def cancel(self):
        self._generation += 1
        for worker, _item, _index in tuple(self._active.values()):
            disconnect_all(worker.done, worker.finished)
            try:
                worker.cancel()
            except RuntimeError:
                pass
            release(worker)
        self._active.clear()
        self._queue.clear()
        self._buffer.clear()

    def close(self):
        if self._closed:
            return
        self._closed = True
        self.cancel()


__all__ = ['BatchDownloadResolver', 'PlaylistLoader']
