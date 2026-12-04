"""Actual concurrent native fragments: a colliding SDK clock cannot share per-stream debt."""

import io
import threading
import time
from types import SimpleNamespace

import pytest

from cozone.core.bandwidth_budget import BandwidthPool, BudgetConfig, ENV_KEY
from cozone.core.events import Emitter, StopRequested
from cozone.core.models import TaskSpec
from cozone.engines.bandwidth_runtime import worker_media_budget, sdk_media_budget, active_budget
from tests import test_v025_bandwidth_fragments as fragments
from tests import bandwidth_evidence as BE

FIRST = b"A" * (16 * 1024)
SECOND = b"B" * (16 * 1024)


@pytest.fixture
def ledger_manifests(monkeypatch):
    monkeypatch.setattr(fragments, "FIRST", FIRST)
    monkeypatch.setattr(fragments, "SECOND", SECOND)
    yield from fragments.manifests.__wrapped__(monkeypatch)


@pytest.mark.parametrize("kind", ["m3u8", "mpd"])
def test_real_concurrent_native_fragments_pay_exact_bytes_with_equal_sdk_start_times(
    kind, ledger_manifests, monkeypatch, og_tmp
):
    import yt_dlp
    from yt_dlp.downloader import http

    base, hits = ledger_manifests
    spec = TaskSpec(base + "/local." + kind, "sites", "single", str(og_tmp))
    lease = BandwidthPool(BudgetConfig(16 * 1024, 1)).reserve(spec)
    monkeypatch.setenv(ENV_KEY, lease.worker_env({})[ENV_KEY])
    output = og_tmp / ("ledger." + ("ts" if kind == "m3u8" else "mp4"))
    barrier = threading.Barrier(2)
    lock = threading.Lock()
    charged = []
    threads = set()
    instances = set()
    starts = set()
    started = time.monotonic()
    with worker_media_budget(spec, Emitter(io.StringIO())) as budget, sdk_media_budget():
        original_charge = budget.throttle
        original_slow = http.HttpFD.slow_down

        def observe_charge(size):
            with lock:
                charged.append(size)
            return original_charge(size)

        def same_position(self, start, now, count):
            with lock:
                threads.add(threading.get_ident())
                instances.add(id(self))
                starts.add(start)
            barrier.wait(timeout=8)
            return original_slow(self, start, now, count)

        # Only SDK timestamps collide. Wallet debt, real socket IO and the elapsed oracle keep real clocks.
        with monkeypatch.context() as local:
            local.setattr(http, "time", SimpleNamespace(time=lambda: 100.0))
            local.setattr(http.HttpFD, "slow_down", same_position)
            local.setattr(budget, "throttle", observe_charge)
            with yt_dlp.YoutubeDL(
                dict(
                    quiet=True,
                    noprogress=True,
                    format="bestvideo/best",
                    fixup="never",
                    check_formats=False,
                    outtmpl=str(output),
                    concurrent_fragment_downloads=2,
                    skip_unavailable_fragments=False,
                    retries=0,
                    fragment_retries=0,
                )
            ) as ydl:
                ydl.extract_info(spec.url, download=True)
    elapsed = time.monotonic() - started
    BE.emit(
        "ledger-" + kind,
        dict(
            hits=hits,
            seconds=elapsed,
            charged_bytes=sum(charged),
            body_bytes=len(FIRST + SECOND),
            threads=len(threads),
            shared_http_instances=len(instances),
            starts=sorted(starts),
        ),
    )
    assert output.read_bytes() == FIRST + SECOND
    assert len(threads) == 2 and len(instances) == 1 and starts == {100.0}
    assert len(charged) >= 64, "each real media fragment must cross many controlled chunks"
    assert sum(charged) == len(FIRST + SECOND), "per-stream counters cannot forgive or duplicate another stream's bytes"
    assert 1.7 <= elapsed <= 6.0, elapsed
    assert active_budget() is None


def test_real_concurrent_fragment_control_cancel_joins_callers_and_never_finalizes(
    ledger_manifests, monkeypatch, og_tmp
):
    import yt_dlp
    from yt_dlp.downloader import http

    base, _ = ledger_manifests
    spec = TaskSpec(base + "/local.m3u8", "sites", "single", str(og_tmp))
    lease = BandwidthPool(BudgetConfig(1024, 1)).reserve(spec)
    monkeypatch.setenv(ENV_KEY, lease.worker_env({})[ENV_KEY])
    em = Emitter(io.StringIO())
    output = og_tmp / "cancelled.ts"
    seen = set()
    lock = threading.Lock()
    barrier = threading.Barrier(2)
    original_method = http.HttpFD.slow_down
    before_threads = {thread.ident for thread in threading.enumerate()}
    with pytest.raises(StopRequested), worker_media_budget(spec, em) as budget, sdk_media_budget():
        original_charge = budget.throttle

        def cancel_before_wait(size):
            with lock:
                seen.add(threading.get_ident())
            barrier.wait(timeout=8)
            em.control.put(dict(op="stop", why="cancel"))
            return original_charge(size)

        with monkeypatch.context() as local:
            local.setattr(budget, "throttle", cancel_before_wait)
            with yt_dlp.YoutubeDL(
                dict(
                    quiet=True,
                    noprogress=True,
                    format="best",
                    fixup="never",
                    check_formats=False,
                    outtmpl=str(output),
                    concurrent_fragment_downloads=2,
                    skip_unavailable_fragments=False,
                    retries=0,
                    fragment_retries=0,
                )
            ) as ydl:
                ydl.extract_info(spec.url, download=True)
    assert len(seen) == 2
    assert not output.exists()
    assert active_budget() is None and http.HttpFD.slow_down is original_method
    assert not [
        thread
        for thread in threading.enumerate()
        if thread.ident not in before_threads and thread.name.startswith("ThreadPoolExecutor")
    ]
