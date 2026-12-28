"""Targeted regression tests for v1100 j01: SSRF guards, loopback proxies, sub-token pop, durable atomic replace."""
from __future__ import annotations

from collections import OrderedDict
import http.client
from pathlib import Path
import socket
import subprocess
from unittest.mock import patch

import pytest
import requests

from cozone.core import (
    bilibili_music_provider as bili,
    browser_bridge as bridge,
    cinema_curated,
    cinema_proxy,
    cinema_subtitles,
    cue_sheet,
    durable,
    live_health,
    live_sources_store,
    mse_remux,
    music_artwork,
)


class _DummyResp:
    def __init__(self, status_code: int = 200, url: str = "https://example.com/sub.srt", chunks=()):
        self.status_code = status_code
        self.url = url
        self.headers = {}
        self._chunks = list(chunks)
        self.closed = False

    def iter_content(self, chunk_size: int = 32768):
        del chunk_size
        yield from self._chunks

    def close(self):
        self.closed = True


class _FakeSession:
    def __init__(self, resp: _DummyResp):
        self._resp = resp

    def get(self, url, **kwargs):
        del url, kwargs
        return self._resp


# --- 1. cinema_subtitles ---


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://127.1/a.srt",
        "https://0177.0.0.1/a.srt",
        "https://0x7f.0.0.1/a.srt",
        "https://127.0x0.0.1/a.srt",
        "https://0/a.srt",
        "https://0x7f000001/a.srt",
        "https://2130706433/a.srt",
        "https://010.0.0.1/a.srt",
        "https://10.1/a.srt",
        "https://127.0.0.1/a.srt",
        "https://169.254.169.254/latest/meta-data/",
        "https://[::ffff:127.0.0.1]/a.srt",
    ],
)
def test_subtitle_url_blocks_obfuscated_numeric_ips_offline(bad_url: str):
    with pytest.raises(ValueError):
        cinema_subtitles.validate_public_subtitle_url(bad_url)


