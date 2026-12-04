"""Explicit music/book lookups with bounded physical QThread ownership.

Replacing an operation cancels its plain stop tokens and keeps only the latest
pending operation. Its providers do not start until the old physical calls have
ended. No abandoned daemon call or per-provider unbounded thread pool is used.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field, replace
from functools import partial
from itertools import islice
import math
import re
import threading
import time

import shiboken6
from PySide6.QtCore import QObject, QThread, QTimer, Qt, Signal, Slot

from ..core.aggregation_models import CatalogItem, DownloadOption, ProviderInfo, SearchPage
from ..core.media_discovery import redact_url
from ..core.media_transport import MediaTransportError
from ..core.music_providers import MusicProviderError
from .qthreads import FnWorker, disconnect_all, release

MAX_PROVIDERS = 64
MAX_WORKERS = 4
MAX_OPTIONS = 128
REAP_INTERVAL_MS = 10
MAX_CONFIG_WARNINGS = 8
_SAFE_CONFIG_MESSAGES = frozenset((
    '来源标识与适配器不兼容，请使用小写字母开头的标识重新接入。',
    '来源配置与适配器不兼容，已停用；请检查接口、联系地址或搜索模板。',
    '青听线路仅提供配置。可接入解析服务或选用可下载的来源。',
    '该青听线路需要原应用内置签名，本版暂未接通；可用小云源、小Q源、小狗源、小窝源。',
    '哔哩哔哩线路由内置「哔哩哔哩音乐音轨」来源提供，无需重复启用。',
    '来源初始化失败，已跳过；请修改配置或恢复此来源。',
    '旧版来源适配器已移除，记录保留为停用；可删除或忽略。',
))
_CONTAINMENT_FAILURES = []  # Retain uncertain transport ownership without its traceback or GUI receivers.
_URL_IN_TEXT = re.compile(r"""https?://[^\s<>"']+""", re.IGNORECASE)


class _Stopped(Exception):
    pass


def _validated_proxy(proxy):
    if proxy is not None and (not isinstance(proxy, str) or len(proxy) > 8192
                              or any(ord(c) < 32 for c in proxy)):
        raise ValueError('proxy must be a bounded URL string or None')
    return proxy


def _configuration_warnings(registry, kind):
    """Read the registry's pure diagnostics after provider construction.

    Old/injected registries without this optional API remain supported. Never
    surface exception text or credentials from a malformed diagnostic producer.
    """
    fallback = '部分来源配置无法启用，已跳过；请在来源配置中修正。'
    try:
        getter = getattr(registry, 'diagnostics', None)
        if getter is None:
            return ()
        values = getter()
    except Exception:
        return (fallback,)
    if not isinstance(values, (tuple, list)):
        return (fallback,)
    result = []
    for row in islice(values, MAX_CONFIG_WARNINGS):
        if type(row) is not dict:
            message = fallback
        elif row.get('kind') != kind:
            continue
        else:
            message = row.get('message')
            if (row.get('stage') not in ('configuration', 'construction') or not isinstance(message, str)
                    or len(message) > 400 or message not in _SAFE_CONFIG_MESSAGES):
                message = fallback
        if message not in result:
            result.append(message)
    if len(values) > MAX_CONFIG_WARNINGS:
        result.append('另有来源配置提示，请在来源配置中查看。')
    return tuple(result)


def _configuration_message(prefix, warnings):
    return (prefix + (' ' + '；'.join(warnings) if warnings else ''))[:1200]


class _StopToken:
    """A provider sees only this plain cancellation/deadline object."""

    def __init__(self, deadline):
        self.deadline = deadline
        self._event = threading.Event()

    def __call__(self):
        return self._event.is_set() or time.monotonic() >= self.deadline

    def is_set(self):
        return self()

    def set(self):
        self._event.set()


@dataclass(frozen=True)
class _Call:
    request_id: int
    provider_id: str
    provider: object = field(repr=False)
    kind: str = ''
    operation: str = ''
    query: str = ''
    cursor: str = ''
    item: CatalogItem | None = None
    limit: int = 25
    proxy: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class _Reply:
    result: object = None
    failed: bool = False
    cancelled: bool = False
    expired: bool = False
    cleanup_uncertain: bool = False
    reason: str = ''


