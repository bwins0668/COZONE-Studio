"""COZONE v0.82.0 offline regression suite: Live Deep Experience & Self-Healing.

100% offline and deterministic (compatible with tests/conftest.py network blocking):
1. Live Prewarm & Zero-Cache Contract (master pruning, fMP4 init map + newest-2 prefetch,
   Live Media Playlist zero-cache preservation, CinemaPlayerWidget prewarm reuse & _seg_cache hit).
2. Tiered Startup Watchdog (8s direct / 12s proxy / 4s retry / 12s VOD) &
   EXT-X-TARGETDURATION Adaptive Stall Threshold + consecutive segment error fast-fail.
3. 3-Tier Self-Healing (Tier 1 same-line reconnect -> Tier 2 FFmpeg /remux -> Tier 3 backup failover
   in <15s) & Sequence Rollback auto #EXT-X-DISCONTINUITY injection.
4. XMLTV EPG Parser (timezones, cross-midnight, inferred stop, gzip, offline fallback),
   >=6h disk cache roundtrip, Traditional/Simplified + alias matching >=80% on FEATURED_LIVE_CHANNELS,
   and Offscreen Qt UI for VirtualChannelListView + LiveHubPage + fail_count auto-demotion.
5. Local threading HTTP + CONNECT Proxy Fixture Regression (trusted_proxy forwarding, CONNECT tunnel
   handshake & bidirectional relay, multi-hop 302 SSRF rejection before reaching proxy, private child
   URL rejection, legacy public_only+proxy rejection, missing PySocks error, FFmpeg -http_proxy policy).
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import gzip
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import select
import socket
import sys
import threading
import time
from types import SimpleNamespace
import urllib.error
import urllib.request
from urllib.parse import urlsplit

import pytest

from cozone.core import cinema_proxy, live_catalog, live_probe
from cozone.core.cinema_models import CinemaItem, PlayEpisode, PlayRoute, make_item_key
from cozone.core.cinema_proxy import LocalCinemaProxy
from cozone.core.live_epg import (
    NO_EPG_TEXT,
    LiveEpgService,
    normalize_epg_name,
    parse_xmltv_bytes,
    parse_xmltv_timestamp,
)
from cozone.core.live_health import LiveHealth, LiveHealthStatus, LiveHealthStore
from tests.qt_helpers import qapp as _shared_qapp


@pytest.fixture
def qapp(request):
    return _shared_qapp(request)


@pytest.fixture
def public_fixture(monkeypatch):
    """Test-only resolver mapping *.public.test to 127.0.0.1; production validation unchanged."""

    def public_resolver(host, port, *, deadline=None):
        if host.endswith(".public.test") or host == "live.public.test":
            return ((socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, ("127.0.0.1", port)),)
        raise live_catalog.PublicHTTPURLError("fixture host is not public")

    monkeypatch.setattr(live_catalog, "resolve_public_addresses", public_resolver)


_TS_PACKET = b"\x47\x40\x00\x10" + b"\xff" * 184
_TS_SEGMENT = _TS_PACKET * 64
_FMP4_INIT = b"\x00\x00\x00\x18ftypiso6\x00\x00\x00\x01iso6msdh" + b"\x00" * 256
_FMP4_SEG = b"\x00\x00\x00\x18stypmsdh\x00\x00\x00\x00msdhmsix" + b"\xab" * 512


def _fetch_full(url: str) -> tuple[int, bytes, dict[str, str]]:
    try:
        with urllib.request.urlopen(url, timeout=10) as resp:
            return resp.status, resp.read(), dict(resp.headers)
    except urllib.error.HTTPError as err:
        return err.code, err.read(), dict(err.headers)


def _token(proxy_url: str) -> str:
    return proxy_url.split("/stream/", 1)[1].split("/", 1)[0]


def _proxied_lines(body: bytes) -> list[str]:
    return [ln.strip() for ln in body.decode("utf-8", errors="replace").splitlines() if ln.startswith("http://127.0.0.1:")]


class _Host:
    def __init__(self, proxy: str = "") -> None:
        self.s = SimpleNamespace(proxy_for=lambda _name: proxy)

    def analyse_text(self, text: str) -> dict:
        return {"count": 0, "text": text}


class _FakeMediaPlayer:
    """Minimal QtMultimedia-compatible stub for deterministic offline player tests."""

    def __init__(self) -> None:
        self.sources: list[str] = []
        self.playing = False
        self.pos_ms = 0

    def setSource(self, qurl) -> None:  # noqa: N802
        self.sources.append(qurl.toString() if hasattr(qurl, "toString") else str(qurl))

    def play(self) -> None:
        self.playing = True

    def stop(self) -> None:
        self.playing = False

    def pause(self) -> None:
        self.playing = False

    def position(self) -> int:
        return self.pos_ms

    def hasVideo(self) -> bool:  # noqa: N802
        return self.playing

    def metaData(self):  # noqa: N802
        return SimpleNamespace()

    def setPlaybackRate(self, _rate: float) -> None:  # noqa: N802
        pass

    def setPosition(self, pos: int) -> None:  # noqa: N802
        self.pos_ms = int(pos)


@contextmanager
def _route_server(handler_fn):
    """Generic local HTTP server delegating GET requests to handler_fn(path, headers)."""
    seen: list[str] = []
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_GET(self):  # noqa: N802
            with lock:
                seen.append(self.path)
            status, headers, body = handler_fn(self.path, dict(self.headers))
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield SimpleNamespace(port=server.server_address[1], seen=seen, lock=lock)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@contextmanager
def _local_http_connect_proxy():
    """Real local threading HTTP proxy supporting both HTTP forward and CONNECT tunneling."""
    seen_requests: list[tuple[str, str]] = []
    lock = threading.Lock()

    def _resolve_target(host: str, port: int) -> tuple[str, int]:
        if host.endswith(".public.test") or host == "live.public.test":
            return ("127.0.0.1", port)
        return (host, port)

    class ProxyHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):  # noqa: A002
            return

        def do_GET(self):  # noqa: N802
            with lock:
                seen_requests.append(("GET", self.path))
            parsed = urlsplit(self.path)
            host = parsed.hostname or ""
            port = parsed.port or 80
            rel_path = parsed.path or "/"
            if parsed.query:
                rel_path = f"{rel_path}?{parsed.query}"
            connect_host, connect_port = _resolve_target(host, port)
            conn = HTTPConnection(connect_host, connect_port, timeout=5)
            try:
                fwd_headers = {
                    k: v
                    for k, v in self.headers.items()
                    if k.lower() not in {"proxy-connection", "connection", "keep-alive"}
                }
                fwd_headers["Connection"] = "close"
                conn.request("GET", rel_path, headers=fwd_headers)
                resp = conn.getresponse()
                body = resp.read()
                self.send_response(resp.status, resp.reason)
                for k, v in resp.getheaders():
                    if k.lower() in {"transfer-encoding", "connection", "keep-alive", "content-length"}:
                        continue
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                if body:
                    self.wfile.write(body)
            finally:
                conn.close()
                self.close_connection = True

        def do_CONNECT(self):  # noqa: N802
            with lock:
                seen_requests.append(("CONNECT", self.path))
            host_part, _, port_part = self.path.rpartition(":")
            host = host_part.strip("[]")
            port = int(port_part or 443)
            connect_host, connect_port = _resolve_target(host, port)
            upstream = socket.create_connection((connect_host, connect_port), timeout=5)
            upstream.settimeout(2.0)
            self.connection.settimeout(2.0)
            try:
                self.wfile.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                self.wfile.flush()
                sockets = [self.connection, upstream]
                while sockets:
                    readable, _, exceptional = select.select(sockets, [], sockets, 1.0)
                    if exceptional or not readable:
                        break
                    for sock in readable:
                        other = upstream if sock is self.connection else self.connection
                        try:
                            data = sock.recv(4096)
                        except OSError:
                            data = b""
                        if not data:
                            sockets = []
                            break
                        other.sendall(data)
            finally:
                try:
                    upstream.close()
                except OSError:
                    pass
                self.close_connection = True

    server = ThreadingHTTPServer(("127.0.0.1", 0), ProxyHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield SimpleNamespace(
            port=server.server_address[1],
            url=f"http://127.0.0.1:{server.server_address[1]}",
            seen_requests=seen_requests,
            lock=lock,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


# ===========================================================================
# 1. Live Prewarm & Zero-Cache Contract
# ===========================================================================


def test_prewarm_master_and_fmp4_live_media_zero_cache_and_target_duration(public_fixture, monkeypatch):
    master_m3u8 = (
        "#EXTM3U\n"
        '#EXT-X-STREAM-INF:BANDWIDTH=12000000,RESOLUTION=3840x2160,CODECS="hvc1.1.6.L150"\n'
        "4k.m3u8\n"
        '#EXT-X-STREAM-INF:BANDWIDTH=4500000,RESOLUTION=1920x1080,CODECS="avc1.640028,mp4a.40.2"\n'
        "1080p.m3u8\n"
        '#EXT-X-STREAM-INF:BANDWIDTH=1500000,RESOLUTION=1280x720,CODECS="avc1.4d401f,mp4a.40.2"\n'
        "720p.m3u8\n"
    ).encode()
    media_m3u8 = (
        "#EXTM3U\n"
        "#EXT-X-VERSION:7\n"
        "#EXT-X-TARGETDURATION:4\n"
        "#EXT-X-MEDIA-SEQUENCE:10\n"
        '#EXT-X-MAP:URI="init.mp4"\n'
        "#EXTINF:4.0,\n"
        "seg10.m4s\n"
        "#EXTINF:4.0,\n"
        "seg11.m4s\n"
        "#EXTINF:4.0,\n"
        "seg12.m4s\n"
        "#EXTINF:4.0,\n"
        "seg13.m4s\n"
    ).encode()

    def handle(path: str, _hdrs: dict):
        if path == "/master.m3u8":
            return 200, {"Content-Type": "application/vnd.apple.mpegurl"}, master_m3u8
        if path == "/1080p.m3u8":
            return 200, {"Content-Type": "application/vnd.apple.mpegurl"}, media_m3u8
        if path == "/init.mp4":
            return 200, {"Content-Type": "video/mp4"}, _FMP4_INIT
        if path.startswith("/seg") and path.endswith(".m4s"):
            return 200, {"Content-Type": "video/iso.segment"}, _FMP4_SEG
        return 404, {"Content-Type": "text/plain"}, b"not found"

    with _route_server(handle) as srv:
        proxy = LocalCinemaProxy()
        monkeypatch.setattr(proxy._prefetch_pool, "submit", lambda fn, *a, **k: fn())
        try:
            origin = f"http://live.public.test:{srv.port}/master.m3u8"
            local = proxy.prewarm_next_stream(origin, public_only=True)
            tok = _token(local)
            media_origin = f"http://live.public.test:{srv.port}/1080p.m3u8"

            # Master pruned to 1080p H.264 (never fetched 4k.m3u8)
            assert "/1080p.m3u8" in srv.seen
            assert "/4k.m3u8" not in srv.seen
            # Target duration recorded
            assert proxy.stream_target_duration(local) == pytest.approx(4.0)
            # Live media playlist MUST NOT be stored in _meta_cache (zero-cache contract)
            assert proxy._meta_cache.get(f"{tok}|{media_origin}", ttl=600.0) is None
            assert f"{tok}|{media_origin}" in proxy._live_meta_keys
            # Init map + newest 2 fMP4 segments prefetched
            assert "/init.mp4" in srv.seen
            assert "/seg12.m4s" in srv.seen and "/seg13.m4s" in srv.seen

            # Now fetch rewritten master -> rewritten 1080p media -> newest .m4s segment -> hits _seg_cache!
            st_m, body_m, _h = _fetch_full(local)
            assert st_m == 200
            child_urls = _proxied_lines(body_m)
            assert len(child_urls) == 1
            st_p, body_p, hdr_p = _fetch_full(child_urls[0])
            assert st_p == 200
            assert "no-store" in hdr_p.get("Cache-Control", "")
            seg_urls = _proxied_lines(body_p)
            assert seg_urls
            hits_before = proxy.stats()["seg_hits"]
            st_s, body_s, _h = _fetch_full(seg_urls[-1])
            assert st_s == 200 and body_s == _FMP4_SEG
            assert proxy.stats()["seg_hits"] >= hits_before + 1
        finally:
            proxy.stop()


def test_player_prewarm_live_channel_reuses_proxy_url_and_hits_seg_cache(qapp, public_fixture, monkeypatch):
    from cozone.gui.studio.cinema_player import CinemaPlayerWidget

    live_m3u8 = (
        "#EXTM3U\n"
        "#EXT-X-VERSION:3\n"
        "#EXT-X-TARGETDURATION:3\n"
        "#EXT-X-MEDIA-SEQUENCE:20\n"
        "#EXTINF:3.0,\nseg20.ts\n"
        "#EXTINF:3.0,\nseg21.ts\n"
        "#EXTINF:3.0,\nseg22.ts\n"
        "#EXTINF:3.0,\nseg23.ts\n"
    ).encode()

    def handle(path: str, _hdrs: dict):
        if path == "/live.m3u8":
            return 200, {"Content-Type": "application/vnd.apple.mpegurl"}, live_m3u8
        if path.startswith("/seg") and path.endswith(".ts"):
            return 200, {"Content-Type": "video/mp2t"}, _TS_SEGMENT
        return 404, {"Content-Type": "text/plain"}, b"not found"

    with _route_server(handle) as srv:
        player = CinemaPlayerWidget(_Host(), live_mode=True)
        fake_mp = _FakeMediaPlayer()
        monkeypatch.setattr(player, "_ensure_player", lambda: fake_mp)
        player._mp = fake_mp
        monkeypatch.setattr(player._proxy._prefetch_pool, "submit", lambda fn, *a, **k: fn())
        try:
            origin = f"http://live.public.test:{srv.port}/live.m3u8"
            prewarmed = player.prewarm_live_channel(origin)
            assert prewarmed.startswith("http://127.0.0.1:")
            assert len(player._prewarmed_pool) >= 1

            reg_calls = 0
            orig_register = player._proxy.register_stream

            def spy_register(*a, **k):
                nonlocal reg_calls
                reg_calls += 1
                return orig_register(*a, **k)

            monkeypatch.setattr(player._proxy, "register_stream", spy_register)
            ep = PlayEpisode(name="直播", url=origin, index=0)
            route = PlayRoute(name="精选", source_id="live", source_name="精选", episodes=(ep,))
            item = CinemaItem(
                key=make_item_key("测试台", "国际", origin),
                title="测试台",
                source_id="live",
                source_name="精选",
                routes=(route,),
            )
            assert player.play_episode(item, route, ep) is True
            assert reg_calls == 0
            assert player._cur_proxy_url == prewarmed

            # Fetching newest segment via prewarmed manifest hits _seg_cache
            st_p, body_p, _h = _fetch_full(prewarmed)
            assert st_p == 200
            seg_urls = _proxied_lines(body_p)
            assert seg_urls
            st_s, body_s, _h = _fetch_full(seg_urls[-1])
            assert st_s == 200 and body_s.startswith(b"\x47")
            assert player._proxy.stats()["seg_hits"] >= 1
        finally:
            player.shutdown()
            player.close()


# ===========================================================================
# 2. Tiered Watchdog & Adaptive Stall Threshold
# ===========================================================================


def test_tiered_load_timeout_ms(qapp):
    from cozone.gui.studio.cinema_player import CinemaPlayerWidget

    live_player = CinemaPlayerWidget(_Host(), live_mode=True)
    vod_player = CinemaPlayerWidget(_Host(), live_mode=False)
    try:
        assert live_player._effective_load_timeout_ms() == 8000
        live_player.set_live_proxy("http://127.0.0.1:7890")
        assert live_player._effective_load_timeout_ms() == 12000
        assert live_player._effective_load_timeout_ms(_is_retry=True) == 4000
        live_player.set_live_proxy(None)
        assert live_player._effective_load_timeout_ms() == 8000
        assert live_player._effective_load_timeout_ms(_is_retry=True) == 4000
        assert vod_player._effective_load_timeout_ms() == 12000
    finally:
        live_player.shutdown()
        live_player.close()
        vod_player.shutdown()
        vod_player.close()


def test_adaptive_stall_threshold_and_fast_fail(qapp, monkeypatch):
    from cozone.gui.studio.cinema_player import CinemaPlayerWidget

    player = CinemaPlayerWidget(_Host(), live_mode=True)
    try:
        player._cur_proxy_url = "http://127.0.0.1:9999/stream/tok/live.m3u8"
        hint = {"consecutive_seg_errors": 0, "seq_rollbacks": 0, "target_duration": 0.0}
        monkeypatch.setattr(player._proxy, "stream_target_duration", lambda _u: hint["target_duration"])
        monkeypatch.setattr(player._proxy, "stream_health_hint", lambda _u: dict(hint))

        # Unknown target_duration -> default 15.0s
        hint["target_duration"] = 0.0
        assert player._effective_stall_threshold_sec() == pytest.approx(15.0)

        # target_duration 2s -> ~6.5s
        hint["target_duration"] = 2.0
        assert 6.0 <= player._effective_stall_threshold_sec() <= 7.5

        # target_duration 6s -> ~14.4s
        hint["target_duration"] = 6.0
        assert 13.5 <= player._effective_stall_threshold_sec() <= 15.5

        # target_duration 10s -> ~22.0s
        hint["target_duration"] = 10.0
        assert 20.0 <= player._effective_stall_threshold_sec() <= 24.0

        # Active consecutive_seg_errors >= 2 -> fast-fail <= 5.5s
        hint["target_duration"] = 6.0
        hint["consecutive_seg_errors"] = 2
        assert player._effective_stall_threshold_sec() <= 5.5
    finally:
        player.shutdown()
        player.close()


# ===========================================================================
# 3. 3-Tier Self-Healing & Sequence Rollback Fault Injection
# ===========================================================================


def test_live_sequence_rollback_injects_discontinuity(public_fixture):
    seq_box = {"calls": 0}

    def handle(path: str, _hdrs: dict):
        if path == "/live.m3u8":
            seq_box["calls"] += 1
            seq = 10 if seq_box["calls"] == 1 else 2
            lines = [
                "#EXTM3U",
                "#EXT-X-VERSION:3",
                "#EXT-X-TARGETDURATION:2",
                f"#EXT-X-MEDIA-SEQUENCE:{seq}",
            ]
            for i in range(4):
                lines += ["#EXTINF:2.0,", f"seg{seq + i}.ts"]
            return 200, {"Content-Type": "application/vnd.apple.mpegurl"}, ("\n".join(lines) + "\n").encode()
        if path.startswith("/seg") and path.endswith(".ts"):
            return 200, {"Content-Type": "video/mp2t"}, _TS_SEGMENT
        return 404, {"Content-Type": "text/plain"}, b"not found"

    with _route_server(handle) as srv:
        proxy = LocalCinemaProxy()
        try:
            origin = f"http://live.public.test:{srv.port}/live.m3u8"
            local = proxy.register_stream(origin, public_only=True)

            st1, body1, _h1 = _fetch_full(local)
            assert st1 == 200
            assert "#EXT-X-MEDIA-SEQUENCE:10" in body1.decode()

            st2, body2, _h2 = _fetch_full(local)
            assert st2 == 200
            text2 = body2.decode()
            assert "#EXT-X-MEDIA-SEQUENCE:2" in text2
            assert "#EXT-X-DISCONTINUITY" in text2
            hint = proxy.stream_health_hint(local)
            assert hint.get("seq_rollbacks", 0) >= 1

            seg_urls = _proxied_lines(body2)
            assert seg_urls
            st_seg, seg_bytes, _hs = _fetch_full(seg_urls[-1])
            assert st_seg == 200 and seg_bytes.startswith(b"\x47")
        finally:
            proxy.stop()


def test_three_tier_self_healing_under_15s_with_backup_failover(qapp, public_fixture, tmp_path, monkeypatch):
    from cozone.core import live_ffmpeg_bridge
    from cozone.gui.studio.page_live import LiveHubPage

    primary_m3u8 = (
        "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:2\n#EXT-X-MEDIA-SEQUENCE:5\n"
        "#EXTINF:2.0,\np_seg5.ts\n#EXTINF:2.0,\np_seg6.ts\n"
    ).encode()
    backup_m3u8 = (
        "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:2\n#EXT-X-MEDIA-SEQUENCE:1\n"
        "#EXTINF:2.0,\nb_seg1.ts\n#EXTINF:2.0,\nb_seg2.ts\n"
    ).encode()

    def handle(path: str, _hdrs: dict):
        if path == "/primary.m3u8":
            return 200, {"Content-Type": "application/vnd.apple.mpegurl"}, primary_m3u8
        if path.startswith("/p_seg"):
            return 404, {"Content-Type": "text/plain"}, b"segment missing"
        if path == "/backup.m3u8":
            return 200, {"Content-Type": "application/vnd.apple.mpegurl"}, backup_m3u8
        if path.startswith("/b_seg"):
            return 200, {"Content-Type": "video/mp2t"}, _TS_SEGMENT
        return 404, {"Content-Type": "text/plain"}, b"not found"

    with _route_server(handle) as srv:
        store = LiveHealthStore(tmp_path / "health.json")
        page = LiveHubPage(_Host(), health_store=store, auto_probe=False)
        page.resize(1120, 760)
        page.show()
        qapp.processEvents()

        ch_primary = live_catalog.LiveChannel(
            key="heal-primary",
            name="自愈测试台 线路1",
            provider="精选直连",
            country="国际",
            language="中文",
            category="新闻",
            url=f"http://live.public.test:{srv.port}/primary.m3u8",
            source_type="hls",
        )
        ch_backup = live_catalog.LiveChannel(
            key="heal-backup",
            name="自愈测试台 线路2",
            provider="精选直连",
            country="国际",
            language="中文",
            category="新闻",
            url=f"http://live.public.test:{srv.port}/backup.m3u8",
            source_type="hls",
        )
        page.set_channels((ch_primary, ch_backup))

        player = page._ensure_player()
        fake_mp = _FakeMediaPlayer()
        monkeypatch.setattr(player, "_ensure_player", lambda: fake_mp)
        monkeypatch.setattr(player, "is_playing", lambda: fake_mp.playing)
        player._mp = fake_mp
        monkeypatch.setattr(live_ffmpeg_bridge, "resolve_ffmpeg_exe", lambda: "ffmpeg-fake")
        monkeypatch.setattr(
            player._proxy,
            "register_remux_stream",
            lambda _u, **_k: "http://127.0.0.1:19999/remux/fake/live.ts",
        )

        try:
            t0 = time.monotonic()
            page.play_channel(ch_primary)
            assert page._current_channel is ch_primary

            # Fault injection: hit primary manifest & observe 404 on primary segment
            st_p, body_p, _hp = _fetch_full(player._cur_proxy_url)
            assert st_p == 200
            p_segs = _proxied_lines(body_p)
            assert p_segs
            st_s, _bs, _hs = _fetch_full(p_segs[-1])
            assert st_s in (404, 502)

            # Simulate mid-playback freeze exceeding adaptive stall threshold
            player._playback_started = True
            player._playback_started_at = time.monotonic() - 10.0
            player._last_stall_pos = 1000
            fake_mp.pos_ms = 1000
            player._stall_since = time.monotonic() - 25.0

            # Tier 1: same-line reconnect
            player._check_mid_playback_stall()
            assert player._mid_retries == 1
            assert page._current_channel is ch_primary

            # Tier 2 (v1.4.0 D08): codec-only error still falls back to FFmpeg /remux;
            # HTTP/network errors bypass 6-10s remux to jump straight to prewarmed backup in <1.5s!
            from PySide6.QtMultimedia import QMediaPlayer

            player._on_error(QMediaPlayer.Error.FormatError, "unsupported codec format")
            assert player._remux_retried is True
            assert "/remux/" in player._cur_proxy_url
            assert page._current_channel is ch_primary

            # Tier 3: remux also fails -> emits live_playback_failed -> auto switch to same-station backup!
            player._on_error(object(), "remux stream failed")
            qapp.processEvents()
            elapsed = time.monotonic() - t0
            assert elapsed < 15.0
            assert page._current_channel is not None
            assert page._current_channel.key == ch_backup.key
        finally:
            page.shutdown()
            page.close()


# ===========================================================================
# 4. EPG XMLTV Parser, Matching >=80%, Disk Cache >=6h & Offscreen UI
# ===========================================================================


def _fmt_xmltv_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y%m%d%H%M%S +0000")


def test_xmltv_parser_timezones_cross_midnight_missing_stop_gzip_and_fallback(tmp_path):
    # Fixed reference: 2026-11-29 16:00:00 UTC == 2026-11-30 00:00:00 +0800 == 2026-11-29 11:00:00 -0500
    now_ts = datetime(2026, 11, 29, 16, 0, 0, tzinfo=timezone.utc).timestamp()

    assert parse_xmltv_timestamp("20261129233000 +0800") == pytest.approx(now_ts - 1800)
    assert parse_xmltv_timestamp("20261129110000 -0500") == pytest.approx(now_ts)
    assert parse_xmltv_timestamp("20261129160000") == pytest.approx(now_ts)

    xml_text = """<?xml version="1.0" encoding="UTF-8"?>
    <tv>
      <channel id="ch.tw">
        <display-name>民視新聞台</display-name>
        <icon src="https://93.184.216.34/ftv.png"/>
      </channel>
      <channel id="ch.us">
        <display-name>US News</display-name>
      </channel>
      <channel id="ch.utc">
        <display-name>UTC Live</display-name>
      </channel>
      <programme start="20261129233000 +0800" stop="20261130003000 +0800" channel="ch.tw">
        <title>跨夜整點新聞</title>
      </programme>
      <programme start="20261130003000 +0800" stop="20261130013000 +0800" channel="ch.tw">
        <title>深夜焦點</title>
      </programme>
      <programme start="20261129103000 -0500" stop="20261129113000 -0500" channel="ch.us">
        <title>Morning Briefing</title>
      </programme>
      <programme start="20261129154500" channel="ch.utc">
        <title>No Stop Programme</title>
      </programme>
      <programme start="20261129164500" stop="20261129174500" channel="ch.utc">
        <title>Following Show</title>
      </programme>
    </tv>
    """.encode("utf-8")

    # Plain XML & gzipped XML must parse identically
    for raw in (xml_text, gzip.compress(xml_text)):
        chans, progs = parse_xmltv_bytes(raw, now_ts=now_ts)
        assert "ch.tw" in chans and chans["ch.tw"]["icon"] == "https://93.184.216.34/ftv.png"
        assert progs["ch.tw"][0].title == "跨夜整點新聞"
        assert progs["ch.tw"][0].start_ts <= now_ts < progs["ch.tw"][0].stop_ts
        assert progs["ch.us"][0].title == "Morning Briefing"
        assert progs["ch.us"][0].start_ts <= now_ts < progs["ch.us"][0].stop_ts
        # Missing stop inferred from next programme start
        assert progs["ch.utc"][0].title == "No Stop Programme"
        assert progs["ch.utc"][0].stop_ts == pytest.approx(progs["ch.utc"][1].start_ts)

    # Invalid/corrupt XML and offline/missing channel fall back safely to NO_EPG_TEXT
    bad_chans, bad_progs = parse_xmltv_bytes(b"<not-valid-xml", now_ts=now_ts)
    assert bad_chans == {} and bad_progs == {}

    svc = LiveEpgService(cache_path=tmp_path / "epg.json", logo_dir=tmp_path / "logos")
    try:
        dummy = live_catalog.LiveChannel(
            key="offline-ch", name="离线无单台", provider="p", country="国际",
            language="zh", category="新闻", url="https://93.184.216.34/x.m3u8", source_type="hls",
        )
        snap = svc.get_snapshot(dummy, now_ts=now_ts)
        assert NO_EPG_TEXT == "暂无节目单"
        assert snap.now_text == NO_EPG_TEXT
        assert snap.has_schedule is False
    finally:
        svc.shutdown()


def test_epg_disk_cache_roundtrip_and_min_ttl_6h(tmp_path):
    now_ts = time.time()
    xml_bytes = (
        '<?xml version="1.0" encoding="UTF-8"?><tv>'
        '<channel id="cna.sg"><display-name>CNA</display-name>'
        '<icon src="https://93.184.216.34/cna.png"/></channel>'
        f'<programme start="{_fmt_xmltv_utc(now_ts - 900)}" stop="{_fmt_xmltv_utc(now_ts + 900)}" channel="cna.sg">'
        "<title>Asia Now</title></programme>"
        f'<programme start="{_fmt_xmltv_utc(now_ts + 900)}" stop="{_fmt_xmltv_utc(now_ts + 2700)}" channel="cna.sg">'
        "<title>World Tonight</title></programme>"
        "</tv>"
    ).encode("utf-8")

    cache_file = tmp_path / "live-epg-cache.json"
    svc1 = LiveEpgService(cache_path=cache_file, logo_dir=tmp_path / "logos", ttl_sec=120.0)
    try:
        assert svc1.ttl_sec >= 6 * 3600
        assert svc1.ingest_xmltv_bytes(xml_bytes, feed_key="sg", now_ts=now_ts) == 1
        svc1.save_cache()
        assert cache_file.is_file()
    finally:
        svc1.shutdown()

    # Reload from disk in a fresh service instance (zero network)
    svc2 = LiveEpgService(cache_path=cache_file, logo_dir=tmp_path / "logos")
    try:
        cna = live_catalog.LiveChannel(
            key="feat-sg-cna", name="CNA 亚洲新闻台", provider="精选直连", country="新加坡",
            language="英语", category="新闻", url="https://93.184.216.34/cna.m3u8", source_type="hls",
        )
        snap = svc2.get_snapshot(cna, now_ts=now_ts)
        assert snap.now_playing is not None and snap.now_playing.title == "Asia Now"
        assert snap.next_playing is not None and snap.next_playing.title == "World Tonight"
        assert snap.logo_url == "https://93.184.216.34/cna.png"
    finally:
        svc2.shutdown()


def test_epg_matching_featured_channels_ge_80_percent(tmp_path):
    assert normalize_epg_name("民視新聞台 1080P") == "民视新闻台"
    assert normalize_epg_name("翡翠台 线路1") == "翡翠台"

    now_ts = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc).timestamp()
    st = _fmt_xmltv_utc(now_ts - 1200)
    en = _fmt_xmltv_utc(now_ts + 2400)

    # Realistic multi-region XMLTV fixture using Traditional Chinese, English aliases, and tvg_id
    entries = [
        ("tw.ftv", "民視新聞台"),
        ("tw.ttv", "台視綜合台"),
        ("tw.ttvnews", "台視新聞台"),
        ("tw.tvbs", "TVBS"),
        ("tw.ebcsuper", "東森超視"),
        ("tw.ebczh", "東森綜合台"),
        ("tw.bltv", "人間衛視"),
        ("tw.hakka", "客家電視台"),
        ("tw.goodtv", "好消息"),
        ("tw.good2", "好消息2台"),
        ("hk.jade", "翡翠台"),
        ("hk.rthk31", "港台電視31"),
        ("hk.phoenix", "鳳凰衛視資訊台"),
        ("hk.petclub", "Pet Club TV"),
        ("sg.ch8", "Channel 8"),
        ("sg.cna", "CNA"),
        ("jp.nhk", "NHK WORLD-JAPAN"),
        ("jp.news24", "日テレNEWS24"),
        ("jp.qvc", "QVC"),
        ("kr.arirang", "Arirang TV"),
        ("kr.ebs1", "EBS 1TV"),
        ("AlJazeera.qa@English", "Al Jazeera English"),
        ("ABCNews.au@Sydney", "ABC News Australia"),
        ("ABCNewsLive.us@SD", "ABC News Live"),
        ("NBCNewsNOW.us@SD", "NBC News NOW"),
        ("EuronewsEnglish.fr@SD", "Euronews"),
        ("France24.fr@English", "France 24"),
        ("de.dw", "DW"),
    ]
    parts = ['<?xml version="1.0" encoding="UTF-8"?><tv>']
    for cid, dname in entries:
        parts.append(f'<channel id="{cid}"><display-name>{dname}</display-name></channel>')
        parts.append(f'<programme start="{st}" stop="{en}" channel="{cid}"><title>{dname} Live</title></programme>')
    parts.append("</tv>")
    xml_bytes = "".join(parts).encode("utf-8")

    svc = LiveEpgService(cache_path=tmp_path / "epg-feat.json", logo_dir=tmp_path / "logos")
    try:
        svc.ingest_xmltv_bytes(xml_bytes, feed_key="fixture", now_ts=now_ts)
        stats = svc.coverage_stats(live_catalog.FEATURED_LIVE_CHANNELS, now_ts=now_ts)
        assert stats["total"] >= 35
        assert stats["coverage_ratio"] >= 0.80, stats
    finally:
        svc.shutdown()


def test_offscreen_epg_channel_row_detail_card_and_fail_count_demotion(qapp, tmp_path):
    from cozone.gui.studio.live_list_view import VirtualChannelRow
    from cozone.gui.studio.page_live import LiveHubPage

    now_ts = time.time()
    xml_bytes = (
        '<?xml version="1.0" encoding="UTF-8"?><tv>'
        '<channel id="cna.sg"><display-name>CNA</display-name></channel>'
        f'<programme start="{_fmt_xmltv_utc(now_ts - 600)}" stop="{_fmt_xmltv_utc(now_ts + 1200)}" channel="cna.sg">'
        "<title>Singapore Tonight</title></programme>"
        f'<programme start="{_fmt_xmltv_utc(now_ts + 1200)}" stop="{_fmt_xmltv_utc(now_ts + 3000)}" channel="cna.sg">'
        "<title>Insight Special</title></programme>"
        "</tv>"
    ).encode("utf-8")

    epg_svc = LiveEpgService(cache_path=tmp_path / "epg-ui.json", logo_dir=tmp_path / "logos")
    epg_svc.ingest_xmltv_bytes(xml_bytes, feed_key="ui", now_ts=now_ts)

    store = LiveHealthStore(tmp_path / "health-ui.json")
    store.update_many([
        LiveHealth(
            key="ch-healthy", status=LiveHealthStatus.VERIFIED, checked_at=now_ts,
            expires_at=now_ts + 600, verified_at=now_ts, latency_ms=85, fail_count=0,
            resolution="1920x1080", bitrate=3500,
        ),
        LiveHealth(
            key="ch-flaky", status=LiveHealthStatus.REACHABLE, checked_at=now_ts,
            expires_at=now_ts + 600, latency_ms=120, fail_count=3,
        ),
        LiveHealth(
            key="ch-dead", status=LiveHealthStatus.FAILED, checked_at=now_ts,
            expires_at=now_ts + 600, fail_count=4,
        ),
    ])

    page = LiveHubPage(_Host(), health_store=store, auto_probe=False)
    # Replace/wire EPG service so test stays 100% offline with our fixture
    old_epg = getattr(page, "epg_service", None)
    if old_epg is not None and old_epg is not epg_svc:
        old_epg.shutdown()
    page.epg_service = epg_svc
    page.resize(1180, 780)
    page.show()
    qapp.processEvents()

    ch_healthy = live_catalog.LiveChannel(
        key="ch-healthy", name="CNA 亚洲新闻台", provider="精选直连", country="新加坡",
        language="英语", category="新闻", url="https://93.184.216.34/cna.m3u8", source_type="hls",
    )
    ch_flaky = live_catalog.LiveChannel(
        key="ch-flaky", name="波动测试台", provider="精选直连", country="国际",
        language="中文", category="新闻", url="https://93.184.216.34/flaky.m3u8", source_type="hls",
    )
    ch_dead = live_catalog.LiveChannel(
        key="ch-dead", name="失效测试台", provider="精选直连", country="国际",
        language="中文", category="新闻", url="https://93.184.216.34/dead.m3u8", source_type="hls",
    )

    try:
        # Verify required v0.82 attributes & signals exist
        assert hasattr(page, "epg_service")
        assert hasattr(page, "prewarm_channel")
        assert hasattr(page, "epg_panel")
        assert hasattr(page, "epg_now_lbl")
        assert hasattr(page, "epg_next_lbl")
        assert hasattr(page, "channel_detail_card")
        assert hasattr(page, "detail_res_lbl")
        assert hasattr(page, "detail_bitrate_lbl")
        assert hasattr(page, "detail_latency_lbl")
        assert hasattr(page, "detail_route_lbl")
        assert hasattr(page.channel_list, "channel_hovered")
        assert hasattr(page.channel_list, "channel_focused")

        page.set_channels((ch_dead, ch_flaky, ch_healthy))
        qapp.processEvents()

        # Healthy channel sorts above fail_count-demoted channels
        ordered_keys = [page.channel_list.item(i).data(0x0100) for i in range(page.channel_list.count())]
        assert ordered_keys[0] == "ch-healthy"
        assert ordered_keys.index("ch-healthy") < ordered_keys.index("ch-flaky") < ordered_keys.index("ch-dead")

        # VirtualChannelRow v0.82 fields + offscreen delegate paint smoke check (with proxy badge & EPG bar)
        row = VirtualChannelRow(
            channel=ch_healthy,
            status_key="verified",
            status_label="已验证",
            resolution="1080P",
            is_favorite=False,
            is_active=True,
            tooltip="CNA",
            epg_now="Singapore Tonight",
            epg_progress=0.35,
            logo_bytes=b"",
            requires_proxy=True,
        )
        page.channel_list.set_rows([row], selected_key=ch_healthy.key)
        pixmap = page.channel_list.grab()
        assert not pixmap.isNull() and pixmap.width() > 0 and pixmap.height() > 0

        # Active channel updates EPG labels & detail card metrics
        page._current_channel = ch_healthy
        page._media_info = "1080P · 预取 80% · 1.2 MB/s"
        page._update_stage_panel()
        qapp.processEvents()
        assert "Singapore Tonight" in page.epg_now_lbl.text()
        assert "Insight Special" in page.epg_next_lbl.text()
        assert page.detail_res_lbl.text().strip() != ""
        assert page.detail_bitrate_lbl.text().strip() != ""
        assert page.detail_latency_lbl.text().strip() != ""
        assert page.detail_route_lbl.text().strip() != ""
    finally:
        page.shutdown()
        page.close()
        epg_svc.shutdown()


# ===========================================================================
# 5. Local threading HTTP + CONNECT Proxy Fixture Regression (trusted_proxy)
# ===========================================================================


def test_local_http_and_connect_proxy_forwarding_and_tunnel(public_fixture):
    live_m3u8 = (
        "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:2\n#EXT-X-MEDIA-SEQUENCE:1\n"
        "#EXTINF:2.0,\nseg1.ts\n"
    ).encode()

    def handle(path: str, _hdrs: dict):
        if path == "/live.m3u8":
            return 200, {"Content-Type": "application/vnd.apple.mpegurl"}, live_m3u8
        if path == "/seg1.ts":
            return 200, {"Content-Type": "video/mp2t"}, _TS_SEGMENT
        return 404, {"Content-Type": "text/plain"}, b"not found"

    # Echo TCP server for verifying CONNECT tunnel bidirectional byte relay
    echo_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    echo_srv.bind(("127.0.0.1", 0))
    echo_srv.listen(4)
    echo_port = echo_srv.getsockname()[1]
    echo_stop = threading.Event()

    def _echo_loop() -> None:
        echo_srv.settimeout(0.5)
        while not echo_stop.is_set():
            try:
                conn, _addr = echo_srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                data = conn.recv(4096)
                if data:
                    conn.sendall(b"ECHO:" + data)

    echo_thread = threading.Thread(target=_echo_loop, daemon=True)
    echo_thread.start()

    try:
        with _route_server(handle) as origin_srv, _local_http_connect_proxy() as pxy:
            # 5a. LocalCinemaProxy with public_only=True, trusted_proxy=... traverses local proxy
            cinema = LocalCinemaProxy()
            try:
                origin = f"http://live.public.test:{origin_srv.port}/live.m3u8"
                local = cinema.register_stream(origin, public_only=True, trusted_proxy=pxy.url)
                st, body, _hdrs = _fetch_full(local)
                assert st == 200
                assert "#EXTM3U" in body.decode()
                assert any(m == "GET" and f"live.public.test:{origin_srv.port}/live.m3u8" in t for m, t in pxy.seen_requests)
            finally:
                cinema.stop()

            # 5b. live_probe.probe_channels(..., proxy=...) traverses local proxy
            before_probe = len(pxy.seen_requests)
            ch = live_catalog.LiveChannel(
                key="pxy-probe", name="代理探测台", provider="精选直连", country="国际",
                language="中文", category="新闻",
                url=f"http://live.public.test:{origin_srv.port}/live.m3u8",
                source_type="hls",
            )
            results = live_probe.probe_channels([ch], proxy=pxy.url)
            assert len(results) == 1
            assert results[0].status == LiveHealthStatus.REACHABLE
            assert len(pxy.seen_requests) > before_probe

            # 5c. HTTP CONNECT tunnel handshake & bidirectional byte relay
            with socket.create_connection(("127.0.0.1", pxy.port), timeout=5) as sock:
                sock.sendall(
                    f"CONNECT live.public.test:{echo_port} HTTP/1.1\r\n"
                    f"Host: live.public.test:{echo_port}\r\n\r\n".encode()
                )
                resp_hdr = sock.recv(4096)
                assert b"200 Connection Established" in resp_hdr
                sock.sendall(b"cozone-v082-tunnel")
                echoed = sock.recv(4096)
                assert echoed == b"ECHO:cozone-v082-tunnel"
            assert ("CONNECT", f"live.public.test:{echo_port}") in pxy.seen_requests
    finally:
        echo_stop.set()
        echo_srv.close()
        echo_thread.join(timeout=3)


def test_trusted_proxy_redirect_ssrf_blocked_before_reaching_proxy(public_fixture):
    live_m3u8 = (
        "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:2\n#EXT-X-MEDIA-SEQUENCE:1\n"
        "#EXTINF:2.0,\nseg1.ts\n"
    ).encode()
    bad_child_m3u8 = (
        "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:2\n#EXT-X-MEDIA-SEQUENCE:1\n"
        "#EXTINF:2.0,\nhttp://10.0.0.1/seg0.ts\n"
    ).encode()

    port_box = {"port": 0}

    def handle(path: str, _hdrs: dict):
        if path == "/live.m3u8":
            return 200, {"Content-Type": "application/vnd.apple.mpegurl"}, live_m3u8
        if path == "/seg1.ts":
            return 200, {"Content-Type": "video/mp2t"}, _TS_SEGMENT
        if path == "/redir-public":
            return 302, {"Location": f"http://live.public.test:{port_box['port']}/live.m3u8"}, b""
        if path == "/redir-loopback":
            return 302, {"Location": "http://127.0.0.1:9/secret"}, b""
        if path == "/redir-rfc1918":
            return 302, {"Location": "http://10.0.0.1/secret"}, b""
        if path == "/redir-metadata":
            return 302, {"Location": "http://169.254.169.254/latest"}, b""
        if path == "/bad-child.m3u8":
            return 200, {"Content-Type": "application/vnd.apple.mpegurl"}, bad_child_m3u8
        return 404, {"Content-Type": "text/plain"}, b"not found"

    with _route_server(handle) as srv, _local_http_connect_proxy() as pxy:
        port_box["port"] = srv.port
        cinema = LocalCinemaProxy()
        try:
            # Public -> Public 302 succeeds through proxy
            ok_local = cinema.register_stream(
                f"http://live.public.test:{srv.port}/redir-public",
                public_only=True,
                trusted_proxy=pxy.url,
            )
            st_ok, body_ok, _h = _fetch_full(ok_local)
            assert st_ok == 200 and "#EXTM3U" in body_ok.decode()

            # Public -> private/loopback/metadata 302 MUST return 403 and NEVER reach proxy server
            for bad_path in ("/redir-loopback", "/redir-rfc1918", "/redir-metadata"):
                local_bad = cinema.register_stream(
                    f"http://live.public.test:{srv.port}{bad_path}",
                    public_only=True,
                    trusted_proxy=pxy.url,
                )
                st_bad, _body_bad, _h_bad = _fetch_full(local_bad)
                assert st_bad == 403, f"expected 403 for {bad_path}, got {st_bad}"

            for _method, target in pxy.seen_requests:
                assert "127.0.0.1:9" not in target
                assert "10.0.0.1" not in target
                assert "169.254.169.254" not in target

            # Private child segment URL in m3u8 rejected with 403
            child_local = cinema.register_stream(
                f"http://live.public.test:{srv.port}/bad-child.m3u8",
                public_only=True,
                trusted_proxy=pxy.url,
            )
            st_child, _b, _h = _fetch_full(child_local)
            assert st_child == 403

            # Direct private URL rejected with PublicHTTPURLError
            with pytest.raises(live_catalog.PublicHTTPURLError):
                cinema.register_stream(
                    "http://127.0.0.1:9/private.m3u8",
                    public_only=True,
                    trusted_proxy=pxy.url,
                )

            # Legacy public_only=True, proxy=... still raises ValueError
            with pytest.raises(ValueError, match="public_only streams do not support proxy URLs"):
                cinema.register_stream(
                    f"http://live.public.test:{srv.port}/live.m3u8",
                    public_only=True,
                    proxy=pxy.url,
                )
        finally:
            cinema.stop()


def test_trusted_proxy_missing_pysocks_and_ffmpeg_http_vs_socks(monkeypatch):
    from cozone.core import live_ffmpeg_bridge

    monkeypatch.setitem(sys.modules, "socks", None)
    with pytest.raises(ValueError, match="PySocks"):
        cinema_proxy._validate_trusted_proxy("socks5://127.0.0.1:1080")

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

    http_remux = live_ffmpeg_bridge.LiveFFmpegRemuxSession(
        "https://8.8.8.8/live.m3u8",
        public_only=False,
        ffmpeg_exe="ffmpeg-fake",
        http_proxy="http://127.0.0.1:7890",
    )
    http_remux.close()
    assert captured and "-http_proxy" in captured[0]
    assert captured[0][captured[0].index("-http_proxy") + 1] == "http://127.0.0.1:7890"

    captured.clear()
    socks_remux = live_ffmpeg_bridge.LiveFFmpegRemuxSession(
        "https://8.8.8.8/live.m3u8",
        public_only=False,
        ffmpeg_exe="ffmpeg-fake",
        http_proxy="socks5://127.0.0.1:1080",
    )
    socks_remux.close()
    assert captured and "-http_proxy" not in captured[0]
