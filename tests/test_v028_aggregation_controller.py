"""Actual Qt/provider scheduling with bounded, cancellable synthetic lookups."""
from __future__ import annotations

from dataclasses import replace
import gc
import json
import threading
import time
from types import SimpleNamespace
import weakref

import pytest
from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QApplication
import shiboken6

from cozone.core.aggregation_models import CatalogItem, DownloadOption, ProviderInfo, SearchPage
from cozone.gui import aggregation_controller as C
from cozone.gui import qthreads


@pytest.fixture(scope='module', autouse=True)
def app(request):
    from tests import qt_helpers
    return qt_helpers.qapp(request)


def pump(condition, timeout=4):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        QApplication.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        if condition():
            return True
        time.sleep(.003)
    return condition()


class Tracker:
    def __init__(self):
        self.lock = threading.Lock()
        self.active = self.peak = 0
        self.calls = []


def item(provider='p0', item_id='recording', kind='music'):
    return CatalogItem(provider, item_id, kind, 'Synthetic ' + item_id,
                       source_url='https://source.example.test/item/' + item_id,
                       evidence=('controlled-provider-fixture',))


def option(provider='p0', item_id='recording', option_id='flac'):
    return DownloadOption(provider, item_id, option_id, title='Synthetic original',
                          url='https://files.example.test/original.flac?signature=TEST', format='flac',
                          mime='audio/flac', availability='public', evidence=('controlled-provider-fixture',))


class Provider:
    def __init__(self, key='p0', *, tracker=None, gate=None, ignore_cancel=False, kind='music'):
        self.info = ProviderInfo(key, 'Source ' + key, kind)
        self.tracker = tracker or Tracker()
        self.gate = gate
        self.ignore_cancel = ignore_cancel
        self.started = threading.Event()
        self.stopped = threading.Event()
        self.search_value = None
        self.detail_value = None
        self.error = None

    def _call(self, mode, value, kwargs):
        assert callable(kwargs['cancel'])
        assert 0 < kwargs['timeout'] <= 120
        with self.tracker.lock:
            self.tracker.active += 1
            self.tracker.peak = max(self.tracker.peak, self.tracker.active)
            self.tracker.calls.append((self.info.id, mode, value, kwargs, threading.get_ident()))
        self.started.set()
        try:
            while self.gate is not None and not self.gate.wait(.005):
                if kwargs['cancel']():
                    self.stopped.set()
                    if not self.ignore_cancel:
                        raise RuntimeError('controlled cancellation')
            if self.error is not None:
                raise self.error
            if mode == 'search':
                return self.search_value if self.search_value is not None else SearchPage(
                    self.info.id, (item(self.info.id, value, self.info.kind),), next_cursor='page2')
            return self.detail_value if self.detail_value is not None else (option(self.info.id, value.item_id),)
        finally:
            with self.tracker.lock:
                self.tracker.active -= 1

    def search(self, query, *, cursor='', limit=25, cancel=None, timeout=25, proxy=None):
        return self._call('search', query, dict(cursor=cursor, limit=limit, cancel=cancel,
                                               timeout=timeout, proxy=proxy))

    def detail(self, value, *, cancel=None, timeout=25, proxy=None):
        return self._call('detail', value, dict(cancel=cancel, timeout=timeout, proxy=proxy))


class Registry:
    def __init__(self, providers):
        self.entries = list(providers)

    def providers(self):
        return tuple(self.entries)


class DiagnosticRegistry(Registry):
    def __init__(self, providers=(), rows=()):
        super().__init__(providers)
        self.rows = rows
        self.order = []

    def providers(self):
        self.order.append('providers')
        return super().providers()

    def diagnostics(self):
        self.order.append('diagnostics')
        return tuple(dict(row) if isinstance(row, dict) else row for row in self.rows)


def diagnostic(message='来源配置与适配器不兼容，已停用；请检查接口、联系地址或搜索模板。', stage='configuration'):
    return dict(provider_id='broken_source', kind='music', stage=stage, message=message)


