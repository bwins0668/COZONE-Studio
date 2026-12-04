"""Real disposable Chromium + loopback fixtures, never resource sites/accounts/proxies.

Run with the agreed interpreter, six environment paths redirected before pytest.
No browser tests are mocked/skipped when WebEngine containment fails: that is a failure.
"""
from __future__ import annotations

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import shutil
import socket
import ssl
import subprocess
import threading
import time

import pytest

from cozone.core import resource_browser as B
from cozone.core import resource_browser_worker as W
from cozone.core import resource_transport as T
from cozone.core.resource_models import FetchResponse, ResourceSource

SOURCE = ResourceSource("fixture", "Owned JS fixture", "http://127.0.0.1/", web2="TRUE")


@contextmanager
def server(route, *, tls=None):
    seen = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_):
            pass

        def do_GET(self):
            seen.append((self.path, {k.lower(): v for k, v in self.headers.items()}))
            try:
                route(self)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.daemon_threads = True
    if tls:
        httpd.socket = tls.wrap_socket(httpd.socket, server_side=True)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"{'https' if tls else 'http'}://127.0.0.1:{httpd.server_port}", seen
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(3)
        assert not thread.is_alive()


def reply(h, body=b"ok", *, status=200, headers=()):
    if isinstance(body, str):
        body = body.encode("utf-8")
    h.send_response(status)
    h.send_header("Content-Type", "text/html; charset=utf-8")
    h.send_header("Content-Length", str(len(body)))
    for key, value in headers:
        h.send_header(key, value)
    h.end_headers()
    h.wfile.write(body)


def browser(url, **kwargs):
    return B.fetch_browser(SOURCE, url, allow_loopback=True, **kwargs)


@pytest.fixture
def jobs(monkeypatch):
    owned = []
    original = B._OwnedJob

    class RecordingJob(original):
        def __init__(self):
            super().__init__()
            self.count_before_drain = None
            owned.append(self)

        def drain(self):
            self.count_before_drain = self.active()
            return super().drain()

    monkeypatch.setattr(B, "_OwnedJob", RecordingJob)
    yield owned
    for job in owned:
        assert job.drained, "Every owned Job must be observed with ActiveProcesses == 0"
        assert job.handle is None, "Every owned Job handle must close"


def test_real_async_fetch_and_dom_generation_no_window(jobs):
    def route(h):
        if h.path == "/api":
            time.sleep(.15)
            reply(h, '{"title":"JS_EXECUTED_资源"}', headers=(("Content-Type", "application/json"),))
        else:
            reply(h, """<!doctype html><title>fixture</title><div id='result'>pending</div>
              <script>setTimeout(async () => { const r=await fetch('/api');
              const data=await r.json(); document.querySelector('#result').textContent=data.title;
              const a=document.createElement('a'); a.href='magnet:?xt=urn:btih:'+'a'.repeat(40);
              a.textContent='generated-resource'; document.body.append(a); }, 120);</script>""")
    with server(route) as (url, seen):
        result = browser(url)
    assert isinstance(result, FetchResponse)
    assert '<div id="result">JS_EXECUTED_资源</div>' in result.text
    assert 'generated-resource</a>' in result.text
    assert any(path == "/api" for path, _ in seen)
    assert result.headers["x-cozone-job-active-processes"] == "0"
    assert int(result.headers["x-cozone-wire-bytes"]) > 0
    assert "tls-ciphertext" in result.headers["x-cozone-https-accounting"]
    assert result.headers["x-cozone-status"] == "qt-observed-http-status"
    assert len(jobs) == 1 and jobs[0].drained


def test_cookie_and_local_storage_are_rejected_across_fetches(jobs):
    page = """<div id='result'></div><script>
      document.cookie='private=secret';
      let storage='denied';try{localStorage.setItem('x','secret');storage='allowed'}catch(e){}
      document.querySelector('#result').textContent='cookie='+document.cookie+';storage='+storage;
      fetch('/probe');</script>"""
    with server(lambda h: reply(h, page, headers=(("Set-Cookie", "account=secret; Path=/"),))) as (url, seen):
        first = browser(url)
        second = browser(url)
    assert 'cookie=;storage=denied</div>' in first.text
    assert 'cookie=;storage=denied</div>' in second.text
    for _, headers in seen:
        assert not headers.get("cookie")
        assert not headers.get("authorization")
        assert not headers.get("proxy-authorization")


