"""Offline verification for E18 in-process 64x64 SSRF-pinned zero-cookie pooled HTTP transport."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import gzip
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import inspect
import os
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
import zlib

import pytest

from cozone import __version__
from cozone.core import aggregation_http as A
from cozone.core import media_transport as T
from cozone.core import public_pooled_http as P
from cozone.core.live_probe import ProbeCancelToken

_SYNTHETIC_PUBLIC_IP = "93.184.216.34"
_SYNTHETIC_PUBLIC_IP_2 = "93.184.216.35"


@pytest.fixture(autouse=True)
def _clean_pooled_http_state():
    P.close_pooled_http()
    try:
        yield
    finally:
        P.close_pooled_http()


@contextmanager
def _http_server(route):
    seen = []
    client_ports = []
    seen_lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args):
            pass

        def do_GET(self):  # noqa: N802
            with seen_lock:
                seen.append((self.path, {k.lower(): v for k, v in self.headers.items()}))
                client_ports.append(self.client_address[1])
            try:
                route(self)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.daemon_threads = True
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd.server_port, seen, client_ports
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(3)
        assert not thread.is_alive()


def _reply(handler, body=b"ok", *, status=200, mime="text/plain", headers=()):
    handler.send_response(status)
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Content-Type", mime)
    for key, value in headers:
        handler.send_header(key, value)
    handler.end_headers()
    if body:
        handler.wfile.write(body)


def _find_openssl() -> str:
    git = shutil.which("git")
    candidates = []
    if git:
        git_root = Path(git).resolve().parent.parent
        candidates += [str(git_root / rel) for rel in ("usr/bin/openssl.exe", "mingw64/bin/openssl.exe")]
    candidates.append(shutil.which("openssl"))
    openssl = next((p for p in candidates if p and Path(p).is_file()), None)
    assert openssl, "OpenSSL executable is required for local TLS SNI fixture"
    return openssl


def _generate_cert(tmp_path: Path, cn: str, san: str) -> tuple[Path, Path]:
    openssl = _find_openssl()
    cert = tmp_path / f"{cn.replace('.', '_')}_cert.pem"
    key = tmp_path / f"{cn.replace('.', '_')}_key.pem"
    proc = subprocess.run(
        [
            openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
            "-subj", f"/CN={cn}",
            "-addext", f"subjectAltName={san}",
            "-keyout", str(key), "-out", str(cert),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        timeout=20,
    )
    assert proc.returncode == 0, proc.stderr.decode(errors="replace")
    return cert, key


@contextmanager
def _tls_server(route, cert: Path, key: Path):
    seen = []
    sni_names = []
    lock = threading.Lock()
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)

    def _on_sni(_ssl_sock, server_name, _ssl_ctx):
        with lock:
            sni_names.append(server_name)

    ctx.sni_callback = _on_sni

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args):
            pass

        def do_GET(self):  # noqa: N802
            with lock:
                seen.append((self.path, {k.lower(): v for k, v in self.headers.items()}))
            try:
                route(self)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.daemon_threads = True
    httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd.server_port, seen, sni_names
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(3)
        assert not thread.is_alive()


@contextmanager
def _pinned_public_routing(monkeypatch, host_to_ip: dict[str, str | list[str] | object], synthetic_ips: set[str]):
    """Route synthetic public IPs to 127.0.0.1 at raw socket.connect without bypassing production SSRF checks."""
    real_getaddrinfo = socket.getaddrinfo
    real_socket_cls = socket.socket
    dns_calls = []
    connect_calls = []
    call_lock = threading.Lock()

    def fake_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        key = str(host).lower()
        with call_lock:
            dns_calls.append((key, port))
        if key in host_to_ip:
            spec = host_to_ip[key]
            ips = spec(key, port) if callable(spec) else spec
            if isinstance(ips, str):
                ips = [ips]
            rows = []
            for ip in ips:
                af = socket.AF_INET6 if ":" in ip else socket.AF_INET
                sa = (ip, int(port), 0, 0) if af == socket.AF_INET6 else (ip, int(port))
                rows.append((af, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", sa))
            return rows
        return real_getaddrinfo(host, port, family, type, proto, flags)

    class _RoutedSocket(real_socket_cls):
        def connect(self, address):
            with call_lock:
                connect_calls.append(address)
            if isinstance(address, tuple) and len(address) >= 2 and address[0] in synthetic_ips:
                redirected = ("127.0.0.1", address[1])
                return super().connect(redirected)
            return super().connect(address)

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    monkeypatch.setattr(P.socket, "socket", _RoutedSocket)
    yield dns_calls, connect_calls


def _install_test_ca(monkeypatch, cert_path: Path) -> None:
    def _build_test_ctx():
        ctx = P._TrackedSSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.verify_mode = ssl.CERT_REQUIRED
        ctx.check_hostname = True
        ctx.load_verify_locations(cafile=str(cert_path))
        return ctx

    monkeypatch.setattr(P, "_build_ssl_context", _build_test_ctx)
    P.close_pooled_http()


# ---------------------------------------------------------------------------
# 1. Import-time purity, API parity, and aggregation_http untouched
# ---------------------------------------------------------------------------

def test_zero_network_activity_and_zero_threads_at_import_time():
    repo_root = str(Path(P.__file__).resolve().parents[2])
    probe = (
        f"import sys, socket, subprocess, threading\n"
        f"sys.path.insert(0, {repo_root!r})\n"
        "audit_events = []\n"
        "def _audit(ev, _args):\n"
        "    if ev.startswith('socket.') or ev == 'subprocess.Popen':\n"
        "        audit_events.append(ev)\n"
        "sys.addaudithook(_audit)\n"
        "def _boom(*a, **k): raise AssertionError('network/subprocess activity at import time')\n"
        "socket.getaddrinfo = _boom\n"
        "socket.create_connection = _boom\n"
        "socket.socket.connect = _boom\n"
        "subprocess.Popen = _boom\n"
        "before = threading.active_count()\n"
        "import cozone.core.public_pooled_http as m\n"
        "after = threading.active_count()\n"
        "assert before == after, (before, after)\n"
        "assert not audit_events, audit_events\n"
        "assert m.POOL_CONNECTIONS == 64 and m.POOL_MAXSIZE == 64\n"
        "assert m._DIRECT_SESSION is None and m._TRACKED_SSL_CTX is None and m._HTTP_STACK is None\n"
        "print('IMPORT_OK')\n"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-c", probe],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    assert "IMPORT_OK" in proc.stdout


def test_api_signature_parity_and_aggregation_http_untouched():
    assert P.POOL_CONNECTIONS == 64
    assert P.POOL_MAXSIZE == 64
    assert P.MAX_REDIRECTS == 10
    assert P.MetadataResponse is T.MetadataResponse
    assert P.MediaTransportError is T.MediaTransportError
    assert P.MediaCancelled is T.MediaCancelled

    agg_sig = inspect.signature(A.fetch_document)
    pooled_sig = inspect.signature(P.fetch_pooled_document)
    assert list(agg_sig.parameters.keys()) == list(pooled_sig.parameters.keys())
    for name, agg_param in agg_sig.parameters.items():
        pooled_param = pooled_sig.parameters[name]
        assert pooled_param.kind == agg_param.kind
        assert pooled_param.default == agg_param.default

    # Confirm aggregation_http.py was never modified to point away from media_transport.fetch_metadata.
    agg_source = Path(A.__file__).read_text(encoding="utf-8")
    assert "from .media_transport import fetch_metadata" in agg_source
    assert "public_pooled_http" not in agg_source


# ---------------------------------------------------------------------------
# 2. 32-way concurrent fetches without 4-slot semaphore ceiling or subprocesses
# ---------------------------------------------------------------------------

def test_32_way_concurrent_fetches_bypass_4_slot_semaphore_and_use_64x64_pool(monkeypatch):
    monkeypatch.setattr(
        subprocess,
        "Popen",
        lambda *_a, **_k: pytest.fail("pooled transport must never spawn subprocesses"),
    )
    # Exhaust ALL 4 slots of media_transport._SLOTS to prove zero dependency on the 4-slot ceiling.
    acquired_slots = 0
    for _ in range(T.MAX_WORKERS):
        assert T._SLOTS.acquire(blocking=False)
        acquired_slots += 1

    in_flight = 0
    max_in_flight = 0
    flight_lock = threading.Lock()
    barrier = threading.Barrier(32, timeout=10)

    def route(handler):
        nonlocal in_flight, max_in_flight
        with flight_lock:
            in_flight += 1
            if in_flight > max_in_flight:
                max_in_flight = in_flight
        try:
            barrier.wait()
            body = f'{{"path":"{handler.path}"}}'.encode("utf-8")
            _reply(handler, body, mime="application/json; charset=utf-8", headers=(("ETag", '"v150"'),))
        finally:
            with flight_lock:
                in_flight -= 1

    try:
        with _http_server(route) as (port, seen, _client_ports):
            with _pinned_public_routing(
                monkeypatch,
                {"pool32.example.com": _SYNTHETIC_PUBLIC_IP},
                {_SYNTHETIC_PUBLIC_IP},
            ) as (_dns_calls, connect_calls):
                def _worker(idx: int):
                    return P.fetch_pooled_document(
                        f"http://pool32.example.com:{port}/item/{idx}",
                        timeout=15,
                    )

                with ThreadPoolExecutor(max_workers=32) as ex:
                    results = list(ex.map(_worker, range(32)))

                assert len(results) == 32
                assert len(seen) == 32
                assert max_in_flight == 32, f"expected 32 simultaneous in-flight requests, got {max_in_flight}"
                for idx, resp in enumerate(results):
                    assert isinstance(resp, T.MetadataResponse)
                    assert resp.status == 200
                    assert resp.url == f"http://pool32.example.com:{port}/item/{idx}"
                    assert resp.body == f'{{"path":"/item/{idx}"}}'.encode("utf-8")
                    assert resp.content_type == "application/json; charset=utf-8"
                    assert resp.body_truncated is False
                    assert resp.total_bytes == len(resp.body)
                    assert resp.headers.get("etag") == '"v150"'
                # Verify 64x64 adapter pool dimensions.
                sess = P._DIRECT_SESSION
                assert sess is not None
                adapter = sess.get_adapter("https://pool32.example.com")
                assert adapter._pool_connections == 64
                assert adapter._pool_maxsize == 64
                # Verify every socket connect used the pinned numeric public IP.
                assert connect_calls
                assert all(addr == (_SYNTHETIC_PUBLIC_IP, port) for addr in connect_calls)
    finally:
        for _ in range(acquired_slots):
            T._SLOTS.release()


def test_keep_alive_connection_reuse_across_sequential_requests(monkeypatch):
    with _http_server(lambda h: _reply(h, b"reused-body", mime="text/plain")) as (port, seen, client_ports):
        with _pinned_public_routing(
            monkeypatch,
            {"keepalive.example.com": _SYNTHETIC_PUBLIC_IP},
            {_SYNTHETIC_PUBLIC_IP},
        ) as (_dns_calls, connect_calls):
            for idx in range(6):
                resp = P.fetch_pooled_document(f"http://keepalive.example.com:{port}/r/{idx}", timeout=5)
                assert resp.body == b"reused-body" and resp.status == 200
            assert len(seen) == 6
            assert len(connect_calls) == 1, f"expected 1 TCP connect reused 6x, got {len(connect_calls)}"
            assert len(set(client_ports)) == 1


# ---------------------------------------------------------------------------
# 3. Exact MetadataResponse compatibility, headers, gzip/deflate, chunked, 429
# ---------------------------------------------------------------------------

def test_metadata_response_fields_safe_headers_and_default_user_agent(monkeypatch):
    for env_key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.setenv(env_key, "http://127.0.0.1:9")
    payload = b'{"ok":true}'

    def route(h):
        _reply(
            h,
            payload,
            mime="application/json; charset=utf-8",
            headers=(
                ("ETag", '"abc"'),
                ("Last-Modified", "Wed, 21 Oct 2025 07:28:00 GMT"),
                ("Accept-Ranges", "bytes"),
                ("Set-Cookie", "secret=drop-me"),
                ("X-Internal-Secret", "drop-me-too"),
                ("Authorization", "Bearer leak"),
            ),
        )

    with _http_server(route) as (port, seen, _):
        with _pinned_public_routing(
            monkeypatch,
            {"meta.example.com": _SYNTHETIC_PUBLIC_IP},
            {_SYNTHETIC_PUBLIC_IP},
        ):
            r1 = P.fetch_pooled_document(
                f"http://meta.example.com:{port}/catalog?p=1",
                referer=f"http://meta.example.com:{port}/private/page?token=secret",
            )
            r2 = P.fetch_pooled_document(
                f"http://meta.example.com:{port}/catalog?p=2",
                user_agent="CustomAgent/1.0",
            )

    assert type(r1) is T.MetadataResponse
    assert r1.url == f"http://meta.example.com:{port}/catalog?p=1"
    assert r1.body == payload
    assert r1.content_type == "application/json; charset=utf-8"
    assert r1.status == 200
    assert r1.body_truncated is False
    assert r1.total_bytes == len(payload)
    assert set(r1.headers.keys()) <= set(T._SAFE_HEADERS)
    assert r1.headers["etag"] == '"abc"'
    assert "set-cookie" not in r1.headers
    assert "x-internal-secret" not in r1.headers
    assert "authorization" not in r1.headers

    assert seen[0][1]["user-agent"] == f"COZONE/{__version__}"
    assert seen[0][1]["referer"] == f"http://meta.example.com:{port}/"
    assert "secret" not in seen[0][1]["referer"]
    assert seen[1][1]["user-agent"] == "CustomAgent/1.0"
    assert "referer" not in seen[1][1]


@pytest.mark.parametrize("encoding", ["gzip", "deflate"])
def test_compressed_and_chunked_responses_decode_accurately(monkeypatch, encoding):
    plain = b'{"items":["alpha","beta"]}' * 40
    packed = gzip.compress(plain) if encoding == "gzip" else zlib.compress(plain)

    def route(h):
        h.send_response(200)
        h.send_header("Content-Type", "application/json")
        h.send_header("Content-Encoding", encoding)
        h.send_header("Transfer-Encoding", "chunked")
        h.end_headers()
        mid = len(packed) // 2
        for part in (packed[:mid], packed[mid:]):
            h.wfile.write(f"{len(part):x}\r\n".encode("ascii") + part + b"\r\n")
        h.wfile.write(b"0\r\n\r\n")

    with _http_server(route) as (port, _seen, _):
        with _pinned_public_routing(
            monkeypatch,
            {"comp.example.com": _SYNTHETIC_PUBLIC_IP},
            {_SYNTHETIC_PUBLIC_IP},
        ):
            resp = P.fetch_pooled_document(f"http://comp.example.com:{port}/data")
    assert resp.body == plain and resp.total_bytes is None and resp.body_truncated is False


def test_http_429_retries_once_within_budget_and_non_200_errors_omit_raw_url(monkeypatch):
    attempts = [0]

    def route(h):
        if h.path == "/rate":
            attempts[0] += 1
            if attempts[0] == 1:
                _reply(h, b"slow down", status=429, headers=(("Retry-After", "0.05"),))
            else:
                _reply(h, b"recovered", status=200)
        else:
            _reply(h, b"nope", status=404)

    with _http_server(route) as (port, _seen, _):
        with _pinned_public_routing(
            monkeypatch,
            {"err.example.com": _SYNTHETIC_PUBLIC_IP},
            {_SYNTHETIC_PUBLIC_IP},
        ):
            ok = P.fetch_pooled_document(f"http://err.example.com:{port}/rate")
            assert ok.body == b"recovered" and attempts[0] == 2
            with pytest.raises(T.MediaTransportError) as caught:
                P.fetch_pooled_document(f"http://err.example.com:{port}/secret-token-path")
            assert "404" in str(caught.value)
            assert "secret-token-path" not in str(caught.value)


# ---------------------------------------------------------------------------
# 4. SSRF blocking: private, loopback, CGNAT, link-local, multicast, IPv6, rebinding
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "bad_url",
    [
        "http://127.0.0.1/secret",
        "http://127.255.255.254/secret",
        "http://10.0.0.1/secret",
        "http://172.16.0.1/secret",
        "http://192.168.1.1/secret",
        "http://169.254.169.254/latest/meta-data/",
        "http://100.64.0.1/cgnat",
        "http://100.127.255.254/cgnat",
        "http://0.0.0.0/unspec",
        "http://224.0.0.1/multicast",
        "http://240.0.0.1/reserved",
        "http://198.18.0.1/benchmark",
        "http://[::1]/loopback6",
        "http://[fc00::1]/ula",
        "http://[fe80::1]/linklocal6",
        "http://[fec0::1]/sitelocal6",
        "http://[::ffff:127.0.0.1]/mapped-loopback",
        "http://[::ffff:10.0.0.1]/mapped-private",
        "http://[64:ff9b::127.0.0.1]/nat64",
        "http://[2002:7f00:1::1]/6to4",
        "http://localhost/local",
        "http://api.localhost/local",
        "http://printer.local/mdns",
        "http://db.internal/internal",
        "http://router.lan/lan",
        "http://0x7f000001/hex",
        "http://2130706433/decimal",
        "http://0177.0.0.1/octal",
        "http://127.1/short",
        "file:///etc/passwd",
        "ftp://93.184.216.34/file",
        "http://user:pass@93.184.216.34/cred",
        "http://93.184.216.34\\@127.0.0.1/x",
    ],
)
def test_ssrf_blocks_non_public_and_malformed_urls_without_tcp_connect(monkeypatch, bad_url):
    monkeypatch.setattr(
        P.socket,
        "socket",
        lambda *_a, **_k: pytest.fail(f"TCP socket created for blocked URL: {bad_url}"),
    )
    with pytest.raises(T.MediaTransportError):
        P.fetch_pooled_document(bad_url, timeout=3)


def test_ssrf_rejects_mixed_public_and_private_dns_answer(monkeypatch):
    with _pinned_public_routing(
        monkeypatch,
        {"mixed.example.com": [_SYNTHETIC_PUBLIC_IP, "10.0.0.5"]},
        {_SYNTHETIC_PUBLIC_IP},
    ) as (dns_calls, connect_calls):
        with pytest.raises(T.MediaTransportError):
            P.fetch_pooled_document("http://mixed.example.com/data", timeout=3)
        assert len(dns_calls) == 1
        assert connect_calls == []


def test_ssrf_dns_rebinding_single_hop_pins_first_resolution_without_second_lookup(monkeypatch):
    call_count = [0]

    def rebinding_dns(_host, _port):
        call_count[0] += 1
        if call_count[0] == 1:
            return [_SYNTHETIC_PUBLIC_IP]
        return ["127.0.0.1"]

    with _http_server(lambda h: _reply(h, b"pinned-ok")) as (port, seen, _):
        with _pinned_public_routing(
            monkeypatch,
            {"rebind-once.example.com": rebinding_dns},
            {_SYNTHETIC_PUBLIC_IP},
        ) as (dns_calls, connect_calls):
            resp = P.fetch_pooled_document(f"http://rebind-once.example.com:{port}/ok", timeout=5)
            assert resp.body == b"pinned-ok"
            assert len(seen) == 1
            assert len(dns_calls) == 1, "must resolve DNS strictly once per hop"
            assert connect_calls == [(_SYNTHETIC_PUBLIC_IP, port)]


def test_ssrf_dns_rebinding_across_redirect_and_keepalive_pool_is_blocked(monkeypatch):
    call_count = [0]

    def rebind_on_second(_host, _port):
        call_count[0] += 1
        return [_SYNTHETIC_PUBLIC_IP] if call_count[0] == 1 else ["127.0.0.1"]

    def redirect_route(h):
        if h.path == "/hop1":
            _reply(h, b"", status=302, headers=(("Location", "/hop2"),))
        else:
            _reply(h, b"should-never-reach", status=200)

    with _http_server(redirect_route) as (port, seen, _):
        with _pinned_public_routing(
            monkeypatch,
            {"rebind-redir.example.com": rebind_on_second},
            {_SYNTHETIC_PUBLIC_IP},
        ) as (dns_calls, connect_calls):
            with pytest.raises(T.MediaTransportError):
                P.fetch_pooled_document(f"http://rebind-redir.example.com:{port}/hop1", timeout=5)
            assert len(dns_calls) == 2
            assert [p for p, _ in seen] == ["/hop1"]
            assert all(addr[0] == _SYNTHETIC_PUBLIC_IP for addr in connect_calls)

    # Also test keep-alive pool invalidation when DNS rebinds to private IP on a 2nd independent call.
    call_count_2 = [0]

    def rebind_call2(_host, _port):
        call_count_2[0] += 1
        return [_SYNTHETIC_PUBLIC_IP] if call_count_2[0] == 1 else ["192.168.0.10"]

    with _http_server(lambda h: _reply(h, b"first-call")) as (port, seen2, _):
        with _pinned_public_routing(
            monkeypatch,
            {"rebind-pool.example.com": rebind_call2},
            {_SYNTHETIC_PUBLIC_IP},
        ):
            assert P.fetch_pooled_document(f"http://rebind-pool.example.com:{port}/a", timeout=5).body == b"first-call"
            with pytest.raises(T.MediaTransportError):
                P.fetch_pooled_document(f"http://rebind-pool.example.com:{port}/b", timeout=5)
            assert len(seen2) == 1


def test_tls_sni_server_hostname_preserved_when_connecting_to_pinned_numeric_ip(monkeypatch, tmp_path):
    cert, key = _generate_cert(tmp_path, "sni-pinned.example.com", "DNS:sni-pinned.example.com")
    _install_test_ca(monkeypatch, cert)

    with _tls_server(lambda h: _reply(h, b'{"tls":"verified"}', mime="application/json"), cert, key) as (
        port,
        seen,
        sni_names,
    ):
        with _pinned_public_routing(
            monkeypatch,
            {
                "sni-pinned.example.com": _SYNTHETIC_PUBLIC_IP,
                "wrong-host.example.com": _SYNTHETIC_PUBLIC_IP,
            },
            {_SYNTHETIC_PUBLIC_IP},
        ) as (dns_calls, connect_calls):
            resp = P.fetch_pooled_document(f"https://sni-pinned.example.com:{port}/secure", timeout=10)
            assert resp.status == 200 and resp.body == b'{"tls":"verified"}'
            assert len(seen) == 1
            assert sni_names == ["sni-pinned.example.com"]
            assert dns_calls == [("sni-pinned.example.com", port)]
            assert connect_calls == [(_SYNTHETIC_PUBLIC_IP, port)]

            # Hostname mismatch must fail strict TLS certificate verification.
            with pytest.raises(T.MediaTransportError):
                P.fetch_pooled_document(f"https://wrong-host.example.com:{port}/secure", timeout=10)


# ---------------------------------------------------------------------------
# 5. Redirects: <= 10 hops, HTTPS->HTTP downgrade block, cross-origin referer
# ---------------------------------------------------------------------------

def test_bounded_redirects_allow_10_hops_and_reject_11_hops(monkeypatch):
    def route(h):
        idx = int(h.path.lstrip("/") or "0")
        if idx > 0:
            _reply(h, b"", status=302, headers=(("Location", f"/{idx - 1}"),))
        else:
            _reply(h, b"arrived", status=200)

    with _http_server(route) as (port, _seen, _):
        with _pinned_public_routing(
            monkeypatch,
            {"redir.example.com": _SYNTHETIC_PUBLIC_IP},
            {_SYNTHETIC_PUBLIC_IP},
        ):
            ok = P.fetch_pooled_document(f"http://redir.example.com:{port}/10", timeout=10)
            assert ok.body == b"arrived" and ok.url == f"http://redir.example.com:{port}/0"

            with pytest.raises(T.MediaTransportError):
                P.fetch_pooled_document(f"http://redir.example.com:{port}/11", timeout=10)


def test_https_to_http_redirect_downgrade_blocked_before_http_target_contact(monkeypatch, tmp_path):
    cert, key = _generate_cert(tmp_path, "tls-src.example.com", "DNS:tls-src.example.com")
    _install_test_ca(monkeypatch, cert)

    with _http_server(lambda h: _reply(h, b"downgraded-secret")) as (http_port, http_seen, _):
        with _tls_server(
            lambda h: _reply(
                h,
                b"",
                status=302,
                headers=(("Location", f"http://plain-dst.example.com:{http_port}/leak"),),
            ),
            cert,
            key,
        ) as (tls_port, tls_seen, _):
            with _pinned_public_routing(
                monkeypatch,
                {
                    "tls-src.example.com": _SYNTHETIC_PUBLIC_IP,
                    "plain-dst.example.com": _SYNTHETIC_PUBLIC_IP_2,
                },
                {_SYNTHETIC_PUBLIC_IP, _SYNTHETIC_PUBLIC_IP_2},
            ) as (_dns_calls, connect_calls):
                with pytest.raises(T.MediaTransportError, match="降级"):
                    P.fetch_pooled_document(f"https://tls-src.example.com:{tls_port}/start", timeout=10)
                assert len(tls_seen) == 1
                assert http_seen == []
                assert all(addr[0] != _SYNTHETIC_PUBLIC_IP_2 for addr in connect_calls)


def test_redirect_to_private_ip_and_cross_origin_referer_strip(monkeypatch):
    with _http_server(lambda h: _reply(h, b"target-ok")) as (dst_port, dst_seen, _):
        def src_route(h):
            if h.path == "/to-private":
                _reply(h, b"", status=302, headers=(("Location", "http://169.254.169.254/meta"),))
            else:
                _reply(
                    h,
                    b"",
                    status=302,
                    headers=(
                        ("Location", f"http://dst.example.com:{dst_port}/final"),
                        ("Set-Cookie", "hop_cookie=never_forward"),
                    ),
                )

        with _http_server(src_route) as (src_port, src_seen, _):
            with _pinned_public_routing(
                monkeypatch,
                {
                    "src.example.com": _SYNTHETIC_PUBLIC_IP,
                    "dst.example.com": _SYNTHETIC_PUBLIC_IP_2,
                },
                {_SYNTHETIC_PUBLIC_IP, _SYNTHETIC_PUBLIC_IP_2},
            ):
                with pytest.raises(T.MediaTransportError):
                    P.fetch_pooled_document(f"http://src.example.com:{src_port}/to-private", timeout=5)
                resp = P.fetch_pooled_document(
                    f"http://src.example.com:{src_port}/to-public",
                    referer=f"http://src.example.com:{src_port}/page?secret=1",
                    timeout=5,
                )
                assert resp.body == b"target-ok"
                assert resp.url == f"http://dst.example.com:{dst_port}/final"
                assert "referer" in src_seen[-1][1]
                assert "referer" not in dst_seen[0][1]
                assert "cookie" not in dst_seen[0][1]


# ---------------------------------------------------------------------------
# 6. Zero cookie persistence across requests and redirects
# ---------------------------------------------------------------------------

def test_zero_cookie_persistence_across_requests_and_redirects(monkeypatch):
    def route(h):
        if h.path == "/login":
            _reply(
                h,
                b"logged-in",
                headers=(
                    ("Set-Cookie", "sid=supersecret; Path=/; HttpOnly"),
                    ("Set-Cookie", "prefs=dark; Path=/"),
                ),
            )
        elif h.path == "/bounce":
            _reply(
                h,
                b"",
                status=302,
                headers=(
                    ("Location", "/after-bounce"),
                    ("Set-Cookie", "redirect_sid=also_secret; Path=/"),
                ),
            )
        else:
            _reply(h, b"clean")

    with _http_server(route) as (port, seen, _):
        with _pinned_public_routing(
            monkeypatch,
            {"cookie.example.com": _SYNTHETIC_PUBLIC_IP},
            {_SYNTHETIC_PUBLIC_IP},
        ):
            r1 = P.fetch_pooled_document(f"http://cookie.example.com:{port}/login")
            r2 = P.fetch_pooled_document(f"http://cookie.example.com:{port}/check")
            r3 = P.fetch_pooled_document(f"http://cookie.example.com:{port}/bounce")

    assert r1.body == b"logged-in" and r2.body == b"clean" and r3.body == b"clean"
    assert len(seen) == 4
    for path, hdrs in seen:
        assert "cookie" not in hdrs, f"Cookie leaked on {path}: {hdrs}"
    for r in (r1, r2, r3):
        assert "set-cookie" not in r.headers and "cookie" not in r.headers
    assert P._DIRECT_SESSION is not None and len(P._DIRECT_SESSION.cookies) == 0


# ---------------------------------------------------------------------------
# 7. max_bytes, gzip bomb, binary_prefix guards & parameter validation
# ---------------------------------------------------------------------------

def test_max_bytes_declared_chunked_and_gzip_bomb_caps(monkeypatch):
    bomb = gzip.compress(b"A" * 65536)

    def route(h):
        if h.path == "/declared":
            _reply(h, b"x" * 2048, mime="text/plain")
        elif h.path == "/chunked":
            h.send_response(200)
            h.send_header("Content-Type", "text/plain")
            h.send_header("Transfer-Encoding", "chunked")
            h.end_headers()
            part = b"y" * 512
            for _ in range(10):
                h.wfile.write(f"{len(part):x}\r\n".encode("ascii") + part + b"\r\n")
                h.wfile.flush()
            h.wfile.write(b"0\r\n\r\n")
        elif h.path == "/bomb":
            _reply(h, bomb, mime="text/html", headers=(("Content-Encoding", "gzip"),))
        elif h.path == "/dup-cl":
            h.send_response(200)
            h.send_header("Content-Type", "text/plain")
            h.send_header("Content-Length", "5")
            h.send_header("Content-Length", "5")
            h.end_headers()
            h.wfile.write(b"hello")

    with _http_server(route) as (port, _seen, _):
        with _pinned_public_routing(
            monkeypatch,
            {"cap.example.com": _SYNTHETIC_PUBLIC_IP},
            {_SYNTHETIC_PUBLIC_IP},
        ):
            for path in ("/declared", "/chunked", "/bomb", "/dup-cl"):
                with pytest.raises(T.MediaTransportError):
                    P.fetch_pooled_document(f"http://cap.example.com:{port}{path}", max_bytes=1024, timeout=5)


@pytest.mark.parametrize("mime", ["audio/mpeg", "video/mp4", "image/png", "application/pdf", "application/epub+zip"])
def test_binary_mime_guard_returns_empty_or_bounded_prefix_without_draining(monkeypatch, mime):
    release = threading.Event()
    declared = 10 * 1024 * 1024 * 1024
    prefix_bytes = b"BINHDR" + (b"\x42" * 5000)

    def route(h):
        h.send_response(200)
        h.send_header("Content-Length", str(declared))
        h.send_header("Content-Type", mime)
        h.end_headers()
        if h.path == "/prefix":
            h.wfile.write(prefix_bytes)
        h.wfile.flush()
        release.wait(3)

    with _http_server(route) as (port, _seen, _):
        with _pinned_public_routing(
            monkeypatch,
            {"bin.example.com": _SYNTHETIC_PUBLIC_IP},
            {_SYNTHETIC_PUBLIC_IP},
        ):
            try:
                no_prefix = P.fetch_pooled_document(
                    f"http://bin.example.com:{port}/hdr", max_bytes=256, timeout=2.5, binary_prefix=False
                )
                with_prefix = P.fetch_pooled_document(
                    f"http://bin.example.com:{port}/prefix", max_bytes=10000, timeout=2.5, binary_prefix=True
                )
                small_cap_prefix = P.fetch_pooled_document(
                    f"http://bin.example.com:{port}/prefix", max_bytes=128, timeout=2.5, binary_prefix=True
                )
            finally:
                release.set()

    assert no_prefix.body == b"" and no_prefix.body_truncated is True and no_prefix.total_bytes == declared
    assert with_prefix.body == prefix_bytes[:4096] and len(with_prefix.body) == 4096
    assert with_prefix.body_truncated is True and with_prefix.total_bytes == declared
    assert small_cap_prefix.body == prefix_bytes[:128] and small_cap_prefix.body_truncated is True


@pytest.mark.parametrize("bad_timeout", [None, True, False, 0, -1, float("nan"), float("inf"), "5"])
def test_invalid_budgets_and_user_agent_rejected_before_network(monkeypatch, bad_timeout):
    monkeypatch.setattr(P.socket, "socket", lambda *_a, **_k: pytest.fail("socket created on invalid params"))
    with pytest.raises(ValueError):
        P.fetch_pooled_document("https://example.com/a", timeout=bad_timeout)
    with pytest.raises(ValueError):
        P.fetch_pooled_document("https://example.com/a", io_timeout=bad_timeout)


@pytest.mark.parametrize("bad_max", [0, -1, True, 1.5, P.MAX_METADATA_BYTES + 1])
def test_invalid_max_bytes_rejected_before_network(monkeypatch, bad_max):
    monkeypatch.setattr(P.socket, "socket", lambda *_a, **_k: pytest.fail("socket created on invalid max_bytes"))
    with pytest.raises(ValueError):
        P.fetch_pooled_document("https://example.com/a", max_bytes=bad_max)


@pytest.mark.parametrize("bad_ua", [None, True, 123, " ", "ua\r\nCookie: x", "客户端", "x" * 513])
def test_invalid_user_agent_rejected_before_network(monkeypatch, bad_ua):
    monkeypatch.setattr(P.socket, "socket", lambda *_a, **_k: pytest.fail("socket created on invalid UA"))
    with pytest.raises(T.MediaTransportError):
        P.fetch_pooled_document("https://example.com/a", user_agent=bad_ua)


# ---------------------------------------------------------------------------
# 8. Active cancel abort (Event, ProbeCancelToken, callable, .cancelled) & timeout
# ---------------------------------------------------------------------------

def test_pre_cancelled_tokens_abort_before_any_socket(monkeypatch):
    monkeypatch.setattr(P.socket, "socket", lambda *_a, **_k: pytest.fail("pre-cancelled call created socket"))
    ev = threading.Event()
    ev.set()
    tok = ProbeCancelToken()
    tok.cancel()
    flag_obj = SimpleNamespace(cancelled=True)
    for cancel_arg in (ev, tok, lambda: True, flag_obj):
        with pytest.raises(T.MediaCancelled):
            P.fetch_pooled_document("https://93.184.216.34/never", cancel=cancel_arg)


@pytest.mark.parametrize("phase", ["headers", "body"])
@pytest.mark.parametrize("kind", ["event", "probe_token", "cancelled_attr"])
def test_active_cancel_aborts_blocked_socket_immediately(monkeypatch, phase, kind):
    entered = threading.Event()
    release = threading.Event()
    body = b'{"slow":true}'

    def held_route(h):
        if phase == "body":
            h.send_response(200)
            h.send_header("Content-Length", str(len(body)))
            h.send_header("Content-Type", "application/json")
            h.end_headers()
            h.wfile.write(body[:1])
            h.wfile.flush()
        entered.set()
        release.wait(5)
        if phase == "headers":
            _reply(h, body, mime="application/json")
        else:
            h.wfile.write(body[1:])

    if kind == "event":
        cancel = threading.Event()
        trigger = cancel.set
    elif kind == "probe_token":
        cancel = ProbeCancelToken()
        trigger = cancel.cancel
    else:
        cancel = SimpleNamespace(cancelled=False)

        def trigger():
            cancel.cancelled = True

    def stopper():
        if entered.wait(4):
            trigger()

    thread = threading.Thread(target=stopper, daemon=True)
    with _http_server(held_route) as (port, seen, _):
        with _pinned_public_routing(
            monkeypatch,
            {"cancel.example.com": _SYNTHETIC_PUBLIC_IP},
            {_SYNTHETIC_PUBLIC_IP},
        ):
            thread.start()
            started = time.monotonic()
            try:
                with pytest.raises(T.MediaCancelled):
                    P.fetch_pooled_document(
                        f"http://cancel.example.com:{port}/slow",
                        cancel=cancel,
                        timeout=10,
                        io_timeout=20.0,
                    )
            finally:
                release.set()
                thread.join(3)
            elapsed = time.monotonic() - started
            assert elapsed < 1.5, f"cancel took too long ({elapsed:.3f}s)"
            assert len(seen) == 1
            if kind == "probe_token":
                assert cancel.active_socket_count == 0


def test_total_timeout_caps_long_io_timeout(monkeypatch):
    entered = threading.Event()
    release = threading.Event()

    def stalled(h):
        entered.set()
        release.wait(5)
        _reply(h, b"too late")

    with _http_server(stalled) as (port, _seen, _):
        with _pinned_public_routing(
            monkeypatch,
            {"timeout.example.com": _SYNTHETIC_PUBLIC_IP},
            {_SYNTHETIC_PUBLIC_IP},
        ):
            started = time.monotonic()
            try:
                with pytest.raises(T.MediaTransportError, match="时限"):
                    P.fetch_pooled_document(
                        f"http://timeout.example.com:{port}/hang",
                        timeout=0.5,
                        io_timeout=20.0,
                    )
            finally:
                release.set()
            elapsed = time.monotonic() - started
            assert elapsed < 1.8, f"timeout took too long ({elapsed:.3f}s)"


# ---------------------------------------------------------------------------
# 9. Explicit local loopback HTTP proxy & close_pooled_http() recovery
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "bad_proxy",
    [
        "",
        "socks5h://127.0.0.1:9050",
        "http://proxy.example.com:8080",
        "http://93.184.216.34:8080",
        "https://127.0.0.1:8080",
        "http://127.0.0.1:8080/path",
    ],
)
def test_unsupported_proxy_rejected_before_network(monkeypatch, bad_proxy):
    monkeypatch.setattr(P.socket, "socket", lambda *_a, **_k: pytest.fail("socket created on invalid proxy"))
    with pytest.raises(T.MediaTransportError):
        P.fetch_pooled_document("https://93.184.216.34/doc", proxy=bad_proxy)


def test_explicit_loopback_http_proxy_pins_numeric_target_and_keeps_auth_private(monkeypatch):
    payload = b"proxied-public-payload"
    with _http_server(lambda h: _reply(h, payload, mime="text/plain")) as (proxy_port, seen, _):
        with _pinned_public_routing(
            monkeypatch,
            {"target.example.com": _SYNTHETIC_PUBLIC_IP},
            set(),  # Do NOT redirect synthetic IP; traffic must go to loopback proxy instead!
        ):
            proxy_url = f"http://proxy-user:proxy-secret@127.0.0.1:{proxy_port}"
            resp = P.fetch_pooled_document("http://target.example.com:8080/doc?q=1", proxy=proxy_url, timeout=5)
    assert resp.body == payload
    assert resp.url == "http://target.example.com:8080/doc?q=1"
    assert len(seen) == 1
    req_target, req_headers = seen[0]
    assert req_target == f"http://{_SYNTHETIC_PUBLIC_IP}:8080/doc?q=1"
    assert req_headers["host"] == "target.example.com:8080"
    assert req_headers["proxy-authorization"].startswith("Basic ")
    assert "cookie" not in req_headers
    assert "proxy-authorization" not in resp.headers


def test_close_pooled_http_clears_pools_and_subsequent_calls_recreate_cleanly(monkeypatch):
    with _http_server(lambda h: _reply(h, b"ok")) as (port, _seen, _):
        with _pinned_public_routing(
            monkeypatch,
            {"lifecycle.example.com": _SYNTHETIC_PUBLIC_IP},
            {_SYNTHETIC_PUBLIC_IP},
        ):
            r1 = P.fetch_pooled_document(f"http://lifecycle.example.com:{port}/1")
            assert r1.body == b"ok" and P._DIRECT_SESSION is not None
            P.close_pooled_http()
            assert P._DIRECT_SESSION is None and P._TRACKED_SSL_CTX is None
            r2 = P.fetch_pooled_document(f"http://lifecycle.example.com:{port}/2")
            assert r2.body == b"ok" and P._DIRECT_SESSION is not None
