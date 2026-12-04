"""Only loopback HTTP, fake DNS/sockets and owned children; no public network."""
from __future__ import annotations

from contextlib import contextmanager
import gzip
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time

import pytest

from cozone.core import resource_transport as T
from cozone.core.resource_models import FetchResponse


@contextmanager
def server(routes):
    seen = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_):
            pass

        def do_GET(self):
            seen.append((self.path, dict(self.headers)))
            try:
                routes(self)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.daemon_threads = True
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_port}", seen
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(3)
        assert not thread.is_alive()


def reply(h, status=200, body=b"ok", headers=()):
    h.send_response(status)
    h.send_header("Content-Length", str(len(body)))
    for key, value in headers:
        h.send_header(key, value)
    h.end_headers()
    h.wfile.write(body)


def test_environment_isolated_before_application_import():
    for key in ("USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP"):
        assert os.environ.get(key), key
    assert os.environ["OG_BT_LOOPBACK"] == "1"


def test_anonymous_no_cookies_no_environment_proxy(monkeypatch):
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.setenv(key, "http://fake:secret@192.0.2.1:9")
    with server(lambda h: reply(h, body="匿名".encode(), headers=(("Set-Cookie", "account=private"),))) as (url, seen):
        a = T.fetch(url, allow_loopback=True)
        b = T.fetch(url, allow_loopback=True)
        assert isinstance(a, FetchResponse) and a.text == "匿名" and b.status == 200
        assert len(seen) == 2
        for _, headers in seen:
            assert headers["Host"] == url.split("://")[1]
            assert not {k.lower() for k in headers} & {"cookie", "authorization", "proxy-authorization", "referer"}


@pytest.mark.parametrize("url", [
    "file:///etc/passwd", "ftp://example.com", "http://u:p@example.com", "http://example.com/#x",
    "http://example.com\\@127.0.0.1", "http://example.com\r\nHost:evil", "http://example.com:0/",
    "http://[fe80::1%25eth0]/", "http://example.com./",
])
def test_bad_urls_before_spawn(monkeypatch, url):
    monkeypatch.setattr(T.subprocess, "Popen", lambda *a, **k: pytest.fail("must reject before spawn"))
    with pytest.raises(T.ResourceFetchError):
        T.fetch(url)


@pytest.mark.parametrize("address", [
    "127.0.0.1", "10.0.0.1", "172.16.0.1", "192.168.0.2", "169.254.169.254", "0.0.0.0",
    "224.0.0.1", "::1", "fc00::1", "fe80::1", "::ffff:127.0.0.1", "2002:7f00:1::", "64:ff9b::7f00:1",
    "fec0::1", "feff:ffff:ffff:ffff:ffff:ffff:ffff:ffff",
])
def test_non_public_addresses_fail_closed(address):
    with pytest.raises(T.ResourceFetchError):
        T._public_address(address)
    if address not in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
        with pytest.raises(T.ResourceFetchError):
            T._public_address(address, True)


