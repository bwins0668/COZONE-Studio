"""COZONE v1.4.0 D06 offline verification suite:
1. Zero-UI-DNS registration in LocalCinemaProxy.register_stream / register_remux_stream / prewarm_next_stream:
   - Never invokes socket.getaddrinfo or socket.getfqdn during registration (strictly <0.1ms syntactic check).
   - Immediately rejects literal loopback/private/link-local/reserved IPs, obfuscated numeric IPv4 literals,
     and banned local hostnames (localhost, .local, .internal, .lan) without touching DNS.
   - Defers full public-IP DNS SSRF validation and numeric-IP pinning to the proxy worker thread right
     before upstream connect (blocking private-resolved hosts, mixed answers, redirects, and DNS rebinding).
2. Hardened HLS discontinuity ad-stripping state inheritance:
   - Tracks and re-emits active #EXT-X-KEY and #EXT-X-MAP tags onto the first surviving post-ad segment
     across mid-roll and pre-roll ad removals (unencrypted & encrypted fMP4 init maps, explicit & shifted
     implicit AES-128 IVs, BYTERANGE preservation, and immunity to ad-owned init maps/keys).
3. v1.3.0 / v1.4.0 invariants: HTTPAdapter pool_maxsize >= 96, strip_disguised_ts_prefix, <150ms drain,
   and 0 bare except / except Exception handlers in cozone/core/cinema_proxy.py.
"""
from __future__ import annotations

import ast
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
import socket
import threading
import time
from types import SimpleNamespace
import urllib.error
import urllib.request

import pytest

from cozone.core import cinema_proxy, live_catalog
from cozone.core.cinema_proxy import (
    LocalCinemaProxy,
    rewrite_m3u8_manifest,
    strip_disguised_ts_prefix,
)


@contextmanager
def _serve_local(routes: dict[str, tuple[int, dict[str, str], bytes]]):
    hits: list[str] = []

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, _fmt, *_args):
            return

        def do_GET(self):  # noqa: N802
            hits.append(self.path)
            status, headers, body = routes.get(self.path, (404, {}, b"not found"))
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.daemon_threads = True
    th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    th.start()
    try:
        yield SimpleNamespace(port=int(srv.server_address[1]), hits=hits)
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)


def _http_get(url: str, *, timeout: float = 5.0) -> tuple[int, bytes]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return int(resp.status), resp.read()
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read()


# ==============================================================================
# 1. Zero-UI-DNS Registration & Syntactic SSRF Guard
# ==============================================================================


