"""Real Qt scheduling/owner races with synthetic, explicitly injected metadata."""
from __future__ import annotations

from dataclasses import replace
import threading
import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject
from PySide6.QtWidgets import QApplication
import shiboken6

from cozone.core.media_discovery import DiscoveryResult, MediaCandidate
from cozone.gui import media_capture_controller as C
from cozone.gui import qthreads

PAGE = 'https://page.example.test/article'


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
    QApplication.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    return condition()


def response(url=PAGE, body=b'<audio src="/recording.m4a"></audio>', mime='text/html'):
    return SimpleNamespace(url=url, body=body, content_type=mime, status=200)


@pytest.fixture(autouse=True)
def reset_faults(monkeypatch):
    monkeypatch.setattr(C, '_CONTAINMENT_FAILURES', [])


@pytest.fixture
def controllers():
    owned = []

    def make(**kwargs):
        controller = C.MediaCaptureController(**kwargs)
        owned.append(controller)
        return controller

    yield make
    for controller in owned:
        controller.shutdown(2000)
        if shiboken6.isValid(controller):
            controller.deleteLater()
    assert pump(lambda: qthreads.orphans() == 0), 'all real test QThreads must exit'


def test_real_document_parse_is_off_gui_and_signals_return_on_gui(controllers):
    main = threading.get_ident()
    fetch_threads, parse_threads, signals = [], [], []

    def fetch(url, **kwargs):
        fetch_threads.append(threading.get_ident())
        assert callable(kwargs['cancel']) and not kwargs['cancel'].is_set()
        assert 0 < kwargs['timeout'] <= 25 and kwargs['max_bytes'] == 4 * 1024 * 1024
        return response(url, b'<audio src="/audio.m4a"></audio><track src="/zh.vtt"><a href="/notes.pdf">notes</a>')

    def parse(*args, **kwargs):
        parse_threads.append(threading.get_ident())
        return C.discover_document(*args, **kwargs)

    controller = controllers(fetcher=fetch, document_parser=parse)
    controller.candidates_changed.connect(lambda rows: signals.append((threading.get_ident(), rows)))
    generation = controller.start(PAGE)
    assert generation == controller.generation and controller.busy
    assert pump(lambda: not controller.busy)
    assert {row.kind for row in controller.candidates} == {'audio', 'subtitle', 'document'}
    assert fetch_threads == parse_threads and fetch_threads[0] != main
    assert all(ident == main and isinstance(rows, tuple) for ident, rows in signals)
    assert controller.physical_active == 0 and controller.state == 'finished'


def test_extensionless_binary_mime_is_a_fact_not_a_body_download(controllers):
    controller = controllers(fetcher=lambda url, **_: response(url, b'', 'audio/mpeg'))
    statuses = []
    controller.status_changed.connect(statuses.append)
    controller.start('https://cdn.example.test/object?id=3&signature=SECRET')
    assert pump(lambda: not controller.busy)
    assert len(controller.candidates) == 1
    assert controller.candidates[0].kind == 'audio'
    assert controller.candidates[0].evidence == ('http-content-type',)
    assert 'SECRET' not in ''.join(statuses)
    assert any('尚未验证实际传输' in item for item in controller.warnings)


def test_known_direct_link_never_reads_media_while_discovering(controllers):
    def forbidden(*_args, **_kwargs):
        pytest.fail('a direct suffix observation must not fetch the media body')

    controller = controllers(fetcher=forbidden, document_parser=forbidden)
    controller.start('https://cdn.example.test/album.flac?signature=SECRET')
    assert pump(lambda: not controller.busy)
    assert controller.candidates[0].kind == 'audio'
    assert controller.candidates[0].evidence == ('url-format',)
    assert controller.warnings == ('已按链接格式识别；尚未验证实际传输。',)