def test_mixed_dns_and_rebinding_are_not_re_resolved(monkeypatch):
    rows = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("8.8.8.8", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", 443))]
    monkeypatch.setattr(T.socket, "getaddrinfo", lambda *a, **k: rows)
    with pytest.raises(T.ResourceFetchError):
        T._resolve("search.example", 443, False)
    rows.pop()
    checked = T._resolve("search.example", 443, False)
    monkeypatch.setattr(T.socket, "getaddrinfo", lambda *a, **k: pytest.fail("connection must not resolve again"))
    calls = []

    class Sock:
        def settimeout(self, t):
            assert 0 < t <= T.IO_TIMEOUT

        def connect(self, address):
            calls.append(address)

        def close(self):
            pass

    class Context:
        def wrap_socket(self, sock, *, server_hostname):
            calls.append(server_hostname)
            return sock

    monkeypatch.setattr(T.socket, "socket", lambda *a: Sock())
    monkeypatch.setattr(T.ssl, "create_default_context", lambda: Context())
    conn = T._PinnedConnection("search.example", 443, checked, "https", time.monotonic() + 2, None)
    conn.connect()
    conn.close()
    assert calls == [("8.8.8.8", 443), "search.example"]


def test_each_redirect_rechecks_dns(monkeypatch):
    real = T._resolve
    calls = []
    with server(lambda h: reply(h, 302, headers=(("Location", "/second"),))) as (url, seen):
        def resolve(*args):
            calls.append(args)
            if len(calls) > 1:
                raise T.ResourceFetchError("DNS rebound denied")
            return real(*args)
        monkeypatch.setattr(T, "_resolve", resolve)
        with pytest.raises(T.ResourceFetchError, match="rebound"):
            T._fetch_in_process(url, allow_loopback=True)
        assert len(calls) == 2 and len(seen) == 1


@pytest.mark.parametrize("location", ["http://127.0.0.1:9/secret", "file:///etc/passwd", "http://u:p@127.0.0.1/"])
def test_redirect_origin_protocol_credentials(location):
    with server(lambda h: reply(h, 302, headers=(("Location", location),))) as (url, seen):
        with pytest.raises(T.ResourceFetchError):
            T.fetch(url, allow_loopback=True)
        assert len(seen) == 1


def test_redirect_limit_and_explicit_origin_allowlist():
    with server(lambda h: reply(h, 302, headers=(("Location", "/next"),))) as (url, seen):
        with pytest.raises(T.ResourceFetchError, match="重定向"):
            T.fetch(url, allow_loopback=True)
        assert len(seen) == T.MAX_REDIRECTS + 1
        with pytest.raises(T.ResourceFetchError, match="白名单"):
            T.fetch(url, allowed_origins=("https://other.example",), allow_loopback=True)


def test_wire_and_decompression_caps():
    bomb = gzip.compress(b"x" * (T.MAX_BODY_BYTES + 1))
    with server(lambda h: reply(h, body=bomb, headers=(("Content-Encoding", "gzip"),))) as (url, _):
        with pytest.raises(T.ResourceFetchError, match="解压后"):
            T.fetch(url, allow_loopback=True)
    with server(lambda h: reply(h, body=b"x" * (T.MAX_WIRE_BYTES + 1))) as (url, _):
        with pytest.raises(T.ResourceFetchError, match="压缩前"):
            T.fetch(url, allow_loopback=True)


# A fixed gzip timestamp keeps byte-derived pytest node IDs identical across
# the independent all/functional/timing collection processes.
@pytest.mark.parametrize("encoding,body", [("gzip", gzip.compress(b"good", mtime=0)), ("deflate", __import__("zlib").compress(b"good"))])
def test_supported_compression(encoding, body):
    with server(lambda h: reply(h, body=body, headers=(("Content-Encoding", encoding),))) as (url, _):
        assert T.fetch(url, allow_loopback=True).body == b"good"


@pytest.mark.parametrize("headers,body", [
    ((("Content-Encoding", "br"),), b"x"),
    ((("Content-Encoding", "gzip"),), gzip.compress(b"good", mtime=0)[:-3]),
    ((("Content-Encoding", "gzip"),), gzip.compress(b"good", mtime=0) + gzip.compress(b"bad", mtime=0)),
    ((("Content-Length", "1"),), b"x"),
    ((("Transfer-Encoding", "chunked"),), b"0\r\n\r\n"),
    ((("Long", "a" * (T.MAX_HEADER_LINE + 1)),), b"x"),
])
def test_invalid_response_encodings_lengths_headers(headers, body):
    with server(lambda h: reply(h, body=body, headers=headers)) as (url, _):
        with pytest.raises(T.ResourceFetchError):
            T.fetch(url, allow_loopback=True)


def test_chunk_framing_trailers_are_bounded(monkeypatch):
    monkeypatch.setattr(T, "MAX_WIRE_BYTES", 64)
    reader = T._HeaderReader(io.BytesIO(b"1\r\na\r\n" * 30))
    reader.active = False
    with pytest.raises(T.ResourceFetchError, match="传输上限"):
        while reader.readline():
            pass


def test_429_wait_is_bounded_and_never_bypasses():
    def retry_once(h):
        if len(seen) == 1:
            reply(h, 429, headers=(("Retry-After", "0.12"),))
        else:
            reply(h)
    with server(retry_once) as (url, seen):
        start = time.monotonic()
        assert T.fetch(url, allow_loopback=True).body == b"ok"
        assert time.monotonic() - start >= .12 and len(seen) == 2
    with server(lambda h: reply(h, 429, headers=(("Retry-After", "60"),))) as (url, seen):
        with pytest.raises(T.ResourceRateLimited) as exc:
            T.fetch(url, allow_loopback=True)
        assert exc.value.retry_after == 60 and len(seen) == 1
    with server(lambda h: reply(h, 429, headers=(("Retry-After", "0"),))) as (url, seen):
        with pytest.raises(T.ResourceRateLimited):
            T.fetch(url, allow_loopback=True)
        assert len(seen) == 2


def _record_processes(monkeypatch):
    created = []
    original = T.subprocess.Popen
    def launch(*args, **kwargs):
        process = original(*args, **kwargs)
        created.append(process)
        return process
    monkeypatch.setattr(T.subprocess, "Popen", launch)
    return created


def _assert_reaped(processes):
    assert processes
    for p in processes:
        assert p.poll() is not None
        assert p.stdin.closed and p.stdout.closed


def test_deadline_kills_owned_blocked_reader_and_reaps(monkeypatch):
    processes = _record_processes(monkeypatch)
    entered = threading.Event()
    end = threading.Event()
    def blocked(h):
        h.send_response(200)
        h.send_header("Content-Length", "20")
        h.end_headers()
        h.wfile.write(b"a")
        h.wfile.flush()
        entered.set()
        end.wait(3)
    try:
        with server(blocked) as (url, _):
            start = time.monotonic()
            with pytest.raises(T.ResourceFetchError, match="时限"):
                T.fetch(url, allow_loopback=True, deadline=start + .8)
            assert entered.is_set() and time.monotonic() - start < 2
            _assert_reaped(processes)
    finally:
        end.set()


def test_cancel_kills_owned_process_without_waiting_for_dns(monkeypatch, tmp_path):
    # The owned child genuinely enters a deliberately blocking FAKE resolver.
    marker = tmp_path / "dns_entered"
    code = ("import time; from pathlib import Path; "
            "from cozone.core import resource_transport as t; "
            f"t.socket.getaddrinfo=lambda *a,**k: (Path({str(marker)!r}).write_text('entered'),time.sleep(60))[1]; "
            "from cozone.core.resource_fetch_worker import worker_main; raise SystemExit(worker_main())")
    monkeypatch.setattr(T, "_worker_command", lambda: [sys.executable, "-c", code])
    processes = _record_processes(monkeypatch)
    start = time.monotonic()
    def stopped():
        return marker.exists() and time.monotonic() - start >= .25
    with pytest.raises(T.ResourceCancelled):
        T.fetch("https://search.example", stop=stopped, deadline=start + 2)
    assert marker.exists() and time.monotonic() - start < 2
    _assert_reaped(processes)
    # Permit was returned only after physical reap.
    assert T._PROCESS_SLOTS.acquire(blocking=False)
    T._PROCESS_SLOTS.release()


def test_pre_cancelled_event_and_expired_deadline_never_spawn(monkeypatch):
    monkeypatch.setattr(T.subprocess, "Popen", lambda *a, **k: pytest.fail("no child after cancel/deadline"))
    event = threading.Event()
    event.set()
    with pytest.raises(T.ResourceCancelled):
        T.fetch("https://search.example", stop=event)
    with pytest.raises(T.ResourceFetchError, match="时限"):
        T.fetch("https://search.example", deadline=time.monotonic() - 1)


def test_worker_capacity_and_frozen_command(monkeypatch):
    monkeypatch.setattr(T, "_PROCESS_SLOTS", threading.BoundedSemaphore(0))
    with pytest.raises(T.ResourceFetchError, match="槽"):
        T.fetch("https://search.example")
    assert T._worker_command() == [sys.executable, "-m", "cozone.core.resource_fetch_worker"]
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert T._worker_command() == [sys.executable, "--resource-fetch"]


def test_explicit_core_proxy_numeric_target_auth_not_origin(monkeypatch):
    def proxy(h):
        reply(h, body=b"proxied")
    with server(proxy) as (core, seen):
        monkeypatch.setattr(T, "_resolve", lambda *args: [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, ("8.8.8.8", 80))])
        endpoint = core.replace("http://", "http://local:secret@")
        result = T._fetch_in_process("http://search.example/query", proxy_url=endpoint)
        assert result.body == b"proxied"
        target, headers = seen[0]
        assert target == "http://8.8.8.8:80/query"
        assert headers["Host"] == "search.example"
        assert headers["Proxy-Authorization"] == "Basic bG9jYWw6c2VjcmV0"
        assert "Authorization" not in headers
    for endpoint in ("socks5h://127.0.0.1:1234", "http://localhost:1234", "http://8.8.8.8:1234", "http://127.0.0.1:1234/path"):
        with pytest.raises(T.ResourceFetchError):
            T._proxy(endpoint)