@pytest.fixture
def controllers(monkeypatch):
    monkeypatch.setattr(C, '_CONTAINMENT_FAILURES', [])
    owned, lifetimes, gates = [], [], []

    def make(providers=(), **kwargs):
        for provider in providers:
            if getattr(provider, 'gate', None) is not None:
                gates.append(provider.gate)
        registry = kwargs.pop('registry', None)
        controller = C.AggregationController('music', registry=registry or Registry(providers), **kwargs)
        owned.append(controller)
        lifetimes.append(controller._life)
        return controller

    yield make
    for gate in gates:
        gate.set()
    for controller in owned:
        if shiboken6.isValid(controller):
            controller.close()
            controller.deleteLater()
    assert pump(lambda: all(life.active_count() == 0 for life in lifetimes) and qthreads.orphans() == 0), (
        'every real QThread must physically end; no abandoned fake provider is allowed')


def test_constructor_and_descriptors_do_not_start_requests(controllers):
    provider = Provider()
    controller = controllers((provider,))
    assert controller.provider_infos == (provider.info,)
    assert controller.registry.providers() == (provider,)
    assert not controller.busy and controller.physical_active_count == 0
    assert controller.request_id == 0 and provider.tracker.calls == []


def test_search_provider_is_off_gui_and_result_order_and_proxy_snapshot_are_preserved(controllers):
    main = threading.get_ident()
    tracker = Tracker()
    providers = (Provider('p0', tracker=tracker), Provider('p1', tracker=tracker))
    controller = controllers(providers, proxy='http://127.0.0.1:7890')
    results, busy = [], []
    controller.search_finished.connect(lambda request, pages: results.append((request, pages, threading.get_ident())))
    controller.busy_changed.connect(busy.append)
    request = controller.search('original')
    assert controller.busy
    assert pump(lambda: not controller.busy)
    assert results[0][0] == request and results[0][2] == main
    assert tuple(page.provider_id for page in results[0][1]) == ('p0', 'p1')
    assert all(call[4] != main for call in tracker.calls)
    assert all(call[3]['proxy'] == 'http://127.0.0.1:7890' for call in tracker.calls)
    assert busy == [True, False] and controller.state == 'finished'


def test_provider_fanout_uses_at_most_four_physical_calls_and_drains_queue(controllers):
    gate, tracker = threading.Event(), Tracker()
    providers = tuple(Provider(f'p{i}', gate=gate, tracker=tracker) for i in range(9))
    controller = controllers(providers)
    results = []
    controller.search_finished.connect(lambda *_: results.append(True))
    controller.search('bounded')
    assert pump(lambda: tracker.active == 4)
    assert controller.physical_active_count == 4 and tracker.peak == 4
    assert sum(p.started.is_set() for p in providers) == 4
    gate.set()
    assert pump(lambda: not controller.busy)
    assert tracker.peak <= 4 and len(tracker.calls) == 9 and results == [True]


def test_many_replacements_wait_for_old_physical_calls_and_only_run_latest(controllers):
    gate, tracker = threading.Event(), Tracker()
    provider = Provider(gate=gate, ignore_cancel=True, tracker=tracker)
    controller = controllers((provider,))
    results, busy = [], []
    controller.search_finished.connect(lambda request, pages: results.append((request, pages)))
    controller.busy_changed.connect(busy.append)
    old = controller.search('old')
    assert pump(provider.started.is_set)
    for i in range(20):
        latest = controller.search('new' + str(i))
    assert latest > old and controller.busy and tracker.active == 1
    assert len(tracker.calls) == 1 and tracker.peak == 1
    gate.set()
    assert pump(lambda: not controller.busy)
    assert [call[2] for call in tracker.calls] == ['old', 'new19']
    assert [request for request, _ in results] == [latest]
    assert results[0][1][0].items[0].item_id == 'new19'
    assert busy == [True, False]


def test_search_cancels_detail_and_never_delivers_old_selected_item(controllers):
    gate, provider = threading.Event(), Provider()
    provider.gate, provider.ignore_cancel = gate, True
    controller = controllers((provider,))
    details, searches = [], []
    controller.detail_finished.connect(lambda *args: details.append(args))
    controller.search_finished.connect(lambda *args: searches.append(args))
    controller.detail(item())
    assert pump(provider.started.is_set)
    latest = controller.search('later')
    gate.set()
    assert pump(lambda: not controller.busy)
    assert details == [] and searches[0][0] == latest


