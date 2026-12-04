"""Frozen controller contracts tested with explicit fake rule/parser/results/fetch functions."""
from __future__ import annotations

import threading
import time
from urllib.parse import parse_qs, urlsplit

import pytest
from PySide6.QtWidgets import QApplication

from cozone.core.resource_models import FetchResponse, ResourceHit, ResourceSource, SearchOptions, SearchPage
from cozone.gui import resource_search_controller as C
from cozone.gui import qthreads


@pytest.fixture(scope="module", autouse=True)
def app():
    application = QApplication.instance() or QApplication([])
    yield application
    QApplication.processEvents()


def pump(condition, timeout=4):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        QApplication.processEvents()
        if condition():
            return True
        time.sleep(.005)
    QApplication.processEvents()
    return condition()


@pytest.fixture(autouse=True)
def dependencies(monkeypatch):
    def url(source, keyword, page):
        return f"https://search.example/{source.id}?q={keyword}&page={page}"
    def parse(source, text, page=1, url="", *, stop=None, deadline=None):
        return SearchPage(source.id, (ResourceHit(source.id, text + ":" + str(page), detail_url=url),),
                          page=page, has_more=page < 2)
    monkeypatch.setattr(C, "build_search_url", url)
    monkeypatch.setattr(C, "parse_page", parse)
    monkeypatch.setattr(C, "merge_hits", lambda hits: tuple({h.key: h for h in hits}.values()))
    monkeypatch.setattr(C, "filter_hits", lambda hits, keyword, options, **kwargs: tuple(hits))


def source(ident="a", **kwargs):
    return ResourceSource(ident, ident, "https://search.example/search?q={keyword}", **kwargs)


def fetcher(url, **kwargs):
    keyword = parse_qs(urlsplit(url).query)["q"][0]
    return FetchResponse(url, 200, keyword.encode(), {"content-type": "text/plain; charset=utf-8"})


@pytest.fixture
def controllers():
    owned = []
    def make(*args, **kwargs):
        controller = C.ResourceSearchController(*args, **kwargs)
        owned.append(controller)
        return controller
    yield make
    for controller in owned:
        controller.close()
    assert pump(lambda: qthreads.orphans() == 0, 5), "all owned fake calls must physically exit"


def test_frozen_api_snapshots_pagination_and_no_download_dependency(controllers):
    controller = controllers((source(), source("disabled", enabled=False)), fetcher=fetcher)
    snapshots, pages, finished = [], [], []
    controller.changed.connect(snapshots.append)
    controller.page_ready.connect(lambda page: pages.append((page, controller.hits)))
    controller.finished.connect(lambda: finished.append(True))
    assert controller.state == "idle" and isinstance(controller.hits, tuple)
    controller.start("first")
    assert pump(lambda: controller.state == "finished")
    assert [hit.title for hit in controller.hits] == ["first:1"]
    assert len(pages) == 1 and pages[0][1] == controller.hits and len(finished) == 1
    snapshot = snapshots[-1]
    assert set(snapshot) == {"state", "generation", "keyword", "hits", "total_loaded", "truncated", "sources", "filter_error", "filtering"}
    assert set(snapshot["sources"]["a"]) == {"state", "page", "count", "error", "has_more"}
    assert snapshot["sources"]["disabled"]["state"] == "disabled"
    # Snapshot is detached: a UI modifying its dictionary cannot mutate the controller.
    snapshot["sources"]["a"]["count"] = 999
    controller.load_more()
    assert pump(lambda: controller.state == "finished" and len(controller.hits) == 2)
    assert [h.title for h in controller.hits] == ["first:1", "first:2"]
    assert len(finished) == 2
    controller.load_more()
    assert pump(lambda: controller.state == "finished")
    assert len(controller.hits) == 2


def test_pause_lets_current_finish_without_launching_next(controllers):
    entered, unblock = threading.Event(), threading.Event()
    calls = []
    def blocked(url, **kwargs):
        calls.append(url)
        entered.set()
        unblock.wait(2)
        return fetcher(url, **kwargs)
    controller = controllers((source(), source("b")), fetcher=blocked)
    try:
        controller.start("pause")
        assert entered.wait(1)
        controller.pause()
        unblock.set()
        assert pump(lambda: bool(controller.hits) and not controller._workers)
        assert controller.state == "paused" and len(calls) == 1
        controller.resume()
        assert pump(lambda: controller.state == "finished")
        assert len(calls) == 2 and len(controller.hits) == 2
    finally:
        unblock.set()


def test_restart_retains_physical_slot_and_stale_result_cannot_fill(controllers):
    entered, unblock = threading.Event(), threading.Event()
    calls = []
    active = 0
    maximum = 0
    lock = threading.Lock()
    def blocked(url, **kwargs):
        nonlocal active, maximum
        with lock:
            active += 1
            maximum = max(maximum, active)
            calls.append(url)
        try:
            if "q=old" in url:
                entered.set()
                unblock.wait(3)  # deliberately ignores stop to model a physical call still alive
            return fetcher(url, **kwargs)
        finally:
            with lock:
                active -= 1
    controller = controllers((source(),), fetcher=blocked)
    try:
        controller.start("old")
        assert entered.wait(1)
        for keyword in ("new1", "new2", "newest"):
            controller.start(keyword)
            QApplication.processEvents()
        assert len(calls) == 1 and len(controller._workers) == 1 and len(controller._pending) == 1
        unblock.set()
        assert pump(lambda: controller.state == "finished")
        assert [h.title for h in controller.hits] == ["newest:1"]
        assert maximum == 1 and len(calls) == 2
    finally:
        unblock.set()