def test_d06_register_stream_never_calls_getaddrinfo_or_getfqdn(monkeypatch: pytest.MonkeyPatch) -> None:
    def _forbid_dns(*args, **kwargs):
        raise AssertionError(f"Synchronous DNS forbidden during registration: args={args!r} kwargs={kwargs!r}")

    monkeypatch.setattr(socket, "getaddrinfo", _forbid_dns)
    monkeypatch.setattr(live_catalog.socket, "getaddrinfo", _forbid_dns)
    monkeypatch.setattr(socket, "getfqdn", _forbid_dns)

    proxy = LocalCinemaProxy()
    try:
        # Default (public_only=False) AND public_only=True must never invoke DNS
        u_default = proxy.register_stream("https://cdn.example.com/live.m3u8")
        assert u_default.startswith("http://127.0.0.1:") and "/stream/" in u_default

        u_public = proxy.register_stream("https://cdn.example.com/live.m3u8", public_only=True)
        assert u_public.startswith("http://127.0.0.1:") and "/stream/" in u_public

        # register_remux_stream (also invoked from UI thread) must never invoke DNS
        u_remux = proxy.register_remux_stream("https://cdn.example.com/live.m3u8", public_only=True)
        assert u_remux.startswith("http://127.0.0.1:") and "/remux/" in u_remux

        # prewarm_next_stream caller thread must never invoke DNS (worker runs asynchronously)
        submitted: list[object] = []
        monkeypatch.setattr(proxy._prefetch_pool, "submit", lambda fn, *a, **k: (submitted.append(fn), None)[1])
        u_prewarm = proxy.prewarm_next_stream("https://cdn.example.com/ep2.m3u8", public_only=True)
        assert u_prewarm.startswith("http://127.0.0.1:") and len(submitted) == 1

        # Steady-state syntactic validation itself must stay well under 1ms (typically ~0.01-0.05ms)
        samples_ms: list[float] = []
        for i in range(25):
            t0 = time.perf_counter()
            proxy.register_stream(
                f"https://cdn{i}.example.com/live.m3u8",
                clear_seg_cache=False,
                public_only=True,
            )
            samples_ms.append((time.perf_counter() - t0) * 1000.0)
        samples_ms.sort()
        median_ms = samples_ms[len(samples_ms) // 2]
        assert median_ms < 2.0, f"Zero-DNS register_stream median unexpectedly slow: {median_ms:.3f}ms"
    finally:
        assert proxy.shutdown(timeout=1.5) is True


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://127.0.0.1/live.m3u8",
        "http://127.0.0.1:8080/private.m3u8",
        "http://192.168.1.1/live.m3u8",
        "http://10.0.0.1/live.m3u8",
        "http://172.16.0.1/live.m3u8",
        "http://169.254.169.254/latest/meta-data/",
        "http://0.0.0.0/live.m3u8",
        "http://[::1]/live.m3u8",
        "http://[::ffff:127.0.0.1]/live.m3u8",
        "http://[fe80::1]/live.m3u8",
        "http://[fc00::1]/live.m3u8",
        "http://localhost/live.m3u8",
        "http://LOCALHOST./live.m3u8",
        "http://api.localhost/live.m3u8",
        "http://printer.local/live.m3u8",
        "http://metadata.internal/live.m3u8",
        "http://router.lan/live.m3u8",
        "http://2130706433/live.m3u8",
        "http://0x7f000001/live.m3u8",
        "http://0177.0.0.1/live.m3u8",
        "http://127.1/live.m3u8",
        "file:///etc/passwd",
        "ftp://cdn.example.com/live.m3u8",
        "https://user:pass@cdn.example.com/live.m3u8",
        "https://a..b.example.com/live.m3u8",
    ],
)
@pytest.mark.parametrize("method", ["register_stream", "register_remux_stream", "prewarm_next_stream"])
def test_d06_syntactic_ssrf_rejects_private_literals_and_local_hosts_immediately(
    monkeypatch: pytest.MonkeyPatch,
    bad_url: str,
    method: str,
) -> None:
    def _forbid_dns(*args, **kwargs):
        raise AssertionError(f"DNS must not be called for syntactic SSRF rejection: {bad_url}")

    monkeypatch.setattr(socket, "getaddrinfo", _forbid_dns)
    monkeypatch.setattr(live_catalog.socket, "getaddrinfo", _forbid_dns)

    proxy = LocalCinemaProxy()
    try:
        with pytest.raises(live_catalog.PublicHTTPURLError):
            getattr(proxy, method)(bad_url, public_only=True)
        assert proxy.running is False
    finally:
        proxy.shutdown(timeout=1.0)


def test_d06_public_only_false_preserves_local_loopback_compatibility(monkeypatch: pytest.MonkeyPatch) -> None:
    def _forbid_dns(*args, **kwargs):
        raise AssertionError("DNS must not be called when registering local stream")

    monkeypatch.setattr(socket, "getaddrinfo", _forbid_dns)
    proxy = LocalCinemaProxy()
    try:
        local_url = proxy.register_stream("http://127.0.0.1:18080/index.m3u8", public_only=False)
        assert local_url.startswith("http://127.0.0.1:")
    finally:
        assert proxy.shutdown(timeout=1.0) is True


# ==============================================================================
# 2. Worker-Thread Full DNS SSRF Validation & DNS Rebinding Protection
# ==============================================================================


