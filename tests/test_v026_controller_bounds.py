"""Controller deadline, GUI reentry and physical ownership contracts (T)."""
from __future__ import annotations

import threading
import time

import pytest
from PySide6.QtWidgets import QApplication

from cozone.core.resource_models import FetchResponse, ResourceHit, ResourceSource, SearchOptions, SearchPage
from cozone.gui import qthreads
from cozone.gui import resource_search_controller as C

VALIDATION_PHASE = "timing"


def pump(condition, timeout=4):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        QApplication.processEvents()
        if condition():
            return True
        time.sleep(.005)
    QApplication.processEvents()
    return condition()


@pytest.fixture
def setup(monkeypatch):
    application = QApplication.instance() or QApplication([])
    source = ResourceSource("a", "a", "https://search.example/search?q={keyword}")
    monkeypatch.setattr(C, "build_search_url", lambda s, keyword, page: "https://search.example/" + keyword)
    monkeypatch.setattr(C, "merge_hits", tuple)
    monkeypatch.setattr(C, "filter_hits", lambda hits, *a, **kw: tuple(hits))
    if hasattr(C, "_CONTAINMENT_FAILURES"):
        monkeypatch.setattr(C, "_CONTAINMENT_FAILURES", [])
    owned = []

    def make(fetcher, sources=None):
        controller = C.ResourceSearchController((source,) if sources is None else sources, fetcher=fetcher)
        owned.append(controller)
        return controller

    yield application, source, make
    for controller in owned:
        assert controller.shutdown(3000) or getattr(controller, "containment_fault", "")
    assert pump(lambda: qthreads.orphans() == 0), "every physical parser must actually exit"


def test_page_parser_shares_fetch_deadline_and_stop_off_gui_thread(setup, monkeypatch):
    _, source, make = setup
    gui_thread = threading.get_ident()
    calls, receivers = [], []

    def fetch(url, **kwargs):
        calls.append(("fetch", kwargs["stop"], kwargs["deadline"], threading.get_ident()))
        return FetchResponse(url, 200, b"movie")

    def parse(s, text, page=1, url="", *, stop=None, deadline=None):
        calls.append(("parse", stop, deadline, threading.get_ident()))
        return SearchPage(s.id, (ResourceHit(s.id, text, detail_url=url),), page)

    monkeypatch.setattr(C, "parse_page", parse)
    controller = make(fetch)
    controller.changed.connect(lambda value: receivers.append(threading.get_ident()))
    controller.page_ready.connect(lambda value: receivers.append(threading.get_ident()))
    controller.finished.connect(lambda: receivers.append(threading.get_ident()))
    controller.start("movie")
    assert pump(lambda: controller.state == "finished")
    assert controller.hits and len(calls) == 2
    assert calls[0][1] is calls[1][1] and callable(calls[1][1])
    assert calls[0][2] == calls[1][2] and calls[1][2] > time.monotonic()
    assert all(call[3] != gui_thread for call in calls)
    assert receivers and all(owner == gui_thread for owner in receivers)


def test_expired_fetch_does_not_enter_parser(setup, monkeypatch):
    _, source, make = setup
    monkeypatch.setattr(C, "TOTAL_TIMEOUT", .03)
    called = []

    def fetch(url, **kwargs):
        time.sleep(.06)
        return FetchResponse(url, 200, b"late")

    def parse(s, text, page=1, url="", **kwargs):
        called.append(True)
        return SearchPage(s.id, (ResourceHit(s.id, "late", detail_url=url),), page)

    monkeypatch.setattr(C, "parse_page", parse)
    controller = make(fetch)
    controller.start("late")
    assert pump(lambda: controller.state == "finished")
    assert not called and not controller.hits
    assert "总时限" in controller._statuses[source.id]["error"]


def test_parser_returning_after_shared_deadline_cannot_publish_hits(setup, monkeypatch):
    _, source, make = setup
    monkeypatch.setattr(C, "TOTAL_TIMEOUT", .03)

    def parse(s, text, page=1, url="", **kwargs):
        time.sleep(.06)
        return SearchPage(s.id, (ResourceHit(s.id, "late", detail_url=url),), page)

    monkeypatch.setattr(C, "parse_page", parse)
    controller = make(lambda url, **kw: FetchResponse(url, 200, b"late"))
    controller.start("late")
    assert pump(lambda: controller.state == "finished")
    assert not controller.hits
    assert "总时限" in controller._statuses[source.id]["error"]