def _safe_reason(error):
    """A short user-facing category without URLs, headers or payload text.

    Only adapters' own bounded, user-facing error types contribute their text;
    arbitrary exception messages stay behind the type name.
    """
    if not isinstance(error, (MusicProviderError, MediaTransportError)):
        return type(error).__name__
    try:
        text = ' '.join(str(error).split())[:160]
    except (TypeError, ValueError, UnicodeError):
        return type(error).__name__
    if text:
        text = _URL_IN_TEXT.sub(lambda match: redact_url(match.group(0)), text)
    return text or type(error).__name__


@dataclass
class _State:
    call: _Call
    token: _StopToken
    reply: _Reply | None = None


@dataclass
class _Running:
    worker: FnWorker
    state: _State
    finished_signal: bool = False


@dataclass
class _Batch:
    request_id: int
    operation: str
    calls: deque
    order: tuple[str, ...]
    deadline: float
    item_key: str = ''
    configuration_warnings: tuple[str, ...] = ()
    results: dict = field(default_factory=dict)
    errors: list = field(default_factory=list)
    reasons: list = field(default_factory=list)
    timed_out: bool = False


def _alive(worker):
    try:
        return not worker.wait(0)
    except RuntimeError:
        return False


class _Lifetime:
    """The destroyed handler never captures or calls the deleted controller."""

    def __init__(self):
        self.closed = False
        self.active = {}
        self.retired = []
        self.containment_fault = bool(_CONTAINMENT_FAILURES)

    def cancel(self):
        for record in self.active.values():
            record.state.token.set()
            record.worker.cancel()

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.cancel()
        records, self.active = tuple(self.active.values()), {}
        for record in records:
            disconnect_all(record.worker.done, record.worker.finished)
            self.retired.append(record)
            release(record.worker)

    def active_count(self):
        return sum(_alive(row.worker) for row in (*self.active.values(), *self.retired))


def _destroy_lifetime(lifetime):
    return lambda *_unused: lifetime.close()


def _search_reply(value, call):
    if type(value) is not SearchPage or value.provider_id != call.provider_id:
        raise ValueError('source returned an invalid search page')
    for item in value.items:
        if (type(item) is not CatalogItem or item.kind != call.kind
                or item.provider_id != call.provider_id):
            raise ValueError('source returned a foreign search item')
    if len(value.items) > call.limit:
        raise ValueError('source exceeded the requested result limit')
    # Roundtrip reapplies the shared bounded DTO contract before queued delivery.
    return SearchPage.from_dict(value.to_dict())


def _detail_reply(value, call):
    if not isinstance(value, tuple) or len(value) > MAX_OPTIONS:
        raise ValueError('source returned an invalid format list')
    options = []
    seen = set()
    for option in value:
        if (type(option) is not DownloadOption or option.provider_id != call.provider_id
                or option.item_id != call.item.item_id):
            raise ValueError('source returned a foreign download option')
        if option.option_id in seen:
            raise ValueError('source returned duplicate format identities')
        seen.add(option.option_id)
        options.append(DownloadOption.from_dict(option.to_dict()))
    return tuple(options)


def _execute(state, thread_stop):
    """No Qt receiver, settings, mutable registry or GUI state enters a call."""
    token, call = state.token, state.call

    def stopped():
        return token() or thread_stop() or bool(_CONTAINMENT_FAILURES)

    try:
        if stopped():
            raise _Stopped
        kwargs = dict(cancel=stopped, timeout=max(.001, token.deadline - time.monotonic()), proxy=call.proxy)
        if call.operation == 'search':
            result = call.provider.search(call.query, cursor=call.cursor, limit=call.limit, **kwargs)
            result = _search_reply(result, call)
        else:
            result = call.provider.detail(call.item, **kwargs)
            result = _detail_reply(result, call)
        if stopped():
            raise _Stopped
        state.reply = _Reply(result=result)
    except _Stopped:
        state.reply = _Reply(cancelled=True, expired=time.monotonic() >= token.deadline,
                             cleanup_uncertain=bool(_CONTAINMENT_FAILURES))
    except BaseException as error:  # provider containment: never expose a URL, header or exception payload
        uncertain = 'cleanup' in type(error).__name__.lower() or bool(getattr(error, 'cleanup_uncertain', False))
        if uncertain:
            _CONTAINMENT_FAILURES.append(error.with_traceback(None))
        state.reply = _Reply(failed=True, cancelled=stopped(), expired=time.monotonic() >= token.deadline,
                             cleanup_uncertain=uncertain, reason=_safe_reason(error))