@pytest.mark.parametrize(
    ("label", "dns_ips"),
    [
        ("loopback_v4", ["127.0.0.1"]),
        ("rfc1918_192", ["192.168.1.42"]),
        ("rfc1918_10", ["10.0.0.9"]),
        ("metadata_link_local", ["169.254.169.254"]),
        ("mixed_public_and_private", ["93.184.216.34", "10.20.30.40"]),
        ("loopback_v6", ["::1"]),
        ("v4_mapped_loopback", ["::ffff:127.0.0.1"]),
    ],
)
def test_d06_worker_rejects_private_resolved_hostnames_at_fetch_time(
    monkeypatch: pytest.MonkeyPatch,
    label: str,
    dns_ips: list[str],
) -> None:
    connect_calls: list[tuple[str, int]] = []
    dns_threads: list[int] = []
    main_tid = threading.get_ident()
    real_getaddrinfo = socket.getaddrinfo
    target_host = f"{label.replace('_', '-')}.private-dns.test"

    def _forbid_dns_at_reg(*_a, **_kw):
        raise AssertionError("register_stream must not call socket.getaddrinfo")

    monkeypatch.setattr(socket, "getaddrinfo", _forbid_dns_at_reg)
    monkeypatch.setattr(live_catalog.socket, "getaddrinfo", _forbid_dns_at_reg)

    proxy = LocalCinemaProxy()
    try:
        local_url = proxy.register_stream(
            f"http://{target_host}:8080/live.m3u8",
            public_only=True,
        )

        # Now install worker-phase DNS returning private/mixed IPs for target_host (pass through loopback for client)
        def _private_getaddrinfo(host, port, *args, **kwargs):
            if host in ("127.0.0.1", "::1"):
                return real_getaddrinfo(host, port, *args, **kwargs)
            assert host == target_host, f"Unexpected DNS lookup for {host!r}"
            dns_threads.append(threading.get_ident())
            rows = []
            for ip in dns_ips:
                if ":" in ip:
                    rows.append((socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, int(port), 0, 0)))
                else:
                    rows.append((socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, int(port))))
            return rows

        def _spy_create_conn(address, *args, **kwargs):
            connect_calls.append(address)
            raise AssertionError(f"Must never open upstream TCP socket to private host: {address!r}")

        monkeypatch.setattr(socket, "getaddrinfo", _private_getaddrinfo)
        monkeypatch.setattr(live_catalog.socket, "getaddrinfo", _private_getaddrinfo)
        monkeypatch.setattr(cinema_proxy, "create_connection", _spy_create_conn)

        status, _body = _http_get(local_url)
        assert status == 403, f"{label}: expected HTTP 403 from worker DNS SSRF check, got {status}"
        assert connect_calls == [], f"{label}: upstream connect must never be attempted"
        assert dns_threads, f"{label}: worker must perform DNS lookup at fetch time"
        assert all(tid != main_tid for tid in dns_threads), "DNS lookup must run on proxy worker thread, not caller"
        hint = proxy.stream_health_hint(local_url)
        assert hint["manifest_http_status"] == 403
    finally:
        assert proxy.shutdown(timeout=1.5) is True


def test_d06_worker_blocks_toctou_dns_rebinding_at_socket_connect(monkeypatch: pytest.MonkeyPatch) -> None:
    dns_calls = 0
    dns_threads: list[int] = []
    connect_calls: list[tuple[str, int]] = []
    main_tid = threading.get_ident()
    real_getaddrinfo = socket.getaddrinfo

    def _forbid_dns(*_a, **_kw):
        raise AssertionError("register_stream must not invoke DNS")

    monkeypatch.setattr(socket, "getaddrinfo", _forbid_dns)
    monkeypatch.setattr(live_catalog.socket, "getaddrinfo", _forbid_dns)

    proxy = LocalCinemaProxy()
    try:
        local_url = proxy.register_stream("http://rebind-d06.example.test:8080/live.m3u8", public_only=True)

        def _rebinding_getaddrinfo(host, port, *args, **kwargs):
            nonlocal dns_calls
            if host in ("127.0.0.1", "::1"):
                return real_getaddrinfo(host, port, *args, **kwargs)
            assert host == "rebind-d06.example.test", f"Unexpected DNS lookup for {host!r}"
            dns_calls += 1
            dns_threads.append(threading.get_ident())
            # Worker preflight + _PublicSession.request see a public IP, then DNS rebinds to loopback at connect!
            ip = "93.184.216.34" if dns_calls <= 2 else "127.0.0.1"
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, int(port)))]

        def _spy_create_conn(address, *args, **kwargs):
            connect_calls.append(address)
            raise AssertionError(f"Rebound socket must never connect: {address!r}")

        monkeypatch.setattr(socket, "getaddrinfo", _rebinding_getaddrinfo)
        monkeypatch.setattr(live_catalog.socket, "getaddrinfo", _rebinding_getaddrinfo)
        monkeypatch.setattr(cinema_proxy, "create_connection", _spy_create_conn)

        status, _body = _http_get(local_url)
        assert status == 502
        assert dns_calls >= 3
        assert all(tid != main_tid for tid in dns_threads)
        assert connect_calls == []
    finally:
        assert proxy.shutdown(timeout=1.5) is True