def test_cancel_close_reopen_no_stale_fill(controllers):
    entered, unblock = threading.Event(), threading.Event()
    def blocked(url, **kwargs):
        entered.set()
        unblock.wait(3)
        return fetcher(url, **kwargs)
    old = controllers((source(),), fetcher=blocked)
    events = []
    old.page_ready.connect(events.append)
    try:
        old.start("old")
        assert entered.wait(1)
        start = time.monotonic()
        old.cancel()
        old.close()
        old.close()
        assert time.monotonic() - start < .1
        assert old.state == "closed" and qthreads.orphans() >= 1
        fresh = controllers((source(),), fetcher=fetcher)
        fresh.start("reopened")
        assert pump(lambda: fresh.state == "finished")
        unblock.set()
        assert pump(lambda: qthreads.orphans() == 0)
        assert old.hits == () and not events
        assert [h.title for h in fresh.hits] == ["reopened:1"]
    finally:
        unblock.set()


def test_proxy_required_not_ready_is_error_no_direct_fallback(controllers):
    called = []
    controller = controllers((source(needs_proxy=True),), fetcher=lambda *a, **k: called.append(True))
    pages = []
    controller.page_ready.connect(pages.append)
    controller.start("x")
    assert pump(lambda: controller.state == "finished")
    assert not called and pages and "代理" in pages[0].error and controller.hits == ()


def test_proxy_lease_release_only_after_real_fetch_returns(controllers):
    entered, unblock = threading.Event(), threading.Event()
    acquired, released, endpoints = [], [], []
    class Lease:
        endpoint = "http://core:secret@127.0.0.1:1234"
        epoch = 8
        def release(self):
            released.append(threading.get_ident())
    def provider():
        acquired.append(threading.get_ident())
        return Lease()
    def blocked(url, **kwargs):
        endpoints.append(kwargs["proxy_url"])
        entered.set()
        unblock.wait(3)
        return fetcher(url, **kwargs)
    controller = controllers((source(needs_proxy=True),), fetcher=blocked, proxy_provider=provider)
    try:
        controller.start("lease")
        assert entered.wait(1)
        assert acquired and acquired[0] != threading.get_ident() and not released
        controller.cancel()
        QApplication.processEvents()
        assert not released and controller._workers
        unblock.set()
        assert pump(lambda: not controller._workers)
        assert released == acquired and endpoints == [Lease.endpoint] and not controller.hits
    finally:
        unblock.set()


def test_parsing_merging_filtering_execute_off_gui_and_errors_are_visible(monkeypatch, controllers):
    gui_thread = threading.get_ident()
    entered, unblock = threading.Event(), threading.Event()
    def filtered(hits, keyword, options, **kwargs):
        assert threading.get_ident() != gui_thread
        entered.set()
        unblock.wait(2)
        return tuple(hits)
    def parsed(s, text, page=1, url="", *, stop=None, deadline=None):
        assert threading.get_ident() != gui_thread
        return SearchPage(s.id, (ResourceHit(s.id, text),), page)
    monkeypatch.setattr(C, "parse_page", parsed)
    monkeypatch.setattr(C, "filter_hits", filtered)
    controller = controllers((source(),), fetcher=fetcher)
    try:
        controller.start("async")
        assert entered.wait(1)
        t0 = time.monotonic()
        controller.pause()
        QApplication.processEvents()
        assert time.monotonic() - t0 < .1 and controller.state == "paused"
        unblock.set()
        controller.resume()
        assert pump(lambda: controller.state == "finished")
    finally:
        unblock.set()
    monkeypatch.setattr(C, "parse_page", lambda *a, **k: (_ for _ in ()).throw(ImportError("fake missing")))
    pages = []
    controller.page_ready.connect(pages.append)
    controller.start("missing")
    assert pump(lambda: controller.state == "finished")
    assert pages[0].error and controller.hits == ()


def test_result_bound_and_set_sources_invalidate_old_work(monkeypatch, controllers):
    monkeypatch.setattr(C, "parse_page", lambda s, text, page=1, url="", *, stop=None, deadline=None: SearchPage(
        s.id, tuple(ResourceHit(s.id, str(i)) for i in range(10)), page, True))
    controller = controllers((source(), source("b")), fetcher=fetcher)
    controller.start("limit", SearchOptions(max_results=3))
    assert pump(lambda: controller.state == "finished")
    assert len(controller.hits) == 3 and controller._truncated
    controller.load_more()
    assert len(controller._pending) == 0
    controller.set_sources((source("new"),))
    assert controller.state == "idle" and controller.sources[0].id == "new" and controller.hits == ()
    with pytest.raises(ValueError):
        controller.set_sources((source(), source()))
    with pytest.raises(ValueError):
        controller.start("", SearchOptions())


