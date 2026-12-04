"""Runtime-only library query snapshots and bounded, dialog-owned QThread admission."""
from __future__ import annotations

from dataclasses import dataclass
import logging
from types import MappingProxyType
import warnings

from PySide6.QtCore import QObject, QThread, Signal, Slot

from .qthreads import release


_log = logging.getLogger('cozone.library_queries')


@dataclass(frozen=True)
class QueryRequest:
    seq: int
    query: object
    limit: int = 200
    after: tuple | None = None
    keep: bool = False

    def __post_init__(self):
        if type(self.seq) is not int or type(self.limit) is not int or self.limit <= 0:
            raise ValueError('query identity or limit')
        object.__setattr__(self, 'query', MappingProxyType(dict(self.query)))
        if self.after is not None:
            object.__setattr__(self, 'after', tuple(self.after))


class QueryWorker(QThread):
    """The historical _QueryThread constructor/done protocol, with a conservative revision.

    The optional preview capture callback runs here, never from paint or the GUI result slot.
    Its version values are opaque to this module and remain separate from SQL row dictionaries.
    """
    done = Signal(int, object)

    def __init__(self, lib, q, seq, parent=None, limit=200, after=None, keep=False,
                 *, preview_capture=None, authors_max=300, tags_max=200):
        super().__init__(parent)
        self.lib, self.q, self.seq = lib, dict(q), seq
        self.limit, self.after, self.keep = int(limit), after, bool(keep)
        self.preview_capture = preview_capture
        self.authors_max, self.tags_max = authors_max, tags_max

    def run(self):
        result = {}
        try:
            revision = self.lib.revision  # Before search and every other SQL read in this round trip.
            rows = self.lib.search(limit=self.limit, after=self.after, **self.q)
            if self.after is not None:
                result = dict(rows=rows, append=True, rev=revision)
            else:
                total = self.lib.count(**self.q) if len(rows) >= self.limit else len(rows)
                result = dict(rows=rows, total=total, stats=self.lib.stats(),
                    platforms=self.lib.platform_options(),
                    authors=self.lib.author_options(self.q.get('platform'), limit=self.authors_max),
                    tags=self.lib.all_tags(limit=self.tags_max), n_new=self.lib.count_new(),
                    sources=self.lib.subscription_sources(), rev=revision)
                if self.keep:
                    result['keep'] = True
            if self.preview_capture is not None:
                result['preview_versions'] = dict(self.preview_capture(rows))
            current = self.lib.revision
            if current != revision:
                result.update(stale=True, observed_rev=current)
        except Exception as exc:  # A query error is a result, not a stranded active worker.
            result = {'error': str(exc)}
        finally:
            try:
                self.lib.close()  # This worker's thread-local SQLite connection, also on error.
            except Exception as exc:
                result = {'error': str(exc)}
        self.done.emit(self.seq, result)


@dataclass
class _Active:
    request: QueryRequest
    token: int
    generation: int
    thread: object = None
    done: bool = False
    released: bool = False


class QueryCoordinator(QObject):
    """One physical active worker and one unconstructed latest pending request.

    thread_factory(request) is resolved only on admission. on_result(seq, result) and
    on_change() run on this QObject's GUI thread. The dialog keeps presentation and paging.
    A closed coordinator retains only a retiring physical worker; it cannot start pending
    work or deliver a result. Reopening waits for that original worker before admitting more.
    """

    def __init__(self, parent=None, *, thread_factory, on_result, on_change=None):
        super().__init__(parent)
        self._factory, self._result, self._change = thread_factory, on_result, on_change
        self._active = None
        self._pending = None
        self._latest = 0
        self._generation = 0
        self._closed = False
        self._draining = False
        self.last_callback_error = None

    @property
    def closed(self):
        return self._closed

    @property
    def busy(self):
        return not self._closed and (self._active is not None or self._pending is not None)

    @property
    def threads(self):
        """Compatibility view: actual query threads; a closed dialog exposes none."""
        if self._closed or self._active is None or self._active.thread is None:
            return []
        return [self._active.thread]

    @property
    def pending(self):
        return self._pending.request if self._pending is not None else None

    def _call(self, callback, *args):
        if callback is None:
            return
        try:
            callback(*args)
        except Exception as exc:
            self.last_callback_error = str(exc)
            _log.exception('Library query callback failed')

    def _publish(self):
        self._call(self._change)

    def request(self, request):
        if self._closed:
            return False
        if not isinstance(request, QueryRequest):
            raise TypeError('QueryRequest required')
        self._latest += 1
        self._pending = _Active(request, self._latest, self._generation)
        self._drain()
        self._publish()
        return True

    def _current(self, entry):
        return (not self._closed and self._active is entry and entry.generation == self._generation
                and entry.token == self._latest)

    @staticmethod
    def _disconnect(thread, signal, slot):
        try:
            with warnings.catch_warnings():
                warnings.simplefilter('ignore', RuntimeWarning)
                getattr(thread, signal).disconnect(slot)
        except (RuntimeError, TypeError):
            pass

    @staticmethod
    def _running(thread):
        try:
            return thread.isRunning()
        except RuntimeError:
            return False

    def _release(self, entry):
        if entry.thread is not None and not entry.released:
            entry.released = True
            release(entry.thread)

    def _drain(self):
        if self._draining:
            return
        self._draining = True
        try:
            while not self._closed and self._active is None and self._pending is not None:
                entry, self._pending = self._pending, None
                self._active = entry  # Reserve before a factory can re-enter or close the dialog.
                try:
                    entry.thread = self._factory(entry.request)
                    if not self._current(entry):
                        self._release(entry)  # The pending request changed during construction; never start this one.
                        if self._active is entry:
                            self._active = None
                        continue
                    entry.thread.done.connect(self._done)
                    entry.thread.finished.connect(self._finished)
                    entry.thread.start()
                except Exception as exc:
                    current = self._current(entry)
                    entry.done = True
                    if entry.thread is not None:
                        self._disconnect(entry.thread, 'done', self._done)
                    # A start() that raised after starting still owns the physical slot until it finishes.
                    running = entry.thread is not None and self._running(entry.thread)
                    if not running:
                        if entry.thread is not None:
                            self._disconnect(entry.thread, 'finished', self._finished)
                        if self._active is entry:
                            self._active = None
                    self._release(entry)
                    if current:
                        self._call(self._result, entry.request.seq, {'error': str(exc)})
                    if running:
                        break
                    continue
                if self._active is entry:
                    break
        finally:
            self._draining = False

    @Slot(int, object)
    def _done(self, seq, result):
        entry = self._active
        if entry is None or self.sender() is not entry.thread or entry.done or seq != entry.request.seq:
            return
        entry.done = True
        if self._current(entry):
            self._call(self._result, seq, result)

    @Slot()
    def _finished(self):
        entry = self._active
        if entry is None or self.sender() is not entry.thread:
            return
        if not entry.done and self._current(entry):
            entry.done = True
            self._call(self._result, entry.request.seq, {'error': 'Query finished without a result'})
        self._active = None
        self._release(entry)
        try:
            self._drain()
        finally:
            self._publish()

    def close(self):
        if self._closed:
            return
        self._closed = True
        self._generation += 1
        self._latest += 1
        self._pending = None
        if self._active is not None and self._active.thread is not None:
            self._disconnect(self._active.thread, 'done', self._done)
            self._release(self._active)
        self._publish()

    def reopen(self):
        if self._closed:
            self._closed = False
            self._generation += 1
            self._publish()