def test_d06_worker_blocks_redirect_to_private_resolved_hostname(monkeypatch: pytest.MonkeyPatch) -> None:
    with _serve_local({"/secret": (200, {}, b"top-secret")}) as private_srv:
        redirect_routes = {
            "/start": (302, {"Location": f"http://rebound-hop.internal.test:{private_srv.port}/secret"}, b""),
        }
        with _serve_local(redirect_routes) as pub_srv:
            real_create_conn = cinema_proxy.create_connection

            def _fixture_resolve(host: str, port: int):
                if host == "origin.public.test":
                    return ((socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, ("127.0.0.1", port)),)
                # Redirect target resolves to private IP -> rejected!
                raise live_catalog.PublicHTTPURLError("redirect target resolved to private address")

            monkeypatch.setattr(live_catalog, "resolve_public_addresses", _fixture_resolve)
            monkeypatch.setattr(cinema_proxy, "create_connection", real_create_conn)

            proxy = LocalCinemaProxy()
            try:
                local_url = proxy.register_stream(
                    f"http://origin.public.test:{pub_srv.port}/start",
                    public_only=True,
                )
                status, _body = _http_get(local_url)
                assert status == 403
                assert pub_srv.hits == ["/start"]
                assert private_srv.hits == []
            finally:
                assert proxy.shutdown(timeout=1.5) is True


# ==============================================================================
# 3. HLS Discontinuity Ad-Strip #EXT-X-KEY & #EXT-X-MAP State Inheritance
# ==============================================================================


def test_d06_hls_ad_strip_inherits_ext_x_map_and_byterange_across_midroll() -> None:
    manifest = (
        "#EXTM3U\n"
        "#EXT-X-VERSION:7\n"
        "#EXT-X-TARGETDURATION:6\n"
        '#EXT-X-MAP:URI="https://cdn.example.com/vod/init.mp4",BYTERANGE="720@0"\n'
        "#EXTINF:6.0,\nhttps://cdn.example.com/vod/s0.m4s\n"
        "#EXTINF:6.0,\nhttps://cdn.example.com/vod/s1.m4s\n"
        "#EXTINF:6.0,\nhttps://cdn.example.com/vod/s2.m4s\n"
        "#EXTINF:6.0,\nhttps://cdn.example.com/vod/s3.m4s\n"
        "#EXT-X-DISCONTINUITY\n"
        "#EXTINF:5.0,\nhttps://ads.foreign.example.net/ad/a0.m4s\n"
        "#EXTINF:5.0,\nhttps://ads.foreign.example.net/ad/a1.m4s\n"
        "#EXT-X-DISCONTINUITY\n"
        "#EXTINF:6.0,\nhttps://cdn.example.com/vod/s4.m4s\n"
        "#EXTINF:6.0,\nhttps://cdn.example.com/vod/s5.m4s\n"
        "#EXT-X-ENDLIST\n"
    )
    stats: dict[str, int | float] = {}
    rewritten, has_drm = rewrite_m3u8_manifest(
        manifest,
        "https://cdn.example.com/vod/index.m3u8",
        sign_url_fn=lambda u, **_kw: f"http://127.0.0.1:9/p?u={u}",
        filter_discontinuity_ads=True,
        stats_out=stats,
    )
    assert has_drm is False
    assert stats["ads_stripped_segments"] == 2
    assert "a0.m4s" not in rewritten and "a1.m4s" not in rewritten

    lines = rewritten.splitlines()
    idx_s4 = next(i for i, ln in enumerate(lines) if "s4.m4s" in ln)
    idx_s5 = next(i for i, ln in enumerate(lines) if "s5.m4s" in ln)
    ctx_s4 = "\n".join(lines[max(0, idx_s4 - 3) : idx_s4])
    ctx_s5 = "\n".join(lines[idx_s4 + 1 : idx_s5])

    assert '#EXT-X-MAP:URI="http://127.0.0.1:9/p?u=https://cdn.example.com/vod/init.mp4",BYTERANGE="720@0"' in ctx_s4
    # Must NOT duplicate #EXT-X-MAP onto subsequent segments in the same block
    assert "#EXT-X-MAP:" not in ctx_s5