def test_proxy_connect_uses_numeric_target_and_original_sni(monkeypatch):
    calls = []
    class Sock:
        def settimeout(self, _):
            pass
        def connect(self, address):
            calls.append(("connect", address))
        def close(self):
            pass
    class Context:
        def wrap_socket(self, sock, *, server_hostname):
            calls.append(("sni", server_hostname))
            return sock
    monkeypatch.setattr(T.socket, "socket", lambda *args: Sock())
    monkeypatch.setattr(T.ssl, "create_default_context", lambda: Context())
    monkeypatch.setattr(T._PinnedConnection, "_tunnel", lambda self: calls.append(("tunnel", self._tunnel_host, self._tunnel_port, self._tunnel_headers)))
    addresses = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, ("8.8.8.8", 443))]
    conn = T._PinnedConnection("search.example", 443, addresses, "https", time.monotonic() + 2, None,
                               T._proxy("http://local:secret@127.0.0.1:1234"))
    conn.connect()
    conn.close()
    assert calls == [("connect", ("127.0.0.1", 1234)),
                     ("tunnel", "8.8.8.8", 443, {"Proxy-Authorization": "Basic bG9jYWw6c2VjcmV0", "Host": "8.8.8.8:443"}),
                     ("sni", "search.example")]


def test_worker_imports_do_not_load_settings_bootstrap_or_requests():
    root = str(Path(__file__).resolve().parents[1])
    code = ("import sys; import cozone.core.resource_fetch_worker; "
            "assert 'cozone.core.settings' not in sys.modules; "
            "assert 'cozone.gui.app' not in sys.modules; "
            "assert 'requests' not in sys.modules; print('isolated-import-ok')")
    p = subprocess.run([sys.executable, "-B", "-c", code], stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, cwd=root, timeout=5)
    assert p.returncode == 0 and p.stdout.strip() == b"isolated-import-ok" and not p.stderr


def test_worker_rejects_invalid_stdin_without_settings():
    root = str(Path(__file__).resolve().parents[1])
    p = subprocess.run([sys.executable, "-m", "cozone.core.resource_fetch_worker"], input=b"{}",
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=root, timeout=5)
    assert p.returncode == 0 and json.loads(p.stdout)["ok"] is False and not p.stderr