def test_subtitle_url_default_no_dns_and_resolve_dns_checks_ips():
    with patch.object(socket, "getaddrinfo", side_effect=AssertionError("DNS must not be called")):
        out = cinema_subtitles.validate_public_subtitle_url("https://subs.example.com/a.srt")
    assert out == "https://subs.example.com/a.srt"

    with patch.object(
        socket,
        "getaddrinfo",
        return_value=[(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", 443))],
    ):
        with pytest.raises(ValueError):
            cinema_subtitles.validate_public_subtitle_url("https://rebind.example.com/a.srt", resolve_dns=True)

    with patch.object(
        socket,
        "getaddrinfo",
        return_value=[(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", 443))],
    ):
        assert (
            cinema_subtitles.validate_public_subtitle_url("https://public.example.com/a.srt", resolve_dns=True)
            == "https://public.example.com/a.srt"
        )


def test_subtitle_https_session_mounts_public_adapter_without_proxy():
    sess = cinema_subtitles._https_session()
    try:
        assert isinstance(sess.get_adapter("https://example.com/"), cinema_proxy._PublicHTTPAdapter)
        assert isinstance(sess.get_adapter("http://example.com/"), cinema_proxy._PublicHTTPAdapter)
    finally:
        sess.close()

    proxied = cinema_subtitles._https_session(proxy="http://127.0.0.1:8080")
    try:
        assert not isinstance(proxied.get_adapter("https://example.com/"), cinema_proxy._PublicHTTPAdapter)
    finally:
        proxied.close()


def test_fetch_public_https_bytes_dns_gating():
    fake = _FakeSession(_DummyResp(200, "https://subs.example.com/a.srt", [b"ok"]))
    with patch.object(socket, "getaddrinfo", side_effect=AssertionError("fake session must skip DNS")):
        status, body = cinema_subtitles._fetch_public_https_bytes(
            fake,  # type: ignore[arg-type]
            "https://subs.example.com/a.srt",
            headers={},
            timeout=1.0,
            max_bytes=1024,
        )
    assert status == 200 and body == b"ok"

    real = requests.Session()
    try:
        with patch.object(
            socket,
            "getaddrinfo",
            return_value=[(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("10.0.0.5", 443))],
        ):
            with pytest.raises(ValueError):
                cinema_subtitles._fetch_public_https_bytes(
                    real,
                    "https://priv.example.com/a.srt",
                    headers={},
                    timeout=1.0,
                    max_bytes=1024,
                )
    finally:
        real.close()


def test_subtitle_cache_uses_durable_replace(tmp_path: Path):
    calls: list[tuple] = []
    real_replace = durable._replace

    def _spy(tmp, path, retries, max_wait):
        calls.append((Path(tmp), Path(path), retries, max_wait))
        return real_replace(tmp, path, retries, max_wait)

    with patch.object(durable, "_replace", side_effect=_spy):
        dest = cinema_subtitles.save_subtitle_cache_atomic(tmp_path, "k1", "1\n00:00:00,000 --> 00:00:01,000\nhi\n")
    assert dest.is_file()
    assert len(calls) == 1
    assert calls[0][2] == durable.BACKGROUND_RETRIES
    assert calls[0][3] == durable.BACKGROUND_MAX_WAIT


# --- 2. bilibili_music_provider ---


def test_bili_proxy_session_adapter_cache_and_track_response():
    pub_sess = bili._BiliProxyUpstreamSession(public_only=True, proxy=None)
    try:
        assert isinstance(pub_sess.get_adapter("https://example.com/"), cinema_proxy._PublicHTTPAdapter)
    finally:
        pub_sess.close()

    prox_sess = bili._BiliProxyUpstreamSession(public_only=True, proxy="http://127.0.0.1:8080")
    try:
        assert not isinstance(prox_sess.get_adapter("https://example.com/"), cinema_proxy._PublicHTTPAdapter)
    finally:
        prox_sess.close()

    assert bili._BiliRangeProxyHTTPServer.allow_reuse_address is False

    ctrl = bili._BiliHeaderProxyController()
    try:
        assert isinstance(ctrl._sessions, OrderedDict)
        s0 = ctrl.get_session(public_only=True, proxy=None)
        s1 = ctrl.get_session(public_only=False, proxy=None)
        s2 = ctrl.get_session(public_only=True, proxy="http://127.0.0.1:9001")
        s3 = ctrl.get_session(public_only=True, proxy="http://127.0.0.1:9002")
        assert ctrl.get_session(public_only=True, proxy=None) is s0
        s4 = ctrl.get_session(public_only=True, proxy="http://127.0.0.1:9003")
        assert s0 is not None and s1 is not None and s2 is not None and s3 is not None and s4 is not None
        assert len(ctrl._sessions) == 4
        # Oldest (s1) should have been evicted
        assert (False, None) not in ctrl._sessions

        r_ok = _DummyResp()
        assert ctrl.track_response(r_ok) is True
        assert not r_ok.closed
    finally:
        ctrl.shutdown()

    assert r_ok.closed
    assert len(ctrl._sessions) == 0
    assert ctrl.get_session(public_only=True, proxy=None) is None

    r_late = _DummyResp()
    assert ctrl.track_response(r_late) is False
    assert r_late.closed


def test_bili_proxy_mid_stream_error_does_not_corrupt_body():
    class _MidStreamFailResp:
        status_code = 200
        headers = {"Content-Type": "audio/mp4"}

        def iter_content(self, chunk_size: int = 32768):
            del chunk_size
            yield b"AUDIO1"
            raise requests.ConnectionError("upstream dropped")

        def close(self):
            pass

    class _FakeCachedSess:
        def request(self, *args, **kwargs):
            del args, kwargs
            return _MidStreamFailResp()

        def close(self):
            pass

    ctrl = bili._BiliHeaderProxyController()
    try:
        tok_url = ctrl.register("https://example.com/audio.m4s", public_only=False)
        ctrl._sessions[(False, None)] = _FakeCachedSess()  # type: ignore[assignment]
        port = ctrl.port
        path = tok_url.split(f":{port}", 1)[1]
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request("GET", path)
            resp = conn.getresponse()
            body = resp.read()
            assert resp.status == 200
            assert body == b"AUDIO1"
            assert b"Upstream request failed" not in body
        finally:
            conn.close()
    finally:
        ctrl.shutdown()


# --- 3. browser_bridge ---


def test_browser_bridge_exclusive_bind_fallback_and_thread_join():
    assert bridge._BridgeHTTPServer.allow_reuse_address is False
    srv1 = bridge.BrowserBridgeServer(port=0, token="t" * 24)
    p1 = srv1.start()
    srv2 = bridge.BrowserBridgeServer(port=p1, token="t" * 24)
    try:
        p2 = srv2.start()
        assert p1 > 0 and p2 > 0 and p2 != p1
        t1 = srv1._thread
        t2 = srv2._thread
        srv2.stop()
        assert srv2._thread is None
        assert t2 is not None and not t2.is_alive()
        srv1.stop()
        assert srv1._thread is None
        assert t1 is not None and not t1.is_alive()
    finally:
        srv2.stop()
        srv1.stop()


def test_browser_bridge_reply_swallows_broken_pipe():
    srv = bridge.BrowserBridgeServer(port=0, token="t" * 24)
    port = srv.start()
    try:
        s = socket.create_connection(("127.0.0.1", port), timeout=2)
        s.sendall(b"GET /api/v1/ping HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
        s.close()
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
        try:
            conn.request("GET", "/api/v1/ping")
            resp = conn.getresponse()
            assert resp.status == 200
        finally:
            conn.close()
    finally:
        srv.stop()


# --- 4. cinema_proxy ---


def test_cinema_proxy_cancel_sub_stream_pops_token():
    proxy = cinema_proxy.LocalCinemaProxy()
    try:
        parent_url = proxy.register_stream("https://example.com/parent.m3u8", public_only=False)
        parent_tok = proxy._extract_token(parent_url)
        sub_url = proxy.register_stream(
            "https://example.com/sub.ts",
            public_only=False,
            root_token=parent_tok,
        )
        sub_tok = proxy._extract_token(sub_url)
        assert sub_tok in proxy._streams
        proxy._cancel_sub_stream(sub_url)
        assert sub_tok not in proxy._streams
        assert parent_tok in proxy._streams
    finally:
        proxy.stop()


def test_cinema_proxy_cancel_sub_only_source_pops_token():
    import inspect

    src = inspect.getsource(cinema_proxy.LocalCinemaProxy._serve_remux)
    assert "self._streams.pop(sub_tok, None)" in src
    assert "self._streams.get(sub_tok)" not in src


# --- 5. durable._replace & mse_remux ---


def test_mse_remux_wait_handles_timeout_expired(tmp_path: Path):
    class _StubProc:
        def __init__(self):
            self.returncode = 0
            self.killed = False
            self.wait_calls = 0

        def poll(self):
            return 0

        def terminate(self):
            pass

        def kill(self):
            self.killed = True

        def wait(self, timeout=None):
            self.wait_calls += 1
            if timeout is not None and self.wait_calls == 2:
                raise subprocess.TimeoutExpired(cmd="ffmpeg", timeout=timeout)
            return 0

    proc = _StubProc()
    with patch.object(mse_remux.subprocess, "Popen", return_value=proc):
        mse_remux._run("ffmpeg", ["-version"], tmp_path, None, 5.0)
    assert proc.killed is True
    assert proc.wait_calls == 3


def test_atomic_writes_route_through_durable_replace(tmp_path: Path):
    calls: list[tuple[Path, int, float]] = []
    real_replace = durable._replace

    def _spy(tmp, path, retries, max_wait):
        calls.append((Path(path), retries, max_wait))
        return real_replace(tmp, path, retries, max_wait)

    with patch.object(durable, "_replace", side_effect=_spy):
        # music_artwork
        img = (
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
            b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
            b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
        )
        assert music_artwork._atomic_write_cache_file(tmp_path / "cover.png", img) is True

        # cinema_curated
        cinema_curated._write_disk_cache({"feeds": {"test": {"items": []}}}, base_dir=tmp_path)

    # live_health retries outside path_lock using durable._waits/is_busy/BACKGROUND_* constants
    waits_calls: list[tuple[int, float]] = []
    real_waits = durable._waits

    def _spy_waits(retries, max_wait):
        waits_calls.append((retries, max_wait))
        return real_waits(retries, max_wait)

    with patch.object(durable, "_waits", side_effect=_spy_waits):
        ok, err = live_health._atomic_write_json(tmp_path / "lh.json", {"ok": True})
        assert ok and not err
    assert waits_calls == [(durable.BACKGROUND_RETRIES, durable.BACKGROUND_MAX_WAIT)]

    with patch.object(durable, "_replace", side_effect=_spy):
        # live_sources_store
        store = live_sources_store.LiveCustomSourceStore(tmp_path / "ls.json")
        store._persist_items_locked({})

    seen_names = {p.name for p, _r, _w in calls}
    assert "cover.png" in seen_names
    assert cinema_curated.CURATED_CACHE_FILENAME in seen_names
    assert "ls.json" in seen_names
    assert all(r == durable.BACKGROUND_RETRIES and w == durable.BACKGROUND_MAX_WAIT for _p, r, w in calls)


def test_cinema_curated_cleans_orphan_tmp_on_replace_error(tmp_path: Path):
    with patch.object(durable, "_replace", side_effect=OSError("disk locked")):
        cinema_curated._write_disk_cache({"feeds": {"x": {}}}, base_dir=tmp_path)
    leftovers = list(tmp_path.glob("*.tmp"))
    assert leftovers == []


def test_cue_sheet_and_mse_remux_use_durable_replace():
    import inspect

    assert "durable._replace(" in inspect.getsource(cue_sheet.split_cue_track_ffmpeg)
    assert "durable._replace(" in inspect.getsource(mse_remux.remux_recordings)