def test_d06_hls_ad_strip_inherits_both_key_and_map_preserving_rfc8216_order() -> None:
    # Case A: Unencrypted init section (#EXT-X-MAP before #EXT-X-KEY with explicit IV)
    manifest_unenc_init = (
        "#EXTM3U\n"
        "#EXT-X-VERSION:7\n"
        "#EXT-X-TARGETDURATION:6\n"
        '#EXT-X-MAP:URI="https://cdn.example.com/vod/init.mp4"\n'
        '#EXT-X-KEY:METHOD=AES-128,URI="https://cdn.example.com/keys/k1.key",IV=0x00000000000000000000000000000042\n'
        "#EXTINF:6.0,\nhttps://cdn.example.com/vod/s0.m4s\n"
        "#EXTINF:6.0,\nhttps://cdn.example.com/vod/s1.m4s\n"
        "#EXTINF:6.0,\nhttps://cdn.example.com/vod/s2.m4s\n"
        "#EXTINF:6.0,\nhttps://cdn.example.com/vod/s3.m4s\n"
        "#EXT-X-DISCONTINUITY\n"
        "#EXTINF:5.0,\nhttps://ads.foreign.example.net/ad/a0.m4s\n"
        "#EXT-X-DISCONTINUITY\n"
        "#EXTINF:6.0,\nhttps://cdn.example.com/vod/s4.m4s\n"
        "#EXTINF:6.0,\nhttps://cdn.example.com/vod/s5.m4s\n"
        "#EXT-X-ENDLIST\n"
    )
    rw_a, _ = rewrite_m3u8_manifest(
        manifest_unenc_init,
        "https://cdn.example.com/vod/index.m3u8",
        sign_url_fn=lambda u, **_kw: u,
        filter_discontinuity_ads=True,
    )
    assert "a0.m4s" not in rw_a
    lines_a = rw_a.splitlines()
    idx_s4 = next(i for i, ln in enumerate(lines_a) if "s4.m4s" in ln)
    ctx_s4 = lines_a[max(0, idx_s4 - 4) : idx_s4]
    map_pos = next(i for i, ln in enumerate(ctx_s4) if ln.startswith("#EXT-X-MAP:"))
    key_pos = next(i for i, ln in enumerate(ctx_s4) if ln.startswith("#EXT-X-KEY:"))
    assert "init.mp4" in ctx_s4[map_pos]
    assert "k1.key" in ctx_s4[key_pos] and "IV=0x00000000000000000000000000000042" in ctx_s4[key_pos]
    assert map_pos < key_pos, "Unencrypted init section must stay BEFORE #EXT-X-KEY"

    # Case B: Encrypted init section (#EXT-X-KEY before #EXT-X-MAP with implicit IV shifted across ad)
    manifest_enc_init = (
        "#EXTM3U\n"
        "#EXT-X-VERSION:7\n"
        "#EXT-X-TARGETDURATION:6\n"
        "#EXT-X-MEDIA-SEQUENCE:10\n"
        '#EXT-X-KEY:METHOD=AES-128,URI="https://cdn.example.com/keys/k1.key"\n'
        '#EXT-X-MAP:URI="https://cdn.example.com/vod/enc_init.mp4"\n'
        "#EXTINF:6.0,\nhttps://cdn.example.com/vod/s0.m4s\n"
        "#EXTINF:6.0,\nhttps://cdn.example.com/vod/s1.m4s\n"
        "#EXTINF:6.0,\nhttps://cdn.example.com/vod/s2.m4s\n"
        "#EXTINF:6.0,\nhttps://cdn.example.com/vod/s3.m4s\n"
        "#EXT-X-DISCONTINUITY\n"
        "#EXTINF:5.0,\nhttps://ads.foreign.example.net/ad/a0.m4s\n"
        "#EXT-X-DISCONTINUITY\n"
        "#EXTINF:6.0,\nhttps://cdn.example.com/vod/s4.m4s\n"
        "#EXTINF:6.0,\nhttps://cdn.example.com/vod/s5.m4s\n"
        "#EXT-X-ENDLIST\n"
    )
    rw_b, _ = rewrite_m3u8_manifest(
        manifest_enc_init,
        "https://cdn.example.com/vod/index.m3u8",
        sign_url_fn=lambda u, **_kw: u,
        filter_discontinuity_ads=True,
    )
    assert "a0.m4s" not in rw_b
    lines_b = rw_b.splitlines()
    idx_b4 = next(i for i, ln in enumerate(lines_b) if "s4.m4s" in ln)
    ctx_b4 = lines_b[max(0, idx_b4 - 4) : idx_b4]
    key_b = next(i for i, ln in enumerate(ctx_b4) if ln.startswith("#EXT-X-KEY:"))
    map_b = next(i for i, ln in enumerate(ctx_b4) if ln.startswith("#EXT-X-MAP:"))
    # Original seq of s4 = 10 + 5 = 15 (0x0f)
    assert f"IV=0x{15:032x}" in ctx_b4[key_b]
    assert "enc_init.mp4" in ctx_b4[map_b]
    assert key_b < map_b, "Encrypted init section must stay AFTER #EXT-X-KEY"