def test_detail_parser_shares_fetch_deadline_and_stop(setup, monkeypatch):
    _, source, make = setup
    original = ResourceHit(source.id, "movie", detail_url="https://search.example/detail")
    calls = []
    monkeypatch.setattr(C, "parse_page", lambda s, text, page=1, url="", **kw: SearchPage(s.id, (original,), page))

    def fetch(url, **kwargs):
        if url.endswith("/detail"):
            calls.append(("fetch", kwargs["stop"], kwargs["deadline"]))
        return FetchResponse(url, 200, b"movie")

    def parse(s, text, url="", *, stop=None, deadline=None):
        calls.append(("parse", stop, deadline))
        return (ResourceHit(s.id, "movie", magnet="magnet:?xt=urn:btih:" + "a" * 40),)

    monkeypatch.setattr(C, "parse_detail", parse)
    controller = make(fetch)
    controller.start("movie")
    assert pump(lambda: controller.state == "finished")
    controller.resolve_details((original.key,))
    assert pump(lambda: controller.state == "finished")
    assert controller.detail_results[original.key][0].downloadable
    assert len(calls) == 2 and calls[0][1] is calls[1][1] and callable(calls[1][1])
    assert calls[0][2] == calls[1][2] and calls[1][2] > time.monotonic()


def test_close_reentry_is_terminal_and_keeps_real_parser_owned(setup, monkeypatch):
    _, source, make = setup
    entered, leave = threading.Event(), threading.Event()

    def parse(s, text, page=1, url="", **kwargs):
        entered.set()
        assert leave.wait(3)
        return SearchPage(s.id, (ResourceHit(s.id, "late", detail_url=url),), page)

    monkeypatch.setattr(C, "parse_page", parse)
    controller = make(lambda url, **kw: FetchResponse(url, 200, b"movie"))
    observations = []

    def finished():
        observations.append((controller.state, None))
        if len(observations) == 1:
            observations[0] = (controller.state, controller.close())

    controller.finished.connect(finished)
    controller.start("movie")
    assert pump(entered.is_set)
    try:
        assert controller.close() is False
        assert observations == [("closed", False)]
        assert controller.state == "closed" and not controller.hits
        assert qthreads.orphans() == 1
    finally:
        leave.set()
    assert pump(lambda: controller.shutdown(0))


def test_set_sources_does_not_resurrect_controller_closed_by_finished_receiver(setup):
    _, source, make = setup
    controller = make(lambda url, **kw: FetchResponse(url, 200, b"movie"))
    closed = []

    def finished():
        if not closed:
            closed.append(True)
            controller.close()

    controller.finished.connect(finished)
    controller.set_sources((source,))
    assert controller.state == "closed"


def test_restart_from_changed_drops_old_page_ready_after_generation_changed(setup, monkeypatch):
    _, source, make = setup
    monkeypatch.setattr(C, "parse_page", lambda s, text, page=1, url="", **kw: SearchPage(
        s.id, (ResourceHit(s.id, text, detail_url=url),), page))
    controller = make(lambda url, **kw: FetchResponse(url, 200, url.rsplit("/", 1)[1].encode()))
    ready, restarted = [], []

    def changed(snapshot):
        if snapshot["hits"] and snapshot["hits"][0].title == "old" and not restarted:
            restarted.append(True)
            controller.start("new")

    controller.changed.connect(changed)
    controller.page_ready.connect(lambda page: ready.append(page.hits[0].title))
    controller.start("old")
    assert pump(lambda: controller.state == "finished")
    assert restarted and [hit.title for hit in controller.hits] == ["new"]
    assert ready == ["new"]