def test_shutdown_confirms_real_call_and_lease_exit(controllers):
    entered, released = threading.Event(), threading.Event()
    class Lease:
        endpoint = "http://127.0.0.1:1234"
        def release(self):
            released.set()
    def cooperative(url, **kwargs):
        entered.set()
        while not kwargs["stop"]():
            time.sleep(.005)
        # Physical cleanup tail must complete before shutdown reports true.
        time.sleep(.05)
        return fetcher(url, **kwargs)
    controller = controllers((source(needs_proxy=True),), fetcher=cooperative, proxy_provider=Lease)
    controller.start("shutdown")
    assert entered.wait(1)
    assert controller.shutdown(1000) is True
    assert released.is_set() and controller.state == "closed"
    assert controller.shutdown(0) is True


def test_shutdown_reaps_real_transport_before_releasing_core(monkeypatch, controllers):
    from tests.test_v026_resource_transport import server
    from cozone.core import resource_transport as transport
    entered, end, released = threading.Event(), threading.Event(), threading.Event()
    processes = []
    original = transport.subprocess.Popen
    def launch(*args, **kwargs):
        process = original(*args, **kwargs)
        processes.append(process)
        return process
    monkeypatch.setattr(transport.subprocess, "Popen", launch)
    def blocked(h):
        h.send_response(200)
        h.send_header("Content-Length", "20")
        h.end_headers()
        h.wfile.flush()
        entered.set()
        end.wait(3)
    try:
        with server(blocked) as (url, _):
            class Lease:
                endpoint = url
                def release(self):
                    assert processes and all(p.poll() is not None and p.stdin.closed and p.stdout.closed for p in processes)
                    released.set()
            monkeypatch.setattr(C, "build_search_url", lambda *args: url + "/query")
            def local_fetch(url, **kwargs):
                return transport.fetch(url, allow_loopback=True, **kwargs)
            controller = controllers((ResourceSource("a", "a", url, needs_proxy=True),),
                                     fetcher=local_fetch, proxy_provider=Lease)
            controller.start("owned")
            assert entered.wait(2)
            assert controller.shutdown(2000) is True
            assert released.is_set() and not controller.hits
            end.set()
    finally:
        end.set()


def test_shutdown_timeout_reports_still_running_instead_of_fake_success(controllers):
    entered, unblock = threading.Event(), threading.Event()
    def uncooperative(url, **kwargs):
        entered.set()
        unblock.wait(3)
        return fetcher(url, **kwargs)
    controller = controllers((source(),), fetcher=uncooperative)
    try:
        controller.start("blocked")
        assert entered.wait(1)
        assert controller.shutdown(20) is False
        assert controller._closing_workers
        unblock.set()
        assert controller.shutdown(1000) is True
    finally:
        unblock.set()


def test_filter_receives_stop_and_deadline_and_shutdown_waits(monkeypatch, controllers):
    entered, left = threading.Event(), threading.Event()
    class ResourceRegexCancelled(Exception):
        pass
    def filtered(hits, keyword, options, *, stop, deadline):
        assert deadline > time.monotonic()
        entered.set()
        while not stop():
            time.sleep(.005)
        left.set()
        raise ResourceRegexCancelled("正则已取消")
    monkeypatch.setattr(C, "filter_hits", filtered)
    controller = controllers((source(),), fetcher=fetcher)
    controller.start("regex", SearchOptions(regex="(a+)+$"))
    assert entered.wait(1)
    assert controller.shutdown(1000) is True
    assert left.is_set() and controller.hits == ()


def test_refilter_real_common_regex_invalid_and_clear_without_network(monkeypatch, controllers):
    from cozone.core.resource_results import filter_hits as real_filter
    calls = []
    monkeypatch.setattr(C, "filter_hits", real_filter)
    monkeypatch.setattr(C, "parse_page", lambda s, text, page=1, url="", *, stop=None, deadline=None: SearchPage(
        s.id, tuple(ResourceHit(s.id, title) for title in ("movie 720p", "movie 1080p", "movie 2160p")), page))
    def counted(url, **kwargs):
        calls.append(url)
        return fetcher(url, **kwargs)
    controller = controllers((source(),), fetcher=counted)
    snapshots = []
    controller.changed.connect(snapshots.append)
    controller.start("movie")
    assert pump(lambda: controller.state == "finished")
    raw = controller._raw
    controller.refilter(SearchOptions(regex=r"(?:720|1080)p$"))
    assert pump(lambda: controller.state == "finished" and not snapshots[-1]["filtering"])
    assert [h.title for h in controller.hits] == ["movie 720p", "movie 1080p"]
    previous = controller.hits
    controller.refilter(SearchOptions(regex="["))
    assert pump(lambda: controller.state == "finished")
    assert controller.hits == previous and snapshots[-1]["filter_error"]
    assert "正则" in snapshots[-1]["filter_error"]
    controller.refilter(SearchOptions(regex=""))
    assert pump(lambda: controller.state == "finished")
    assert len(controller.hits) == 3 and not snapshots[-1]["filter_error"]
    assert len(calls) == 1 and controller._raw == raw and snapshots[-1]["keyword"] == "movie"