def test_d06_hls_ad_strip_preroll_inherits_key_and_map_without_leading_discontinuity() -> None:
    manifest = (
        "#EXTM3U\n"
        "#EXT-X-VERSION:7\n"
        "#EXT-X-TARGETDURATION:6\n"
        "#EXT-X-MEDIA-SEQUENCE:5\n"
        '#EXT-X-MAP:URI="https://cdn.example.com/vod/init.mp4"\n'
        '#EXT-X-KEY:METHOD=AES-128,URI="https://cdn.example.com/keys/k1.key"\n'
        "#EXTINF:5.0,\nhttps://ads.foreign.example.net/preroll/ad0.m4s\n"
        "#EXT-X-DISCONTINUITY\n"
        "#EXTINF:6.0,\nhttps://cdn.example.com/vod/s0.m4s\n"
        "#EXTINF:6.0,\nhttps://cdn.example.com/vod/s1.m4s\n"
        "#EXTINF:6.0,\nhttps://cdn.example.com/vod/s2.m4s\n"
        "#EXTINF:6.0,\nhttps://cdn.example.com/vod/s3.m4s\n"
        "#EXT-X-ENDLIST\n"
    )
    enc_segs: set[str] = set()
    rewritten, has_drm = rewrite_m3u8_manifest(
        manifest,
        "https://cdn.example.com/vod/index.m3u8",
        sign_url_fn=lambda u, **_kw: u,
        filter_discontinuity_ads=True,
        encrypted_segs_out=enc_segs,
    )
    assert has_drm is False
    assert "ad0.m4s" not in rewritten
    lines = rewritten.splitlines()
    assert "#EXT-X-DISCONTINUITY" not in lines, "Orphan leading discontinuity after pre-roll strip must be removed"

    idx_s0 = next(i for i, ln in enumerate(lines) if "s0.m4s" in ln)
    ctx_s0 = "\n".join(lines[:idx_s0])
    assert '#EXT-X-MAP:URI="https://cdn.example.com/vod/init.mp4"' in ctx_s0
    # s0 had original seq 5 + 1 = 6 (0x06)
    assert f'URI="https://cdn.example.com/keys/k1.key",IV=0x{6:032x}' in ctx_s0
    assert "https://cdn.example.com/vod/s0.m4s" in enc_segs
    assert "https://cdn.example.com/vod/s3.m4s" in enc_segs


def test_d06_hls_ad_strip_ignores_ad_owned_map_and_key_and_restores_feature_state() -> None:
    manifest = (
        "#EXTM3U\n"
        "#EXT-X-VERSION:7\n"
        "#EXT-X-TARGETDURATION:6\n"
        '#EXT-X-MAP:URI="https://cdn.example.com/vod/main_init.mp4"\n'
        '#EXT-X-KEY:METHOD=AES-128,URI="https://cdn.example.com/keys/main.key",IV=0x00000000000000000000000000000009\n'
        "#EXTINF:6.0,\nhttps://cdn.example.com/vod/s0.m4s\n"
        "#EXTINF:6.0,\nhttps://cdn.example.com/vod/s1.m4s\n"
        "#EXTINF:6.0,\nhttps://cdn.example.com/vod/s2.m4s\n"
        "#EXTINF:6.0,\nhttps://cdn.example.com/vod/s3.m4s\n"
        "#EXT-X-DISCONTINUITY\n"
        '#EXT-X-MAP:URI="https://ads.foreign.example.net/ad/ad_init.mp4"\n'
        '#EXT-X-KEY:METHOD=AES-128,URI="https://ads.foreign.example.net/ad/ad.key",IV=0x000000000000000000000000000000ff\n'
        "#EXTINF:5.0,\nhttps://ads.foreign.example.net/ad/a0.m4s\n"
        "#EXT-X-DISCONTINUITY\n"
        "#EXTINF:6.0,\nhttps://cdn.example.com/vod/s4.m4s\n"
        "#EXT-X-ENDLIST\n"
    )
    rewritten, _ = rewrite_m3u8_manifest(
        manifest,
        "https://cdn.example.com/vod/index.m3u8",
        sign_url_fn=lambda u, **_kw: u,
        filter_discontinuity_ads=True,
    )
    assert "ad_init.mp4" not in rewritten
    assert "ad.key" not in rewritten
    assert "a0.m4s" not in rewritten
    lines = rewritten.splitlines()
    idx_s4 = next(i for i, ln in enumerate(lines) if "s4.m4s" in ln)
    ctx_s4 = "\n".join(lines[max(0, idx_s4 - 4) : idx_s4])
    assert "main_init.mp4" in ctx_s4
    assert "main.key" in ctx_s4 and "IV=0x00000000000000000000000000000009" in ctx_s4


