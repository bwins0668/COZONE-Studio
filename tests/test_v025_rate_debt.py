"""Draft debt/cancellation oracles, not real-clock throughput measurements.

Run only after Root copies this module into a matching source checkout. The
limiter/downloader/Emitter/Control are real; only time passage and wait scheduling
are controlled. HTTP fixtures stay on loopback under the existing network guard.
"""
from __future__ import annotations

import hashlib
import io
import threading
import time
from types import SimpleNamespace

import pytest
import requests

from cozone.core.events import Emitter, StopRequested
from cozone.core.models import TaskOptions, TaskSpec
from cozone.engines import base
from tests import site_server as SS

KIB = 1024
BLOCK = 32 * KIB
HOST = "rate-fixture.example"
PAYLOAD = bytes(range(256)) * 256  # 64 KiB of deterministic fixture data.


class Clock:
    def __init__(self):
        self.now = 0.0
        self.waits = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        assert 0 < seconds <= 5.0
        self.waits.append(seconds)
        self.now += seconds


def install_clock(monkeypatch, clock):
    # Replacing only base.time leaves pytest, requests, the server and thread
    # condition deadlines on their real clocks. No global time monkeypatch.
    monkeypatch.setattr(base, "time", SimpleNamespace(monotonic=clock.monotonic, sleep=clock.sleep,
                                                      time=time.time))


def test_real_limiter_pays_all_32_seconds_and_keeps_the_next_block_in_debt(monkeypatch):
    clock = Clock()
    install_clock(monkeypatch, clock)
    limiter = base.RateLimiter(KIB)
    limiter.throttle(BLOCK)
    first = clock.now
    limiter.throttle(BLOCK)
    assert (first, clock.now) == pytest.approx((32.0, 64.0))
    assert sum(clock.waits) == pytest.approx(64.0)


class ConcurrentClock:
    """Two real callers reserve debt before a controller advances virtual time."""
    def __init__(self):
        self.condition = threading.Condition()
        self.now = 0.0
        self.pending = {}
        self.completed = {}
        self.errors = []
        self.waits = []
        self.closed = False

    def monotonic(self):
        with self.condition:
            return self.now

    def sleep(self, seconds):
        assert 0 < seconds <= 5.0
        name = threading.current_thread().name
        with self.condition:
            deadline = self.now + seconds
            self.pending[name] = deadline
            self.waits.append((name, self.now, seconds))
            self.condition.notify_all()
            while not self.closed and self.now < deadline:
                if not self.condition.wait(timeout=5):
                    raise AssertionError("virtual clock controller did not wake the caller")
            if self.closed:
                raise RuntimeError("virtual clock closed during caller cleanup")
            self.pending.pop(name, None)
            self.condition.notify_all()

    def drive(self):
        deadline = time.monotonic() + 5
        with self.condition:
            while len(self.completed) < 2 and not self.errors:
                remaining = deadline - time.monotonic()
                assert remaining > 0, "limiter callers did not complete under controlled time"
                # Do not advance while a woken caller is updating its next wait
                # or recording completion. This keeps finish times deterministic.
                if len(self.pending) + len(self.completed) == 2 and all(
                        end > self.now for end in self.pending.values()):
                    self.now = min(self.pending.values())
                    self.condition.notify_all()
                else:
                    self.condition.wait(timeout=remaining)


def test_two_real_threads_share_one_budget_without_releasing_both_after_five_seconds(monkeypatch):
    clock = ConcurrentClock()
    install_clock(monkeypatch, clock)
    limiter = base.RateLimiter(KIB)
    start = threading.Barrier(2)

    def caller():
        try:
            start.wait(timeout=5)
            limiter.throttle(BLOCK)
            with clock.condition:
                clock.completed[threading.current_thread().name] = clock.now
                clock.condition.notify_all()
        except BaseException as error:
            with clock.condition:
                clock.errors.append(error)
                clock.condition.notify_all()

    threads = [threading.Thread(target=caller, name=f"rate-caller-{n}", daemon=True) for n in range(2)]
    for thread in threads:
        thread.start()
    try:
        clock.drive()
    finally:
        with clock.condition:
            clock.closed = True
            clock.condition.notify_all()
        for thread in threads:
            thread.join(timeout=2)
    assert not any(thread.is_alive() for thread in threads), "owned callers must be joined"
    assert clock.errors == []
    assert sorted(clock.completed.values()) == pytest.approx([32.0, 64.0])