def test_initial_regex_failure_preserves_fetched_raw_for_refilter(monkeypatch, controllers):
    from cozone.core.resource_results import filter_hits as real_filter
    monkeypatch.setattr(C, "filter_hits", real_filter)
    calls = []
    def counted(url, **kwargs):
        calls.append(url)
        return fetcher(url, **kwargs)
    controller = controllers((source(),), fetcher=counted)
    snapshots = []
    controller.changed.connect(snapshots.append)
    controller.start("movie", SearchOptions(regex="["))
    assert pump(lambda: controller.state == "finished")
    assert controller.hits == () and len(controller._raw) == 1 and snapshots[-1]["filter_error"]
    controller.refilter(SearchOptions())
    assert pump(lambda: controller.state == "finished")
    assert [h.title for h in controller.hits] == ["movie:1"] and len(calls) == 1


def test_refilter_coalesces_latest_generation_while_physical_filter_retires(monkeypatch, controllers):
    entered, unblock = threading.Event(), threading.Event()
    calls = []
    active = 0
    maximum = 0
    def filtered(hits, keyword, options, **kwargs):
        nonlocal active, maximum
        active += 1
        maximum = max(maximum, active)
        calls.append(options.regex)
        try:
            if options.regex == "old":
                entered.set()
                unblock.wait(3)  # deliberately ignore stop; the physical slot must remain occupied
            return tuple(ResourceHit(h.source_id, options.regex or h.title) for h in hits)
        finally:
            active -= 1
    monkeypatch.setattr(C, "filter_hits", filtered)
    controller = controllers((source(),), fetcher=fetcher)
    try:
        controller.start("movie")
        assert pump(lambda: controller.state == "finished")
        raw = controller._raw
        calls.clear()
        controller.refilter(SearchOptions(regex="old"))
        assert entered.wait(1)
        for regex in ("intermediate1", "intermediate2", "latest"):
            controller.refilter(SearchOptions(regex=regex))
            QApplication.processEvents()
        assert len(controller._workers) == 1 and controller._pending_filter[-1].regex == "latest"
        assert calls == ["old"]
        unblock.set()
        assert pump(lambda: controller.state == "finished")
        assert [h.title for h in controller.hits] == ["latest"]
        assert calls == ["old", "latest"] and maximum == 1 and controller._raw == raw
    finally:
        unblock.set()


def test_refilter_real_regex_timeout_and_close_reap_children(monkeypatch, controllers):
    from cozone.core import resource_results as results
    processes = []
    launched = threading.Event()
    original = results.subprocess.Popen
    def launch(*args, **kwargs):
        process = original(*args, **kwargs)
        processes.append(process)
        launched.set()
        return process
    monkeypatch.setattr(results.subprocess, "Popen", launch)
    monkeypatch.setattr(C, "filter_hits", results.filter_hits)
    monkeypatch.setattr(C, "parse_page", lambda s, text, page=1, url="", *, stop=None, deadline=None: SearchPage(
        s.id, (ResourceHit(s.id, "movie " + "a" * 100 + "!"),), page))
    controller = controllers((source(),), fetcher=fetcher)
    snapshots = []
    controller.changed.connect(snapshots.append)
    controller.start("movie")
    assert pump(lambda: controller.state == "finished")
    previous = controller.hits
    controller.refilter(SearchOptions(regex=r"(a+)+$"))
    assert pump(lambda: controller.state == "finished", 4)
    assert controller.hits == previous and "超时" in snapshots[-1]["filter_error"]
    assert processes and all(p.poll() is not None for p in processes)
    launched.clear()
    controller.refilter(SearchOptions(regex=r"(a+)+$"))
    assert launched.wait(1)
    t0 = time.monotonic()
    controller.close()
    assert time.monotonic() - t0 < .1
    assert controller.shutdown(1500) is True
    assert all(p.poll() is not None for p in processes)
    assert all(stream.closed for p in processes for stream in (p.stdin, p.stdout, p.stderr) if stream is not None)


def test_refilter_from_paused_preserves_pause_without_launching_queued_sources(monkeypatch, controllers):
    entered, unblock = threading.Event(), threading.Event()
    calls = []
    def blocked(url, **kwargs):
        calls.append(url)
        entered.set()
        unblock.wait(2)
        return fetcher(url, **kwargs)
    controller = controllers((source(), source("b")), fetcher=blocked)
    try:
        controller.start("movie")
        assert entered.wait(1)
        controller.pause()
        unblock.set()
        assert pump(lambda: len(controller.hits) == 1 and not controller._workers)
        controller.refilter(SearchOptions(regex="local"))
        assert pump(lambda: not controller._filtering)
        assert controller.state == "paused" and len(calls) == 1 and len(controller._raw) == 1
        controller.resume()
        assert pump(lambda: controller.state == "finished")
        assert len(calls) == 1  # refilter is never an implicit network continuation
    finally:
        unblock.set()