def test_foreign_origin_cannot_be_contacted(jobs):
    with server(lambda h: reply(h)) as (other, denied):
        with server(lambda h: reply(h, f"<script>fetch('{other}/secret').catch(()=>{{}})</script>")) as (url, _):
            with pytest.raises(T.ResourceFetchError, match="origin|白名单|安全策略"):
                browser(url)
        assert denied == []


def test_private_target_even_explicitly_allowlisted_is_blocked(jobs):
    private = "http://192.168.77.1:12345"
    with server(lambda h: reply(h, f"<script>fetch('{private}/secret').catch(()=>{{}})</script>")) as (url, _):
        with pytest.raises(T.ResourceFetchError, match="非公网|安全策略|白名单"):
            browser(url, allowed_origins=(url, private))


def test_loopback_implicit_chromium_bypass_disabled(jobs):
    # Initial navigation is a loopback URL but fixture permission is false. If
    # Chromium bypassed our proxy it would load it; the server must see no request.
    with server(lambda h: reply(h, "BYPASS_WOULD_BE_BAD")) as (url, seen):
        with pytest.raises(T.ResourceFetchError, match="非公网|失败|安全策略"):
            B.fetch_browser(SOURCE, url)
        assert seen == []


@pytest.mark.parametrize("destination", ["file:///C:/Windows/win.ini", "data:text/html,forbidden", "http://127.0.0.1:9/"])
def test_top_navigation_denied(jobs, destination):
    # HTTP redirect is observable even when Chromium itself suppresses a scripted
    # data: navigation before acceptNavigationRequest.
    with server(lambda h: reply(h, b"", status=302, headers=(("Location", destination),))) as (url, _):
        with pytest.raises(T.ResourceFetchError):
            browser(url)


def test_download_denied(jobs):
    with server(lambda h: reply(h, b"test-download", headers=(("Content-Disposition", "attachment; filename=unwanted.bin"),))) as (url, _):
        with pytest.raises(T.ResourceFetchError, match="下载|失败"):
            browser(url)


def test_bad_tls_certificate_is_not_bypassed(tmp_path, jobs, monkeypatch):
    monkeypatch.setenv("QTWEBENGINE_CHROMIUM_FLAGS", "--ignore-certificate-errors --no-sandbox --disable-web-security")
    monkeypatch.setenv("QTWEBENGINE_DISABLE_SANDBOX", "1")
    # the Git-bundled OpenSSL first: an "openssl" found on PATH may live inside a
    # WindowsApps package folder that cannot be spawned (MSIX ACL denies CreateProcess)
    openssl = shutil.which("openssl", path=r"C:\Program Files\Git\usr\bin") or shutil.which("openssl")
    assert openssl, "The local self-signed TLS fixture requires the installed Git OpenSSL"
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    made = subprocess.run([openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                           "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
                           "-keyout", str(key), "-out", str(cert)], stdout=subprocess.DEVNULL,
                          stderr=subprocess.PIPE, timeout=15)
    assert made.returncode == 0, made.stderr.decode(errors="replace")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    with server(lambda h: reply(h, "UNTRUSTED_TLS"), tls=context) as (url, seen):
        with pytest.raises(T.ResourceFetchError, match="证书|TLS|失败"):
            browser(url)
        assert seen == []


def test_rendered_html_budget_is_real(jobs):
    with server(lambda h: reply(h, f"<div id='big'></div><script>document.querySelector('#big').textContent='中'.repeat({B.MAX_HTML_BYTES // 3 + 1});</script>")) as (url, _):
        with pytest.raises(T.ResourceFetchError, match="HTML|上限|异常"):
            browser(url)


