"""COZONE v0.99.0 offline gate suite: non-blocking proxy teardown, HLS cascade, loopback proxy bypass & WebEngine exit safety.

Strictly 100% offline: uses loopback TCP servers and local fixtures only, isolates all env/app_dir
paths under ``tmp_path``, and never imports ``PySide6.QtWebEngine*`` in the main pytest process.
"""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import os
from pathlib import Path
import socket
import subprocess
import sys
import textwrap
import threading
import time
import urllib.error
import urllib.request

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QSettings, QUrl, Signal
from PySide6.QtNetwork import QNetworkProxy, QNetworkProxyFactory, QNetworkProxyQuery
from PySide6.QtWidgets import QApplication

from cozone.core.cinema_proxy import LocalCinemaProxy, _TrackedSSLSocket
from cozone.core import vhub_resolver as vr
from cozone.core.vhub_models import VhubVideoItem
from cozone.gui.studio import player_tools as pt
from cozone.gui.studio import vhub_browser as vb
from cozone.gui.studio.javdb_player_host import JavdbPlayerHost
from cozone.gui.studio.javdb_player_window import movie_number
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme
from cozone.gui.studio.vhub_player_bridge import VhubPlayerBridge

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush_qt(qapp: QApplication, rounds: int = 3) -> None:
    for _ in range(rounds):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        qapp.processEvents()


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from cozone.core import db_credentials, settings

    app_root = tmp_path / "app"
    appdata = tmp_path / "appdata"
    localappdata = tmp_path / "localappdata"
    home = tmp_path / "home"
    temp = tmp_path / "temp"
    for folder in (app_root, appdata, localappdata, home, temp):
        folder.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.setenv("LOCALAPPDATA", str(localappdata))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TEMP", str(temp))
    monkeypatch.setenv("TMP", str(temp))
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_SKIP_ONBOARDING", "1")
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")

    monkeypatch.setattr(settings, "app_dir", lambda: app_root)
    monkeypatch.setattr(db_credentials, "default_credentials_path", lambda: app_root / "db-module" / "c.bin")
    yield app_root


# ------------------------------------------------------------------ 1. Non-blocking stop() under 50ms


def test_proxy_stop_returns_under_50ms_during_buffered_read_and_preheader_connect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """proxy.stop() returns <50ms while one stream blocks in BufferedReader.read() and another blocks in connect()."""
    release_all = threading.Event()
    held_conns: list[socket.socket] = []

    # Upstream 1: sends HTTP 200 headers + first chunk, then stalls 10s mid-body (BufferedReader.read()).
    body_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    body_srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    body_srv.bind(("127.0.0.1", 0))
    body_srv.listen(4)
    body_port = body_srv.getsockname()[1]
    body_accepted = threading.Event()

    def _serve_body_stall() -> None:
        body_srv.settimeout(0.2)
        while not release_all.is_set():
            try:
                conn, _addr = body_srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            held_conns.append(conn)
            try:
                conn.settimeout(1.0)
                conn.recv(4096)
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: video/mp2t\r\n"
                    b"Content-Length: 10485760\r\n\r\n"
                    + (b"\x47" + b"A" * 187) * 400
                )
            except OSError:
                pass
            body_accepted.set()
            release_all.wait(timeout=10.0)

    # Upstream 2: accepts socket and holds silently for 10s to back a simulated stalled pre-header connect().
    stall_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    stall_srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    stall_srv.bind(("127.0.0.1", 0))
    stall_srv.listen(4)
    stall_port = stall_srv.getsockname()[1]

    def _serve_silent() -> None:
        stall_srv.settimeout(0.2)
        while not release_all.is_set():
            try:
                conn, _addr = stall_srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            held_conns.append(conn)
            release_all.wait(timeout=10.0)

    t_body_srv = threading.Thread(target=_serve_body_stall, daemon=True)
    t_silent_srv = threading.Thread(target=_serve_silent, daemon=True)
    t_body_srv.start()
    t_silent_srv.start()

    proxy = LocalCinemaProxy()
    tracked_before_connect: list[bool] = []
    connect_entered = threading.Event()
    real_connect = socket.socket.connect

    def _stalling_connect(sock_self: socket.socket, address) -> None:
        if isinstance(address, tuple) and address == ("127.0.0.1", stall_port):
            tracked_before_connect.append(sock_self in proxy._inflight_upstream_sockets)
            real_connect(sock_self, address)
            connect_entered.set()
            sock_self.settimeout(10.0)
            # Hold inside connect() for up to 10s until proxy.stop() aborts the tracked raw socket.
            sock_self.recv(1)
            return
        real_connect(sock_self, address)

    monkeypatch.setattr(socket.socket, "connect", _stalling_connect)

    try:
        body_url = proxy.register_stream(f"http://127.0.0.1:{body_port}/slow.ts", public_only=False)
        connect_url = proxy.register_stream(
            f"http://127.0.0.1:{stall_port}/preheader.ts",
            clear_seg_cache=False,
            public_only=False,
        )

        # Also open an idle HTTP/1.1 keep-alive connection against the proxy to verify rfile.readline() aborts.
        keepalive_sock = socket.create_connection(("127.0.0.1", proxy.port), timeout=3.0)
        held_conns.append(keepalive_sock)

        body_got_first = threading.Event()
        body_done = threading.Event()
        connect_done = threading.Event()

        def _client_body() -> None:
            try:
                with urllib.request.urlopen(body_url, timeout=10.0) as resp:
                    if resp.read(188):
                        body_got_first.set()
                    resp.read()
            except BaseException:  # noqa: BLE001
                pass
            finally:
                body_done.set()

        def _client_connect() -> None:
            try:
                with urllib.request.urlopen(connect_url, timeout=10.0) as resp:
                    resp.read()
            except BaseException:  # noqa: BLE001
                pass
            finally:
                connect_done.set()

        t_c1 = threading.Thread(target=_client_body, daemon=True)
        t_c2 = threading.Thread(target=_client_connect, daemon=True)
        t_c1.start()
        t_c2.start()

        assert body_accepted.wait(timeout=3.0), "body upstream never received connection"
        assert body_got_first.wait(timeout=3.0), "body client never read first chunk"
        assert connect_entered.wait(timeout=3.0), "pre-header connect never entered"
        assert tracked_before_connect == [True], "raw socket was not registered before connect() completed"
        assert not body_done.is_set()
        assert not connect_done.is_set()

        t0 = time.monotonic()
        proxy.stop()
        elapsed_ms = (time.monotonic() - t0) * 1000.0

        assert proxy.port == 0
        assert proxy.running is False
        assert elapsed_ms < 50.0, f"proxy.stop() blocked for {elapsed_ms:.1f}ms (expected <50ms)"

        assert body_done.wait(timeout=1.5), "mid-body client did not unblock after proxy.stop()"
        assert connect_done.wait(timeout=1.5), "pre-header connect client did not unblock after proxy.stop()"
        t_c1.join(timeout=1.0)
        t_c2.join(timeout=1.0)
    finally:
        monkeypatch.undo()
        release_all.set()
        for c in held_conns:
            try:
                c.close()
            except OSError:
                pass
        for s in (body_srv, stall_srv):
            try:
                s.close()
            except OSError:
                pass
        proxy.stop()
        t_body_srv.join(timeout=1.0)
        t_silent_srv.join(timeout=1.0)