def test_resolve_details_loopback_real_transport_and_parser_preserves_old_selection(monkeypatch, controllers):
    from tests.test_v026_resource_transport import server, reply
    from cozone.core.resource_transport import fetch
    from cozone.core.resource_parsers import parse_page, parse_detail
    magnet = "magnet:?xt=urn:btih:" + "a" * 40
    def routes(h):
        if h.path == "/list":
            reply(h, body=b'<article><a href="/detail/1">movie item</a></article>')
        else:
            reply(h, body=('<h1>movie item</h1><a href="' + magnet + '">download</a>').encode())
    with server(routes) as (url, seen):
        monkeypatch.setattr(C, "build_search_url", lambda *args: url + "/list")
        monkeypatch.setattr(C, "parse_page", parse_page)
        monkeypatch.setattr(C, "parse_detail", parse_detail)
        controller = controllers((ResourceSource("local", "local", url, division="<article"),),
                                 fetcher=lambda url, **kw: fetch(url, allow_loopback=True, **kw))
        snapshots, pages = [], []
        controller.changed.connect(snapshots.append)
        controller.page_ready.connect(pages.append)
        controller.start("movie")
        assert pump(lambda: controller.state == "finished")
        assert len(controller.hits) == 1 and not controller.hits[0].downloadable
        old_key = controller.hits[0].key
        old_generation = controller.generation
        token = controller.resolve_details((old_key,))
        assert token == controller.generation == old_generation + 1
        assert controller.state == "resolving"
        assert pump(lambda: controller.state == "finished")
        hit = controller.hits[0]
        assert hit.downloadable and hit.key == "bt:" + "a" * 40 and old_key in hit.origin_keys
        assert controller.detail_results[old_key] == (hit,) and not controller.detail_errors
        assert len(seen) == 2 and len(pages) == 1  # detail completion is not a fabricated SearchPage
        assert set(snapshots[-1]) == {"state", "generation", "keyword", "hits", "total_loaded", "truncated",
                                      "sources", "filter_error", "filtering"}
        copy = controller.detail_results
        copy.clear()
        assert controller.detail_results[old_key] == (hit,)


@pytest.mark.parametrize("detail_url", ["https://evil.example/private", "http://127.0.0.1:9/private",
                                        "https://user:secret@search.example/private", "file:///private"])
def test_resolve_details_rejects_unconfigured_origins_before_fetch(monkeypatch, controllers, detail_url):
    calls = []
    monkeypatch.setattr(C, "parse_page", lambda s, text, page=1, url="", *, stop=None, deadline=None: SearchPage(
        s.id, (ResourceHit(s.id, "movie", detail_url=detail_url),), page))
    def counted(url, **kwargs):
        calls.append(url)
        return fetcher(url, **kwargs)
    controller = controllers((source(),), fetcher=counted)
    controller.start("movie")
    assert pump(lambda: controller.state == "finished")
    original = controller.hits
    key = original[0].key
    controller.resolve_details((key,))
    assert pump(lambda: controller.state == "finished")
    assert len(calls) == 1 and controller.hits == original and controller._raw == original
    assert key in controller.detail_errors and not controller.detail_results
    assert controller._statuses["a"]["error"]
    with pytest.raises(ValueError):
        controller.resolve_details(("result:not-loaded",))


def test_resolve_details_keeps_all_distinct_magnets_not_first_or_all_downloaded(monkeypatch, controllers):
    old = ResourceHit("a", "movie", detail_url="https://search.example/detail/1")
    monkeypatch.setattr(C, "parse_page", lambda s, text, page=1, url="", *, stop=None, deadline=None: SearchPage(s.id, (old,), page))
    candidates = tuple(ResourceHit("a", "movie " + str(i), magnet="magnet:?xt=urn:btih:" + digit * 40)
                       for i, digit in enumerate(("a", "b")))
    monkeypatch.setattr(C, "parse_detail", lambda *args, **kwargs: candidates)
    controller = controllers((source(),), fetcher=lambda url, **kwargs: FetchResponse(url, 200, b"detail"))
    controller.start("movie")
    assert pump(lambda: controller.state == "finished")
    controller.resolve_details((old.key,))
    assert pump(lambda: controller.state == "finished")
    assert len(controller._raw) == len(controller.hits) == len(controller.detail_results[old.key]) == 2
    assert {hit.key for hit in controller.hits} == {"bt:" + "a" * 40, "bt:" + "b" * 40}
    assert all(old.key in hit.origin_keys for hit in controller.hits)
    assert not hasattr(controller, "download_requested")  # controller resolves metadata, not admission


