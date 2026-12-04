"""The suite-wide network guard of tests/conftest.py (v0.11 integration): an offline test can look up and connect
to this machine only.  Any other DNS lookup or connection is refused like on an offline machine and fails the test at
teardown - also when the code under test swallows the error (a leaked update check once reached PyPI and three
mirrors from inside an unrelated test).  These tests provoke refusals on purpose and clear them afterwards.
"""
from __future__ import annotations

import http.server
import socket
import threading

import pytest
import requests


@pytest.mark.parametrize("host, ok", [
    ("localhost", True), ("LOCALHOST.", True), ("127.0.0.1", True), ("127.8.9.10", True), ("::1", True),
    ("[::1]", True), (b"127.0.0.1", True), (None, True), ("0.0.0.0", True), ("app.localhost", True),
    ("pypi.org", False), ("10.0.0.1", False), ("192.168.1.1", False), ("8.8.8.8", False), ("2001:db8::1", False),
    ("example.invalid", False),
])
def test_loopback_hosts(network_guard, host, ok):
    assert network_guard.is_loopback(host) is ok


def test_real_names_and_addresses_are_refused(network_guard):
    with pytest.raises(socket.gaierror):
        socket.getaddrinfo("pypi.org", 443)
    with pytest.raises(socket.gaierror):
        socket.gethostbyname("mirrors.aliyun.com")
    s = socket.socket()
    try:
        s.settimeout(1)
        with pytest.raises(ConnectionRefusedError):
            s.connect(("8.8.8.8", 53))
        assert s.connect_ex(("1.1.1.1", 443)) == 10061
    finally:
        s.close()
    with pytest.raises(requests.ConnectionError):                 # what a leaked update check would hit
        requests.get("https://pypi.org/pypi/gallery-dl/json", timeout=5)
    seen = list(network_guard.attempts)
    assert any("pypi.org" in a for a in seen) and any("8.8.8.8" in a for a in seen)
    assert all("test_real_names_and_addresses_are_refused" in a for a in seen[-4:])
    network_guard.attempts.clear()                                # provoked on purpose: the test must not fail


def test_a_leaked_thread_is_caught_too(network_guard):
    """A thread that outlives its test still meets the guard (the update-check leak ran in its own thread)."""
    err: list = []

    def leak():
        try:
            socket.getaddrinfo("mirrors.cloud.tencent.com", 443)
        except OSError as e:
            err.append(e)

    t = threading.Thread(target=leak, name="og-update-check")
    t.start()
    t.join(5)
    assert err and isinstance(err[0], socket.gaierror)
    assert any("og-update-check" in a for a in network_guard.attempts)
    network_guard.attempts.clear()


def test_loopback_servers_keep_working():
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            body = b"ok"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        port = srv.server_address[1]
        assert requests.get(f"http://127.0.0.1:{port}/", timeout=5).text == "ok"
        assert requests.get(f"http://localhost:{port}/", timeout=5).text == "ok"
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.network
def test_network_tests_are_not_guarded(network_guard):
    """(--network) the guard steps aside for the network markers."""
    assert network_guard.allowed