# ------------------------------------------------------------------ 2. HLS root_token tree cascade


def test_cancel_stream_root_m3u8_cascades_to_variant_and_seg_tokens() -> None:
    """cancel_stream(root_m3u8) cascades atomically to child variant .m3u8 and active /seg/ sockets."""
    seg_started = threading.Event()
    release_seg = threading.Event()

    class _HlsHandler(BaseHTTPRequestHandler):
        def log_message(self, _fmt, *_args) -> None:
            return

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/master.m3u8":
                body = (
                    b"#EXTM3U\n"
                    b"#EXT-X-STREAM-INF:BANDWIDTH=2400000,RESOLUTION=1280x720\n"
                    b"variants/720p.m3u8\n"
                )
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/variants/720p.m3u8":
                body = (
                    b"#EXTM3U\n"
                    b"#EXT-X-VERSION:3\n"
                    b"#EXT-X-TARGETDURATION:6\n"
                    b"#EXTINF:6.0,\n"
                    b"seg000.ts\n"
                    b"#EXTINF:6.0,\n"
                    b"seg001.ts\n"
                    b"#EXT-X-ENDLIST\n"
                )
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/variants/seg000.ts":
                self.send_response(200)
                self.send_header("Content-Type", "video/mp2t")
                self.send_header("Content-Length", "10485760")
                self.end_headers()
                try:
                    self.wfile.write((b"\x47" + b"X" * 187) * 400)
                    self.wfile.flush()
                except OSError:
                    return
                seg_started.set()
                release_seg.wait(timeout=10.0)
                return
            self.send_error(404)

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), _HlsHandler)
    upstream.daemon_threads = True
    up_port = int(upstream.server_address[1])
    up_thread = threading.Thread(target=upstream.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    up_thread.start()

    proxy = LocalCinemaProxy()
    try:
        # Disable background segment prewarm so only our explicit seg000.ts fetch hits upstream.
        proxy._prewarm_head_segments = lambda _reg: None  # type: ignore[method-assign]
        root_url = proxy.register_stream(f"http://127.0.0.1:{up_port}/master.m3u8", public_only=False)
        root_tok = proxy._extract_token(root_url)

        with urllib.request.urlopen(root_url, timeout=5.0) as resp:
            master_text = resp.read().decode("utf-8")
        variant_urls = [ln.strip() for ln in master_text.splitlines() if ln.strip().startswith("http://127.0.0.1:")]
        assert len(variant_urls) == 1
        variant_url = variant_urls[0]
        child_tok = proxy._extract_token(variant_url)
        assert child_tok and child_tok != root_tok

        child_reg = proxy._get_stream(child_tok)
        assert child_reg is not None
        assert child_reg.root_token == root_tok

        with urllib.request.urlopen(variant_url, timeout=5.0) as resp:
            variant_text = resp.read().decode("utf-8")
        seg_urls = [ln.strip() for ln in variant_text.splitlines() if ln.strip().startswith("http://127.0.0.1:")]
        assert len(seg_urls) == 2
        seg0_url, seg1_url = seg_urls
        assert f"/seg/{child_tok}/" in seg0_url

        seg_got_chunk = threading.Event()
        seg_done = threading.Event()

        def _read_seg0() -> None:
            try:
                with urllib.request.urlopen(seg0_url, timeout=10.0) as resp:
                    if resp.read(188):
                        seg_got_chunk.set()
                    resp.read()
            except BaseException:  # noqa: BLE001
                pass
            finally:
                seg_done.set()

        t_seg = threading.Thread(target=_read_seg0, daemon=True)
        t_seg.start()
        assert seg_started.wait(timeout=3.0)
        assert seg_got_chunk.wait(timeout=3.0)
        assert not seg_done.is_set()

        # Cancel ONLY the root master playlist URL -> must cascade to child variant & active seg0 socket immediately!
        t0 = time.monotonic()
        proxy.cancel_stream(root_url)
        assert seg_done.wait(timeout=1.5), "active /seg/<child>/ fetch did not unblock on cancel_stream(root)"
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        assert elapsed_ms < 200.0, f"cascaded cancel took {elapsed_ms:.1f}ms"
        t_seg.join(timeout=1.0)

        root_reg = proxy._get_stream(root_tok)
        assert root_reg is not None and root_reg.cancelled is True
        assert child_reg.cancelled is True

        # Subsequent variant and segment fetches must immediately fail with 410 Stream cancelled.
        for follow_url in (variant_url, seg1_url):
            with pytest.raises(urllib.error.HTTPError) as exc_info:
                urllib.request.urlopen(follow_url, timeout=3.0)
            assert exc_info.value.code == 410
    finally:
        release_seg.set()
        proxy.stop()
        upstream.shutdown()
        upstream.server_close()
        up_thread.join(timeout=2.0)


# ------------------------------------------------------------------ 3. stop() -> start() _prefetch_pool recreation


def test_proxy_stop_then_start_recreates_working_prefetch_pool() -> None:
    """After proxy.stop(), calling proxy.start() binds a new port and recreates a working _prefetch_pool."""
    proxy = LocalCinemaProxy()
    try:
        port1 = proxy.start()
        assert port1 > 0
        pool1 = proxy._prefetch_pool
        assert pool1.submit(lambda: 41 + 1).result(timeout=2.0) == 42

        proxy.stop()
        assert proxy.port == 0
        assert proxy.running is False

        port2 = proxy.start()
        assert port2 > 0
        pool2 = proxy._prefetch_pool
        assert pool2 is not pool1
        assert pool2.submit(lambda: "reborn").result(timeout=2.0) == "reborn"
    finally:
        proxy.stop()


# ------------------------------------------------------------------ 4. _LoopbackBypassProxyFactory


def test_loopback_bypass_proxy_factory_routes_only_external_hosts() -> None:
    """_LoopbackBypassProxyFactory returns NoProxy for loopback/localhost/empty and configured proxy for external hosts."""
    cfg = QNetworkProxy(QNetworkProxy.ProxyType.HttpProxy, "127.0.0.1", 7890)
    factory = vb._LoopbackBypassProxyFactory(cfg)

    for local_url in (
        "http://127.0.0.1:49152/stream/tok/playlist.m3u8",
        "http://localhost:8080/media.mp4",
        "http://[::1]:9000/seg.ts",
        "http://0.0.0.0:8000/health",
    ):
        res = factory.queryProxy(QNetworkProxyQuery(QUrl(local_url)))
        assert len(res) == 1
        assert res[0].type() == QNetworkProxy.ProxyType.NoProxy, f"expected NoProxy for {local_url}"

    empty_res = factory.queryProxy(QNetworkProxyQuery())
    assert len(empty_res) == 1
    assert empty_res[0].type() == QNetworkProxy.ProxyType.NoProxy

    for external_url in (
        "https://cdn.example.org/hls/master.m3u8",
        "https://missav.ws/new",
        "http://93.184.216.34/video.mp4",
    ):
        res = factory.queryProxy(QNetworkProxyQuery(QUrl(external_url)))
        assert len(res) == 1
        assert res[0].type() == QNetworkProxy.ProxyType.HttpProxy
        assert res[0].hostName() == "127.0.0.1"
        assert res[0].port() == 7890

    # Ensure setApplicationProxy is never called in vhub_browser._apply_vhub_network_proxy
    import inspect

    src = inspect.getsource(vb._apply_vhub_network_proxy)
    assert "setApplicationProxy(" not in src


def test_vhub_network_proxy_recovers_after_external_set_application_proxy(qapp: QApplication) -> None:
    """_apply_vhub_network_proxy detects C++ factory invalidation after external setApplicationProxy."""
    import shiboken6

    try:
        assert vb._apply_vhub_network_proxy("http://127.0.0.1:7890") is True
        first_factory = vb._APP_PROXY_FACTORY
        assert first_factory is not None and shiboken6.isValid(first_factory)

        # External module overrides app proxy -> Qt C++ destroys the previous factory wrapper.
        QNetworkProxy.setApplicationProxy(QNetworkProxy(QNetworkProxy.ProxyType.HttpProxy, "127.0.0.1", 9999))
        assert not shiboken6.isValid(first_factory)

        # Re-applying vhub proxy must detect invalidation and reinstall a fresh loopback-bypass factory.
        assert vb._apply_vhub_network_proxy("http://127.0.0.1:7891") is True
        second_factory = vb._APP_PROXY_FACTORY
        assert second_factory is not None
        assert second_factory is not first_factory
        assert shiboken6.isValid(second_factory)

        local_res = QNetworkProxyFactory.proxyForQuery(QNetworkProxyQuery(QUrl("http://127.0.0.1:49152/stream/a.ts")))
        assert local_res and local_res[0].type() == QNetworkProxy.ProxyType.NoProxy
        ext_res = QNetworkProxyFactory.proxyForQuery(QNetworkProxyQuery(QUrl("https://cdn.example.org/hls/master.m3u8")))
        assert ext_res and ext_res[0].type() == QNetworkProxy.ProxyType.HttpProxy
        assert ext_res[0].port() == 7891
    finally:
        QNetworkProxy.setApplicationProxy(QNetworkProxy(QNetworkProxy.ProxyType.NoProxy))
        with vb._APP_PROXY_FACTORY_LOCK:
            vb._APP_PROXY_FACTORY = None


def test_https_tls_handshake_stall_aborts_immediately_via_tracked_sslsocket() -> None:
    """Real HTTPS TLS handshake stall registers _TrackedSSLSocket and aborts <200ms on cancel_stream() and stop()."""
    release_all = threading.Event()
    held_conns: list[socket.socket] = []

    tls_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    tls_srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    tls_srv.bind(("127.0.0.1", 0))
    tls_srv.listen(8)
    tls_port = tls_srv.getsockname()[1]

    def _serve_silent_tls() -> None:
        tls_srv.settimeout(0.2)
        while not release_all.is_set():
            try:
                conn, _addr = tls_srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            held_conns.append(conn)
            release_all.wait(timeout=10.0)

    t_srv = threading.Thread(target=_serve_silent_tls, daemon=True)
    t_srv.start()

    proxy = LocalCinemaProxy()
    try:
        # 1) Abort stalled TLS handshake via cancel_stream(url)
        url1 = proxy.register_stream(f"https://127.0.0.1:{tls_port}/tls_stall_1.ts", public_only=False)
        done1 = threading.Event()

        def _fetch1() -> None:
            try:
                with urllib.request.urlopen(url1, timeout=10.0) as resp:
                    resp.read()
            except BaseException:  # noqa: BLE001
                pass
            finally:
                done1.set()

        t1 = threading.Thread(target=_fetch1, daemon=True)
        t1.start()

        deadline = time.monotonic() + 3.0
        saw_tracked_ssl = False
        while time.monotonic() < deadline:
            with proxy._lock:
                if any(isinstance(s, _TrackedSSLSocket) for s in proxy._inflight_upstream_sockets):
                    saw_tracked_ssl = True
                    break
            time.sleep(0.01)
        assert saw_tracked_ssl, "_TrackedSSLSocket was never registered during HTTPS TLS handshake"
        assert not done1.is_set()

        t0 = time.monotonic()
        proxy.cancel_stream(url1)
        assert done1.wait(timeout=1.5), "HTTPS TLS handshake stall did not unblock on cancel_stream()"
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        assert elapsed_ms < 200.0, f"cancel_stream() TLS abort took {elapsed_ms:.1f}ms (expected <200ms)"
        t1.join(timeout=1.0)

        # 2) Abort stalled TLS handshake via non-blocking proxy.stop()
        url2 = proxy.register_stream(f"https://127.0.0.1:{tls_port}/tls_stall_2.ts", public_only=False)
        done2 = threading.Event()

        def _fetch2() -> None:
            try:
                with urllib.request.urlopen(url2, timeout=10.0) as resp:
                    resp.read()
            except BaseException:  # noqa: BLE001
                pass
            finally:
                done2.set()

        t2 = threading.Thread(target=_fetch2, daemon=True)
        t2.start()

        deadline2 = time.monotonic() + 3.0
        saw_tracked_ssl_2 = False
        while time.monotonic() < deadline2:
            with proxy._lock:
                if any(isinstance(s, _TrackedSSLSocket) for s in proxy._inflight_upstream_sockets):
                    saw_tracked_ssl_2 = True
                    break
            time.sleep(0.01)
        assert saw_tracked_ssl_2, "_TrackedSSLSocket was not registered on second TLS stall"

        t_stop = time.monotonic()
        proxy.stop()
        stop_ms = (time.monotonic() - t_stop) * 1000.0
        assert stop_ms < 50.0, f"proxy.stop() blocked for {stop_ms:.1f}ms during TLS stall"
        assert done2.wait(timeout=1.5), "HTTPS TLS handshake stall did not unblock on proxy.stop()"
        assert (time.monotonic() - t_stop) * 1000.0 < 250.0
        t2.join(timeout=1.0)
    finally:
        release_all.set()
        proxy.stop()
        for c in held_conns:
            try:
                c.close()
            except OSError:
                pass
        try:
            tls_srv.close()
        except OSError:
            pass
        t_srv.join(timeout=1.0)


def test_proxy_stop_start_race_isolates_server_identity_and_preserves_new_streams() -> None:
    """Rapid stop()->start() keeps new server streams intact and rejects stale handlers from prior server."""
    from types import SimpleNamespace

    class _OkHandler(BaseHTTPRequestHandler):
        def log_message(self, _fmt, *_args) -> None:
            return

        def do_GET(self) -> None:  # noqa: N802
            body = b"OK_PAYLOAD"
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), _OkHandler)
    upstream.daemon_threads = True
    up_port = int(upstream.server_address[1])
    up_thread = threading.Thread(target=upstream.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    up_thread.start()

    proxy = LocalCinemaProxy()
    try:
        proxy.start()
        srv1 = proxy._server
        assert srv1 is not None
        assert proxy._is_handler_server_active(SimpleNamespace(server=srv1)) is True

        proxy.stop()
        assert proxy.port == 0
        port2 = proxy.start()
        assert port2 > 0
        srv2 = proxy._server
        assert srv2 is not None and srv2 is not srv1

        url2 = proxy.register_stream(f"http://127.0.0.1:{up_port}/fresh.mp4", public_only=False)
        tok2 = proxy._extract_token(url2)

        dummy_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            assert proxy._is_handler_server_active(SimpleNamespace(server=srv1)) is False
            assert proxy._is_handler_server_active(SimpleNamespace(server=srv2)) is True
            assert proxy._register_handler_socket(dummy_sock, server=srv1) is False
            assert proxy._register_client_socket(tok2, dummy_sock, server=srv1) is False
            assert proxy._register_handler_socket(dummy_sock, server=srv2) is True
            assert proxy._register_client_socket(tok2, dummy_sock, server=srv2) is True
            proxy._unregister_client_socket(tok2, dummy_sock)
            proxy._unregister_handler_socket(dummy_sock)
        finally:
            dummy_sock.close()

        with urllib.request.urlopen(url2, timeout=3.0) as resp:
            assert resp.read() == b"OK_PAYLOAD"

        # Rapid stop()->start()->register->fetch cycling must stay consistent across iterations.
        for idx in range(8):
            proxy.stop()
            assert proxy.port == 0
            u = proxy.register_stream(f"http://127.0.0.1:{up_port}/iter_{idx}.mp4", public_only=False)
            with urllib.request.urlopen(u, timeout=3.0) as resp:
                assert resp.read() == b"OK_PAYLOAD"
    finally:
        proxy.stop()
        upstream.shutdown()
        upstream.server_close()
        up_thread.join(timeout=2.0)


# ------------------------------------------------------------------ 5. Standalone frame, GateDialog 4-theme & clean keys


def test_standalone_player_host_frameless_style_and_gate_dialog_four_themes(qapp: QApplication, monkeypatch) -> None:
    """Standalone host strips outer 1px border & padding; VhubGateDialog tracks all 4 studio themes."""
    standalone_host = JavdbPlayerHost(lambda: None, standalone=True)
    embedded_host = JavdbPlayerHost(lambda: None, standalone=False)
    try:
        assert standalone_host._compact_bar.isHidden()
        assert standalone_host._collapse_btn.isHidden()
        assert not standalone_host._theater_container.isHidden()
        s_qss = standalone_host._player_frame.styleSheet()
        assert "border: none" in s_qss
        assert "border-radius: 8px" in s_qss
        assert "background: transparent" in s_qss
        assert "background: #000000" not in s_qss
        assert "1px solid" not in s_qss
        s_margins = standalone_host.player._root_lay.contentsMargins()
        assert (s_margins.left(), s_margins.top(), s_margins.right(), s_margins.bottom()) == (0, 0, 0, 0)

        e_qss = embedded_host._player_frame.styleSheet()
        assert "1px solid" in e_qss
        e_margins = embedded_host.player._root_lay.contentsMargins()
        assert (e_margins.left(), e_margins.top(), e_margins.right(), e_margins.bottom()) == (6, 6, 6, 6)
    finally:
        standalone_host.shutdown()
        embedded_host.shutdown()
        standalone_host.deleteLater()
        embedded_host.deleteLater()
        _flush_qt(qapp)

    monkeypatch.setattr(vb, "webengine_available", lambda: False)
    orig_pref = studio_theme._pref
    dlg = vb.VhubGateDialog(url="https://cdn.example.org/check", kind="cloudflare", site_title="Demo")
    try:
        assert dlg.property("studioModal") is True
        seen_bgs: set[str] = set()
        for name in STUDIO_THEMES:
            studio_theme.apply(name, app=qapp)
            qapp.processEvents()
            expected_bg = studio_theme.token("bg")
            expected_surface = studio_theme.token("surface")
            qss = dlg.styleSheet()
            assert expected_bg in qss
            assert expected_surface in qss
            seen_bgs.add(expected_bg)
        assert len(seen_bgs) == len(STUDIO_THEMES)
    finally:
        dlg.shutdown()
        dlg.deleteLater()
        studio_theme.apply(orig_pref, app=qapp)
        _flush_qt(qapp)


def test_vhub_bridge_cinema_item_keys_are_always_storage_clean(qapp: QApplication, tmp_path: Path) -> None:
    """Every vhub item produces a _KEY_RE-clean key accepted by ResumeMemory & BookmarkList while keeping vod_id."""
    bridge = VhubPlayerBridge(None)
    items = [
        VhubVideoItem(
            site_key="missav",
            video_id="dm278/hmn-916?ref=home&x=1",
            title="HMN-916 测试影片",
            url="https://missav.ws/dm278/hmn-916",
            cover_url="",
            code="HMN-916",
        ),
        VhubVideoItem(
            site_key="custom site",
            video_id="中文路径/空格 影片 " + ("x" * 120),
            title="这是一部没有番号但有很长中文标题的影片用于测试截取与队列映射效果",
            url="https://vod.example.org/watch/1",
            cover_url="",
            code="",
        ),
        VhubVideoItem(
            site_key="custom site",
            video_id="中文路径/空格 影片 第二集 " + ("y" * 120),
            title="这是一部没有番号但有很长中文标题的影片用于测试截取与队列映射效果_第二集",
            url="https://vod.example.org/watch/2",
            cover_url="",
            code="",
        ),
    ]

    cinema_items = [bridge._to_cinema_item(it) for it in items]
    keys = [ci.key for ci in cinema_items]
    assert len(set(keys)) == len(keys)
    for ci in cinema_items:
        assert pt._KEY_RE.match(ci.key), f"CinemaItem.key not _KEY_RE-clean: {ci.key!r}"
        assert pt._clean_key(ci.key) == ci.key
    assert movie_number(cinema_items[1]) == cinema_items[1].vod_id
    assert cinema_items[1].vod_id != cinema_items[2].vod_id

    # Verify round-trip persistence in ResumeMemory & BookmarkList
    settings_factory = lambda: QSettings(str(tmp_path / "ui.ini"), QSettings.IniFormat)  # noqa: E731
    base_dir = tmp_path / "resume_db"
    marks = pt.BookmarkList()
    resume = pt.ResumeMemory(marks, base_dir=base_dir, settings_factory=settings_factory)
    try:
        for idx, ci in enumerate(cinema_items, start=1):
            resume.put(ci.key, idx * 30_000, 600_000)
            assert marks.add(ci.key, idx * 10_000) is True
        assert resume.set_persistent(True).enabled is True
    finally:
        resume.shutdown()
        marks.shutdown()

    marks2 = pt.BookmarkList()
    resume2 = pt.ResumeMemory(marks2, base_dir=base_dir, settings_factory=settings_factory)
    try:
        for idx, ci in enumerate(cinema_items, start=1):
            assert resume2.get(ci.key) == idx * 30_000
            assert marks2.list(ci.key) == [idx * 10_000]
    finally:
        resume2.set_persistent(False)
        resume2.shutdown()
        marks2.shutdown()
        bridge.shutdown()
        _flush_qt(qapp)


# ------------------------------------------------------------------ 6. Synchronous WebEngine page teardown


class _FakePage(QObject):
    permissionRequested = Signal(object)
    loadFinished = Signal(bool)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.interceptors: list[object] = []
        self.urls: list[str] = []

    def setUrlRequestInterceptor(self, interceptor: object) -> None:  # noqa: N802
        self.interceptors.append(interceptor)

    def setUrl(self, qurl: QUrl) -> None:  # noqa: N802
        self.urls.append(qurl.toString())


class _FakeInterceptor(QObject):
    media_hit = Signal(str, str)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.deactivated = False

    def deactivate(self) -> None:
        self.deactivated = True


def test_sync_webengine_page_cleanup_helpers_destroy_tracked_pages(qapp: QApplication) -> None:
    """cleanup_vhub_webengine_pages() & shutdown_all_hidden_pages() detach interceptors and delete QObjects sync."""
    import shiboken6

    gate_page = _FakePage()
    hidden_page = _FakePage()
    hidden_interceptor = _FakeInterceptor()
    vb._register_gate_page(gate_page)
    vr._register_hidden_page(hidden_page, hidden_interceptor)

    assert shiboken6.isValid(gate_page)
    assert shiboken6.isValid(hidden_page)

    cleaned = vb.cleanup_vhub_webengine_pages()
    assert cleaned >= 2
    assert not shiboken6.isValid(gate_page)
    assert not shiboken6.isValid(hidden_page)
    assert hidden_interceptor.deactivated is True
    assert vb.cleanup_vhub_webengine_pages() == 0
    assert vr.shutdown_all_hidden_pages() == 0
    hidden_interceptor.deleteLater()
    _flush_qt(qapp)


_REAL_WEBENGINE_EXIT_SCRIPT = textwrap.dedent(
    """
    from __future__ import annotations

    import os
    from pathlib import Path
    import sys

    import PySide6.QtWebEngineWidgets  # noqa: F401
    from PySide6.QtCore import QCoreApplication, Qt
    from PySide6.QtWidgets import QApplication
    import shiboken6

    QCoreApplication.setAttribute(Qt.AA_ShareOpenGLContexts)
    app = QApplication([])

    from cozone.core import settings
    from cozone.core import vhub_resolver as vr
    from cozone.gui.studio import vhub_browser as vb

    app_dir = Path(os.environ["VHUB_EXIT_APP_DIR"])
    settings.app_dir = lambda: app_dir

    profile = vb.make_vhub_profile(app)
    assert profile is not None

    hidden_page, hidden_ic = vr._create_hidden_webengine_page(profile, app, allow_loopback_for_tests=True)
    dlg = vb.VhubGateDialog(profile=profile)
    dlg._ensure_view()
    gate_page = dlg._page
    assert gate_page is not None and shiboken6.isValid(gate_page)
    assert shiboken6.isValid(hidden_page)

    # Synchronous cleanup MUST destroy all pages before profile is deleted.
    cleaned = vb.cleanup_vhub_webengine_pages()
    assert cleaned >= 2, f"expected >=2 cleaned pages, got {cleaned}"
    assert not shiboken6.isValid(gate_page), "gate QWebEnginePage still alive after cleanup"
    assert not shiboken6.isValid(hidden_page), "hidden QWebEnginePage still alive after cleanup"

    dlg.shutdown()
    shiboken6.delete(profile)
    assert not shiboken6.isValid(profile)
    print("WEBENGINE_SYNC_TEARDOWN_OK", flush=True)
    """
).lstrip()


def test_real_webengine_sync_teardown_before_profile_destruction(tmp_path: Path) -> None:
    """Isolated subprocess: cleanup_vhub_webengine_pages() destroys real pages before QWebEngineProfile with zero warnings."""
    if importlib.util.find_spec("PySide6.QtWebEngineWidgets") is None:
        pytest.skip("PySide6.QtWebEngineWidgets unavailable (Lite environment)")

    appdata = tmp_path / "appdata"
    localappdata = tmp_path / "localappdata"
    home = tmp_path / "home"
    tempdir = tmp_path / "temp"
    for d in (appdata, localappdata, home, tempdir):
        d.mkdir(parents=True, exist_ok=True)

    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env["APPDATA"] = str(appdata)
    env["LOCALAPPDATA"] = str(localappdata)
    env["USERPROFILE"] = str(home)
    env["HOME"] = str(home)
    env["TEMP"] = str(tempdir)
    env["TMP"] = str(tempdir)
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["QTWEBENGINE_DISABLE_SANDBOX"] = "1"
    env["QTWEBENGINE_CHROMIUM_FLAGS"] = "--proxy-server=http://127.0.0.1:1"
    env["VHUB_EXIT_APP_DIR"] = str(appdata)
    env["VHUB_SMOKE_APP_DIR"] = str(appdata)

    proc = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", _REAL_WEBENGINE_EXIT_SCRIPT],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        timeout=45,
    )
    out = proc.stdout.decode("utf-8", "replace")
    err = proc.stderr.decode("utf-8", "replace")
    assert proc.returncode == 0, f"WebEngine sync teardown failed (rc={proc.returncode}):\nstdout:\n{out}\nstderr:\n{err}"
    assert "WEBENGINE_SYNC_TEARDOWN_OK" in out
    assert "WebEnginePage still not deleted" not in err