@pytest.mark.parametrize("hash_digits", [("a",), ("a", "b")], ids=("unique-may-inherit", "multi-must-stay-unknown"))
def test_real_detail_parser_does_not_spread_parent_size_date_to_multiple_hashes(monkeypatch, controllers, hash_digits):
    from cozone.core.resource_parsers import parse_detail as real_parse_detail
    old = ResourceHit("a", "movie", detail_url="https://search.example/detail/1",
                      size_bytes=3 * 1024 ** 3, raw_size="3GB", date_text="2026-11-14")
    html = '<h1>movie</h1>' + ''.join(
        '<a href="magnet:?xt=urn:btih:' + digit * 40 + '">movie candidate ' + digit + '</a>'
        for digit in hash_digits)
    monkeypatch.setattr(C, "parse_page", lambda s, text, page=1, url="", *, stop=None, deadline=None: SearchPage(s.id, (old,), page))
    monkeypatch.setattr(C, "parse_detail", real_parse_detail)
    controller = controllers((source(),), fetcher=lambda url, **kwargs: FetchResponse(url, 200, html.encode()))
    controller.start("movie")
    assert pump(lambda: controller.state == "finished")
    assert controller.hits[0].size_bytes == 3 * 1024 ** 3
    controller.resolve_details((old.key,))
    assert pump(lambda: controller.state == "finished")
    candidates = controller.detail_results[old.key]
    assert len(candidates) == len(controller._raw) == len(controller.hits) == len(hash_digits)
    assert {hit.key for hit in candidates} == {"bt:" + digit * 40 for digit in hash_digits}
    assert all(old.key in hit.origin_keys for hit in candidates)
    if len(hash_digits) == 1:
        assert candidates[0].size_bytes == old.size_bytes
        assert candidates[0].raw_size == "movie movie candidate a"  # parser's explicit raw text wins over parent fallback
        assert candidates[0].date_text == old.date_text
    else:
        for hit in (*candidates, *controller._raw, *controller.hits):
            assert hit.size_bytes is None and hit.raw_size == "" and hit.date_text == ""


def test_unique_detail_candidate_can_inherit_missing_list_metadata(monkeypatch, controllers):
    old = ResourceHit("a", "movie", detail_url="https://search.example/detail/1",
                      size_bytes=3 * 1024 ** 3, raw_size="3GB", date_text="2026-11-14")
    monkeypatch.setattr(C, "parse_page", lambda s, text, page=1, url="", *, stop=None, deadline=None: SearchPage(s.id, (old,), page))
    monkeypatch.setattr(C, "parse_detail", lambda s, text, url="", *, stop=None, deadline=None: (
        ResourceHit(s.id, "movie", magnet="magnet:?xt=urn:btih:" + "a" * 40),))
    controller = controllers((source(),), fetcher=lambda url, **kw: FetchResponse(url, 200, b"detail"))
    controller.start("movie")
    assert pump(lambda: controller.state == "finished")
    controller.resolve_details((old.key,))
    assert pump(lambda: controller.state == "finished")
    candidate, = controller.detail_results[old.key]
    assert candidate.size_bytes == old.size_bytes and candidate.raw_size == old.raw_size
    assert candidate.date_text == old.date_text and old.key in candidate.origin_keys


def test_resolve_details_generation_cancels_old_physical_call_without_early_lease_release(monkeypatch, controllers):
    entered, unblock = threading.Event(), threading.Event()
    acquired, released = [], []
    old = ResourceHit("a", "movie", detail_url="https://search.example/detail/1")
    monkeypatch.setattr(C, "parse_page", lambda s, text, page=1, url="", *, stop=None, deadline=None: SearchPage(
        s.id, (old if text == "movie" else ResourceHit(s.id, text),), page))
    monkeypatch.setattr(C, "parse_detail", lambda *a, **kw: pytest.fail("cancelled old response must not parse"))
    class Lease:
        endpoint = "http://127.0.0.1:1234"
        def __init__(self):
            self.token = len(acquired)
            acquired.append(self.token)
        def release(self):
            released.append(self.token)
    def blocked(url, **kwargs):
        if "/detail/" in url:
            entered.set()
            unblock.wait(3)
            return FetchResponse(url, 200, b"stale")
        return fetcher(url, **kwargs)
    controller = controllers((source(needs_proxy=True),), fetcher=blocked, proxy_provider=Lease)
    try:
        controller.start("movie")
        assert pump(lambda: controller.state == "finished")
        token = controller.resolve_details((old.key,))
        assert pump(entered.is_set)
        assert len(acquired) == 2 and len(released) == 1
        controller.start("new")
        QApplication.processEvents()
        assert controller.generation > token and len(controller._workers) == 1
        assert len(released) == 1  # logical start/cancel did not release the old physical lease
        unblock.set()
        assert pump(lambda: controller.state == "finished")
        assert [h.title for h in controller.hits] == ["new"]
        assert not controller.detail_results and not controller.detail_errors
        assert len(acquired) == len(released) == 3
    finally:
        unblock.set()