class AggregationController(QObject):
    search_finished = Signal(int, object)
    detail_finished = Signal(int, object, object)
    failed = Signal(int, str)
    warning = Signal(int, str)
    busy_changed = Signal(bool)

    def __init__(self, kind, *, registry=None, proxy=None, parent=None, timeout=25, max_workers=4, limit=25):
        super().__init__(parent)
        if kind not in ('music', 'ebooks'):
            raise ValueError('kind must be music or ebooks')
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout) or not 0 < timeout <= 120):
            raise ValueError('timeout must be within (0, 120] seconds')
        if type(max_workers) is not int or not 1 <= max_workers <= MAX_WORKERS:
            raise ValueError('max_workers must be within [1, 4]')
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError('limit must be within [1, 50]')
        proxy = _validated_proxy(proxy)
        if registry is None:
            from ..core.aggregation_sources import SourceRegistry
            registry = SourceRegistry(kind)
        self.kind, self._registry = kind, registry
        self._proxy, self._timeout = proxy, float(timeout)
        self._max_workers, self._limit = max_workers, limit
        self._life = _Lifetime()
        self._generation = self._job_id = 0
        self._pending = None
        self._busy = False
        self._state = 'idle'
        self._reap_timer = QTimer(self)
        self._reap_timer.setSingleShot(True)
        self._reap_timer.setInterval(REAP_INTERVAL_MS)
        self._reap_timer.timeout.connect(self._reap_finished)
        self.destroyed.connect(_destroy_lifetime(self._life))
        self._snapshot()  # Only inspect inert provider descriptors; never start a lookup.
        self._configuration_warnings = _configuration_warnings(self._registry, self.kind)

    def _assert_owner(self, *, allow_fault=False):
        if QThread.currentThread() != self.thread():
            raise RuntimeError('aggregation operations must be requested on the owning GUI thread')
        if self._life.closed:
            raise RuntimeError('aggregation controller is closed')
        if (self._life.containment_fault or _CONTAINMENT_FAILURES) and not allow_fault:
            raise RuntimeError('后台清理尚未确认，请重新启动应用后重试。')

    def _snapshot(self, registry=None):
        try:
            values = (self._registry if registry is None else registry).providers()
            providers = tuple(islice(values, MAX_PROVIDERS + 1))
        except (AttributeError, TypeError):
            raise ValueError('invalid aggregation source registry') from None
        if len(providers) > MAX_PROVIDERS:
            raise ValueError('too many aggregation sources')
        seen = set()
        for provider in providers:
            info = getattr(provider, 'info', None)
            if (type(info) is not ProviderInfo or info.kind != self.kind or info.id in seen
                    or isinstance(provider, QObject)):
                raise ValueError('invalid or duplicate aggregation source descriptor')
            seen.add(info.id)
        return providers

    @property
    def provider_infos(self):
        return tuple(provider.info for provider in self._snapshot())

    @property
    def configuration_warnings(self):
        return self._configuration_warnings

    @property
    def registry(self):
        return self._registry

    @property
    def proxy(self):
        """The proxy the providers use; the playback resolver reuses it."""
        return self._proxy

    @property
    def request_id(self):
        return self._generation

    @property
    def generation(self):
        return self._generation

    @property
    def busy(self):
        return bool(self._life.active_count() or self._pending is not None)

    @property
    def physical_active_count(self):
        return self._life.active_count()

    @property
    def state(self):
        return 'closed' if self._life.closed else self._state

    @property
    def closed(self):
        return self._life.closed

    def _can_signal(self, request_id=None):
        return (not self._life.closed and shiboken6.isValid(self)
                and (request_id is None or self._generation == request_id))

    def _sync_busy(self):
        value = self.busy
        if value != self._busy:
            self._busy = value
            if self._can_signal():
                self.busy_changed.emit(value)

    def _replace(self, operation, providers, *, query='', cursor='', item=None, configuration_warnings=()):
        self._generation += 1
        request_id = self._generation
        self._life.cancel()
        calls = deque(_Call(request_id, provider.info.id, provider, self.kind, operation,
                            query, cursor, item, self._limit, self._proxy) for provider in providers)
        self._pending = _Batch(request_id, operation, calls, tuple(p.info.id for p in providers),
                               time.monotonic() + self._timeout, item.key if item is not None else '',
                               configuration_warnings=configuration_warnings)
        self._state = 'waiting' if self._life.active else 'running'
        self._sync_busy()
        self._dispatch()
        return request_id

    def search(self, query, *, provider_ids=(), cursor=''):
        self._assert_owner()
        if not isinstance(query, str) or not query.strip() or len(query) > 512 or '\x00' in query:
            raise ValueError('请输入不超过512字的搜索关键词')
        if (not isinstance(provider_ids, (tuple, list)) or len(provider_ids) > MAX_PROVIDERS
                or any(not isinstance(key, str) for key in provider_ids)):
            raise ValueError('请选择有效来源')
        if not isinstance(cursor, str) or len(cursor) > 4096 or any(ord(c) < 32 for c in cursor):
            raise ValueError('分页信息无效，请重新搜索')
        available = self._snapshot()
        warnings = _configuration_warnings(self._registry, self.kind)
        self._configuration_warnings = warnings
        wanted = set(provider_ids)
        providers = tuple(p for p in available if p.info.enabled and p.info.supports_search
                          and (not wanted or p.info.id in wanted))
        unavailable = wanted.difference(p.info.id for p in providers)
        if unavailable and not providers:
            raise ValueError(_configuration_message('所选来源已不可用，请检查来源配置后重新选择。', warnings))
        if not providers:
            raise ValueError(_configuration_message('没有可用的搜索来源，请打开来源配置修正。', warnings))
        if unavailable:
            warnings += ('部分所选来源已不可用，已跳过；其他来源继续搜索。',)
        if cursor and len(providers) != 1:
            raise ValueError('翻页时请只选择一个来源')
        return self._replace('search', providers, query=' '.join(query.split()), cursor=cursor,
                             configuration_warnings=warnings)

    def detail(self, item):
        self._assert_owner()
        if type(item) is not CatalogItem or item.kind != self.kind or getattr(item, 'redacted', False):
            raise ValueError('作品信息无效，请重新搜索')
        available = self._snapshot()
        warnings = _configuration_warnings(self._registry, self.kind)
        self._configuration_warnings = warnings
        providers = tuple(p for p in available if p.info.id == item.provider_id and p.info.enabled)
        if len(providers) != 1:
            raise ValueError(_configuration_message('作品来源已停用或配置无效，请重新搜索。', warnings))
        return self._replace('detail', providers, item=item, configuration_warnings=warnings)

    def update_context(self, *, registry, proxy):
        """Invalidate old results without mutating a running provider's context."""
        self._assert_owner(allow_fault=True)
        if registry is None:
            raise ValueError('registry must provide aggregation sources')
        proxy = _validated_proxy(proxy)
        self._snapshot(registry)
        warnings = _configuration_warnings(registry, self.kind)
        self._generation += 1
        self._pending = None
        self._life.cancel()
        self._registry, self._proxy = registry, proxy
        self._configuration_warnings = warnings
        self._state = 'cancelling' if self._life.active else 'idle'
        self._sync_busy()

    def cancel(self):
        if self._life.closed:
            return
        self._assert_owner(allow_fault=True)
        self._generation += 1
        self._pending = None
        self._life.cancel()
        self._state = 'cancelling' if self._life.active else 'idle'
        self._sync_busy()

    def close(self):
        if self._life.closed:
            return
        self._assert_owner(allow_fault=True)
        self._generation += 1
        self._pending = None
        self._reap_timer.stop()
        self._life.close()
        self._state = 'closed'

    def _dispatch(self):
        if not self._can_signal():
            return
        batch = self._pending
        if batch is None:
            if not self._life.active:
                self._state = 'idle'
            self._sync_busy()
            return
        # Old operations retain their physical seats until finished + wait(0).
        if any(row.state.call.request_id != batch.request_id for row in self._life.active.values()):
            return
        self._life.containment_fault = self._life.containment_fault or bool(_CONTAINMENT_FAILURES)
        if time.monotonic() >= batch.deadline or self._life.containment_fault:
            batch.timed_out = time.monotonic() >= batch.deadline
            while batch.calls:
                batch.errors.append(batch.calls.popleft().provider_id)
            self._life.cancel()
        self._state = 'running'
        while batch.calls and len(self._life.active) < self._max_workers:
            if _CONTAINMENT_FAILURES or time.monotonic() >= batch.deadline:
                self._life.containment_fault = bool(_CONTAINMENT_FAILURES)
                batch.timed_out = time.monotonic() >= batch.deadline
                while batch.calls:
                    batch.errors.append(batch.calls.popleft().provider_id)
                self._life.cancel()
                break
            call = batch.calls.popleft()
            state = _State(call, _StopToken(batch.deadline))
            worker = FnWorker(partial(_execute, state), abandon=False)
            self._job_id += 1
            worker.setProperty('_aggregation_job_id', self._job_id)
            self._life.active[self._job_id] = _Running(worker, state)
            worker.finished.connect(self._worker_finished, Qt.QueuedConnection)
            try:
                worker.start()
            except RuntimeError:
                self._life.active.pop(self._job_id)
                batch.errors.append(call.provider_id)
                disconnect_all(worker.done, worker.finished)
                release(worker)
        if not batch.calls and not self._life.active:
            self._complete(batch)
        self._sync_busy()

    @Slot()
    def _worker_finished(self):
        if not self._can_signal():
            return
        worker = self.sender()
        key = worker.property('_aggregation_job_id') if worker is not None else None
        record = self._life.active.get(key)
        if record is not None:
            record.finished_signal = True
        self._reap_finished()

    @Slot()
    def _reap_finished(self):
        if not self._can_signal():
            return
        waiting = False
        for key, record in tuple(self._life.active.items()):
            if not record.finished_signal:
                continue
            if _alive(record.worker):
                waiting = True
                continue
            self._life.active.pop(key)
            reply = record.state.reply or _Reply(failed=True)
            if reply.cleanup_uncertain:
                self._life.containment_fault = True
            batch = self._pending
            if batch is not None and record.state.call.request_id == batch.request_id:
                if reply.failed or reply.expired or reply.cleanup_uncertain:
                    batch.errors.append(record.state.call.provider_id)
                    if reply.reason and not reply.cleanup_uncertain and not reply.expired:
                        if reply.reason not in batch.reasons:
                            batch.reasons.append(reply.reason)
                    batch.timed_out = batch.timed_out or reply.expired
                elif not reply.cancelled:
                    batch.results[record.state.call.provider_id] = reply.result
            disconnect_all(record.worker.done, record.worker.finished)
            release(record.worker)
        if waiting:
            self._reap_timer.start()
        self._dispatch()

    def _complete(self, batch):
        if self._pending is not batch or not self._can_signal(batch.request_id):
            return
        self._pending = None
        self._state = 'failed' if batch.errors and not batch.results else 'finished'
        if batch.errors:
            message = ('后台清理尚未确认，请重新启动应用后重试。' if self._life.containment_fault else
                       '搜索或详情请求超过时限，请重试或减少所选来源。' if batch.timed_out else
                       '部分来源暂时不可用或返回格式不受支持，请检查来源和网络设置后重试。')
            if not batch.timed_out and batch.reasons:
                prefix = '读取下载文件失败：' if batch.operation == 'detail' else '来源检索失败：'
                reason = batch.reasons[0][:160].rstrip('。')
                message = prefix + reason + '。可重试或换一个来源。'
            self.failed.emit(batch.request_id, message)
        if batch.configuration_warnings and self._can_signal(batch.request_id):
            self.warning.emit(batch.request_id, _configuration_message('来源配置提示：', batch.configuration_warnings))
        if self._can_signal(batch.request_id):
            if batch.operation == 'search':
                pages = tuple(batch.results[key] for key in batch.order if key in batch.results)
                if pages and batch.configuration_warnings:
                    first = pages[0]
                    combined = tuple(dict.fromkeys((*batch.configuration_warnings, *first.warnings)))[:32]
                    pages = (replace(first, warnings=combined), *pages[1:])
                self.search_finished.emit(batch.request_id, pages)
            elif batch.results:
                self.detail_finished.emit(batch.request_id, batch.item_key, batch.results[batch.order[0]])


__all__ = ['AggregationController']