def test_detail_returns_exact_item_key_and_no_automatic_lookup(controllers):
    provider = Provider()
    controller = controllers((provider,))
    details = []
    controller.detail_finished.connect(lambda *args: details.append(args))
    controller.search('recording')
    assert pump(lambda: not controller.busy)
    assert details == [] and all(call[1] == 'search' for call in provider.tracker.calls)
    selected = item()
    request = controller.detail(selected)
    assert pump(lambda: not controller.busy)
    assert details == [(request, selected.key, (option(),))]


def test_cancel_keeps_busy_until_ignoring_provider_physically_ends(controllers):
    gate, provider = threading.Event(), Provider()
    provider.gate, provider.ignore_cancel = gate, True
    controller = controllers((provider,))
    results = []
    controller.search_finished.connect(lambda *_: results.append(True))
    request = controller.search('cancelled')
    assert pump(provider.started.is_set)
    controller.cancel()
    assert controller.request_id > request and controller.busy and controller.state == 'cancelling'
    assert pump(provider.stopped.is_set)
    assert controller.physical_active_count == 1 and results == []
    gate.set()
    assert pump(lambda: not controller.busy)
    assert results == [] and controller.state == 'idle'


def test_close_is_idempotent_suppresses_queued_results_and_retains_running_thread(controllers):
    gate, provider = threading.Event(), Provider()
    provider.gate, provider.ignore_cancel = gate, True
    controller = controllers((provider,))
    results = []
    controller.search_finished.connect(lambda *_: results.append(True))
    controller.search('closing')
    assert pump(provider.started.is_set)
    controller.close()
    controller.close()
    assert controller.closed and controller.state == 'closed' and controller.physical_active_count == 1
    with pytest.raises(RuntimeError, match='closed'):
        controller.search('late')
    gate.set()
    assert pump(lambda: controller.physical_active_count == 0 and qthreads.orphans() == 0)
    assert results == []


def test_actual_qobject_destruction_cancels_lifetime_without_deleted_receiver_callbacks(controllers):
    gate, provider = threading.Event(), Provider()
    provider.gate, provider.ignore_cancel = gate, True
    controller = controllers((provider,))
    life, results = controller._life, []
    controller.search_finished.connect(lambda *_: results.append(True))
    controller.search('destroyed')
    assert pump(provider.started.is_set)
    controller.deleteLater()
    assert pump(lambda: not shiboken6.isValid(controller))
    assert life.closed and provider.stopped.wait(1)
    gate.set()
    assert pump(lambda: life.active_count() == 0 and qthreads.orphans() == 0)
    assert results == []


def test_partial_provider_failure_preserves_other_success_and_never_exposes_exception_url(controllers):
    good, bad = Provider('good'), Provider('bad')
    bad.error = ValueError('https://private.example.test/?token=SECRET Authorization: account')
    controller = controllers((good, bad))
    pages, errors = [], []
    controller.search_finished.connect(lambda _, value: pages.extend(value))
    controller.failed.connect(lambda _, text: errors.append(text))
    controller.search('public')
    assert pump(lambda: not controller.busy)
    assert [page.provider_id for page in pages] == ['good']
    assert len(errors) == 1 and 'SECRET' not in errors[0] and 'Authorization' not in errors[0]


@pytest.mark.parametrize('mode', ('foreign_page', 'foreign_item', 'too_many_items',
                                  'foreign_option', 'duplicate_option'))
