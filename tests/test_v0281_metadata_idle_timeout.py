"""Slow real HTTP reads remain bounded by cancellation and a total deadline."""
from __future__ import annotations

import base64
import math
import threading
import time

import pytest

from cozone.core import aggregation_http as A
from cozone.core import media_transport as T
from tests.test_v027_media_transport import reply, server


@pytest.fixture
def loopback_transport(monkeypatch):
    original = T._run_owned

    def fixture_run(request, **kwargs):
        kwargs["allow_loopback"] = True
        return original(request, **kwargs)

    monkeypatch.setattr(T, "_run_owned", fixture_run)


def slow_catalog(phase, delay=3.6):
    body = b'{"results":[{"title":"public catalogue"}]}'

    def route(handler):
        if phase == "headers":
            time.sleep(delay)
            reply(handler, body, mime="application/json")
        else:
            handler.send_response(200)
            handler.send_header("Content-Length", str(len(body)))
            handler.send_header("Content-Type", "application/json")
            handler.end_headers()
            handler.wfile.write(body[:1])
            handler.wfile.flush()
            time.sleep(delay)
            handler.wfile.write(body[1:])
    return route, body


@pytest.mark.parametrize("phase", ["headers", "body"])
def test_aggregation_catalogue_accepts_real_read_delay_longer_than_legacy_three_seconds(loopback_transport, phase):
    route, body = slow_catalog(phase)
    with server(route) as (url, seen):
        result = A.fetch_document(url, timeout=8)
        assert result.status == 200 and result.body == body and len(seen) == 1


@pytest.mark.parametrize("idle", [None, True, False, 0, -1, float("nan"), float("inf"), 60.01, "20", {}, []])
def test_invalid_read_budget_is_rejected_before_any_worker(monkeypatch, idle):
    monkeypatch.setattr(T, "_run_owned", lambda *_a, **_k: pytest.fail("invalid idle budget spawned helper"))
    with pytest.raises(ValueError):
        T.fetch_metadata("https://example.invalid/catalog", io_timeout=idle)
    with pytest.raises(ValueError):
        A.fetch_document("https://example.invalid/catalog", io_timeout=idle)


def test_legacy_default_request_remains_three_and_source_default_twenty_inside_total_25(monkeypatch):
    requests = []

    def capture(request, **kwargs):
        requests.append((request, kwargs["deadline"] - time.monotonic()))
        return dict(url=request["url"], body=base64.b64encode(b"metadata").decode("ascii"),
                    content_type="text/plain", status=200, headers={}, body_truncated=False, total_bytes=8)

    monkeypatch.setattr(T, "_run_owned", capture)
    T.fetch_metadata("https://example.invalid/catalog")
    A.fetch_document("https://example.invalid/catalog")
    A.fetch_document("https://example.invalid/catalog", io_timeout=60, timeout=7)
    assert [row[0]["io_timeout"] for row in requests] == [3.0, 20.0, 60.0]
    assert set(requests[0][0]) == {"operation", "url", "referer", "max_bytes", "io_timeout", "proxy"}
    assert all(math.isfinite(row[1]) for row in requests)
    assert 24 <= requests[0][1] <= 25 and 24 <= requests[1][1] <= 25 and 6 <= requests[2][1] <= 7


def held_catalog(phase, entered, release):
    body = b'{"results":[]}'

    def route(handler):
        if phase == "body":
            handler.send_response(200)
            handler.send_header("Content-Length", str(len(body)))
            handler.send_header("Content-Type", "application/json")
            handler.end_headers()
            handler.wfile.write(body[:1])
            handler.wfile.flush()
        entered.set()
        release.wait(5)
        if phase == "headers":
            reply(handler, body, mime="application/json")
        else:
            handler.wfile.write(body[1:])
    return route


@pytest.mark.parametrize("phase", ["headers", "body"])
def test_long_idle_cannot_extend_the_short_total_deadline(loopback_transport, phase):
    entered, release = threading.Event(), threading.Event()
    with server(held_catalog(phase, entered, release)) as (url, seen):
        started = time.monotonic()
        try:
            with pytest.raises(T.MediaTransportError):
                A.fetch_document(url, timeout=.6)
        finally:
            release.set()
        assert time.monotonic() - started < 2.5 and len(seen) <= 1


@pytest.mark.parametrize("phase", ["headers", "body"])
def test_cancel_interrupts_an_actual_blocked_read_without_waiting_twenty_seconds(loopback_transport, phase):
    entered, release, cancel = threading.Event(), threading.Event(), threading.Event()

    def stop_after_contact():
        if entered.wait(4):
            cancel.set()

    stopper = threading.Thread(target=stop_after_contact)
    with server(held_catalog(phase, entered, release)) as (url, seen):
        stopper.start()
        started = time.monotonic()
        try:
            with pytest.raises(T.MediaCancelled):
                A.fetch_document(url, timeout=5, cancel=cancel)
        finally:
            release.set()
            stopper.join(4)
        assert not stopper.is_alive() and len(seen) == 1 and time.monotonic() - started < 2.5