def test_manifest_expansion_is_explicit_preserves_other_candidates_and_never_fetches_segments(controllers):
    calls = []

    def fetch(url, **_kwargs):
        calls.append(url)
        if url == PAGE:
            return response(url, b'<video src="/master.m3u8"></video><audio src="/podcast.m4a"></audio>')
        assert url == 'https://page.example.test/master.m3u8'
        return response(url, b'#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=640000,RESOLUTION=640x360\n360.m3u8\n',
                        'application/vnd.apple.mpegurl')

    controller = controllers(fetcher=fetch)
    controller.start(PAGE)
    assert pump(lambda: not controller.busy)
    assert calls == [PAGE]
    manifest = next(c for c in controller.candidates if c.kind == 'hls')
    previous = controller.generation
    controller.expand(manifest)
    assert controller.generation > previous
    assert pump(lambda: not controller.busy)
    assert calls == [PAGE, manifest.url]
    assert any(c.url.endswith('podcast.m4a') for c in controller.candidates)
    variant = next(c for c in controller.candidates if c.url.endswith('360.m3u8'))
    assert variant.width == 640 and variant.height == 360 and variant.kind == 'hls'


def test_restarts_coalesce_to_latest_without_freeing_a_running_physical_slot(controllers):
    entered, unblock = threading.Event(), threading.Event()
    calls, active, maximum = [], 0, 0
    lock = threading.Lock()

    def fetch(url, **_kwargs):
        nonlocal active, maximum
        with lock:
            calls.append(url)
            active += 1
            maximum = max(maximum, active)
        try:
            if url.endswith('/old'):
                entered.set()
                assert unblock.wait(3)
            return response(url, f'<audio src="/{url.rsplit("/", 1)[-1]}.m4a"></audio>'.encode())
        finally:
            with lock:
                active -= 1

    controller = controllers(fetcher=fetch)
    try:
        controller.start('https://page.example.test/old')
        assert entered.wait(1)
        for name in ('first', 'second', 'latest'):
            controller.start('https://page.example.test/' + name)
        assert controller.physical_active == 1 and calls == ['https://page.example.test/old']
        unblock.set()
        assert pump(lambda: not controller.busy)
        assert calls == ['https://page.example.test/old', 'https://page.example.test/latest']
        assert maximum == 1 and [c.url for c in controller.candidates] == ['https://page.example.test/latest.m4a']
    finally:
        unblock.set()


def test_cancel_returns_promptly_and_drops_late_candidates_and_external_batches(controllers):
    entered, unblock = threading.Event(), threading.Event()

    def fetch(url, **_kwargs):
        entered.set()
        assert unblock.wait(3)
        return response(url)

    controller = controllers(fetcher=fetch)
    delivered, errors = [], []
    controller.candidates_changed.connect(delivered.append)
    controller.error.connect(errors.append)
    try:
        controller.start(PAGE)
        assert entered.wait(1)
        begin = time.monotonic()
        controller.cancel()
        assert time.monotonic() - begin < .1 and not controller.busy
        assert not controller.add_candidates((MediaCandidate('https://cdn.example.test/stale.m4a', 'audio'),))
        unblock.set()
        assert pump(lambda: controller.physical_active == 0)
        assert delivered == [()] and not errors and not controller.candidates
    finally:
        unblock.set()


def test_parent_deferred_delete_retains_live_thread_until_actual_exit(controllers):
    entered, unblock = threading.Event(), threading.Event()

    def fetch(url, **_kwargs):
        entered.set()
        assert unblock.wait(3)
        return response(url)

    parent = QObject()
    controller = controllers(parent=parent, fetcher=fetch)
    events = []
    controller.candidates_changed.connect(events.append)
    try:
        controller.start(PAGE)
        assert entered.wait(1)
        parent.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        assert not shiboken6.isValid(controller) and controller.closed
        assert qthreads.orphans() == 1
        unblock.set()
        assert pump(lambda: qthreads.orphans() == 0)
        assert events == [()]
    finally:
        unblock.set()


def test_result_receiver_may_synchronously_close_without_late_status_or_busy_callbacks(controllers):
    controller = controllers(fetcher=lambda url, **_: response(url))
    statuses, busy = [], []
    controller.status_changed.connect(statuses.append)
    controller.busy_changed.connect(busy.append)
    controller.candidates_changed.connect(lambda rows: controller.close() if rows else None)
    controller.start(PAGE)
    assert pump(lambda: controller.closed and qthreads.orphans() == 0)
    assert busy == [True]
    assert not any(text.startswith('已发现') for text in statuses)