def test_wire_budget_is_real(jobs):
    def route(h):
        if h.path == "/big":
            reply(h, b"x" * (B.MAX_WIRE_BYTES + 65536))
        else:
            reply(h, "<script>fetch('/big').then(r=>r.text()).then(t=>document.body.textContent=t)</script>")
    with server(route) as (url, _):
        with pytest.raises(T.ResourceFetchError, match="传输|预算|上限"):
            browser(url)


def test_inflight_close_cancels_original_popen_and_all_children(jobs):
    entered, release, stop = threading.Event(), threading.Event(), threading.Event()

    def route(h):
        if h.path == "/hang":
            entered.set()
            release.wait(8)
            reply(h)
        else:
            reply(h, "<script>fetch('/hang')</script>")

    errors = []
    with server(route) as (url, _):
        def run():
            try:
                browser(url, stop=stop)
            except Exception as exc:
                errors.append(exc)
        thread = threading.Thread(target=run)
        thread.start()
        try:
            assert entered.wait(10), "Real Chromium must enter the in-flight JS request"
            start = time.monotonic()
            stop.set()
            thread.join(6)
            assert not thread.is_alive()
            assert time.monotonic() - start < 6
            assert len(errors) == 1 and isinstance(errors[0], T.ResourceCancelled)
        finally:
            stop.set()
            release.set()
            thread.join(10)
    assert jobs and jobs[0].drained
    assert jobs[0].count_before_drain >= 2, "Helper and real Chromium descendants must belong to the same Job"


def test_deadline_kills_hung_render(jobs):
    # CPU-bound page cannot answer runJavaScript; parent deadline still applies.
    with server(lambda h: reply(h, "<script>while(true){}</script>")) as (url, _):
        start = time.monotonic()
        with pytest.raises(T.ResourceFetchError, match="总时限"):
            browser(url, deadline=start + 3)
        assert time.monotonic() - start < 8


def test_bootstrap_detects_proxy_bypass_before_resource_navigation(monkeypatch, jobs):
    # Simulate a Qt/Chromium build that ignores the required fixed-proxy config.
    # Its direct origin-form GET cannot satisfy the authenticated absolute-form
    # bootstrap. The *resource* server must not be contacted even once.
    code = ("from cozone.core import resource_browser_worker as W; "
            "W._chromium_flags=lambda port:'--proxy-server=direct://'; "
            "raise SystemExit(W.worker_main())")
    monkeypatch.setattr(B, "_worker_command", lambda: [B.sys.executable, "-B", "-X", "utf8", "-c", code])
    with server(lambda h: reply(h, "must-not-open")) as (url, seen):
        with pytest.raises(T.ResourceFetchError):
            browser(url)
        assert seen == []


def test_real_job_memory_cap_rejects_oversize_allocation(monkeypatch, jobs):
    # Still the same original Popen, gate and Job. No uncontained allocator is run.
    code = ("import sys; sys.stdin.buffer.read(); "
            f"bytearray({B.PROCESS_MEMORY_BYTES + 64 * 1024 * 1024})")
    monkeypatch.setattr(B, "_worker_command", lambda: [B.sys.executable, "-B", "-X", "utf8", "-c", code])
    with pytest.raises(T.ResourceFetchError, match="异常退出"):
        browser("http://127.0.0.1:1/", deadline=time.monotonic() + 6)
    assert jobs[0].drained


def test_ipc_budget_stops_owned_child(monkeypatch, jobs):
    code = ("import sys; sys.stdin.buffer.read(); "
            f"sys.stdout.buffer.write(b'x'*{B.MAX_IPC_BYTES + 65536}); sys.stdout.buffer.flush()")
    monkeypatch.setattr(B, "_worker_command", lambda: [B.sys.executable, "-B", "-X", "utf8", "-c", code])
    with pytest.raises(T.ResourceFetchError, match="IPC"):
        browser("http://127.0.0.1:1/")