def test_production_parser_route_owns_and_reaps_real_guardian(setup, monkeypatch):
    from cozone.core import resource_parse as P

    _, source, make = setup
    original_popen = P.subprocess.Popen
    processes = []

    def popen(*args, **kwargs):
        process = original_popen(*args, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(P.subprocess, "Popen", popen)
    configured = ResourceSource(source.id, source.name, source.search_url, division="<article")
    controller = make(lambda url, **kw: FetchResponse(
        url, 200, b'<article><a href="/detail/1">movie item</a></article>'), (configured,))
    controller.start("movie")
    assert pump(lambda: controller.state == "finished")
    assert [hit.title for hit in controller.hits] == ["movie item"]
    assert len(processes) == 1, "production must use the hard parser boundary even with a fixture fetcher"
    assert processes[0].returncode == 0
    assert processes[0]._handle.closed


def test_cleanup_fault_is_terminal_and_blocks_queued_and_reopened_controllers(setup, monkeypatch):
    from cozone.core.resource_parse import _CleanupError

    _, source, make = setup
    calls, snapshots = [], []

    def fetch(url, **kwargs):
        calls.append(url)
        return FetchResponse(url, 200, b"movie")

    def parse(*args, **kwargs):
        raise _CleanupError("fixture cannot confirm owned process cleanup")

    monkeypatch.setattr(C, "parse_page", parse)
    controller = make(fetch, (source, ResourceSource("b", "b", source.search_url)))
    controller.changed.connect(snapshots.append)
    controller.start("movie")
    assert pump(lambda: controller.state in ("fault", "finished"))
    assert controller.state == "fault" and controller.containment_fault
    assert len(calls) == 1 and len(controller._workers) == 1
    assert snapshots[-1]["sources"]["a"]["state"] == "error"
    assert "停止" in snapshots[-1]["filter_error"]
    controller.start("again")
    controller.refilter(SearchOptions())
    controller.set_sources((source,))
    assert controller.state == "fault" and len(calls) == 1
    assert controller.close() is False and controller.shutdown(0) is False
    reopened = make(fetch)
    reopened.start("reopened")
    assert reopened.state == "fault" and reopened.containment_fault
    assert len(calls) == 1 and reopened.close() is False


def test_cleanup_fault_from_cancelled_generation_cannot_launch_latest_request(setup):
    from cozone.core.resource_browser import _CleanupError

    _, source, make = setup
    entered, leave = threading.Event(), threading.Event()
    calls = []

    def fetch(url, **kwargs):
        calls.append(url)
        entered.set()
        assert leave.wait(3)
        raise _CleanupError("fixture uncertain cleanup from old generation")

    controller = make(fetch)
    controller.start("old")
    assert pump(entered.is_set)
    controller.start("latest")
    leave.set()
    assert pump(lambda: controller.state in ("fault", "finished"))
    assert controller.state == "fault" and len(calls) == 1
    assert len(controller._workers) == 1 and controller.shutdown(0) is False


def test_close_does_not_hide_cleanup_fault_after_result_receiver_disconnected(setup):
    from cozone.core.resource_parse import _CleanupError

    _, source, make = setup
    entered, leave = threading.Event(), threading.Event()

    def fetch(url, **kwargs):
        entered.set()
        assert leave.wait(3)
        raise _CleanupError("fixture cleanup fault after close")

    controller = make(fetch)
    controller.start("movie")
    assert pump(entered.is_set)
    assert controller.close() is False
    leave.set()
    assert pump(lambda: qthreads.orphans() == 0)
    assert controller.shutdown(0) is False and controller.containment_fault


def test_uncertain_fetch_cleanup_retains_proxy_lease_until_process_restart():
    from cozone.core.resource_browser import _CleanupError

    releases = []

    class Lease:
        endpoint = "http://127.0.0.1:1234"

        def release(self):
            releases.append(True)

    lease = Lease()
    source = ResourceSource("a", "a", "https://search.example/search?q={keyword}", needs_proxy=True)

    def fetch(url, **kwargs):
        raise _CleanupError("fixture unknown owned process")

    try:
        C._request_source(source, "https://search.example/movie", fetch, lambda: lease,
                          lambda: False, time.monotonic() + 2)
    except _CleanupError as caught:
        assert not releases
        assert caught._retained_resource_lease is lease
    else:
        raise AssertionError("uncertain cleanup must remain a typed failure")