def test_untrusted_source_results_cannot_cross_provider_or_item_identity(controllers, mode):
    provider = Provider()
    controller = controllers((provider,))
    errors, pages, details = [], [], []
    controller.failed.connect(lambda *args: errors.append(args))
    controller.search_finished.connect(lambda _, value: pages.extend(value))
    controller.detail_finished.connect(lambda *args: details.append(args))
    if mode == 'foreign_page':
        provider.search_value = SearchPage('other')
    elif mode == 'foreign_item':
        # Constructing a hostile page may itself be rejected by the shared DTO;
        # this test bypasses only its inert provider field to exercise the receiver.
        provider.search_value = SearchPage('p0', (item(),))
        object.__setattr__(provider.search_value.items[0], 'provider_id', 'other')
    elif mode == 'too_many_items':
        provider.search_value = SearchPage('p0', tuple(item(item_id=str(i)) for i in range(26)))
    elif mode == 'foreign_option':
        provider.detail_value = (option(item_id='another'),)
    else:
        provider.detail_value = (option(), option())
    if mode.endswith('option'):
        controller.detail(item())
    else:
        controller.search('request')
    assert pump(lambda: not controller.busy)
    assert len(errors) == 1 and pages == [] and details == []


def test_global_operation_deadline_does_not_reset_for_queued_sources(controllers):
    gate = threading.Event()
    first, second = Provider('first', gate=gate), Provider('second')
    controller = controllers((first, second), max_workers=1, timeout=.06)
    errors, pages = [], []
    controller.failed.connect(lambda _, value: errors.append(value))
    controller.search_finished.connect(lambda _, value: pages.extend(value))
    controller.search('deadline')
    assert pump(first.started.is_set)
    assert pump(lambda: not controller.busy)
    assert first.stopped.is_set() and not second.started.is_set()
    assert pages == [] and len(errors) == 1 and '时限' in errors[0]


def test_cleanup_fault_retains_ownership_blocks_pending_sources_and_still_allows_close(controllers):
    class Lease:
        pass

    class CleanupError(RuntimeError):
        cleanup_uncertain = True

    lease = Lease()
    lease_ref = weakref.ref(lease)
    error = CleanupError('secret transport context')
    error.ownership = lease
    first, second = Provider('first'), Provider('second')
    first.error = error
    controller = controllers((first, second), max_workers=1)
    errors = []
    controller.failed.connect(lambda _, text: errors.append(text))
    controller.search('fault')
    assert pump(lambda: not controller.busy)
    assert not second.started.is_set() and len(errors) == 1 and '清理' in errors[0]
    first.error = None
    del error, lease
    gc.collect()
    assert lease_ref() is not None and len(C._CONTAINMENT_FAILURES) == 1
    with pytest.raises(RuntimeError, match='清理'):
        controller.search('blocked')
    controller.cancel()
    controller.close()
    controller.close()


def test_reentrant_success_handler_can_replace_operation_without_old_busy_false_or_detail(controllers):
    provider = Provider()
    controller = controllers((provider,))
    results, busy = [], []
    controller.busy_changed.connect(busy.append)

    def ready(request, pages):
        results.append((request, pages))
        if len(results) == 1:
            controller.search('second')

    controller.search_finished.connect(ready)
    first = controller.search('first')
    assert pump(lambda: len(results) == 2 and not controller.busy)
    assert [entry[1][0].items[0].item_id for entry in results] == ['first', 'second']
    assert results[0][0] == first and results[1][0] > first
    assert busy == [True, False]


def test_reentrant_error_handler_closes_before_success_signal_without_deleted_qt_access(controllers):
    provider = Provider()
    provider.error = ValueError('failure')
    controller = controllers((provider,))
    results = []
    controller.failed.connect(lambda *_: (controller.close(), controller.deleteLater()))
    controller.search_finished.connect(lambda *_: results.append(True))
    controller.search('failure')
    assert pump(lambda: not shiboken6.isValid(controller))
    assert results == []


@pytest.mark.parametrize('kwargs', ({'timeout': True}, {'timeout': float('nan')}, {'max_workers': 5},
                                   {'max_workers': True}, {'limit': 0}, {'proxy': 'bad\nproxy'}))
def test_invalid_constructor_budget_does_not_start_any_provider(controllers, kwargs):
    provider = Provider()
    with pytest.raises(ValueError):
        controllers((provider,), **kwargs)
    assert provider.tracker.calls == []