def test_nonzero_exit_cannot_forge_success(monkeypatch, jobs):
    code = ('import sys; sys.stdin.buffer.read(); '
            'sys.stdout.write(\'{"ok":true,"status":200,"body":"","url":"http://127.0.0.1/","wire_bytes":0}\'); '
            'sys.stdout.flush(); raise SystemExit(7)')
    monkeypatch.setattr(B, "_worker_command", lambda: [B.sys.executable, "-B", "-X", "utf8", "-c", code])
    with pytest.raises(T.ResourceFetchError, match="异常退出"):
        browser("http://127.0.0.1/")


def test_permissions_and_new_windows_are_not_granted(jobs):
    with server(lambda h: reply(h)) as (other, denied):
        page = f"""<div id='popup'></div><div id='permission'>pending</div><div id='policy'>pending</div><script>
        navigator.permissions.query({{name:'geolocation'}}).then(p=>document.querySelector('#policy').textContent=p.state);
        document.querySelector('#popup').textContent=window.open('{other}/popup')?'opened':'denied';
        try {{ navigator.geolocation.getCurrentPosition(
          () => document.querySelector('#permission').textContent='granted',
          e => document.querySelector('#permission').textContent='denied-'+e.code); }}
        catch(e) {{ document.querySelector('#permission').textContent='exception-'+e.name; }}
        </script>"""
        with server(lambda h: reply(h, page)) as (url, _):
            result = browser(url)
        assert '<div id="popup">denied</div>' in result.text
        # Qt/Windows can defer getCurrentPosition's callback even with a denied
        # decision. Assert the browser's *actual* permission state, not a fabricated
        # callback result or "pending means denied" claim.
        assert '<div id="policy">denied</div>' in result.text
        assert '<div id="permission">granted</div>' not in result.text
        assert denied == []


def test_http_failure_does_not_become_render_success(jobs):
    with server(lambda h: reply(h, "<div>not found</div>", status=404)) as (url, _):
        with pytest.raises(T.ResourceFetchError, match="404|失败"):
            browser(url)


def test_environment_and_flags_replace_unsafe_inheritance(monkeypatch, tmp_path):
    monkeypatch.setenv("QTWEBENGINE_CHROMIUM_FLAGS", "--no-sandbox --ignore-certificate-errors --disable-web-security")
    monkeypatch.setenv("QTWEBENGINE_DISABLE_SANDBOX", "1")
    monkeypatch.setenv("HTTPS_PROXY", "http://secret:private@127.0.0.1:1")
    monkeypatch.setenv("TMPDIR", str(tmp_path / "inherited-host-temp"))
    env = B._environment(tmp_path)
    assert all(env[key] == str(tmp_path) for key in B._ENV_KEYS)
    assert "QTWEBENGINE_DISABLE_SANDBOX" not in env
    assert "QTWEBENGINE_CHROMIUM_FLAGS" not in env
    assert "HTTPS_PROXY" not in env
    assert "TMPDIR" not in env
    flags = W._chromium_flags(12345)
    assert "<-loopback>" in flags and "--disable-quic" in flags
    assert "disable_non_proxied_udp" in flags
    assert all(bad not in flags for bad in ("--no-sandbox", "ignore-certificate", "disable-web-security"))


def test_hostile_inherited_flags_cannot_bypass_own_proxy(monkeypatch, jobs):
    monkeypatch.setenv("QTWEBENGINE_CHROMIUM_FLAGS", "--no-sandbox --disable-web-security --proxy-server=direct://")
    monkeypatch.setenv("QTWEBENGINE_DISABLE_SANDBOX", "1")
    with server(lambda h: reply(h, "<div>isolated-browser</div>")) as (url, _):
        response = browser(url)
        assert '<div>isolated-browser</div>' in response.text
        assert int(response.headers["x-cozone-wire-bytes"]) > 0