def test_status_receiver_can_restart_and_only_new_generation_finishes(controllers):
    controller = controllers(fetcher=lambda url, **_: response(url,
        b'<audio src="/new.m4a"></audio>' if url.endswith('/new') else b'<audio src="/old.m4a"></audio>'))
    restarted = []

    def restart(status):
        if status.startswith('已发现') and not restarted:
            restarted.append(True)
            controller.start('https://page.example.test/new')

    controller.status_changed.connect(restart)
    controller.start(PAGE)
    assert pump(lambda: restarted and not controller.busy)
    assert [c.url for c in controller.candidates] == ['https://page.example.test/new.m4a']


def test_deadline_retires_logical_request_but_keeps_physical_call_owned(controllers):
    entered, unblock = threading.Event(), threading.Event()

    def fetch(url, **_kwargs):
        entered.set()
        assert unblock.wait(3)
        return response(url)

    controller = controllers(fetcher=fetch, timeout=.05)
    errors = []
    controller.error.connect(errors.append)
    try:
        controller.start(PAGE)
        assert entered.wait(1)
        assert pump(lambda: controller.state == 'timeout', 1)
        assert not controller.busy and controller.physical_active == 1
        assert len(errors) == 1 and not controller.candidates
        unblock.set()
        assert pump(lambda: controller.physical_active == 0)
        assert len(errors) == 1 and controller.state == 'timeout'
    finally:
        unblock.set()


def test_browser_generation_reset_drops_stale_batch_and_cancel_blocks_default_append(controllers):
    controller = controllers()
    first = controller.reset(PAGE)
    candidate = MediaCandidate('https://cdn.example.test/audio.m4a?signature=SECRET', 'audio')
    assert controller.add_candidates((candidate,), generation=first)
    second = controller.reset('https://page.example.test/next')
    assert second > first and not controller.candidates
    assert not controller.add_candidates((candidate,), generation=first)
    assert controller.add_candidates((candidate,), generation=second)
    controller.cancel()
    assert not controller.add_candidates((candidate,))


def test_merge_keeps_restrictions_and_reports_capacity_without_erasing_existing_rows(controllers):
    controller = controllers(max_candidates=2)
    first = MediaCandidate('https://cdn.example.test/a.m3u8', 'hls', evidence=('dom',))
    second = MediaCandidate('https://cdn.example.test/b.m4a', 'audio')
    controller.add_candidates((first, second))
    controller.add_candidates((replace(first, drm=True, evidence=('manifest',)),
                               MediaCandidate('https://cdn.example.test/c.pdf', 'document')))
    assert len(controller.candidates) == 2 and controller.candidates[0].drm and controller.truncated
    assert set(controller.candidates[0].evidence) == {'dom', 'manifest'}
    assert not controller.add_candidates((object(),)) and len(controller.candidates) == 2


def test_invalid_url_and_foreign_expansion_do_not_replace_current_session(controllers):
    controller = controllers()
    errors = []
    controller.error.connect(errors.append)
    generation = controller.reset(PAGE)
    assert controller.start('https://user:secret@example.test/page') is None
    assert controller.expand(MediaCandidate('https://elsewhere.example.test/foreign.m3u8', 'hls')) is None
    assert controller.generation == generation and controller.url == PAGE and len(errors) == 2


def test_network_strips_only_fragment_preserving_original_signed_query(controllers):
    requested = []
    original = PAGE + '?sig=A%2BB&sig=x%2fy#rd'

    def fetch(url, **kwargs):
        requested.append((url, kwargs['referer']))
        return response(url)

    controller = controllers(fetcher=fetch)
    controller.start(original)
    assert pump(lambda: not controller.busy)
    assert requested == [(PAGE + '?sig=A%2BB&sig=x%2fy', '')]
    assert controller.url == original


