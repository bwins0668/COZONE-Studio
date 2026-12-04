"""v0.81.0 live-stability regression: sliding-window HLS must never be served from cache.

Covers the three user-reported pain points:
1. Live media playlists bypass _meta_cache entirely (master/VOD still cached),
   prefetch only the newest 1~2 segments, and tight upstream timeouts.
2. Fast probe budget (3s, 18 workers), fresh-cache skip, first-screen limit and
   400ms progressive list refresh.
3. Opt-in trusted live proxy keeps public-target SSRF validation on every hop.
"""
from __future__ import annotations

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import re
import socket
import sys
import threading
import time
from types import SimpleNamespace
import urllib.error
import urllib.request

import pytest

from cozone.core import cinema_proxy, live_catalog, live_probe
from cozone.core.cinema_proxy import LocalCinemaProxy, _classify_hls_playlist
from cozone.core.live_health import LiveHealth, LiveHealthStatus, LiveHealthStore

from tests.qt_helpers import qapp as _shared_qapp


@pytest.fixture
def qapp(request):
    return _shared_qapp(request)


# --------------------------------------------------------------------------- core helpers


@pytest.fixture
def public_fixture(monkeypatch):
    """Test-only resolver mapping *.public.test to loopback; production validation unchanged."""

    def public_resolver(host, port):
        if host == "live.public.test":
            return ((socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, ("127.0.0.1", port)),)
        raise live_catalog.PublicHTTPURLError("fixture host is not public")

    monkeypatch.setattr(live_catalog, "resolve_public_addresses", public_resolver)


_TS_PACKET = b"\x47\x40\x00\x10" + b"\xff" * 184
_TS_SEGMENT = _TS_PACKET * 256
_WINDOW = 4
_CYCLE = 2.0