def test_unknown_disabled_and_multi_source_cursor_are_rejected_without_calls(controllers):
    one, two = Provider('one'), Provider('two')
    controller = controllers((one, two))
    with pytest.raises(ValueError, match='来源'):
        controller.search('query', provider_ids=('foreign',))
    with pytest.raises(ValueError, match='一个来源'):
        controller.search('query', cursor='page2')
    one.info = replace(one.info, enabled=False)
    with pytest.raises(ValueError, match='停用'):
        controller.detail(item('one'))
    assert one.tracker.calls == two.tracker.calls == []


def test_detail_and_search_calls_from_non_owner_thread_fail_before_qt_mutation(controllers):
    provider = Provider()
    controller = controllers((provider,))
    errors = []

    def run():
        for call in (lambda: controller.search('thread'), lambda: controller.detail(item())):
            try:
                call()
            except RuntimeError as error:
                errors.append(str(error))

    worker = threading.Thread(target=run)
    worker.start()
    worker.join(2)
    assert not worker.is_alive() and len(errors) == 2 and provider.tracker.calls == []


def test_invalid_registry_sources_are_rejected_without_requests(controllers):
    provider = Provider()
    with pytest.raises(ValueError, match='duplicate'):
        controllers((provider, provider))
    with pytest.raises(ValueError, match='descriptor'):
        controllers((SimpleNamespace(info=provider.info.__dict__),))


def test_context_update_invalidates_results_and_preserves_running_proxy_until_physical_exit(controllers):
    gate, old, fresh = threading.Event(), Provider('old'), Provider('fresh')
    old.gate, old.ignore_cancel = gate, True
    controller = controllers((old,), proxy='http://127.0.0.1:7890')
    results = []
    controller.search_finished.connect(lambda *args: results.append(args))
    original = controller.search('old-request')
    assert pump(old.started.is_set)
    registry = Registry((fresh,))
    controller.update_context(registry=registry, proxy='http://127.0.0.1:7891')
    assert controller.generation == controller.request_id > original
    assert controller.registry is registry and controller.provider_infos == (fresh.info,)
    request = controller.search('new-request')
    assert not fresh.started.is_set() and controller.physical_active_count == 1
    assert old.tracker.calls[0][3]['proxy'] == 'http://127.0.0.1:7890'
    gate.set()
    assert pump(lambda: not controller.busy)
    assert len(results) == 1 and results[0][0] == request
    assert fresh.tracker.calls[0][3]['proxy'] == 'http://127.0.0.1:7891'


def test_invalid_new_context_preserves_current_generation_registry_and_active_call(controllers):
    gate, provider = threading.Event(), Provider()
    provider.gate = gate
    controller = controllers((provider,))
    request = controller.search('unchanged')
    assert pump(provider.started.is_set)
    original_registry = controller.registry
    with pytest.raises(ValueError, match='registry'):
        controller.update_context(registry=None, proxy=None)
    with pytest.raises(ValueError, match='registry'):
        controller.update_context(registry=object(), proxy=None)
    with pytest.raises(ValueError, match='proxy'):
        controller.update_context(registry=Registry(()), proxy='invalid\nproxy')
    with pytest.raises(ValueError, match='descriptor'):
        controller.update_context(registry=Registry((SimpleNamespace(info={}),)), proxy=None)
    assert controller.registry is original_registry and controller.generation == request
    assert not provider.stopped.is_set()
    gate.set()
    assert pump(lambda: not controller.busy)


def test_unbounded_registry_iterator_is_stopped_before_gui_hang(controllers):
    provider = Provider()

    class RepeatingRegistry:
        calls = 0

        def providers(self):
            while True:
                self.calls += 1
                yield provider

    registry = RepeatingRegistry()
    with pytest.raises(ValueError, match='too many'):
        C.AggregationController('music', registry=registry)
    assert registry.calls == C.MAX_PROVIDERS + 1 and provider.tracker.calls == []


