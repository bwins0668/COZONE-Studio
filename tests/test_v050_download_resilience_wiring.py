"""v0.50 P7 韧性接线：412 换链、队列 add 换链、link_refresher 绑定、Retry-After 退避（本地 fixture，禁网）。"""
from __future__ import annotations

import io
import os
from types import SimpleNamespace

import pytest
import requests

from cozone.core.events import Emitter
from cozone.core.models import TaskOptions, TaskSpec
from cozone.engines import base
from cozone.engines.netdisk import link_refresher
from tests.site_server import SiteServer

DATA = os.urandom(300 * 1024)


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setattr(base, "RETRY_BACKOFF_STEP", 0.02)
    monkeypatch.setattr(base, "RETRY_BACKOFF_MAX", 0.05)


def _dl(out, em=None, **opts):
    o = dict(file_workers=1, chunks=1, timeout=10, sleep=0)
    o.update(opts)
    spec = TaskSpec(url="https://example.com/", platform="bilibili", kind="single",
                    out_dir=str(out), options=TaskOptions(**o))
    return base.MediaDownloader(spec, em or Emitter(io.StringIO()))


@pytest.mark.parametrize("status", [403, 410, 412])
def test_refused_link_refreshes_once(tmp_path, status):
    with SiteServer() as server:
        server.add("cdn.test", "/f.mp4", DATA, query={"tok": "new"})
        server.add("cdn.test", "/f.mp4", b"refused", query={"tok": "old"}, status=status)
        old = server.url("cdn.test", "/f.mp4") + "?tok=old"
        new = server.url("cdn.test", "/f.mp4") + "?tok=new"
        dl = _dl(tmp_path)
        calls = []

        def refresh():
            calls.append(1)
            return new

        path = tmp_path / "f.mp4"
        dl.fetch(old, path, refresh=refresh)
        dl.pool.shutdown(wait=True)
        assert path.read_bytes() == DATA
        assert calls == [1]


def test_queued_add_refreshes_refused_link(tmp_path):
    with SiteServer() as server:
        server.add("cdn.test", "/g.mp4", DATA, query={"tok": "new"})
        server.add("cdn.test", "/g.mp4", b"refused", query={"tok": "old"}, status=403)
        old = server.url("cdn.test", "/g.mp4") + "?tok=old"
        new = server.url("cdn.test", "/g.mp4") + "?tok=new"
        em = Emitter(io.StringIO())
        dl = _dl(tmp_path, em)
        calls = []
        dl.add(old, tmp_path / "g.mp4", refresh=lambda: calls.append(1) or new)
        dl.wait()
        dl.pool.shutdown(wait=True)
        assert (tmp_path / "g.mp4").read_bytes() == DATA
        assert calls == [1]


def test_link_refresher_binds_each_file():
    class Resolver:
        def download_link(self, share, file):
            return SimpleNamespace(url=f"https://cdn.test/{file.fid}")

    resolver, share = Resolver(), SimpleNamespace()
    first = link_refresher(resolver, share, SimpleNamespace(fid="1"))
    second = link_refresher(resolver, share, SimpleNamespace(fid="2"))
    assert first() == "https://cdn.test/1"
    assert second() == "https://cdn.test/2"


def test_retry_after_of_extracts_header():
    response = requests.Response()
    response.headers["Retry-After"] = "90"
    error = requests.HTTPError(response=response)
    assert base._retry_after_of(error) == 90.0
    assert base._retry_after_of(Exception("no response")) is None
    response.headers["Retry-After"] = "not-a-date"
    assert base._retry_after_of(error) is None


def test_retry_sleep_exponential_and_retry_after(monkeypatch):
    monkeypatch.setattr(base, "RETRY_BACKOFF_STEP", 0.8)
    monkeypatch.setattr(base, "RETRY_BACKOFF_MAX", 30.0)
    slept = []
    monkeypatch.setattr(base.time, "sleep", lambda s: slept.append(s))
    base._retry_sleep(1)
    base._retry_sleep(3)
    base._retry_sleep(9)
    base._retry_sleep(5, retry_after=200.0)
    base._retry_sleep(2, retry_after=4.0)
    assert slept == [0.8, 3.2, 30.0, 120.0, 4.0]


class _SlowResponse:
    def __init__(self, data, total, start, delay):
        self.status_code = 206
        self.headers = {"Content-Range": f"bytes {start}-{start + len(data) - 1}/{total}"}
        self._data, self._delay = data, delay

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def raise_for_status(self):
        pass

    def close(self):
        pass

    def iter_content(self, chunk_size):
        import time
        for i in range(0, len(self._data), chunk_size):
            if self._delay:
                time.sleep(self._delay)
            yield self._data[i:i + chunk_size]


class _SlowSession:
    """Every range streams slowly so the single-URL watchdog preempts (capped), then finishes."""
    def __init__(self, data, delay=0.01):
        self.data, self.delay = data, delay

    def get(self, url, *, headers=None, stream=False, timeout=None):
        rng = (headers or {}).get("Range", "bytes=0-")
        spec = rng.split("=", 1)[1]
        start_s, _, end_s = spec.partition("-")
        start = int(start_s)
        end = int(end_s) if end_s else len(self.data) - 1
        end = min(end, len(self.data) - 1)
        return _SlowResponse(self.data[start:end + 1], len(self.data), start, self.delay)


def test_single_url_watchdog_preempts_and_completes(tmp_path, monkeypatch):
    from cozone.core import range_scheduler as RS
    monkeypatch.setattr(RS, "SAMPLE_INTERVAL", 0.005)
    monkeypatch.setattr(RS, "SLOW_MIN_RUNTIME", 0.005)
    monkeypatch.setattr(RS, "SLOW_MIN_REMAINING", 1)
    monkeypatch.setattr(RS, "SLOW_ABSOLUTE", 100 * 1024 * 1024)
    monkeypatch.setattr(RS, "PREEMPT_COOLDOWN", 0.0)
    monkeypatch.setattr(RS, "MAX_PREEMPTS", 2)
    monkeypatch.setattr(base.MediaDownloader, "CHUNK_MIN", 1024)
    data = os.urandom(64 * 1024)
    em = Emitter(io.StringIO())
    dl = _dl(tmp_path, em, chunks=2)
    dl.session = _SlowSession(data)
    dl.block = 4096
    path = tmp_path / "slow.mp4"
    dl.fetch("https://cdn.test/slow.mp4", path)
    dl.pool.shutdown(wait=True)
    assert path.read_bytes() == data
    logs = "\n".join(ln for ln in em._stream.getvalue().splitlines())
    assert "抢占重连" in logs