def test_frozen_lite_or_unknown_refused_before_spawn(monkeypatch, tmp_path):
    monkeypatch.setattr(B.sys, "frozen", True, raising=False)
    monkeypatch.setattr(B.sys, "_MEIPASS", str(tmp_path), raising=False)
    monkeypatch.setattr(B.subprocess, "Popen", lambda *a, **k: pytest.fail("must not spawn"))
    for text in ("lite", "unknown"):
        (tmp_path / "cozone_variant.txt").write_text(text)
        with pytest.raises(T.ResourceFetchError, match="full"):
            browser("http://127.0.0.1/")


def test_missing_webengine_is_explicit(monkeypatch, tmp_path):
    import builtins
    real_import = builtins.__import__
    monkeypatch.setattr(W, "_prepare_qt_environment", lambda *_: None)
    def fail_import(name, *args, **kwargs):
        if name.startswith("PySide6.QtWebEngine"):
            raise ImportError("fixture missing Qt")
        return real_import(name, *args, **kwargs)
    monkeypatch.setattr(builtins, "__import__", fail_import)
    class Proxy:
        port = 1
    with pytest.raises(T.ResourceFetchError, match="缺少.*QtWebEngine"):
        W._render({}, tmp_path, Proxy())


@pytest.mark.parametrize("url", ["file:///C:/x", "data:text/html,x", "http://u:p@example.invalid/", "http://x\\@127.0.0.1/"])
def test_invalid_url_before_spawn(monkeypatch, url):
    monkeypatch.setattr(B.subprocess, "Popen", lambda *a, **k: pytest.fail("must not spawn"))
    with pytest.raises(T.ResourceFetchError):
        browser(url)


def test_cannot_render_non_browser_source():
    with pytest.raises(T.ResourceFetchError, match="browser_required"):
        B.fetch_browser(ResourceSource("plain", "plain", "http://127.0.0.1/"), "http://127.0.0.1/")


def test_concurrency_cap_before_spawn(monkeypatch):
    monkeypatch.setattr(B, "_SLOTS", threading.BoundedSemaphore(0))
    monkeypatch.setattr(B.subprocess, "Popen", lambda *a, **k: pytest.fail("must not spawn"))
    with pytest.raises(T.ResourceFetchError, match="槽已满"):
        browser("http://127.0.0.1/")


def test_strict_job_assignment_failure_never_releases_qt_gate(monkeypatch, jobs):
    def denied(self, process):
        # Child has not received the request and must not have spawned Chromium.
        assert self.active() == 0
        raise T.ResourceFetchError("fixture Job assignment denied")
    monkeypatch.setattr(B._OwnedJob, "assign", denied)
    with server(lambda h: reply(h)) as (url, seen):
        with pytest.raises(T.ResourceFetchError, match="assignment denied"):
            browser(url)
        assert not seen
    assert jobs[0].count_before_drain == 0


def test_mixed_dns_and_private_answers_fail_without_dial(monkeypatch):
    rows = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("8.8.8.8", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", 443))]
    monkeypatch.setattr(T.socket, "getaddrinfo", lambda *a, **k: rows)
    proxy = W._ForwardProxy(("https://owned.invalid",), time.monotonic() + 3)
    try:
        monkeypatch.setattr(proxy, "_dial", lambda *_: pytest.fail("mixed DNS must never dial"))
        with pytest.raises(T.ResourceFetchError, match="非公网"):
            proxy._destination("owned.invalid", 443)
    finally:
        proxy.listener.close()


def test_numeric_dial_has_no_second_dns_lookup(monkeypatch):
    proxy = W._ForwardProxy(("https://owned.invalid",), time.monotonic() + 3)
    rows = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, ("8.8.8.8", 443))]
    calls = []
    class Socket:
        def settimeout(self, timeout):
            pass
        def connect(self, address):
            calls.append(address)
        def close(self):
            pass
        def shutdown(self, *_):
            pass
    monkeypatch.setattr(W, "_resolve", lambda *args: rows)
    monkeypatch.setattr(W.socket, "socket", lambda *_: Socket())
    monkeypatch.setattr(W.socket, "getaddrinfo", lambda *_a, **_k: pytest.fail("must not re-resolve"))
    try:
        sock = proxy._destination("owned.invalid", 443)
        proxy._close(sock)
        assert calls == [("8.8.8.8", 443)]
    finally:
        proxy.listener.close()