_STUDIO_PORTAL_QUIT_SCRIPT = textwrap.dedent(
    """
    from __future__ import annotations

    import os
    from pathlib import Path
    import sys

    import PySide6.QtWebEngineWidgets  # noqa: F401
    from PySide6.QtCore import QCoreApplication, QTimer, Qt
    from PySide6.QtWidgets import QApplication

    QCoreApplication.setAttribute(Qt.AA_ShareOpenGLContexts)
    app = QApplication([])

    from cozone.core import db_credentials, settings
    from cozone.gui.studio import db_portal as _db_portal
    from cozone.gui.studio import javdb_workspace as _javdb_workspace
    from cozone.gui.studio.db_portal import open_portal
    from cozone.gui.studio.db_section import (
        DbSectionProvider,
        register_db_section,
        reset_db_sections,
    )
    from cozone.gui.studio.javdb_web_bridge import JavdbWebBridge
    from cozone.gui.studio.window import StudioWindow

    app_root = Path(os.environ["PORTAL_EXIT_APP_DIR"])
    settings.app_dir = lambda: app_root
    db_credentials.default_credentials_path = lambda: app_root / "db-module" / "c.bin"

    # v1.1.3：默认表封存了 JavDB 板块；本用例要验 WebEngine 桥退出，测试内自行启封注册
    reset_db_sections()
    _db_portal.register_default_db_sections()
    register_db_section(
        DbSectionProvider(
            key="javdb",
            title="JavDB",
            icon="film",
            order=10,
            enabled=True,
            factory=lambda portal: _javdb_workspace._mount_javdb_section(portal),
        )
    )

    win = StudioWindow(settings.Settings())
    win.show()

    def _open_and_switch() -> None:
        portal = open_portal(win)
        print("PORTAL_OPENED:", portal is not None, flush=True)
        bridges = win.findChildren(JavdbWebBridge)
        print("BRIDGES_COUNT:", len(bridges), "AVAIL:", [b.is_available for b in bridges], flush=True)
        if portal is not None:
            portal.switch_section("vhub")
        QTimer.singleShot(300, _close_and_quit)

    def _close_and_quit() -> None:
        win.close()
        app.quit()

    QTimer.singleShot(200, _open_and_switch)
    rc = app.exec()
    print("APP_EXEC_RC:", rc, flush=True)
    sys.exit(rc)
    """
).lstrip()