def test_expansion_strips_request_and_referer_fragments_without_mutating_candidate(controllers):
    requested = []

    def fetch(url, **kwargs):
        requested.append((url, kwargs['referer']))
        return response(url, b'#EXTM3U\n#EXTINF:1,\na.ts\n#EXT-X-ENDLIST\n',
                        'application/vnd.apple.mpegurl')

    controller = controllers(fetcher=fetch)
    source = PAGE + '?page_sig=KEEP#section'
    candidate = MediaCandidate('https://cdn.example.test/file.m3u8?sig=A%2BB#t=4', 'hls', source_url=source)
    controller.reset(source)
    controller.add_candidates((candidate,))
    controller.expand(candidate)
    assert pump(lambda: not controller.busy)
    assert requested == [('https://cdn.example.test/file.m3u8?sig=A%2BB', PAGE + '?page_sig=KEEP')]
    assert candidate.url.endswith('#t=4') and candidate.source_url.endswith('#section')


def test_real_owned_metadata_and_cancel_reap_children_without_downloading_candidates(controllers, monkeypatch):
    from cozone.core import media_transport as transport
    from tests.test_v027_media_transport import reply, server

    original_run, original_popen = transport._run_owned, transport.subprocess.Popen
    children, requested = [], []
    entered, unblock = threading.Event(), threading.Event()

    def fixture_run(request, **kwargs):
        kwargs['allow_loopback'] = True  # Explicit fixture injection; production defaults remain unchanged.
        return original_run(request, **kwargs)

    def observe(*args, **kwargs):
        process = original_popen(*args, **kwargs)
        children.append(process)
        return process

    def route(handler):
        requested.append(handler.path)
        if handler.path == '/stall':
            handler.send_response(200)
            handler.send_header('Content-Length', '1000000')
            handler.send_header('Content-Type', 'text/html')
            handler.end_headers()
            handler.wfile.write(b'<html>')
            handler.wfile.flush()
            entered.set()
            unblock.wait(3)
            return
        assert handler.path == '/page'
        reply(handler, b'<audio src="/song.m4a"></audio><track src="/zh.vtt">', mime='text/html')

    monkeypatch.setattr(transport, '_run_owned', fixture_run)
    monkeypatch.setattr(transport.subprocess, 'Popen', observe)
    controller = controllers()
    try:
        with server(route) as (url, _seen):
            controller.start(url + '/page')
            assert pump(lambda: not controller.busy, 8)
            assert {c.kind for c in controller.candidates} == {'audio', 'subtitle'}
            assert requested == ['/page'], 'finding media must not download its candidate URLs'
            assert len(children) == 1 and children[0].returncode == 0
            controller.start(url + '/stall#rd')
            assert pump(entered.is_set, 8)
            begin = time.monotonic()
            controller.cancel()
            assert time.monotonic() - begin < .1
            assert pump(lambda: controller.physical_active == 0, 5)
            assert len(children) == 2 and requested == ['/page', '/stall']
            assert all(child.returncode is not None for child in children)
            assert all(child.stdin.closed and child.stdout.closed for child in children)
            assert all(getattr(getattr(child, '_handle', None), 'closed', True) for child in children)
            assert controller.cleanup_confirmed and not controller.candidates
            unblock.set()
    finally:
        unblock.set()


@pytest.mark.parametrize('bad_body', [None, object(), b'x' * (4 * 1024 * 1024 + 1)])
def test_transport_body_contract_failures_never_parse_or_leak_error_urls(controllers, bad_body):
    def parser(*_args, **_kwargs):
        pytest.fail('invalid or oversized metadata must not reach the parser')

    controller = controllers(fetcher=lambda url, **_: response(url, bad_body), document_parser=parser)
    errors = []
    controller.error.connect(errors.append)
    controller.start(PAGE)
    assert pump(lambda: not controller.busy)
    assert not controller.candidates and len(errors) == 1 and 'https://' not in errors[0]


def test_parser_warning_urls_are_redacted_and_truncation_fact_is_retained(controllers):
    rows = tuple(MediaCandidate(f'https://cdn.example.test/{i}.m4a', 'audio') for i in range(3))
    controller = controllers(fetcher=lambda url, **_: response(url), max_candidates=2,
        document_parser=lambda *_a, **_kw: DiscoveryResult(
            rows, ('source https://a.example.test/p?token=SECRET',), True))
    controller.start(PAGE)
    assert pump(lambda: not controller.busy)
    assert len(controller.candidates) == 2 and controller.truncated
    assert 'SECRET' not in controller.warnings[0] and '[redacted]' in controller.warnings[0]