def test_resolve_details_repeated_same_keys_use_latest_generation_only(monkeypatch, controllers):
    entered, unblock = threading.Event(), threading.Event()
    old = ResourceHit("a", "movie", detail_url="https://search.example/detail/1")
    calls, parsed = [], []
    monkeypatch.setattr(C, "parse_page", lambda s, text, page=1, url="", *, stop=None, deadline=None: SearchPage(s.id, (old,), page))
    def detail(s, text, url="", *, stop=None, deadline=None):
        parsed.append(text)
        return (ResourceHit(s.id, "movie", magnet="magnet:?xt=urn:btih:" + "b" * 40),)
    monkeypatch.setattr(C, "parse_detail", detail)
    def blocked(url, **kwargs):
        if "/detail/" in url:
            calls.append(url)
            if len(calls) == 1:
                entered.set()
                unblock.wait(3)
                return FetchResponse(url, 200, b"stale")
            return FetchResponse(url, 200, b"latest")
        return fetcher(url, **kwargs)
    controller = controllers((source(),), fetcher=blocked)
    try:
        controller.start("movie")
        assert pump(lambda: controller.state == "finished")
        first = controller.resolve_details((old.key,))
        assert pump(entered.is_set)
        latest = controller.resolve_details((old.key,))
        QApplication.processEvents()
        assert latest > first and len(calls) == 1 and len(controller._workers) == 1
        unblock.set()
        assert pump(lambda: controller.state == "finished")
        assert controller.generation == latest and parsed == ["latest"]
        assert controller.detail_results[old.key][0].key == "bt:" + "b" * 40
    finally:
        unblock.set()


def test_resolve_details_real_blocked_child_shutdown_reaps_before_lease_release(monkeypatch, controllers):
    from tests.test_v026_resource_transport import server, reply
    from cozone.core import resource_transport as transport
    entered, end = threading.Event(), threading.Event()
    processes, releases = [], []
    original = transport.subprocess.Popen
    def launch(*args, **kwargs):
        p = original(*args, **kwargs)
        processes.append(p)
        return p
    monkeypatch.setattr(transport.subprocess, "Popen", launch)
    def routes(h):
        if urlsplit(h.path).path == "/list":
            reply(h, body=b"movie")
        else:
            h.send_response(200)
            h.send_header("Content-Length", "20")
            h.end_headers()
            h.wfile.flush()
            entered.set()
            end.wait(3)
    try:
        with server(routes) as (url, _):
            old = ResourceHit("a", "movie", detail_url=url + "/detail/1")
            monkeypatch.setattr(C, "build_search_url", lambda *a: url + "/list")
            monkeypatch.setattr(C, "parse_page", lambda s, text, page=1, url="", *, stop=None, deadline=None: SearchPage(s.id, (old,), page))
            class Lease:
                endpoint = url
                def release(self):
                    assert all(p.poll() is not None and p.stdin.closed and p.stdout.closed for p in processes)
                    releases.append(True)
            controller = controllers((ResourceSource("a", "a", url, needs_proxy=True),),
                fetcher=lambda url, **kw: transport.fetch(url, allow_loopback=True, **kw), proxy_provider=Lease)
            controller.start("movie")
            assert pump(lambda: controller.state == "finished")
            controller.resolve_details((old.key,))
            assert pump(entered.is_set)
            assert len(releases) == 1
            assert controller.shutdown(1500) is True
            assert len(releases) == 2 and not controller.detail_results
            assert len(processes) == 2 and all(p.poll() is not None for p in processes)
            end.set()
    finally:
        end.set()


def test_browser_required_routes_to_lazy_dynamic_backend_off_gui(monkeypatch, controllers):
    calls, releases = [], []
    dynamic = source(web2="TRUE", needs_proxy=True)
    class Lease:
        endpoint = "http://core:secret@127.0.0.1:1234"
        def release(self):
            releases.append(True)
    def browser(s, url, **kwargs):
        assert threading.get_ident() != gui_thread
        assert s is dynamic and kwargs["allow_loopback"] is False
        assert kwargs["proxy_url"] == Lease.endpoint and kwargs["allowed_origins"] == ("https://search.example",)
        assert callable(kwargs["stop"]) and kwargs["deadline"] > time.monotonic()
        assert not releases
        calls.append(url)
        return FetchResponse(url, 200, b"dynamic movie")
    gui_thread = threading.get_ident()
    monkeypatch.setattr(C, "fetch_browser", browser)
    monkeypatch.setattr(C, "fetch", lambda *a, **kw: pytest.fail("browser source must not silently use static HTTP"))
    controller = controllers((dynamic,), proxy_provider=Lease)
    controller.start("movie")
    assert pump(lambda: controller.state == "finished")
    assert len(calls) == len(releases) == 1
    assert [hit.title for hit in controller.hits] == ["dynamic movie:1"]


