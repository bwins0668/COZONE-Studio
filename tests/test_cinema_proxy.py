"""Focused offline SSRF tests for the local Cinema stream proxy."""
from __future__ import annotations

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import re
import socket
import threading
from types import SimpleNamespace
import urllib.error
import urllib.request

import pytest

from cozone.core import cinema_proxy, live_catalog


@pytest.fixture
def public_fixture(monkeypatch):
    """Map explicit *.public.test names to loopback fixtures, never real DNS.

    Production validation is unchanged. This test-only resolver models public
    answers so the real DNS-pinning adapter can be exercised without internet.
    """
    state = SimpleNamespace(connect_targets=[])
    real_create_connection = cinema_proxy.create_connection

    def fake_create_connection(address, *args, **kwargs):
        state.connect_targets.append(address)
        return real_create_connection(address, *args, **kwargs)

    def public_resolver(host, port):
        if host in {"stream.public.test", "child.public.test", "target.public.test"}:
            row = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, ("127.0.0.1", port))
            return (row,)
        raise live_catalog.PublicHTTPURLError("fixture host is not public")

    state.resolver = public_resolver
    monkeypatch.setattr(cinema_proxy, "create_connection", fake_create_connection)
    monkeypatch.setattr(live_catalog, "resolve_public_addresses", lambda host, port: state.resolver(host, port))
    return state


@contextmanager
def _serve(routes):
    hits = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_GET(self):  # noqa: N802
            hits.append(self.path)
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
        yield SimpleNamespace(url=f"http://127.0.0.1:{server.server_address[1]}", hits=hits)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _fetch(url):
    try:
        with urllib.request.urlopen(url, timeout=8) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


def _token(proxy_url):
    return proxy_url.split("/stream/", 1)[1].split("/", 1)[0]


@pytest.mark.parametrize("method", ["register_stream", "prewarm_next_stream"])
def test_public_only_rejects_private_initial_urls(method):
    proxy = cinema_proxy.LocalCinemaProxy()
    try:
        with pytest.raises(live_catalog.PublicHTTPURLError):
            getattr(proxy, method)("http://127.0.0.1:8080/private.m3u8", public_only=True)
        assert proxy.running is False
    finally:
        proxy.stop()


def test_public_only_rejects_proxy_because_remote_dns_cannot_be_pinned():
    proxy = cinema_proxy.LocalCinemaProxy()
    try:
        with pytest.raises(ValueError, match="proxy URLs"):
            proxy.register_stream("https://8.8.8.8/live.m3u8", proxy="http://proxy.example:8080", public_only=True)
    finally:
        proxy.stop()


def test_public_only_blocks_public_to_private_redirect(public_fixture):
    with _serve({"/secret": (200, {}, b"private")}) as private:
        redirect = (302, {"Location": f"{private.url}/secret"}, b"")
        with _serve({"/redirect": redirect}) as public:
            proxy = cinema_proxy.LocalCinemaProxy()
            try:
                local_url = proxy.register_stream(
                    f"http://stream.public.test:{public.url.rsplit(':', 1)[1]}/redirect",
                    public_only=True,
                )
                status, _body = _fetch(local_url)
                assert status == 403
                assert public.hits == ["/redirect"]
                assert private.hits == []
            finally:
                proxy.stop()


@pytest.mark.parametrize("child_kind", ["segment", "key", "playlist"])
def test_public_only_rejects_private_hls_children_before_fetch(public_fixture, child_kind):
    with _serve({"/secret": (200, {}, b"private")}) as private:
        private_child = f"{private.url}/secret"
        if child_kind == "segment":
            manifest = f"#EXTM3U\n#EXTINF:4.0,\n{private_child}.ts\n#EXT-X-ENDLIST\n"
        elif child_kind == "key":
            manifest = f'#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="{private_child}.key"\n#EXTINF:4.0,\npart.ts\n'
        else:
            manifest = f"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1280000\n{private_child}.m3u8\n"
        with _serve({"/index.m3u8": (200, {"Content-Type": "application/vnd.apple.mpegurl"}, manifest.encode())}) as public:
            proxy = cinema_proxy.LocalCinemaProxy()
            try:
                port = public.url.rsplit(":", 1)[1]
                local_url = proxy.register_stream(f"http://stream.public.test:{port}/index.m3u8", public_only=True)
                status, _body = _fetch(local_url)
                assert status == 403
                assert private.hits == []
            finally:
                proxy.stop()