@pytest.mark.parametrize('stage', ('configuration', 'construction'))
def test_bad_source_diagnostics_preserve_successful_search_and_are_visible_before_results(controllers, stage):
    provider = Provider('good')
    registry = DiagnosticRegistry((provider,), (diagnostic(stage=stage),))
    controller = controllers((provider,), registry=registry)
    events, errors = [], []
    controller.warning.connect(lambda request, text: events.append(('warning', request, text)))
    controller.search_finished.connect(lambda request, pages: events.append(('search', request, pages)))
    controller.failed.connect(lambda *args: errors.append(args))
    registry.order.clear()
    request = controller.search('public')
    assert pump(lambda: not controller.busy)
    assert registry.order[:2] == ['providers', 'diagnostics']
    assert [event[0] for event in events] == ['warning', 'search'] and errors == []
    assert all(event[1] == request for event in events)
    pages = events[1][2]
    assert len(pages) == 1 and pages[0].provider_id == 'good'
    assert pages[0].items[0].item_id == 'public' and '配置' in events[0][2]
    assert diagnostic()['message'] in pages[0].warnings
    assert len(provider.tracker.calls) == 1


def test_explicit_good_and_missing_selected_source_still_runs_good_search(controllers):
    provider = Provider('good')
    controller = controllers((provider,), registry=DiagnosticRegistry((provider,), (diagnostic(),)))
    results = []
    controller.search_finished.connect(lambda _, pages: results.extend(pages))
    controller.search('public', provider_ids=('good', 'broken_source'))
    assert pump(lambda: not controller.busy)
    assert len(results) == 1 and results[0].provider_id == 'good'
    assert any('其他来源继续搜索' in warning for warning in results[0].warnings)
    assert len(provider.tracker.calls) == 1


def test_configuration_warning_does_not_turn_valid_detail_into_fatal_failure(controllers):
    provider = Provider()
    registry = DiagnosticRegistry((provider,), (diagnostic(),))
    controller = controllers((provider,), registry=registry)
    events, errors = [], []
    controller.warning.connect(lambda request, text: events.append(('warning', request, text)))
    controller.detail_finished.connect(lambda request, key, options: events.append(('detail', request, key, options)))
    controller.failed.connect(lambda *args: errors.append(args))
    selected = item()
    request = controller.detail(selected)
    assert pump(lambda: not controller.busy)
    assert [event[0] for event in events] == ['warning', 'detail'] and errors == []
    assert events[1][1:] == (request, selected.key, (option(),))
    assert events[1][3][0].downloadable
    assert controller.configuration_warnings == (diagnostic()['message'],)


def test_no_usable_sources_names_configuration_problem_without_starting_a_call(controllers):
    registry = DiagnosticRegistry((), (diagnostic(),))
    controller = controllers(registry=registry)
    errors = []
    controller.failed.connect(lambda *args: errors.append(args))
    with pytest.raises(ValueError, match='配置') as caught:
        controller.search('public')
    assert diagnostic()['message'] in str(caught.value)
    assert not controller.busy and controller.physical_active_count == 0
    assert controller.generation == 0 and errors == []


def test_missing_detail_source_reports_safe_configuration_reason(controllers):
    controller = controllers(registry=DiagnosticRegistry((), (diagnostic(),)))
    with pytest.raises(ValueError, match='配置') as caught:
        controller.detail(item('broken_source'))
    assert diagnostic()['message'] in str(caught.value)
    assert controller.physical_active_count == 0


@pytest.mark.parametrize('message', (
    'bad https://example.test/api?token=SECRET',
    'Authorization: Bearer SECRET Cookie: account',
    r'cannot read C:\Users\RealAccount\source.json',
    'cannot read /home/RealAccount/source.json',
    'cannot read /mnt/c/Users/RealAccount/source.json',
    'relative/private/source.json',
    'x' * 401,
))
def test_configuration_diagnostics_do_not_expose_urls_credentials_paths_or_unbounded_text(controllers, message):
    provider = Provider()
    controller = controllers((provider,), registry=DiagnosticRegistry((provider,), (diagnostic(message),)))
    warnings, pages = [], []
    controller.warning.connect(lambda _, text: warnings.append(text))
    controller.search_finished.connect(lambda _, values: pages.extend(values))
    controller.search('public')
    assert pump(lambda: not controller.busy)
    visible = ' '.join(warnings + list(pages[0].warnings))
    assert all(part not in visible for part in ('SECRET', 'RealAccount', 'https://', 'Bearer', 'x' * 401))
    assert message not in visible
    assert '配置' in visible and len(visible) < 1000
    assert pages[0].items and len(provider.tracker.calls) == 1