def test_browser_required_detail_uses_same_dynamic_route_and_origin_guard(monkeypatch, controllers):
    calls = []
    old = ResourceHit("a", "movie", detail_url="https://search.example/detail/1")
    monkeypatch.setattr(C, "parse_page", lambda s, text, page=1, url="", *, stop=None, deadline=None: SearchPage(s.id, (old,), page))
    monkeypatch.setattr(C, "parse_detail", lambda s, text, url="", *, stop=None, deadline=None: (
        ResourceHit(s.id, "movie", magnet="magnet:?xt=urn:btih:" + "a" * 40),))
    def browser(s, url, **kwargs):
        calls.append((s, url, kwargs))
        return FetchResponse(url, 200, b"rendered")
    monkeypatch.setattr(C, "fetch_browser", browser)
    monkeypatch.setattr(C, "fetch", lambda *a, **kw: pytest.fail("no static detail fallback"))
    controller = controllers((source(web2="TRUE"),))
    controller.start("movie")
    assert pump(lambda: controller.state == "finished")
    token = controller.resolve_details((old.key,))
    assert pump(lambda: controller.state == "finished")
    assert controller.generation == token and len(calls) == 2
    assert controller.detail_results[old.key][0].downloadable
    assert all(call[2]["allow_loopback"] is False and call[2]["allowed_origins"] == ("https://search.example",) for call in calls)
    monkeypatch.setattr(C, "build_search_url", lambda *args: "https://evil.example/query")
    controller.start("foreign")
    assert pump(lambda: controller.state == "finished")
    assert len(calls) == 2 and controller._statuses["a"]["error"]


@pytest.mark.parametrize("message", [
    "动态资源浏览器仅 full 构建可用；lite/未知构建不可用",
    "当前full构建缺少Qt WebEngine，动态资源浏览器不可用",
    "动态浏览器需要 Windows 严格 Job 隔离，当前平台失败关闭",
])
def test_browser_capability_errors_are_explicit_without_http_fallback(monkeypatch, controllers, message):
    def browser(*args, **kwargs):
        raise C.ResourceFetchError(message)
    monkeypatch.setattr(C, "fetch_browser", browser)
    monkeypatch.setattr(C, "fetch", lambda *a, **kw: pytest.fail("capability failure must not fall back to HTTP"))
    controller = controllers((source(web2="TRUE"),))
    pages = []
    controller.page_ready.connect(pages.append)
    controller.start("movie")
    assert pump(lambda: controller.state == "finished")
    assert pages[0].error == message and controller.hits == ()


def test_browser_missing_module_is_lazy_precise_error(monkeypatch, controllers):
    import sys
    monkeypatch.setitem(sys.modules, "cozone.core.resource_browser", None)
    monkeypatch.setattr(C, "fetch", lambda *a, **kw: pytest.fail("missing browser must not use HTTP"))
    controller = controllers((source(web2="TRUE"),))
    pages = []
    controller.page_ready.connect(pages.append)
    controller.start("movie")
    assert pump(lambda: controller.state == "finished")
    assert "full" in pages[0].error and "缺少浏览器组件" in pages[0].error


def test_browser_disabled_source_stays_disabled(monkeypatch, controllers):
    monkeypatch.setattr(C, "fetch_browser", lambda *a, **kw: pytest.fail("do not enable upstream disabled browser source"))
    monkeypatch.setattr(C, "fetch", lambda *a, **kw: pytest.fail("disabled source cannot use HTTP either"))
    controller = controllers((source(web2="TRUE", enabled=False),))
    controller.start("movie")
    assert pump(lambda: controller.state == "finished")
    assert not controller.sources[0].enabled and controller._statuses["a"]["state"] == "disabled"


def test_browser_cancel_restart_keeps_physical_slot_and_actual_lease(monkeypatch, controllers):
    entered, unblock = threading.Event(), threading.Event()
    calls, acquired, released = [], [], []
    class Lease:
        endpoint = "http://127.0.0.1:1234"
        def __init__(self):
            self.token = len(acquired)
            acquired.append(self.token)
        def release(self):
            released.append(self.token)
    def browser(s, url, **kwargs):
        calls.append(url)
        if "q=old" in url:
            entered.set()
            unblock.wait(3)  # backend cleanup may outlast logical cancellation
        keyword = parse_qs(urlsplit(url).query)["q"][0]
        return FetchResponse(url, 200, keyword.encode())
    monkeypatch.setattr(C, "fetch_browser", browser)
    monkeypatch.setattr(C, "fetch", lambda *a, **kw: pytest.fail("no HTTP fallback on browser cancel"))
    controller = controllers((source(web2="TRUE", needs_proxy=True),), proxy_provider=Lease)
    try:
        controller.start("old")
        assert entered.wait(1)
        controller.start("new")
        QApplication.processEvents()
        assert len(calls) == len(acquired) == 1 and not released and len(controller._workers) == 1
        unblock.set()
        assert pump(lambda: controller.state == "finished")
        assert calls and len(calls) == len(acquired) == len(released) == 2
        assert [hit.title for hit in controller.hits] == ["new:1"]
    finally:
        unblock.set()


def test_explicit_browser_fixture_adapter_controls_loopback_without_new_constructor_flags(controllers):
    calls = []
    def fixture_adapter(url, **kwargs):
        # A real browser fixture adapter can call fetch_browser(source,url,allow_loopback=True,...).
        # Controller does not widen production policy or infer capability from OG_BT_LOOPBACK.
        assert "allow_loopback" not in kwargs
        calls.append(url)
        return FetchResponse(url, 200, b"fixture movie")
    controller = controllers((source(web2="TRUE"),), fetcher=fixture_adapter)
    controller.start("movie")
    assert pump(lambda: controller.state == "finished")
    assert len(calls) == 1 and controller.hits[0].title == "fixture movie:1"