def test_public_fixture_streams_manifest_key_and_segment_with_numeric_dns_pinning(public_fixture):
    key = b"0123456789abcdef"
    segment = b"\x47" + b"fixture-transport-payload" * 8
    manifest = b'#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="key.bin"\n#EXTINF:4.0,\npart.ts\n#EXT-X-ENDLIST\n'
    routes = {
        "/index.m3u8": (200, {"Content-Type": "application/vnd.apple.mpegurl"}, manifest),
        "/key.bin": (200, {"Content-Type": "application/octet-stream"}, key),
        "/part.ts": (200, {"Content-Type": "video/mp2t"}, segment),
    }
    with _serve(routes) as public:
        proxy = cinema_proxy.LocalCinemaProxy()
        try:
            port = public.url.rsplit(":", 1)[1]
            local_url = proxy.register_stream(f"http://stream.public.test:{port}/index.m3u8", public_only=True)
            status, body = _fetch(local_url)
            assert status == 200, body
            text = body.decode()
            assert "http://stream.public.test" not in text
            key_url = re.search(r'URI="([^"]+)"', text).group(1)
            segment_url = next(line for line in text.splitlines() if line.startswith("http://127.0.0.1:"))
            assert key_url.startswith("http://127.0.0.1:")
            assert ".key?" in key_url and ".ts?" in segment_url
            assert _fetch(key_url) == (200, key)
            assert _fetch(segment_url) == (200, segment)
            assert public_fixture.connect_targets
            assert all(address[0] == "127.0.0.1" for address in public_fixture.connect_targets)
        finally:
            proxy.stop()


def test_dns_rebinding_is_rechecked_at_socket_creation(public_fixture):
    calls = 0

    def rebinding_resolver(host, port):
        nonlocal calls
        if host != "rebind.public.test":
            return public_fixture.resolver(host, port)
        calls += 1
        if calls <= 2:  # registration and request preflight are initially public
            return ((socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, ("93.184.216.34", port)),)
        # The production resolver raises here when a later DNS answer is private.
        raise live_catalog.PublicHTTPURLError("DNS rebound to a private address")

    public_fixture.resolver = rebinding_resolver
    proxy = cinema_proxy.LocalCinemaProxy()
    try:
        local_url = proxy.register_stream("http://rebind.public.test:8080/index.m3u8", public_only=True)
        status, _body = _fetch(local_url)
        assert status == 502
        assert calls >= 3
        assert public_fixture.connect_targets == []
    finally:
        proxy.stop()


def test_prewarm_propagates_public_only_and_separates_sessions(public_fixture, monkeypatch):
    proxy = cinema_proxy.LocalCinemaProxy()
    monkeypatch.setattr(proxy._prefetch_pool, "submit", lambda *args, **kwargs: None)
    try:
        local_url = proxy.prewarm_next_stream("http://stream.public.test:8080/index.m3u8", public_only=True)
        registered = proxy._get_stream(_token(local_url))
        assert registered is not None and registered.public_only is True
        assert isinstance(proxy._get_http_session(None, public_only=True), cinema_proxy._PublicSession)
        assert not isinstance(proxy._get_http_session(None), cinema_proxy._PublicSession)
    finally:
        proxy.stop()


def test_default_cinema_policy_still_allows_loopback_streams():
    proxy = cinema_proxy.LocalCinemaProxy()
    try:
        local_url = proxy.register_stream("http://127.0.0.1:8080/index.m3u8")
        registered = proxy._get_stream(_token(local_url))
        assert registered is not None and registered.public_only is False
        assert not isinstance(proxy._get_http_session(None), cinema_proxy._PublicSession)
    finally:
        proxy.stop()