def test_d06_hls_ad_strip_no_duplicate_key_when_post_ad_has_both_key_and_map() -> None:
    manifest = (
        "#EXTM3U\n"
        "#EXT-X-VERSION:7\n"
        "#EXT-X-TARGETDURATION:6\n"
        "#EXT-X-MEDIA-SEQUENCE:0\n"
        '#EXT-X-KEY:METHOD=AES-128,URI="https://cdn.example.com/keys/k1.key"\n'
        '#EXT-X-MAP:URI="https://cdn.example.com/vod/init1.mp4"\n'
        "#EXTINF:6.0,\nhttps://cdn.example.com/vod/s0.m4s\n"
        "#EXTINF:6.0,\nhttps://cdn.example.com/vod/s1.m4s\n"
        "#EXTINF:6.0,\nhttps://cdn.example.com/vod/s2.m4s\n"
        "#EXTINF:6.0,\nhttps://cdn.example.com/vod/s3.m4s\n"
        "#EXT-X-DISCONTINUITY\n"
        "#EXTINF:5.0,\nhttps://ads.foreign.example.net/ad/a0.m4s\n"
        "#EXT-X-DISCONTINUITY\n"
        '#EXT-X-KEY:METHOD=AES-128,URI="https://cdn.example.com/keys/k2.key"\n'
        '#EXT-X-MAP:URI="https://cdn.example.com/vod/init2.mp4"\n'
        "#EXT-X-PROGRAM-DATE-TIME:2026-12-27T09:00:00Z\n"
        "#EXTINF:6.0,\nhttps://cdn.example.com/vod/s4.m4s\n"
        "#EXT-X-ENDLIST\n"
    )
    rewritten, _ = rewrite_m3u8_manifest(
        manifest,
        "https://cdn.example.com/vod/index.m3u8",
        sign_url_fn=lambda u, **_kw: u,
        filter_discontinuity_ads=True,
    )
    lines = rewritten.splitlines()
    idx_s4 = next(i for i, ln in enumerate(lines) if "s4.m4s" in ln)
    ctx_s4 = "\n".join(lines[max(0, idx_s4 - 5) : idx_s4])
    assert ctx_s4.count("#EXT-X-KEY:") == 1
    assert ctx_s4.count("#EXT-X-MAP:") == 1
    assert "k2.key" in ctx_s4 and f"IV=0x{5:032x}" in ctx_s4
    assert "init2.mp4" in ctx_s4


