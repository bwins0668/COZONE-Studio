"""One shared media wallet in a worker with a finite coordinator allocation."""

from __future__ import annotations

from contextlib import contextmanager
import threading
import time

from ..core.bandwidth_budget import read_worker_lease
from ..core.errors import UnsupportedError

_ACTIVE = None


def active_budget():
    return _ACTIVE


def effective_bytes(spec, lease):
    if lease is None:
        return None
    user = (
        (spec.options.bt or {}).get("down_kb", 0)
        if spec.platform == "bt"
        else getattr(spec.options, "speed_limit_kb", 0)
    )
    try:
        user_bps = max(0, int(float(user) * 1024))
    except (ValueError, TypeError, OverflowError):
        user_bps = 0
    return min(lease.share_bps, user_bps) if user_bps else lease.share_bps


class MediaBudget:
    """FIFO virtual-time debt; one shared wallet across files/SDK/native streams.

    Up to one second of idle credit. Network/OS buffers are not wire-level QoS.
    A canceled ticket may leave conservative debt; it never grants extra bytes.
    """

    def __init__(self, rate, em, *, clock=time.monotonic, sleeper=time.sleep):
        if type(rate) is not int or rate <= 0:
            raise ValueError("finite_rate")
        self.rate = rate
        self.active = True
        self.quantum = max(1, min(256 * 1024, rate // 64))
        self.em, self.clock, self.sleep = em, clock, sleeper
        self._lock = threading.Lock()
        self._next = clock()
        self._waiters = {}
        self._last_report = 0.0
        self._reported = False
        self._last_bt_probe = float("-inf")

    def _report(self, force=False):
        now = self.clock()
        with self._lock:
            remaining = max(0.0, max(self._waiters.values(), default=now) - now)
            waiting = bool(self._waiters) and remaining >= 0.5
            if not force and now - self._last_report < 1.0:
                return
            if not waiting and not self._reported and not force:
                return
            self._last_report, self._reported = now, waiting
        self.em._send(
            dict(t="bandwidth_wait", waiting=waiting, rate_bps=self.rate, wait_s=round(min(3600.0, remaining), 3))
        )

    def throttle(self, size):
        if size <= 0:
            return
        ticket = object()
        with self._lock:
            now = self.clock()
            self._next = max(self._next, now - 1.0) + size / self.rate
            end = self._next
            self._waiters[ticket] = end
        try:
            while True:
                self.em.control.check()
                remaining = end - self.clock()
                if remaining <= 0:
                    break
                self._report()
                self.sleep(min(0.1, remaining))
        finally:
            with self._lock:
                self._waiters.pop(ticket, None)
            self._report()

    def chunks(self, content):
        for block in content:
            for offset in range(0, len(block), self.quantum):
                piece = block[offset : offset + self.quantum]
                self.throttle(len(piece))
                yield piece

    def observe_bt(self, handle, lt, state):
        # Actual libtorrent read quota state, never guessed from slow/zero transfer speed.
        now = self.clock()
        with self._lock:
            if now - self._last_bt_probe < 1.0:
                return
            self._last_bt_probe = now
        try:
            waiting = state in ("downloading", "stalled") and any(
                int(peer.read_state) & int(lt.peer_info.bw_limit) for peer in handle.get_peer_info()
            )
        except Exception:
            return  # unavailable observation is not proof of bandwidth waiting or platform throttle
        with self._lock:
            changed = waiting != self._reported
            if not changed and now - self._last_report < 1.0:
                return
            if not waiting and not self._reported:
                return
            self._last_report, self._reported = now, waiting
        self.em._send(dict(t="bandwidth_wait", waiting=bool(waiting), rate_bps=self.rate, wait_s=0.0))

    def close(self):
        with self._lock:
            self._waiters.clear()
        self._report(force=True)


@contextmanager
def worker_media_budget(spec, em):
    global _ACTIVE
    try:
        lease = read_worker_lease()
    except (ValueError, TypeError) as error:
        raise UnsupportedError("本机带宽预算无效，未启动下载；请刷新队列设置后重试") from error
    if lease is None:
        yield None
        return
    if _ACTIVE is not None:
        raise UnsupportedError("同一下载进程不能混用多个带宽预算")
    budget = MediaBudget(effective_bytes(spec, lease), em)
    _ACTIVE = budget
    try:
        yield budget
    finally:
        try:
            budget.close()
        finally:
            _ACTIVE = None


@contextmanager
def sdk_media_budget(*, enabled=True):
    """Only installed while a finite worker runs. Restore every SDK hook."""
    budget = active_budget()
    if budget is None or not enabled:
        yield
        return
    undo = []

    def replace(obj, name, fn):
        old = getattr(obj, name)
        undo.append((obj, name, name in vars(obj), old))
        setattr(obj, name, fn)
        return old

    try:
        from gallery_dl.downloader.http import HttpDownloader
        from gallery_dl.job import DownloadJob
        from yt_dlp import YoutubeDL
        from yt_dlp.downloader.common import FileDownloader
        from yt_dlp.downloader.http import HttpFD
        from yt_dlp.downloader.fragment import HttpQuietDownloader
        from yt_dlp.downloader.hls import HlsFD
        from yt_dlp.downloader.dash import DashSegmentsFD
        from yt_dlp.downloader.ism import IsmFD
        from yt_dlp.downloader.external import ExternalFD

        original_http_init = HttpDownloader.__init__

        def http_init(self, *args, **kwargs):
            original_http_init(self, *args, **kwargs)
            self.chunk_size = min(self.chunk_size, budget.quantum)
            self.rate = None  # shared wallet includes the user's old per-task cap

        replace(HttpDownloader, "__init__", http_init)
        for name in ("receive", "_receive_rate"):
            original = getattr(HttpDownloader, name)

            def receive(self, fp, content, *args, _original=original, **kwargs):
                return _original(self, fp, budget.chunks(content), *args, **kwargs)

            replace(HttpDownloader, name, receive)
        get_downloader = DownloadJob.get_downloader

        def guarded_downloader(self, scheme):
            instance = get_downloader(self, scheme)
            if instance is not None and getattr(instance, "scheme", "") not in ("http", "https", "ytdl"):
                raise UnsupportedError("总媒体预算不能控制此下载方式；关闭预算后可重试，未启动外部传输")
            return instance

        replace(DownloadJob, "get_downloader", guarded_downloader)

        init = HttpFD.__init__

        def fd_init(self, *args, **kwargs):
            init(self, *args, **kwargs)
            self.params = dict(self.params, ratelimit=None, buffersize=budget.quantum, noresizebuffer=True)

        replace(HttpFD, "__init__", fd_init)
        active_reads = threading.local()
        original_real_download = HttpFD.real_download
        original_urlopen = YoutubeDL.urlopen

        class BudgetResponse:
            def __init__(self, response):
                self._response = response

            def __getattr__(self, name):
                return getattr(self._response, name)

            def read(self, *args, **kwargs):
                data = self._response.read(*args, **kwargs)
                budget.throttle(len(data))
                return data

        def native_http(self, *args, **kwargs):
            depth = getattr(active_reads, "depth", 0)
            active_reads.depth = depth + 1
            try:
                return original_real_download(self, *args, **kwargs)
            finally:
                if depth:
                    active_reads.depth = depth
                else:
                    del active_reads.depth

        def native_response(self, *args, **kwargs):
            response = original_urlopen(self, *args, **kwargs)
            # HttpFD retries/resume and fragment callers pay actual new read bytes.
            # The one downloader instance can be shared: no per-instance cumulative ledger exists.
            return BudgetResponse(response) if getattr(active_reads, "depth", 0) else response

        replace(HttpFD, "real_download", native_http)
        replace(YoutubeDL, "urlopen", native_response)
        download = FileDownloader.download
        # The native fragment worker is an exact SDK-owned HttpFD subclass.
        # A name match or an arbitrary subclass cannot establish a controlled path.
        allowed = {cls: cls.real_download for cls in (HttpFD, HttpQuietDownloader, HlsFD, DashSegmentsFD, IsmFD)}

        def guarded_download(self, *args, **kwargs):
            expected = allowed.get(type(self))
            if expected is None or getattr(self.real_download, "__func__", None) is not expected:
                raise UnsupportedError("总媒体预算不支持此外部网络下载方式；关闭预算后可重试")
            return download(self, *args, **kwargs)

        replace(FileDownloader, "download", guarded_download)

        def refuse_external(self, *args, **kwargs):
            raise UnsupportedError("总媒体预算不支持外部网络下载；未启动传输，关闭预算后可重试")

        # HLS and DASH fallback call real_download directly, bypassing download.
        replace(ExternalFD, "real_download", refuse_external)
    except (AttributeError, ImportError) as error:
        for obj, name, owned, original in reversed(undo):
            if owned:
                setattr(obj, name, original)
            else:
                delattr(obj, name)
        raise UnsupportedError("当前下载内核缺少受控带宽接口；未使用不受控回退，请检查内核或关闭预算") from error
    except BaseException:
        for obj, name, owned, original in reversed(undo):
            if owned:
                setattr(obj, name, original)
            else:
                delattr(obj, name)
        raise
    try:
        yield
    finally:
        for obj, name, owned, original in reversed(undo):
            if owned:
                setattr(obj, name, original)
            else:
                delattr(obj, name)