def test_real_studio_window_portal_open_and_quit_exits_zero(tmp_path: Path) -> None:
    """Isolated subprocess: StudioWindow + open_portal() (JavdbWebBridge + vhub) -> win.close(); app.quit() exits 0."""
    if importlib.util.find_spec("PySide6.QtWebEngineWidgets") is None:
        pytest.skip("PySide6.QtWebEngineWidgets unavailable (Lite environment)")

    app_root = tmp_path / "app"
    appdata = tmp_path / "appdata"
    localappdata = tmp_path / "localappdata"
    home = tmp_path / "home"
    tempdir = tmp_path / "temp"
    for d in (app_root, appdata, localappdata, home, tempdir):
        d.mkdir(parents=True, exist_ok=True)

    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env["APPDATA"] = str(appdata)
    env["LOCALAPPDATA"] = str(localappdata)
    env["USERPROFILE"] = str(home)
    env["HOME"] = str(home)
    env["TEMP"] = str(tempdir)
    env["TMP"] = str(tempdir)
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["QTWEBENGINE_DISABLE_SANDBOX"] = "1"
    env["QTWEBENGINE_CHROMIUM_FLAGS"] = "--proxy-server=http://127.0.0.1:1"
    env["OG_DISABLE_BRIDGE"] = "1"
    env["OG_SKIP_ONBOARDING"] = "1"
    env["OG_SKIP_UPDATE_CHECK"] = "1"
    env["PORTAL_EXIT_APP_DIR"] = str(app_root)

    proc = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", _STUDIO_PORTAL_QUIT_SCRIPT],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        timeout=60,
    )
    out = proc.stdout.decode("utf-8", "replace")
    err = proc.stderr.decode("utf-8", "replace")
    assert proc.returncode == 0, f"StudioWindow portal quit crashed (rc={proc.returncode}):\nstdout:\n{out}\nstderr:\n{err}"
    assert "PORTAL_OPENED: True" in out
    assert "BRIDGES_COUNT: 1" in out
    assert "APP_EXEC_RC: 0" in out
    assert "WebEnginePage still not deleted" not in err


def test_main_pytest_process_never_imported_webengine() -> None:
    assert "PySide6.QtWebEngineCore" not in sys.modules
    assert "PySide6.QtWebEngineWidgets" not in sys.modules
