"""Owned real QThreads at query admission, failure, callback and close/reopen boundaries."""
import threading
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication, QEvent

from cozone.core.library import Library
from cozone.gui.library_queries import QueryCoordinator, QueryRequest, QueryWorker
from cozone.gui.qthreads import wait_orphans
from tests.test_v023_library_query import app as _app, alive, until

app = _app


@pytest.fixture
def owned_queries(app, fresh_appdata, og_tmp):
    lib = Library(og_tmp / 'library.db')
    threads, coordinators, gates = [], [], []

    def worker(request):
        return QueryWorker(lib, request.query, request.seq, limit=request.limit,
                           after=request.after, keep=request.keep)

    def coordinator(on_result, build=None):
        def factory(request):
            thread = (build or worker)(request)
            threads.append(thread)
            return thread
        controller = QueryCoordinator(thread_factory=factory, on_result=on_result)
        coordinators.append(controller)
        return controller

    try:
        yield SimpleNamespace(lib=lib, threads=threads, gates=gates,
                              coordinator=coordinator, worker=worker)
    finally:
        for gate in gates:
            gate.set()
        try:
            for controller in coordinators:
                controller.close()
            assert until(lambda: not any(alive(t) for t in threads)), 'owned worker did not finish'
            for thread in threads:
                try:
                    assert thread.wait(5000)
                except RuntimeError:
                    pass
            assert wait_orphans(5000)
        finally:
            for controller in coordinators:
                controller.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
            lib.close()


def test_close_then_reopen_waits_for_the_original_physical_worker_and_rejects_its_result(
        owned_queries, monkeypatch):
    env = owned_queries
    entered, release = threading.Event(), threading.Event()
    env.gates.append(release)
    real_search = env.lib.search
    calls, results = [], []

    def search(*args, **kwargs):
        text = kwargs.get('text', '')
        calls.append(text)
        if text == 'old':
            entered.set()
            if not release.wait(10):
                raise RuntimeError('old physical query was not released')
        return real_search(*args, **kwargs)

    monkeypatch.setattr(env.lib, 'search', search)
    controller = env.coordinator(lambda seq, result: results.append((seq, result)))
    controller.request(QueryRequest(1, {'text': 'old'}))
    assert entered.wait(5)
    controller.request(QueryRequest(2, {'text': 'discarded'}))
    controller.close()
    assert controller.closed and not controller.busy and controller.threads == [] and controller.pending is None
    controller.reopen()
    latest = {'text': 'fresh'}
    controller.request(QueryRequest(3, latest))
    latest['text'] = 'mutated after capture'
    assert len(env.threads) == 1 and calls == ['old'], 'reopen must not overlap the retiring physical query'
    assert controller.busy and controller.pending.seq == 3
    release.set()
    assert until(lambda: not controller.busy)
    assert calls == ['old', 'fresh'] and [seq for seq, _ in results] == [3]


def test_factory_reentry_replaces_the_request_before_the_unstarted_worker_can_run(owned_queries, monkeypatch):
    env = owned_queries
    real_search = env.lib.search
    calls, constructed, results, owner = [], [], [], {}

    def search(*args, **kwargs):
        calls.append(kwargs.get('text', ''))
        return real_search(*args, **kwargs)

    def build(request):
        thread = env.worker(request)
        constructed.append(request.seq)
        if request.seq == 1:
            owner['controller'].request(QueryRequest(2, {'text': 'latest'}))
        return thread

    monkeypatch.setattr(env.lib, 'search', search)
    controller = owner['controller'] = env.coordinator(lambda seq, result: results.append(seq), build)
    controller.request(QueryRequest(1, {'text': 'never run'}))
    assert until(lambda: not controller.busy)
    assert constructed == [1, 2] and calls == ['latest'] and results == [2]


@pytest.mark.parametrize('after_start', [False, True], ids=['unstarted', 'already-running'])
def test_start_failure_preserves_a_started_physical_slot_and_admits_the_next_request_once(
        owned_queries, monkeypatch, after_start):
    env = owned_queries
    entered, release = threading.Event(), threading.Event()
    env.gates.append(release)
    real_search = env.lib.search
    calls, results, owner = [], [], {}

    def search(*args, **kwargs):
        text = kwargs.get('text', '')
        calls.append(text)
        if text == 'first':
            entered.set()
            if not release.wait(10):
                raise RuntimeError('started failure worker was not released')
        return real_search(*args, **kwargs)

    class StartFailure(QueryWorker):
        def start(self):
            if after_start:
                super().start()
                assert entered.wait(5), 'the original QThread never reached search'
            raise RuntimeError('injected start failure')

    def build(request):
        return (StartFailure(env.lib, request.query, request.seq) if request.seq == 1 else env.worker(request))

    def result(seq, value):
        results.append((seq, value))
        if seq == 1:
            owner['controller'].request(QueryRequest(2, {'text': 'next'}))

    monkeypatch.setattr(env.lib, 'search', search)
    controller = owner['controller'] = env.coordinator(result, build)
    controller.request(QueryRequest(1, {'text': 'first'}))
    if after_start:
        assert entered.is_set() and len(env.threads) == 1 and controller.pending.seq == 2
    release.set()
    assert until(lambda: not controller.busy)
    assert [seq for seq, _ in results] == [1, 2]
    assert results[0][1] == {'error': 'injected start failure'} and 'rows' in results[1][1]
    assert calls == (['first', 'next'] if after_start else ['next'])


def test_result_callback_exception_does_not_strand_its_newer_pending_query(owned_queries):
    env = owned_queries
    results, owner = [], {}

    def result(seq, value):
        results.append(seq)
        if seq == 1:
            owner['controller'].request(QueryRequest(2, {'text': 'latest'}))
            raise ValueError('callback failed after requesting newer work')

    controller = owner['controller'] = env.coordinator(result)
    controller.request(QueryRequest(1, {}))
    assert until(lambda: not controller.busy)
    assert results == [1, 2] and controller.pending is None
    assert controller.last_callback_error == 'callback failed after requesting newer work'


def test_worker_closes_its_real_thread_local_connection_and_keeps_preview_data_out_of_rows(
        owned_queries, monkeypatch, og_tmp):
    env = owned_queries
    real_close = env.lib.close
    closed, results = [], []
    main_thread = threading.get_ident()

    def close():
        connection = getattr(env.lib._local, 'conn', None)
        real_close()
        if threading.get_ident() != main_thread:
            closed.append((connection is not None, getattr(env.lib._local, 'conn', None)))

    marker = object()

    def build(request):
        return QueryWorker(env.lib, request.query, request.seq,
                           preview_capture=lambda rows: {'owned-source': marker})

    monkeypatch.setattr(env.lib, 'close', close)
    controller = env.coordinator(lambda seq, value: results.append(value), build)
    controller.request(QueryRequest(1, {}))
    assert until(lambda: not controller.busy)
    assert closed == [(True, None)]
    assert results[0]['preview_versions'] == {'owned-source': marker} and results[0]['rows'] == []
    env.lib.close()
    path = og_tmp / 'library.db'
    moved = og_tmp / 'closed-library.db'
    path.rename(moved)  # A real Windows rename checks no query-thread SQLite handle is left open.
    moved.rename(path)