def test_stale_cleanup_failure_blocks_pending_and_future_controllers(controllers):
    entered, unblock = threading.Event(), threading.Event()
    calls = []

    class CleanupError(RuntimeError):
        pass

    def fetch(url, **_kwargs):
        calls.append(url)
        if url == PAGE:
            entered.set()
            assert unblock.wait(3)
            raise CleanupError('child reap unconfirmed https://private.test/path?secret=HIDDEN')
        return response(url)

    controller = controllers(fetcher=fetch)
    already_open = controllers(fetcher=fetch)
    try:
        controller.start(PAGE)
        assert entered.wait(1)
        controller.start('https://page.example.test/replacement')
        unblock.set()
        assert pump(lambda: not controller.busy and controller.physical_active == 0)
        assert calls == [PAGE], 'an unconfirmed old child must prevent a replacement network request'
        next_controller = controllers(fetcher=fetch)
        assert already_open.start('https://page.example.test/already-open') is None
        assert next_controller.start('https://page.example.test/next-window') is None
        assert not controller.shutdown(100) and not next_controller.shutdown(100)
    finally:
        unblock.set()


def test_missing_reply_error_receiver_cannot_clear_new_requests_busy(controllers, monkeypatch):
    entered, unblock = threading.Event(), threading.Event()
    original = C.FnWorker

    class MissingReplyWorker(original):
        def run(self):
            if self.request.url.endswith('/silent'):
                return
            super().run()

    def fetch(url, **_kwargs):
        entered.set()
        assert unblock.wait(3)
        return response(url)

    monkeypatch.setattr(C, 'FnWorker', MissingReplyWorker)
    controller = controllers(fetcher=fetch)
    controller.error.connect(lambda message: controller.start(PAGE) if '未正常交付' in message else None)
    try:
        controller.start('https://page.example.test/silent')
        assert pump(entered.is_set)
        assert controller.busy, 'the previous retirement must not clear a reentrant new request'
        unblock.set()
        assert pump(lambda: not controller.busy and bool(controller.candidates))
    finally:
        unblock.set()


def test_cleanup_failure_after_close_is_retained_process_wide(controllers):
    entered, unblock = threading.Event(), threading.Event()

    class CleanupError(RuntimeError):
        pass

    def fetch(url, **_kwargs):
        entered.set()
        assert unblock.wait(3)
        raise CleanupError('owned child cleanup uncertain')

    controller = controllers(fetcher=fetch)
    try:
        controller.start(PAGE)
        assert entered.wait(1)
        assert not controller.close()
        unblock.set()
        assert pump(lambda: qthreads.orphans() == 0)
        next_controller = controllers(fetcher=lambda url, **_: response(url))
        assert next_controller.start(PAGE) is None
        assert not controller.shutdown(100)
    finally:
        unblock.set()


@pytest.mark.parametrize('proxy', [None, ''])
def test_default_proxy_does_not_add_a_kwarg_to_strict_legacy_fetchers(controllers, proxy):
    calls = []

    def strict_fetch(url, *, referer, cancel, timeout, max_bytes):
        calls.append(url)
        return response(url)

    controller = controllers(fetcher=strict_fetch, proxy=proxy)
    controller.start(PAGE)
    assert pump(lambda: not controller.busy)
    assert calls == [PAGE] and controller.candidates


def test_explicit_proxy_is_frozen_before_reentrant_gui_context_change_and_not_reported(controllers):
    first = 'http://synthetic-user:synthetic-secret@127.0.0.1:8171'
    second = 'http://127.0.0.1:8172'
    observed, messages = [], []

    def fetch(url, **kwargs):
        observed.append(kwargs['proxy'])
        return response(url)

    controller = controllers(fetcher=fetch, proxy=first)
    controller.busy_changed.connect(lambda busy: setattr(controller, '_proxy', second) if busy else None)
    controller.status_changed.connect(messages.append)
    controller.error.connect(messages.append)
    controller.start(PAGE)
    assert pump(lambda: not controller.busy)
    assert observed == [first], 'a queued job must not reread a subsequently changed caller context'
    assert 'synthetic-secret' not in ''.join(messages) and first not in ''.join(messages)