def make_downloader(out, session, emitter):
    spec = TaskSpec(url=f"https://{HOST}/payload.bin", platform="bilibili", kind="single",
                    out_dir=str(out), options=TaskOptions(file_workers=1, chunks=1, timeout=5,
                                                         speed_limit_kb=1))
    return base.MediaDownloader(spec, emitter, session=session, retries=1)


def test_real_loopback_downloader_64kib_requires_64_virtual_seconds_not_ten(monkeypatch, og_tmp):
    clock = Clock()
    install_clock(monkeypatch, clock)
    with SS.SiteServer() as server, requests.Session() as session:
        session.trust_env = False
        SS.rewrite_transport(monkeypatch, server, (HOST,))
        server.add(HOST, "/payload.bin", PAYLOAD, content_type="application/octet-stream")
        emitter = Emitter(io.StringIO())
        # Real Control.wait uses an Event. Only its scheduling is replaced here;
        # no cancellation is injected, so each timed wait advances virtual time.
        monkeypatch.setattr(emitter.control, "wait", lambda seconds: clock.sleep(seconds) or False)
        downloader = make_downloader(og_tmp, session, emitter)
        path = og_tmp / "payload.bin"
        try:
            with SS.local_only(server) as guard:
                downloader.fetch(f"https://{HOST}/payload.bin", path)
        finally:
            downloader.wait()
        assert downloader.block == BLOCK and downloader.limiter.rate == KIB
        assert clock.now == pytest.approx(64.0) and sum(clock.waits) == pytest.approx(64.0)
        assert hashlib.sha256(path.read_bytes()).digest() == hashlib.sha256(PAYLOAD).digest()
        assert not path.with_name(path.name + ".part").exists()
        assert server.count(HOST) == 1 and guard.attempts == []


def test_real_control_interrupts_debt_without_finalizing_or_starting_another_request(monkeypatch, og_tmp):
    clock = Clock()
    install_clock(monkeypatch, clock)
    with SS.SiteServer() as server, requests.Session() as session:
        session.trust_env = False
        SS.rewrite_transport(monkeypatch, server, (HOST,))
        server.add(HOST, "/payload.bin", PAYLOAD, content_type="application/octet-stream")
        emitter = Emitter(io.StringIO())

        def interrupted_wait(seconds):
            # The control packet and check are real. The wait gets interrupted at
            # virtual +0.25s rather than sleeping for 32 seconds in the test.
            assert seconds > 0
            clock.waits.append(seconds)
            clock.now += 0.25
            emitter.control.put({"op": "stop", "why": "cancel"})
            return True

        # The legacy no-Control implementation also receives the stop, through
        # its old sleep path, then incorrectly ignores it; this gives a real red.
        clock.sleep = interrupted_wait
        install_clock(monkeypatch, clock)
        monkeypatch.setattr(emitter.control, "wait", interrupted_wait)
        downloader = make_downloader(og_tmp, session, emitter)
        path = og_tmp / "cancelled.bin"
        try:
            with SS.local_only(server) as guard, pytest.raises(StopRequested) as stopped:
                downloader.fetch(f"https://{HOST}/payload.bin", path)
        finally:
            downloader.wait()
        assert stopped.value.why == "cancel" and emitter.control.stopped
        assert clock.now == pytest.approx(0.25)
        assert not path.exists(), "a cancelled transfer must not rename the final output"
        assert path.with_name(path.name + ".part").read_bytes() == PAYLOAD[:BLOCK]
        assert server.count(HOST) == 1 and guard.attempts == []