@contextmanager
def _live_server():
    """Sliding-window live HLS origin: EXT-X-MEDIA-SEQUENCE advances every 2 seconds."""
    t0 = time.monotonic()
    state = SimpleNamespace(playlist_hits=0)

    def current_seq():
        return int((time.monotonic() - t0) // _CYCLE)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_GET(self):  # noqa: N802
            seq = current_seq()
            if self.path == "/live.m3u8":
                state.playlist_hits += 1
                lines = [
                    "#EXTM3U",
                    "#EXT-X-VERSION:3",
                    f"#EXT-X-TARGETDURATION:{int(_CYCLE)}",
                    f"#EXT-X-MEDIA-SEQUENCE:{seq}",
                ]
                for i in range(_WINDOW):
                    lines += ["#EXTINF:2.0,", f"seg{seq + i}.ts"]
                body = "\n".join(lines) + "\n"
                ctype = "application/vnd.apple.mpegurl"
                status = 200
                payload = body.encode()
            elif re.fullmatch(r"/seg\d+\.ts", self.path):
                num = int(self.path[4:-3])
                if num >= seq - 2:
                    status, ctype, payload = 200, "video/mp2t", _TS_SEGMENT
                else:
                    status, ctype, payload = 404, "text/plain", b"expired"
            else:
                status, ctype, payload = 404, "text/plain", b"not found"
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield SimpleNamespace(port=server.server_address[1], state=state, seq=current_seq)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _fetch_full(url):
    try:
        with urllib.request.urlopen(url, timeout=10) as response:
            return response.status, response.read(), dict(response.headers)
    except urllib.error.HTTPError as error:
        return error.code, error.read(), dict(error.headers)


def _fetch(url):
    status, body, _headers = _fetch_full(url)
    return status, body


def _token(proxy_url):
    return proxy_url.split("/stream/", 1)[1].split("/", 1)[0]


def _segment_urls(body: bytes) -> list[str]:
    return [ln for ln in body.decode().splitlines() if ln.startswith("http://127.0.0.1:")]


# --------------------------------------------------------------------------- 1. cache bug


def test_playlist_classification_master_vod_live():
    assert _classify_hls_playlist("#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nv.m3u8\n") == "master"
    assert _classify_hls_playlist("#EXTM3U\n#EXTINF:4,\na.ts\n#EXT-X-ENDLIST\n") == "vod"
    assert _classify_hls_playlist("#EXTM3U\n#EXT-X-PLAYLIST-TYPE:VOD\n#EXTINF:4,\na.ts\n") == "vod"
    assert _classify_hls_playlist("#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:9\n#EXTINF:2,\na.ts\n") == "live"
    assert _classify_hls_playlist("#EXTM3U\n#EXT-X-PLAYLIST-TYPE:EVENT\n#EXTINF:2,\na.ts\n") == "live"


def test_live_sliding_window_never_served_from_cache(public_fixture):
    """Headline v0.81 regression: >3 window cycles of requests always return the newest window."""
    with _live_server() as srv:
        proxy = LocalCinemaProxy()
        try:
            origin = f"http://live.public.test:{srv.port}/live.m3u8"
            local = proxy.register_stream(origin, public_only=True)
            ckey = f"{_token(local)}|{origin}"
            seqs = []
            for round_idx in range(4):
                if round_idx:
                    time.sleep(_CYCLE + 0.3)
                status, body, headers = _fetch_full(local)
                assert status == 200, body
                cache_control = headers.get("Cache-Control", "")
                assert "no-store" in cache_control and "no-cache" in cache_control
                match = re.search(r"#EXT-X-MEDIA-SEQUENCE:(\d+)", body.decode())
                assert match, body
                seqs.append(int(match.group(1)))
                assert proxy._meta_cache.get(ckey, ttl=600.0) is None
                urls = _segment_urls(body)
                assert len(urls) == _WINDOW
                seg_status, seg_body = _fetch(urls[-1])
                assert seg_status == 200 and seg_body.startswith(b"\x47")
            assert all(later > earlier for earlier, later in zip(seqs, seqs[1:])), seqs
            assert seqs[-1] - seqs[0] >= 3, seqs
            assert ckey in proxy._live_meta_keys
            assert srv.state.playlist_hits >= 4
        finally:
            proxy.stop()


def test_live_window_refresh_prefetches_only_newest_two(public_fixture, monkeypatch):
    with _live_server() as srv:
        proxy = LocalCinemaProxy()
        recorded: list[list[str]] = []
        monkeypatch.setattr(
            proxy, "_schedule_prefetch_urls",
            lambda reg, targets, gen: recorded.append(list(targets)),
        )
        try:
            origin = f"http://live.public.test:{srv.port}/live.m3u8"
            local = proxy.register_stream(origin, public_only=True)
            status, body, _headers = _fetch_full(local)
            assert status == 200
            reg = proxy._get_stream(_token(local))
            assert reg.is_live is True
            assert recorded and recorded[0] == reg.segments[-2:]
            assert len(recorded[0]) <= 2
        finally:
            proxy.stop()


def test_live_playlist_under_default_policy_also_never_cached():
    with _live_server() as srv:
        proxy = LocalCinemaProxy()
        try:
            origin = f"http://127.0.0.1:{srv.port}/live.m3u8"
            local = proxy.register_stream(origin)
            ckey = f"{_token(local)}|{origin}"
            first_status, first_body, _h = _fetch_full(local)
            assert first_status == 200
            time.sleep(_CYCLE + 0.3)
            second_status, second_body, _h = _fetch_full(local)
            assert second_status == 200
            assert first_body != second_body
            assert proxy._meta_cache.get(ckey, ttl=600.0) is None
            assert ckey in proxy._live_meta_keys
        finally:
            proxy.stop()


def test_vod_manifest_still_cached_for_cinema():
    manifest = b"#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4.0,\npart.ts\n#EXT-X-ENDLIST\n"
    routes = {
        "/vod.m3u8": (200, {"Content-Type": "application/vnd.apple.mpegurl"}, manifest),
        "/part.ts": (200, {"Content-Type": "video/mp2t"}, _TS_SEGMENT),
    }
    with _static_server(routes) as srv:
        proxy = LocalCinemaProxy()
        try:
            origin = f"http://127.0.0.1:{srv.port}/vod.m3u8"
            local = proxy.register_stream(origin)
            ckey = f"{_token(local)}|{origin}"
            assert _fetch(local)[0] == 200
            assert proxy._meta_cache.get(ckey, ttl=120.0) is not None
            hits_before = proxy.stats()["meta_hits"]
            assert _fetch(local)[0] == 200
            assert proxy.stats()["meta_hits"] == hits_before + 1
        finally:
            proxy.stop()


def test_prewarm_live_does_not_pollute_meta_cache(public_fixture, monkeypatch):
    with _live_server() as srv:
        proxy = LocalCinemaProxy()
        monkeypatch.setattr(proxy._prefetch_pool, "submit", lambda fn, *a, **k: fn())
        recorded: list[list[str]] = []
        monkeypatch.setattr(
            proxy, "_schedule_prefetch_urls",
            lambda reg, targets, gen: recorded.append(list(targets)),
        )
        try:
            origin = f"http://live.public.test:{srv.port}/live.m3u8"
            local = proxy.prewarm_next_stream(origin, public_only=True)
            ckey = f"{_token(local)}|{origin}"
            assert proxy._meta_cache.get(ckey, ttl=600.0) is None
            assert ckey in proxy._live_meta_keys
            reg = proxy._get_stream(_token(local))
            assert recorded and recorded[0] == reg.segments[-2:]
        finally:
            proxy.stop()


@contextmanager
def _static_server(routes):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_GET(self):  # noqa: N802
            status, headers, body = routes.get(self.path, (404, {}, b"not found"))
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield SimpleNamespace(port=server.server_address[1])
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


# --------------------------------------------------------------------------- 3. trusted proxy


def test_trusted_proxy_rejects_private_targets():
    proxy = LocalCinemaProxy()
    try:
        with pytest.raises(live_catalog.PublicHTTPURLError):
            proxy.register_stream(
                "http://127.0.0.1:9/private.m3u8",
                public_only=True,
                trusted_proxy="http://127.0.0.1:7890",
            )
    finally:
        proxy.stop()


def test_trusted_proxy_scheme_validation(monkeypatch):
    with pytest.raises(ValueError):
        cinema_proxy._validate_trusted_proxy("ftp://127.0.0.1:21")
    with pytest.raises(ValueError):
        cinema_proxy._validate_trusted_proxy("http://127.0.0.1:7890\r\nX: y")
    monkeypatch.setitem(sys.modules, "socks", None)
    with pytest.raises(ValueError, match="PySocks"):
        cinema_proxy._validate_trusted_proxy("socks5://127.0.0.1:1080")
    assert cinema_proxy._validate_trusted_proxy(None) is None
    assert cinema_proxy._validate_trusted_proxy("http://127.0.0.1:7890") == "http://127.0.0.1:7890"


def test_trusted_proxy_session_validates_every_hop_before_send():
    proxy = LocalCinemaProxy()
    try:
        sess = proxy._get_http_session(None, public_only=True, trusted_proxy="http://proxy.example:8080")
        assert isinstance(sess, cinema_proxy._PublicProxiedSession)
        assert sess.proxies["https"] == "http://proxy.example:8080"
        with pytest.raises(live_catalog.PublicHTTPURLError):
            sess.get("http://127.0.0.1:1/secret.m3u8")
        with pytest.raises(live_catalog.PublicHTTPURLError):
            sess.rebuild_auth(SimpleNamespace(url="http://10.0.0.1:80/secret.m3u8"), SimpleNamespace())
        # Strict pinned mode (no opt-in) still refuses any proxy parameter.
        with pytest.raises(ValueError, match="proxy URLs"):
            proxy._get_http_session("http://proxy.example:8080", public_only=True)
    finally:
        proxy.stop()


def test_remux_session_passes_http_proxy_to_ffmpeg(monkeypatch):
    from cozone.core import live_ffmpeg_bridge

    captured: list[list[str]] = []

    class _Proc:
        stdin = stdout = stderr = None

        def poll(self):
            return 0

        def kill(self):
            pass

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(live_ffmpeg_bridge.subprocess, "Popen", lambda cmd, **kw: captured.append(cmd) or _Proc())
    session = live_ffmpeg_bridge.LiveFFmpegRemuxSession(
        "https://8.8.8.8/live.m3u8", public_only=False, ffmpeg_exe="ffmpeg-fake",
        http_proxy="http://127.0.0.1:7890",
    )
    session.close()
    assert captured and "-http_proxy" in captured[0]
    assert captured[0][captured[0].index("-http_proxy") + 1] == "http://127.0.0.1:7890"
    assert "-reconnect" in captured[0] and "-reconnect_streamed" in captured[0]
    captured.clear()
    socks_session = live_ffmpeg_bridge.LiveFFmpegRemuxSession(
        "https://8.8.8.8/live.m3u8", public_only=False, ffmpeg_exe="ffmpeg-fake",
        http_proxy="socks5://127.0.0.1:1080",
    )
    socks_session.close()
    assert captured and "-http_proxy" not in captured[0]


# --------------------------------------------------------------------------- 2. probe engine


def test_probe_fast_fail_budget_and_defaults(monkeypatch):
    import inspect

    sig = inspect.signature(live_probe.probe_channels)
    assert sig.parameters["concurrency"].default == 16
    assert sig.parameters["timeout"].default == 3.0
    assert inspect.signature(live_probe.probe_channel).parameters["timeout"].default == 3.0

    captured = {}

    class _Resp:
        status_code = 200
        headers = {"Content-Type": "application/vnd.apple.mpegurl"}
        url = "https://8.8.8.8/x.m3u8"

        def iter_content(self, chunk_size=4096):
            yield b"#EXTM3U\n"

        def close(self):
            pass

    class _Sess:
        def get(self, url, **kwargs):
            captured.update(kwargs)
            return _Resp()

    monkeypatch.setattr(live_probe, "_probe_session", lambda proxy=None: _Sess())
    live_probe._fast_public_probe_fetch("https://8.8.8.8/x.m3u8", timeout=3.0)
    assert captured["timeout"] == pytest.approx((1.8, 2.5))


def test_probe_channels_flows_proxy_to_workers(monkeypatch):
    seen = {}

    def fake_probe(channel, *, timeout, cancel, proxy=None):
        seen["proxy"] = proxy
        seen["timeout"] = timeout
        return live_probe.LiveProbeResult(channel.key, LiveHealthStatus.REACHABLE, 10)

    monkeypatch.setattr(live_probe, "probe_channel", fake_probe)
    channel = live_catalog.LiveChannel(
        key="x", name="X", provider="p", country="国际", language="zh", category="新闻",
        url="https://media.example.com/live.m3u8", source_type="hls",
    )
    results = live_probe.probe_channels([channel], proxy="http://127.0.0.1:7890")
    assert len(results) == 1
    assert seen == {"proxy": "http://127.0.0.1:7890", "timeout": 3.0}


# --------------------------------------------------------------------------- GUI regressions


class _Host:
    def __init__(self, proxy=""):
        self.s = SimpleNamespace(proxy_for=lambda _name: proxy)

    def analyse_text(self, text):
        return {"count": 0, "text": text}


def _page(qapp, *, host=None, **kwargs):
    from cozone.gui.studio.page_live import LiveHubPage

    kwargs.setdefault("auto_probe", False)
    page = LiveHubPage(host if host is not None else _Host(), **kwargs)
    page.resize(1120, 760)
    page.show()
    qapp.processEvents()
    return page


def _wait_until(qapp, predicate, timeout_ms=5000):
    from PySide6.QtTest import QTest

    elapsed = 0
    while not predicate() and elapsed < timeout_ms:
        QTest.qWait(20)
        qapp.processEvents()
        elapsed += 20
    assert predicate()


def _channel(key, **kwargs):
    return live_catalog.LiveChannel(
        key=key, name=kwargs.pop("name", key), provider="Public",
        country=kwargs.pop("country", "国际"), language="中文", category="新闻",
        url=kwargs.pop("url", f"https://media.example.com/{key}.m3u8"),
        source_type="hls", **kwargs,
    )


def _fresh_store(tmp_path):
    return LiveHealthStore(tmp_path / "health.json")


def test_auto_probe_skips_fresh_cache_and_manual_reprobe_forces(qapp, tmp_path, monkeypatch):
    import cozone.gui.studio.page_live as pl

    store = _fresh_store(tmp_path)
    now = time.time()
    store.update(LiveHealth(
        key="cached", status=LiveHealthStatus.VERIFIED, checked_at=now,
        expires_at=now + 600, verified_at=now, latency_ms=40,
    ))
    calls = []

    def probe(channels, **kwargs):
        calls.append([c.key for c in channels])
        return tuple(live_probe.LiveProbeResult(c.key, LiveHealthStatus.REACHABLE, 20) for c in channels)

    monkeypatch.setattr(pl, "probe_channels", probe)
    page = _page(qapp, health_store=store, auto_probe=False)
    page._auto_probe = True  # enable after show() so the featured seed probe does not interfere
    try:
        page.set_channels((_channel("cached"), _channel("new")))
        _wait_until(qapp, lambda: not page._workers)
        assert calls == [["new"]]
        page.reprobe_channels()
        _wait_until(qapp, lambda: not page._workers)
        assert len(calls) == 2 and set(calls[1]) == {"cached", "new"}
    finally:
        page.shutdown()
        page.close()


def test_auto_probe_first_screen_limit(qapp, tmp_path, monkeypatch):
    import cozone.gui.studio.page_live as pl

    sizes = []

    def probe(channels, **kwargs):
        sizes.append(len(channels))
        return tuple(live_probe.LiveProbeResult(c.key, LiveHealthStatus.REACHABLE, 20) for c in channels)

    monkeypatch.setattr(pl, "probe_channels", probe)
    page = _page(qapp, health_store=_fresh_store(tmp_path), auto_probe=False)
    page._auto_probe = True
    try:
        page.set_channels(tuple(_channel(f"c{i:02d}") for i in range(90)))
        _wait_until(qapp, lambda: not page._workers)
        assert sizes and sizes[0] == pl.AUTO_PROBE_CHANNELS
        assert pl.AUTO_PROBE_CHANNELS == 72
    finally:
        page.shutdown()
        page.close()


def test_probe_progressive_flush_updates_store_before_done(qapp, tmp_path, monkeypatch):
    import cozone.gui.studio.page_live as pl

    store = _fresh_store(tmp_path)
    started = threading.Event()
    release = threading.Event()

    def probe(channels, *, on_result=None, cancel=None, **kwargs):
        result = live_probe.LiveProbeResult(channels[0].key, LiveHealthStatus.REACHABLE, 30)
        if on_result is not None:
            on_result(result)
        started.set()
        release.wait(4.0)
        return (result,)

    monkeypatch.setattr(pl, "probe_channels", probe)
    page = _page(qapp, health_store=store, auto_probe=False)
    page._auto_probe = True
    try:
        page.set_channels((_channel("early"), _channel("late")))
        assert started.wait(2.0)
        # The 400ms flush timer must surface the first verdict while the batch is still running.
        _wait_until(qapp, lambda: store.get("early").status == LiveHealthStatus.REACHABLE, timeout_ms=3000)
        assert page._probe_workers, "flush happened only after the whole batch finished"
        release.set()
        _wait_until(qapp, lambda: not page._workers)
        assert "检测完成" in page.status_lbl.text()
    finally:
        release.set()
        page.shutdown()
        page.close()


def test_live_proxy_toggle_persists_and_wires_player(qapp, tmp_path, monkeypatch):
    import cozone.gui.studio.page_live as pl

    prefs: dict = {}
    monkeypatch.setattr(pl, "load_live_prefs", lambda: dict(prefs))
    monkeypatch.setattr(pl, "save_live_prefs", lambda value: prefs.update(value))
    page = _page(qapp, host=_Host("http://127.0.0.1:7890"), health_store=_fresh_store(tmp_path))
    try:
        assert page.live_proxy_check.isChecked() is False
        assert page._live_proxy_url() is None
        page.live_proxy_check.setChecked(True)
        assert prefs.get("use_live_proxy") is True
        assert page._live_proxy_url() == "http://127.0.0.1:7890"
        player = page._ensure_player()
        assert player._live_proxy == "http://127.0.0.1:7890"
        assert "已启用" in page.live_proxy_check.toolTip()
        page.live_proxy_check.setChecked(False)
        assert prefs.get("use_live_proxy") is False
        assert page._live_proxy_url() is None
        assert player._live_proxy is None
    finally:
        page.shutdown()
        page.close()


def test_live_proxy_toggle_without_configured_proxy_shows_direct_hint(qapp, tmp_path, monkeypatch):
    import cozone.gui.studio.page_live as pl

    monkeypatch.setattr(pl, "load_live_prefs", lambda: {})
    monkeypatch.setattr(pl, "save_live_prefs", lambda value: None)
    page = _page(qapp, host=_Host(""), health_store=_fresh_store(tmp_path))
    try:
        page.live_proxy_check.setChecked(True)
        assert page._live_proxy_url() is None
        assert "尚未配置" in page.live_proxy_check.toolTip()
    finally:
        page.shutdown()
        page.close()


def test_verified_low_latency_channels_sort_above_failed(qapp, tmp_path):
    store = _fresh_store(tmp_path)
    now = time.time()
    store.update_many([
        LiveHealth(key="fast", status=LiveHealthStatus.VERIFIED, checked_at=now, expires_at=now + 600, verified_at=now, latency_ms=50),
        LiveHealth(key="slow", status=LiveHealthStatus.REACHABLE, checked_at=now, expires_at=now + 600, latency_ms=900),
        LiveHealth(key="dead", status=LiveHealthStatus.FAILED, checked_at=now, expires_at=now + 600, fail_count=2),
    ])
    page = _page(qapp, health_store=store)
    try:
        page.set_channels((_channel("dead"), _channel("new"), _channel("slow"), _channel("fast")))
        keys = [page.channel_list.item(i).data(0x0100) for i in range(page.channel_list.count())]
        assert keys == ["fast", "slow", "new", "dead"]
    finally:
        page.shutdown()
        page.close()