def _proxy_get(proxy, target, *, authenticate=True, extra=b""):
    sock = socket.create_connection(("127.0.0.1", proxy.port), timeout=3)
    sock.settimeout(3)
    auth = f"Proxy-Authorization: {proxy.authorization}\r\n".encode() if authenticate else b""
    sock.sendall(f"GET {target} HTTP/1.1\r\nHost: {urlsplit_netloc(target)}\r\n".encode() + auth + extra + b"\r\n")
    result = bytearray()
    try:
        while True:
            chunk = sock.recv(16384)
            if not chunk:
                return bytes(result)
            result.extend(chunk)
    finally:
        sock.close()


def urlsplit_netloc(url):
    from urllib.parse import urlsplit
    return urlsplit(url).netloc


def test_proxy_requires_auth_and_never_forwards_credentials():
    with server(lambda h: reply(h, b"proxy-visible")) as (url, seen):
        proxy = W._ForwardProxy((url,), time.monotonic() + 5, allow_loopback=True).start()
        try:
            assert b"407 Proxy Authentication" in _proxy_get(proxy, url, authenticate=False)
            assert not seen
            response = _proxy_get(proxy, url, extra=b"Cookie: account=secret\r\nAuthorization: Bearer secret\r\n")
            assert b"proxy-visible" in response
            assert len(seen) == 1
            assert not {"cookie", "authorization", "proxy-authorization"} & seen[0][1].keys()
        finally:
            proxy.close()


def test_proxy_counts_requests_and_wire_hard_limits(monkeypatch):
    with server(lambda h: reply(h, b"x" * 4096)) as (url, _):
        proxy = W._ForwardProxy((url,), time.monotonic() + 5, allow_loopback=True).start()
        try:
            monkeypatch.setattr(B, "MAX_WIRE_BYTES", 1024)
            _proxy_get(proxy, url)
            assert "传输字节" in proxy.error
        finally:
            proxy.close()
        monkeypatch.setattr(B, "MAX_REQUESTS", 0)
        proxy = W._ForwardProxy((url,), time.monotonic() + 5, allow_loopback=True).start()
        try:
            _proxy_get(proxy, url)
            assert "请求总数" in proxy.error
        finally:
            proxy.close()


def test_upstream_gets_only_numeric_connect_and_proxy_authorization(monkeypatch):
    # A deliberately tiny fake user core. It never dials anything; the goal is
    # inspecting precisely what our numeric routing boundary sends upstream.
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    captured = []
    def core():
        conn, _ = listener.accept()
        with conn:
            conn.settimeout(3)
            data = bytearray()
            while not data.endswith(b"\r\n\r\n"):
                data.extend(conn.recv(1))
            captured.append(bytes(data))
            conn.sendall(b"HTTP/1.1 502 Rejected\r\nContent-Length: 0\r\n\r\n")
    thread = threading.Thread(target=core, daemon=True)
    thread.start()
    proxy = W._ForwardProxy(("http://owned.invalid",), time.monotonic() + 5,
                            proxy_url=f"http://fixture:password@127.0.0.1:{listener.getsockname()[1]}")
    monkeypatch.setattr(W, "_resolve", lambda *_: [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, ("8.8.8.8", 80))])
    try:
        with pytest.raises(T.ResourceFetchError, match="CONNECT"):
            proxy._destination("owned.invalid", 80)
        thread.join(3)
        assert captured and captured[0].startswith(b"CONNECT 8.8.8.8:80 HTTP/1.1\r\nHost: 8.8.8.8:80\r\n")
        assert b"\r\nProxy-Authorization: Basic " in captured[0]
        assert b"owned.invalid" not in captured[0]
        assert b"\r\nAuthorization:" not in captured[0]
    finally:
        proxy.listener.close()
        listener.close()
        thread.join(3)
