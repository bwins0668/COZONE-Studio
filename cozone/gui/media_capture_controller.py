"""Explicit, bounded media discovery outside the GUI thread.

One physical call may exist at a time. Cancelling a generation never pretends
that its thread or owned transport child has exited. Nothing here admits tasks
to a scheduler, uses a login profile, or downloads the discovered candidates.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import math
import re
import threading
import time

from PySide6.QtCore import QObject, Qt, QThread, QTimer, Signal, Slot

from ..core.media_discovery import DiscoveryResult, MediaCandidate, make_candidate, merge_candidates, redact_url
from .qthreads import FnWorker, disconnect_all, release

MAX_CANDIDATES = 512
MAX_BODY_BYTES = 4 * 1024 * 1024
MAX_WARNINGS = 16
_CONTAINMENT_FAILURES = []
_URL_TEXT = re.compile(r'''https?://[^\s<>"']+''', re.IGNORECASE)
_MANIFEST_MIMES = frozenset({'application/vnd.apple.mpegurl', 'application/x-mpegurl',
                            'audio/mpegurl', 'audio/x-mpegurl', 'application/dash+xml'})


def fetch_metadata(url, **kwargs):
    from ..core.media_transport import fetch_metadata as implementation
    return implementation(url, **kwargs)


def discover_document(body, page_url, content_type='', **kwargs):
    from ..core.media_document import discover_document as implementation
    return implementation(body, page_url, content_type, **kwargs)


def discover_manifest(body, manifest_url, content_type='', **kwargs):
    from ..core.media_manifest import discover_manifest as implementation
    return implementation(body, manifest_url, content_type, **kwargs)


def _safe_message(value):
    if not isinstance(value, str):
        return ''
    value = ''.join(c for c in value[:1024] if c in '\n\t' or ord(c) >= 32)
    return _URL_TEXT.sub(lambda match: redact_url(match.group(0)), value)[:240]


class _Stopped(Exception):
    pass


class _Expired(Exception):
    pass


class _StopToken:
    """Plain Python cancellation, accepted as either callable or Event-like."""

    def __init__(self):
        self._event = threading.Event()

    def __call__(self):
        return self._event.is_set()

    def is_set(self):
        return self._event.is_set()

    def set(self):
        self._event.set()


@dataclass(frozen=True)
class _Request:
    generation: int
    mode: str
    url: str
    referer: str
    deadline: float
    proxy: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class _Reply:
    generation: int
    result: DiscoveryResult | None = None
    error: str = ''
    cancelled: bool = False
    timed_out: bool = False
    cleanup_uncertain: bool = False


class _Lifetime:
    """Destruction cleanup must not capture or call a deleted controller."""

    def __init__(self):
        self.closed = False
        self.worker = None
        self.retired = []

    def cancel(self):
        if self.worker is not None:
            self.worker.stop_token.set()
            self.worker.cancel()

    def close(self):
        if self.closed:
            return
        self.closed = True
        worker, self.worker = self.worker, None
        if worker is not None:
            worker.stop_token.set()
            worker.cancel()
            disconnect_all(worker.done, worker.finished)
            self.retired.append(worker)
            release(worker)

    def active_count(self):
        count = 0
        for worker in [self.worker, *self.retired]:
            if worker is not None:
                try:
                    count += not worker.wait(0)
                except RuntimeError:
                    pass  # qthreads already deleted a physically finished object
        return count


def _destroy_lifetime(lifetime):
    return lambda *_unused: lifetime.close()


def _check(token, deadline):
    if token():
        raise _Stopped
    if time.monotonic() >= deadline:
        raise _Expired


def _is_manifest(url, content_type, body):
    hint = make_candidate(url, mime=content_type)
    if content_type in _MANIFEST_MIMES or (hint and hint.kind in ('hls', 'dash')):
        return True
    prefix = body[:4096].lstrip()
    return prefix.startswith(b'#EXTM3U') or re.search(br'<(?:[A-Za-z_][\w.-]*:)?MPD(?:\s|>)', prefix) is not None


def _run_request(request, token, fetcher, document_parser, manifest_parser, limit):
    """Only immutable request values and plain Python dependencies enter a thread."""
    try:
        _check(token, request.deadline)
        network_url = request.url.partition('#')[0]
        network_referer = request.referer.partition('#')[0]
        hint = make_candidate(network_url, evidence=('url-format',), source_url=request.referer)
        if request.mode == 'page' and hint and hint.kind not in ('unknown', 'hls', 'dash'):
            return _Reply(request.generation, DiscoveryResult((hint,),
                ('已按链接格式识别；尚未验证实际传输。',)))
        # Empty/default contexts preserve existing strict injected fetchers.
        # An explicit unsupported proxy must fail in transport, never fall back.
        request_options = dict(referer=network_referer, cancel=token,
                               timeout=max(.001, request.deadline - time.monotonic()), max_bytes=MAX_BODY_BYTES)
        if request.proxy:
            request_options['proxy'] = request.proxy
        response = fetcher(network_url, **request_options)
        _check(token, request.deadline)
        url, body = response.url, response.body
        mime = str(response.content_type).split(';', 1)[0].strip().lower()
        if make_candidate(url) is None or not 200 <= getattr(response, 'status', 200) < 300:
            raise ValueError('invalid transport response')
        if not isinstance(body, (str, bytes)):
            raise ValueError('invalid metadata body')
        body = body.encode('utf-8') if isinstance(body, str) else body
        if len(body) > MAX_BODY_BYTES:
            raise ValueError('metadata body exceeds budget')
        typed = make_candidate(url, mime=mime, source_url=request.referer,
                               evidence=('http-content-type',))
        if _is_manifest(url, mime, body):
            result = manifest_parser(body, url, mime, limit=limit)
        elif typed and typed.kind != 'unknown' and mime not in ('text/plain', 'text/markdown', 'text/csv'):
            # A transport may return an empty binary prefix deliberately. MIME is
            # an observation, never proof that the media itself was downloaded.
            result = DiscoveryResult((typed,), ('已识别响应媒体类型；尚未验证实际传输。',))
        else:
            result = document_parser(body, url, mime, limit=limit)
        _check(token, request.deadline)
        if not isinstance(result, DiscoveryResult):
            raise ValueError('parser must return DiscoveryResult')
        candidates = merge_candidates(result.candidates, limit=limit)
        warnings = tuple(dict.fromkeys(_safe_message(w) for w in result.warnings if _safe_message(w)))[:MAX_WARNINGS]
        return _Reply(request.generation, DiscoveryResult(candidates, warnings,
            result.truncated or len(result.candidates) > limit))
    except _Stopped:
        return _Reply(request.generation, cancelled=True)
    except _Expired:
        return _Reply(request.generation, error='页面分析超过时限，请稍后重试。', timed_out=True)
    except BaseException as exc:  # containment boundary; never expose signed URLs or headers
        name = type(exc).__name__.lower()
        if 'cancel' in name:
            return _Reply(request.generation, cancelled=True)
        uncertain = 'cleanup' in name or bool(getattr(exc, 'cleanup_uncertain', False))
        if uncertain:
            # This plain state survives cancelled generations and deleted Qt
            # receivers. Hold the transport's retained ownership, not its trace.
            _CONTAINMENT_FAILURES.append(exc.with_traceback(None))
        error = ('后台清理尚未确认，请关闭窗口并重启应用后重试。' if uncertain
                 else '页面分析失败；链接可能受限、格式不受支持，或暂时无法访问。')
        return _Reply(request.generation, error=error, cleanup_uncertain=uncertain)


class MediaCaptureController(QObject):
    candidates_changed = Signal(object)
    status_changed = Signal(str)
    busy_changed = Signal(bool)
    error = Signal(str)

    def __init__(self, parent=None, *, fetcher=None, document_parser=None, manifest_parser=None,
                 timeout=25, max_candidates=MAX_CANDIDATES, proxy=None):
        super().__init__(parent)
        if (isinstance(timeout, bool) or not isinstance(timeout, (float, int))
                or not math.isfinite(timeout) or not 0 < timeout <= 120):
            raise ValueError('timeout must be within (0, 120] seconds')
        if type(max_candidates) is not int or not 1 <= max_candidates <= MAX_CANDIDATES:
            raise ValueError('max_candidates must be within [1, 512]')
        if proxy is not None and (not isinstance(proxy, str) or len(proxy) > 8192 or '\x00' in proxy):
            raise ValueError('proxy must be a bounded URL string or None')
        self._life = _Lifetime()
        self._generation = 0
        self._pending = None
        self._candidates = ()
        self._warnings = ()
        self._truncated = False
        self._busy = False
        self._state = 'idle'
        self._url = ''
        self._accept_external = True
        self._containment_fault = bool(_CONTAINMENT_FAILURES)
        self._fault_notice_sent = False
        self._timeout, self._limit = float(timeout), max_candidates
        self._proxy = proxy or None  # Only caller-supplied context; no Settings/environment/profile reads.
        self._dependencies = (fetcher or fetch_metadata, document_parser or discover_document,
                              manifest_parser or discover_manifest)
        self._deadline_timer = QTimer(self)
        self._deadline_timer.setSingleShot(True)
        self._deadline_timer.setTimerType(Qt.PreciseTimer)
        self._deadline_timer.timeout.connect(self._timeout_current)
        self._retire_timer = QTimer(self)
        self._retire_timer.setSingleShot(True)
        self._retire_timer.timeout.connect(self._retire_current)
        self.destroyed.connect(_destroy_lifetime(self._life))

    @property
    def candidates(self):
        return self._candidates

    def probe_sizes(self, *, check=None):
        """Probe discovered candidates' size/duration/resolution and republish ranked (P5).

        Observation only; call off the GUI thread (bounded network per candidate). DRM/live
        flags are reinforced from the probe. Ranking weighs duration first, then size.
        """
        from ..core.media_sniff_probe import probe_candidates
        if self.closed or not self._candidates:
            return
        probed = probe_candidates(self._candidates, proxy=self._proxy, check=check)
        if self.closed:
            return
        self._candidates = probed
        self._publish(self._generation, candidates=True)

    def start_probe(self):
        """Probe candidate size/duration/resolution off the GUI thread, then republish ranked (P5).

        The worker only touches a frozen snapshot and returns ranked candidates; this thread applies
        them, so observation never races a new analysis generation.
        """
        if self.closed:
            return None
        self._ui_thread()
        if self._block_if_fault() or self._busy or self._life.worker is not None:
            return None
        if not self._candidates:
            self._publish(self._generation, error='尚未发现可探测的媒体候选。')
            return None
        from ..core.media_sniff_probe import probe_candidates
        self._generation += 1
        generation = self._generation
        snapshot, proxy = self._candidates, self._proxy
        self._busy, self._state, self._accept_external = True, 'probing', False
        token = _StopToken()

        def _probe(stop):
            def check():
                if stop():
                    raise _Stopped()
            return probe_candidates(snapshot, proxy=proxy, check=check)

        worker = FnWorker(_probe, abandon=False)
        worker.request = _Request(generation, 'probe', '', '', 0.0, proxy)
        worker.stop_token, worker.received = token, False
        self._life.worker = worker
        worker.done.connect(self._on_probe_done, Qt.QueuedConnection)
        worker.finished.connect(self._on_finished, Qt.QueuedConnection)
        self._publish(generation, busy=True, status='正在探测候选的大小、时长与分辨率…')
        worker.start()
        return generation

    @Slot(object, object)
    def _on_probe_done(self, probed, error):
        worker = self.sender()
        if self.closed or worker is not self._life.worker:
            return
        worker.received = True
        if self._block_if_fault():
            return
        generation = worker.request.generation
        if not self._current(generation):
            return
        if worker.stop_token.is_set():
            self._state = 'cancelled'
            self._publish(generation, busy=True, status='已取消探测；已观察到的结果仍保留。')
            return
        if error or not isinstance(probed, tuple):
            self._state = 'fault'
            self._publish(generation, busy=True, error='媒体探测未返回有效结果。')
            return
        self._candidates = probed
        self._state = 'finished'
        self._publish(generation, candidates=True, busy=True,
                      status=f'已探测 {len(probed)} 个候选；按正片优先排序，预览片段可在筛选中区分。')

    @property
    def generation(self):
        return self._generation

    @property
    def busy(self):
        return self._busy and not self.closed

    @property
    def warnings(self):
        return self._warnings

    @property
    def truncated(self):
        return self._truncated

    @property
    def closed(self):
        return self._life.closed

    @property
    def state(self):
        return 'closed' if self.closed else self._state

    @property
    def url(self):
        return self._url

    @property
    def physical_active(self):
        """Actual QThreads still running; cleanup_confirmed also checks children."""
        return self._life.active_count()

    @property
    def cleanup_confirmed(self):
        return self.physical_active == 0 and not (self._containment_fault or _CONTAINMENT_FAILURES)

    def _current(self, generation):
        return not self.closed and self._generation == generation

    def _ui_thread(self):
        if QThread.currentThread() != self.thread():
            raise RuntimeError('MediaCaptureController methods must run on its Qt thread')

    def _publish(self, generation, *, candidates=False, busy=False, status='', error=''):
        for signal, value, enabled in ((self.candidates_changed, self._candidates, candidates),
            (self.status_changed, status, bool(status)), (self.error, error, bool(error)),
            (self.busy_changed, self.busy, busy)):
            if not self._current(generation):
                return
            if enabled:
                signal.emit(value)

    def _validate_url(self, url):
        if not isinstance(url, str) or make_candidate(url.strip()) is None:
            self._publish(self._generation, error='请输入不含账号凭据的完整 HTTP(S) 页面链接。')
            return None
        return url.strip()

    def _block_if_fault(self):
        if not (self._containment_fault or _CONTAINMENT_FAILURES):
            return False
        self._containment_fault = True
        if not self.closed and not self._fault_notice_sent:
            self._fault_notice_sent = True
            self._generation += 1
            self._pending, self._accept_external, self._busy = None, False, False
            self._state = 'fault'
            self._deadline_timer.stop()
            self._life.cancel()
            message = '后台清理尚未确认，请关闭窗口并重启应用后重试。'
            self._publish(self._generation, busy=True, status=message, error=message)
        return True

    def _begin(self, url, *, busy):
        self._generation += 1
        self._pending = None
        self._life.cancel()
        self._deadline_timer.stop()
        self._url, self._candidates, self._warnings = url, (), ()
        self._truncated, self._busy, self._accept_external = False, busy, True
        self._state = 'analyzing' if busy else 'observing'
        return self._generation

    def reset(self, url=''):
        """Begin a browser-only observation generation without a metadata request."""
        if self.closed:
            return None
        self._ui_thread()
        if self._block_if_fault():
            return None
        if url:
            url = self._validate_url(url)
            if url is None:
                return None
        generation = self._begin(url, busy=False)
        self._publish(generation, candidates=True, busy=True, status='等待当前页面的媒体观察结果。')
        return generation

    def start(self, url):
        if self.closed:
            return None
        self._ui_thread()
        if self._block_if_fault():
            return None
        url = self._validate_url(url)
        if url is None:
            return None
        generation = self._begin(url, busy=True)
        self._pending = _Request(generation, 'page', url, '', time.monotonic() + self._timeout, self._proxy)
        self._deadline_timer.start(max(1, math.ceil(self._timeout * 1000)))
        self._publish(generation, candidates=True, busy=True, status='正在后台分析页面与媒体线索…')
        if self._current(generation):
            self._pump()
        return generation

    def expand(self, candidate):
        if self.closed:
            return None
        self._ui_thread()
        if self._block_if_fault():
            return None
        current = next((c for c in self._candidates if c == candidate), None)
        if current is None or current.kind not in ('hls', 'dash') or current.redacted:
            self._publish(self._generation, error='请选择当前结果中的原始 HLS/DASH 清单。')
            return None
        self._generation += 1
        generation = self._generation
        self._life.cancel()
        self._pending = _Request(generation, 'manifest', current.url, current.source_url,
                                 time.monotonic() + self._timeout, self._proxy)
        self._busy, self._state, self._accept_external = True, 'expanding', True
        self._deadline_timer.start(max(1, math.ceil(self._timeout * 1000)))
        self._publish(generation, busy=True, status='正在读取所选清单的轨道与格式信息…')
        if self._current(generation):
            self._pump()
        return generation

    def add_candidates(self, candidates, *, generation=None):
        if self.closed or not self._accept_external:
            return False
        self._ui_thread()
        if self._block_if_fault():
            return False
        if generation is not None and generation != self._generation:
            return False
        if not isinstance(candidates, (tuple, list)) or len(candidates) > MAX_CANDIDATES or any(
                not isinstance(c, MediaCandidate) for c in candidates):
            self._publish(self._generation, error='媒体观察批次无效或超过数量上限，已忽略。')
            return False
        before = self._candidates
        self._truncated |= len({c.key for c in (*before, *candidates)}) > self._limit
        self._candidates = merge_candidates((*before, *candidates), limit=self._limit)
        if self._candidates != before:
            self._publish(self._generation, candidates=True,
                          status=f'已观察到 {len(self._candidates)} 个媒体候选；请确认类型与可用状态。')
        return True

    def _pump(self):
        if (self.closed or self._block_if_fault()
                or self._life.worker is not None or self._pending is None):
            return
        request, self._pending = self._pending, None
        token = _StopToken()
        dependencies, limit = self._dependencies, self._limit
        worker = FnWorker(lambda _stop: _run_request(request, token, *dependencies, limit), abandon=False)
        worker.request, worker.stop_token, worker.received = request, token, False
        self._life.worker = worker
        worker.done.connect(self._on_done, Qt.QueuedConnection)
        worker.finished.connect(self._on_finished, Qt.QueuedConnection)
        worker.start()

    @Slot(object, object)
    def _on_done(self, reply, error):
        worker = self.sender()
        if self.closed or worker is not self._life.worker:
            return
        worker.received = True
        request = worker.request
        if self._block_if_fault():
            return
        if not self._current(request.generation) or worker.stop_token():
            return
        if error or not isinstance(reply, _Reply) or reply.generation != request.generation:
            reply = _Reply(request.generation, error='媒体后台分析未返回有效结果。')
        self._deadline_timer.stop()
        self._state = 'cancelled' if reply.cancelled else 'fault' if reply.error else 'finished'
        self._containment_fault |= reply.cleanup_uncertain
        if reply.result is not None:
            incoming = reply.result.candidates
            self._truncated |= (reply.result.truncated
                                or len({c.key for c in (*self._candidates, *incoming)}) > self._limit)
            self._candidates = merge_candidates((*self._candidates, *incoming), limit=self._limit)
            self._warnings = tuple(dict.fromkeys((*self._warnings, *reply.result.warnings)))[:MAX_WARNINGS]
        status = reply.error or ('已取消页面分析。' if reply.cancelled else
            f'已发现 {len(self._candidates)} 个候选；观察结果不代表实际下载已验证。')
        if not reply.error and not reply.cancelled and not self._candidates:
            status = '未发现媒体；可尝试浏览器嗅探并播放可公开访问的内容。'
        self._publish(request.generation, candidates=reply.result is not None, status=status, error=reply.error)

    @Slot()
    def _on_finished(self):
        if not self.closed and self.sender() is self._life.worker:
            self._retire_current()

    def _retire_current(self):
        worker = self._life.worker
        if self.closed or worker is None:
            return
        self._block_if_fault()
        if self.closed:
            return
        if not worker.wait(0):
            self._retire_timer.start(10)
            return
        self._life.worker = None
        disconnect_all(worker.done, worker.finished)
        release(worker)
        generation = self._generation
        if not worker.received and self._current(worker.request.generation):
            self._deadline_timer.stop()
            self._state = 'fault'
            self._publish(self._generation, error='媒体后台线程未正常交付结果。')
        if not self._current(generation) or self._life.worker is not None:
            return
        if self._pending is not None and not self._containment_fault:
            self._pump()
        elif self._busy:
            self._busy = False
            self._publish(self._generation, busy=True)

    def cancel(self):
        if self.closed:
            return
        self._ui_thread()
        self._generation += 1
        self._pending, self._accept_external, self._busy = None, False, False
        self._state = 'cancelled'
        self._deadline_timer.stop()
        self._life.cancel()
        self._publish(self._generation, busy=True, status='已取消；已观察到的结果仍保留。')

    @Slot()
    def _timeout_current(self):
        if self.closed or not self._busy:
            return
        self._generation += 1
        self._pending, self._accept_external, self._busy = None, False, False
        self._state = 'timeout'
        self._life.cancel()
        self._publish(self._generation, busy=True, status='页面分析超过时限。',
                      error='页面分析超过时限，后台取消正在收尾。')

    def close(self):
        if not self.closed:
            self._ui_thread()
            self._generation += 1
            self._pending, self._accept_external, self._busy = None, False, False
            self._deadline_timer.stop()
            self._retire_timer.stop()
            self._life.close()
        return self.cleanup_confirmed

    def shutdown(self, timeout_ms=3000):
        """Only explicit application exit may wait for actual owned call cleanup."""
        self.close()
        end = time.monotonic() + max(0, min(8000, int(timeout_ms))) / 1000
        for worker in self._life.retired:
            try:
                worker.wait(max(0, int((end - time.monotonic()) * 1000)))
            except RuntimeError:
                pass
        return self.cleanup_confirmed


__all__ = ['MediaCaptureController', 'MAX_CANDIDATES', 'MAX_BODY_BYTES']