def test_malformed_or_failing_optional_diagnostics_do_not_block_valid_provider(controllers):
    class BrokenDiagnostics(Registry):
        def diagnostics(self):
            raise RuntimeError('https://example.test/?token=SECRET')

    provider = Provider()
    controller = controllers((provider,), registry=BrokenDiagnostics((provider,)))
    pages, warnings = [], []
    controller.search_finished.connect(lambda _, values: pages.extend(values))
    controller.warning.connect(lambda _, text: warnings.append(text))
    controller.search('still-valid')
    assert pump(lambda: not controller.busy)
    assert pages[0].items[0].item_id == 'still-valid'
    assert warnings and 'SECRET' not in warnings[0]


def test_configuration_warnings_update_atomically_with_registry_context(controllers):
    provider = Provider()
    controller = controllers((provider,), registry=DiagnosticRegistry((provider,), (diagnostic(),)))
    old = controller.configuration_warnings
    with pytest.raises(ValueError):
        controller.update_context(registry=None, proxy=None)
    assert controller.configuration_warnings == old
    controller.update_context(registry=Registry((provider,)), proxy=None)
    assert controller.configuration_warnings == () and provider.tracker.calls == []


def test_warning_callback_cancellation_prevents_stale_success_delivery(controllers):
    provider = Provider()
    controller = controllers((provider,), registry=DiagnosticRegistry((provider,), (diagnostic(),)))
    results = []
    controller.warning.connect(lambda *_: controller.cancel())
    controller.search_finished.connect(lambda *args: results.append(args))
    original = controller.search('cancel-on-warning')
    assert pump(lambda: not controller.busy)
    assert controller.generation > original and results == []


def test_real_registry_isolates_bad_legacy_config_and_real_public_adapter_still_searches_and_resolves(controllers):
    from cozone.core.aggregation_sources import SourceRegistry, builtin_sources
    from cozone.core.media_transport import MetadataResponse

    calls = []
    response = {'query': {'pages': [{
        'pageid': 123, 'ns': 6, 'title': 'File:Controller fixture.flac',
        'imageinfo': [{'mime': 'audio/flac', 'mediatype': 'AUDIO', 'size': 1200, 'duration': 1,
                       'url': 'https://upload.wikimedia.org/wikipedia/commons/a/ab/Controller_fixture.flac',
                       'commonmetadata': [], 'extmetadata': {'LicenseShortName': {'value': 'CC0'}}}],
    }]}}

    def fetch(url, **kwargs):
        calls.append((url, kwargs))
        return MetadataResponse(url, json.dumps(response).encode(), 'application/json')

    good = next(row for row in builtin_sources('music') if row['id'] == 'commons_music')
    bad = {'id': 'BadSource', 'name': 'Legacy', 'kind': 'music', 'provider': 'json',
           'config': {'search_url': 'https://catalog.example.test/search?q={query}'}}
    registry = SourceRegistry('music', fetch=fetch, sources=(good, bad))
    controller = controllers(registry=registry)
    pages, details, warnings, errors = [], [], [], []
    controller.search_finished.connect(lambda _, values: pages.extend(values))
    controller.detail_finished.connect(lambda *args: details.append(args))
    controller.warning.connect(lambda _, message: warnings.append(message))
    controller.failed.connect(lambda *args: errors.append(args))
    assert [info.id for info in controller.provider_infos] == ['commons_music'] and calls == []
    controller.search('fixture')
    assert pump(lambda: not controller.busy)
    assert len(pages) == 1 and len(pages[0].items) == 1 and calls
    assert warnings and pages[0].warnings and errors == []
    assert registry.diagnostics()[0]['provider_id'] == 'BadSource'
    selected = pages[0].items[0]
    request = controller.detail(selected)
    assert pump(lambda: not controller.busy)
    assert len(details) == 1 and details[0][0:2] == (request, selected.key)
    assert details[0][2][0].downloadable and details[0][2][0].format.lower() == 'flac'
    assert len(warnings) == 2 and errors == []