def test_manifest_expansion_uses_the_explicit_proxy_without_automatic_requests(controllers):
    proxy = 'http://127.0.0.1:8173'
    observed = []

    def fetch(url, **kwargs):
        observed.append((url, kwargs['proxy']))
        return response(url, b'#EXTM3U\n#EXTINF:1,\na.ts\n#EXT-X-ENDLIST\n',
                        'application/vnd.apple.mpegurl')

    controller = controllers(fetcher=fetch, proxy=proxy)
    candidate = MediaCandidate('https://cdn.example.test/master.m3u8', 'hls', source_url=PAGE)
    controller.reset(PAGE)
    controller.add_candidates((candidate,))
    assert not observed
    controller.expand(candidate)
    assert pump(lambda: not controller.busy)
    assert observed == [(candidate.url, proxy)]


def test_unsupported_explicit_proxy_never_falls_back_to_direct_or_starts_a_child(controllers, monkeypatch):
    from cozone.core import media_transport as transport

    monkeypatch.setattr(transport, '_run_owned',
                        lambda *_a, **_kw: pytest.fail('unsupported proxy started a worker or direct fallback'))
    controller = controllers(proxy='socks5h://fake-user:FAKE-SECRET@127.0.0.1:9050')
    errors = []
    controller.error.connect(errors.append)
    controller.start(PAGE)
    assert pump(lambda: not controller.busy)
    assert controller.state == 'fault' and not controller.candidates
    assert len(errors) == 1 and 'FAKE-SECRET' not in errors[0]


def test_real_explicit_http_proxy_metadata_and_cancel_reap_the_original_child(controllers, monkeypatch):
    from cozone.core import media_transport as transport
    from tests.test_v027_media_transport import reply, server

    original_run, original_popen = transport._run_owned, transport.subprocess.Popen
    children = []
    entered, unblock = threading.Event(), threading.Event()

    def fixture_run(request, **kwargs):
        kwargs['allow_loopback'] = True
        return original_run(request, **kwargs)

    def observe(*args, **kwargs):
        process = original_popen(*args, **kwargs)
        children.append(process)
        return process

    def proxy_route(handler):
        if handler.path.endswith('/stall'):
            handler.send_response(200)
            handler.send_header('Content-Length', '1000000')
            handler.send_header('Content-Type', 'text/html')
            handler.end_headers()
            handler.wfile.write(b'<html>')
            handler.wfile.flush()
            entered.set()
            unblock.wait(3)
            return
        assert handler.path == 'http://127.0.0.1:9/page?sig=KEEP'
        reply(handler, b'<audio src="/song.m4a"></audio>', mime='text/html')

    monkeypatch.setattr(transport, '_run_owned', fixture_run)
    monkeypatch.setattr(transport.subprocess, 'Popen', observe)
    try:
        with server(proxy_route) as (proxy, seen):
            proxy_with_auth = proxy.replace('http://', 'http://fake-user:fake-password@')
            controller = controllers(proxy=proxy_with_auth)
            controller.start('http://127.0.0.1:9/page?sig=KEEP#rd')
            assert pump(lambda: not controller.busy, 8)
            assert len(controller.candidates) == 1 and controller.candidates[0].kind == 'audio'
            assert seen[0][0] == 'http://127.0.0.1:9/page?sig=KEEP'
            assert seen[0][1]['proxy-authorization'].startswith('Basic ')
            assert not {'cookie', 'authorization'} & set(seen[0][1])
            controller.start('http://127.0.0.1:9/stall')
            assert pump(entered.is_set, 8)
            begin = time.monotonic()
            controller.cancel()
            assert time.monotonic() - begin < .1
            assert pump(lambda: controller.physical_active == 0, 5)
            assert len(children) == 2 and len(seen) == 2
            assert all(child.returncode is not None for child in children)
            assert all(child.stdin.closed and child.stdout.closed for child in children)
            assert all(getattr(getattr(child, '_handle', None), 'closed', True) for child in children)
            assert controller.cleanup_confirmed
            unblock.set()
    finally:
        unblock.set()