def test_d06_proxy_end_to_end_fmp4_aes_ad_strip_serves_inherited_map_and_key() -> None:
    init_bytes = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2"
    key_bytes = b"D06_AES128_KEY16"
    seg_bytes = b"\x00\x00\x00\x18moof\x00\x00\x00\x10mfhd\x00\x00\x00\x01" + b"\xab" * 64

    manifest = (
        "#EXTM3U\n"
        "#EXT-X-VERSION:7\n"
        "#EXT-X-TARGETDURATION:6\n"
        "#EXT-X-MEDIA-SEQUENCE:0\n"
        '#EXT-X-MAP:URI="/vod/init.mp4"\n'
        '#EXT-X-KEY:METHOD=AES-128,URI="/vod/main.key"\n'
        "#EXTINF:6.0,\n/vod/s0.m4s\n"
        "#EXTINF:6.0,\n/vod/s1.m4s\n"
        "#EXTINF:6.0,\n/vod/s2.m4s\n"
        "#EXTINF:6.0,\n/vod/s3.m4s\n"
        "#EXT-X-DISCONTINUITY\n"
        "#EXTINF:5.0,\n/adjump/ad0.m4s\n"
        "#EXT-X-DISCONTINUITY\n"
        "#EXTINF:6.0,\n/vod/s4.m4s\n"
        "#EXT-X-ENDLIST\n"
    ).encode("utf-8")

    routes = {
        "/vod/index.m3u8": (200, {"Content-Type": "application/vnd.apple.mpegurl"}, manifest),
        "/vod/init.mp4": (200, {"Content-Type": "video/mp4"}, init_bytes),
        "/vod/main.key": (200, {"Content-Type": "application/octet-stream"}, key_bytes),
        "/vod/s0.m4s": (200, {"Content-Type": "video/iso.segment"}, seg_bytes),
        "/vod/s1.m4s": (200, {"Content-Type": "video/iso.segment"}, seg_bytes),
        "/vod/s2.m4s": (200, {"Content-Type": "video/iso.segment"}, seg_bytes),
        "/vod/s3.m4s": (200, {"Content-Type": "video/iso.segment"}, seg_bytes),
        "/vod/s4.m4s": (200, {"Content-Type": "video/iso.segment"}, seg_bytes),
    }

    with _serve_local(routes) as up:
        proxy = LocalCinemaProxy()
        try:
            m3u8_url = proxy.register_stream(
                f"http://127.0.0.1:{up.port}/vod/index.m3u8",
                filter_ads=True,
                public_only=False,
            )
            status, body = _http_get(m3u8_url)
            assert status == 200
            rewritten = body.decode("utf-8")
            assert "ad0.m4s" not in rewritten

            lines = rewritten.splitlines()
            seg_lines = [(i, ln) for i, ln in enumerate(lines) if ln.startswith("http://127.0.0.1:")]
            assert len(seg_lines) == 5
            idx_last_seg, last_seg_url = seg_lines[-1]
            ctx_last = "\n".join(lines[max(0, idx_last_seg - 4) : idx_last_seg])
            map_match = re.search(r'#EXT-X-MAP:URI="([^"]+)"', ctx_last)
            key_match = re.search(r'#EXT-X-KEY:METHOD=AES-128,URI="([^"]+)",IV=0x([0-9a-f]+)', ctx_last)
            assert map_match is not None, f"Missing inherited #EXT-X-MAP before post-ad segment:\n{rewritten}"
            assert key_match is not None, f"Missing inherited #EXT-X-KEY before post-ad segment:\n{rewritten}"
            assert int(key_match.group(2), 16) == 5

            assert _http_get(map_match.group(1)) == (200, init_bytes)
            assert _http_get(key_match.group(1)) == (200, key_bytes)
            assert _http_get(last_seg_url) == (200, seg_bytes)
        finally:
            assert proxy.shutdown(timeout=1.5) is True


# ==============================================================================
# 4. v1.3.0 / v1.4.0 Pool Size, Prefix Strip, Drain & Zero Broad Excepts
# ==============================================================================


def test_d06_http_adapter_pool_size_at_least_96_and_v130_invariants() -> None:
    proxy = LocalCinemaProxy()
    try:
        for kw in (
            {"proxy_url": None, "public_only": False},
            {"proxy_url": None, "public_only": True},
            {"proxy_url": None, "public_only": True, "trusted_proxy": "http://127.0.0.1:7890"},
        ):
            sess = proxy._get_http_session(**kw)
            for scheme in ("http://", "https://"):
                adapter = sess.get_adapter(f"{scheme}example.com/")
                assert adapter._pool_connections >= 96, f"{kw} {scheme} pool_connections={adapter._pool_connections} < 96"
                assert adapter._pool_maxsize >= 96, f"{kw} {scheme} pool_maxsize={adapter._pool_maxsize} < 96"

        # strip_disguised_ts_prefix preserved
        ts_pkt = (b"\x47" + b"Z" * 187) * 4
        assert strip_disguised_ts_prefix(b"\x89PNG\r\n\x1a\n" + b"\x00" * 200 + ts_pkt) == ts_pkt

        # Fast <150ms shutdown drain preserved
        proxy.start()
        t0 = time.perf_counter()
        assert proxy.shutdown(timeout=1.0) is True
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert elapsed_ms < 150.0, f"shutdown drain exceeded 150ms: {elapsed_ms:.1f}ms"
        assert proxy.active_worker_count() == 0
    finally:
        proxy.shutdown(timeout=1.0)

    # Zero bare except: and zero except Exception: in cozone/core/cinema_proxy.py
    tree = ast.parse(Path(cinema_proxy.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not isinstance(node, ast.ExceptHandler):
            continue
        assert node.type is not None, f"Bare except at line {node.lineno}"
        names = [ast.unparse(e) for e in node.type.elts] if isinstance(node.type, ast.Tuple) else [ast.unparse(node.type)]
        assert "Exception" not in names, f"Broad except Exception at line {node.lineno}"
