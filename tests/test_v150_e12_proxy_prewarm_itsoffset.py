"""COZONE Studio v1.5.0 E12 offline verification suite:
1. LocalCinemaProxy 600s prewarm/pinned cache TTL (fixes hardcoded 120s eviction bug so an episode
   prewarmed at 85% of a 45-minute episode survives 6.75+ minutes AND ongoing active-episode LRU).
2. Upgraded prewarm_next_stream:
   - HLS VOD streams with #EXT-X-KEY:METHOD=AES-128,URI="..." prefetch & cache the 16-byte .key
     alongside M3U8 + initial TS segments with 600s TTL and full SSRF public-IP validation.
   - Direct .mp4 streams prefetch Range: bytes=0-524287 (512 KB ftyp+moov header) into proxy cache
     for <250ms episode transitions (HEAD, bounded Range RAM hit, and instant-prefix + tail splice).
3. Zero-transcode FFmpeg -itsoffset <sec> stream-copy (-c copy) audio sync delay:
   - build_itsoffset_remux_args(src_url, *, audio_offset_ms=0, start_sec=0.0, headers=None)
     constructing dual-input -i <src> -itsoffset <sec> -i <src> -map 0:v? -map 1:a? -c copy
     (positive & negative offsets) with CREATE_NO_WINDOW.
   - LocalCinemaProxy.register_remux_stream(..., audio_offset_ms=...) end-to-end with real FFmpeg
     verifying actual MPEG-TS audio/video PTS shift.
4. Regression invariants: zero UI-thread socket.getaddrinfo, HLS ad-strip KEY/MAP inheritance,
   disguised-TS prefix stripping, HTTPAdapter pool >= 96, <150ms drain, 0 bare/broad excepts.
"""
from __future__ import annotations

import ast
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import re
import socket
import struct
import subprocess
import threading
import time
from types import SimpleNamespace
import urllib.error
import urllib.request

import pytest

from cozone.core import cinema_proxy, live_catalog, live_ffmpeg_bridge
from cozone.core.cinema_proxy import (
    LocalCinemaProxy,
    strip_disguised_ts_prefix,
)
from cozone.core.live_ffmpeg_bridge import (
    WIN_CREATE_NO_WINDOW,
    LiveFFmpegRemuxSession,
    build_itsoffset_remux_args,
    ffmpeg_creationflags,
    resolve_ffmpeg_exe,
    wait_pending_reapers,
)


def _make_ts_packets(count: int = 5, tag: bytes = b"E12") -> bytes:
    out = bytearray()
    for i in range(count):
        body = (tag + f"{i:02d}".encode("ascii") + bytes([(i * 19 + 7) % 256]) * 187)[:187]
        out.append(0x47)
        out.extend(body)
    return bytes(out)


def _make_synthetic_mp4_bytes(total_bytes: int) -> bytes:
    """Build deterministic ISO BMFF (ftyp + moov + mdat) payload of exact size *total_bytes*."""
    ftyp = struct.pack(">I4s", 24, b"ftyp") + b"isom\x00\x00\x02\x00isomiso2mp41"
    moov_body = b"MOOV_HDR_E12_" + bytes(range(256)) * 16
    moov = struct.pack(">I4s", 8 + len(moov_body), b"moov") + moov_body
    header = ftyp + moov
    mdat_total = max(16, total_bytes - len(header))
    mdat_payload_len = mdat_total - 8
    # Deterministic non-repeating pattern across 512KB boundary so splice corruption is immediately caught
    pattern = bytearray(mdat_payload_len)
    for pos in range(0, mdat_payload_len, 4096):
        chunk_idx = pos // 4096
        blk = (struct.pack(">I", chunk_idx) * 1024)[: min(4096, mdat_payload_len - pos)]
        pattern[pos : pos + len(blk)] = blk
    return header + struct.pack(">I4s", mdat_total, b"mdat") + bytes(pattern)


@contextmanager
def _serve_range_and_routes(
    routes: dict[str, tuple[int, dict[str, str], bytes]],
    *,
    delay_by_path: dict[str, float] | None = None,
    delay_enabled: threading.Event | None = None,
):
    hits: list[tuple[str, str, str | None]] = []
    hits_lock = threading.Lock()
    delays = delay_by_path or {}

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, _fmt, *_args):
            return

        def _serve(self, head_only: bool) -> None:
            rng = self.headers.get("Range")
            with hits_lock:
                hits.append(("HEAD" if head_only else "GET", self.path, rng))
            if self.path in delays and (delay_enabled is None or delay_enabled.is_set()):
                time.sleep(delays[self.path])
            entry = routes.get(self.path)
            if entry is None:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            status, hdrs, body = entry
            if status in (301, 302, 303, 307, 308):
                self.send_response(status)
                for k, v in hdrs.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if not head_only and body:
                    self.wfile.write(body)
                return

            total = len(body)
            if rng and rng.lower().startswith("bytes=") and status == 200 and total > 0:
                spec = rng[6:].split(",", 1)[0].strip()
                if "-" in spec:
                    s_part, e_part = (p.strip() for p in spec.split("-", 1))
                    if s_part:
                        start = int(s_part)
                        end = min(total - 1, int(e_part)) if e_part else (total - 1)
                    else:
                        suffix = int(e_part)
                        start = max(0, total - suffix)
                        end = total - 1
                    if start >= total or end < start:
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{total}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    sliced = body[start : end + 1]
                    self.send_response(206)
                    for k, v in hdrs.items():
                        self.send_header(k, v)
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
                    self.send_header("Content-Length", str(len(sliced)))
                    self.end_headers()
                    if not head_only:
                        self.wfile.write(sliced)
                    return

            self.send_response(status)
            for k, v in hdrs.items():
                self.send_header(k, v)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(total))
            self.end_headers()
            if not head_only and body:
                self.wfile.write(body)

        def do_HEAD(self):  # noqa: N802
            self._serve(head_only=True)

        def do_GET(self):  # noqa: N802
            self._serve(head_only=False)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.daemon_threads = True
    th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    th.start()
    try:
        yield SimpleNamespace(port=int(srv.server_address[1]), hits=hits, hits_lock=hits_lock)
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)


def _http_req(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    timeout: float = 5.0,
) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status), {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as exc:
        return int(exc.code), {k.lower(): v for k, v in exc.headers.items()}, exc.read()


def _wait_until(pred, *, timeout: float = 4.0) -> bool:
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        if pred():
            return True
        time.sleep(0.01)
    return bool(pred())


# ==============================================================================
# 1. 600s Prewarm & Pinned Cache TTL + Active-Episode LRU Protection
# ==============================================================================


def test_e12_prewarm_600s_ttl_survives_405s_episode_transition_and_active_lru(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An episode prewarmed at 85% of a 45m episode (~405s before transition) MUST NOT be evicted."""
    real_monotonic = time.monotonic
    clock_offset = [0.0]
    monkeypatch.setattr(cinema_proxy.time, "monotonic", lambda: real_monotonic() + clock_offset[0])

    aes_key = b"E12_AES128_KEY16"
    seg0 = _make_ts_packets(4, tag=b"S0")
    seg1 = _make_ts_packets(4, tag=b"S1")
    seg2 = _make_ts_packets(4, tag=b"S2")
    ep2_manifest = (
        "#EXTM3U\n"
        "#EXT-X-VERSION:3\n"
        "#EXT-X-TARGETDURATION:6\n"
        '#EXT-X-KEY:METHOD=AES-128,URI="ep2.key"\n'
        "#EXTINF:6.0,\nseg0.ts\n"
        "#EXTINF:6.0,\nseg1.ts\n"
        "#EXTINF:6.0,\nseg2.ts\n"
        "#EXT-X-ENDLIST\n"
    ).encode("utf-8")

    routes = {
        "/ep2.m3u8": (200, {"Content-Type": "application/vnd.apple.mpegurl"}, ep2_manifest),
        "/ep2.key": (200, {"Content-Type": "application/octet-stream"}, aes_key),
        "/seg0.ts": (200, {"Content-Type": "video/mp2t"}, seg0),
        "/seg1.ts": (200, {"Content-Type": "video/mp2t"}, seg1),
        "/seg2.ts": (200, {"Content-Type": "video/mp2t"}, seg2),
    }

    with _serve_range_and_routes(routes) as up:
        proxy = LocalCinemaProxy()
        try:
            origin_m3u8 = f"http://127.0.0.1:{up.port}/ep2.m3u8"
            origin_key = f"http://127.0.0.1:{up.port}/ep2.key"
            origin_s0 = f"http://127.0.0.1:{up.port}/seg0.ts"
            origin_s1 = f"http://127.0.0.1:{up.port}/seg1.ts"
            origin_s2 = f"http://127.0.0.1:{up.port}/seg2.ts"

            ep2_proxy_url = proxy.prewarm_next_stream(origin_m3u8, public_only=False)
            tok = proxy._extract_token(ep2_proxy_url)

            assert _wait_until(
                lambda: (
                    proxy._meta_cache.get(f"{tok}|{origin_m3u8}", ttl=600.0) is not None
                    and proxy._meta_cache.get(f"{tok}|{origin_key}", ttl=600.0) is not None
                    and proxy._seg_cache.get(f"{tok}|{origin_s0}", ttl=600.0) is not None
                    and proxy._seg_cache.get(f"{tok}|{origin_s1}", ttl=600.0) is not None
                    and proxy._seg_cache.get(f"{tok}|{origin_s2}", ttl=600.0) is not None
                ),
                timeout=5.0,
            ), "Prewarm did not populate manifest, AES-128 key, and head TS segments"

            # Simulate remaining 6.75 minutes (405s) of Episode 1 playing 30 more unpinned segments!
            for idx in range(30):
                proxy._seg_cache.put(
                    f"ep1_tok|http://127.0.0.1:{up.port}/ep1_tail_{idx}.ts",
                    _make_ts_packets(3, tag=b"E1"),
                    "video/mp2t",
                    pinned=False,
                )
            clock_offset[0] = 405.0

            with up.hits_lock:
                hits_before_transition = len(up.hits)
            stats_before = proxy.stats()

            # Episode 1 ends -> player switches to prewarmed Episode 2 (even WITHOUT calling pin_stream first!)
            st_m, _h_m, body_m = _http_req(ep2_proxy_url)
            assert st_m == 200
            rewritten = body_m.decode("utf-8")
            key_match = re.search(r'#EXT-X-KEY:METHOD=AES-128,URI="([^"]+)"', rewritten)
            assert key_match is not None
            seg_urls = [ln.strip() for ln in rewritten.splitlines() if ln.strip().startswith("http://127.0.0.1:")]
            assert len(seg_urls) == 3

            # Key and all 3 head segments MUST still hit RAM cache after 405s (even after is_prewarm flipped!)
            st_k, _h_k, body_k = _http_req(key_match.group(1))
            assert st_k == 200 and body_k == aes_key

            st_0, _h_0, body_0 = _http_req(seg_urls[0])
            st_1, _h_1, body_1 = _http_req(seg_urls[1])
            st_2, _h_2, body_2 = _http_req(seg_urls[2])
            assert (st_0, body_0) == (200, seg0)
            assert (st_1, body_1) == (200, seg1)
            assert (st_2, body_2) == (200, seg2)

            with up.hits_lock:
                assert len(up.hits) == hits_before_transition, (
                    f"Prewarmed Ep2 suffered upstream cache miss after 405s: {up.hits[hits_before_transition:]}"
                )
            stats_after = proxy.stats()
            assert stats_after["meta_hits"] >= stats_before["meta_hits"] + 2  # manifest + key
            assert stats_after["seg_hits"] >= stats_before["seg_hits"] + 3  # seg0..seg2

            # Advance clock past 600s TTL (605s) -> entries expire cleanly and revalidate upstream
            clock_offset[0] = 605.0
            st_m2, _h_m2, _b_m2 = _http_req(ep2_proxy_url)
            assert st_m2 == 200
            with up.hits_lock:
                assert any(p == "/ep2.m3u8" for _m, p, _r in up.hits[hits_before_transition:])
        finally:
            assert proxy.shutdown(timeout=1.5) is True


def test_e12_pinned_stream_uses_600s_ttl_while_unpinned_uses_120s_ttl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_monotonic = time.monotonic
    clock_offset = [0.0]
    monkeypatch.setattr(cinema_proxy.time, "monotonic", lambda: real_monotonic() + clock_offset[0])

    seg0 = _make_ts_packets(3, tag=b"PN")
    manifest = b"#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:6.0,\nseg0.ts\n#EXT-X-ENDLIST\n"
    routes = {
        "/pin.m3u8": (200, {"Content-Type": "application/vnd.apple.mpegurl"}, manifest),
        "/unpin.m3u8": (200, {"Content-Type": "application/vnd.apple.mpegurl"}, manifest),
        "/seg0.ts": (200, {"Content-Type": "video/mp2t"}, seg0),
    }

    with _serve_range_and_routes(routes) as up:
        proxy = LocalCinemaProxy()
        try:
            pin_url = proxy.register_stream(
                f"http://127.0.0.1:{up.port}/pin.m3u8", clear_seg_cache=False, public_only=False
            )
            unpin_url = proxy.register_stream(
                f"http://127.0.0.1:{up.port}/unpin.m3u8", clear_seg_cache=False, public_only=False
            )
            proxy.pin_stream(pin_url)

            # Prime both manifests and wait for seg0 prefetch
            assert _http_req(pin_url)[0] == 200
            assert _http_req(unpin_url)[0] == 200
            pin_tok = proxy._extract_token(pin_url)
            unpin_tok = proxy._extract_token(unpin_url)
            s0_origin = f"http://127.0.0.1:{up.port}/seg0.ts"
            assert _wait_until(
                lambda: (
                    proxy._seg_cache.get(f"{pin_tok}|{s0_origin}", ttl=600.0) is not None
                    and proxy._seg_cache.get(f"{unpin_tok}|{s0_origin}", ttl=600.0) is not None
                ),
                timeout=3.0,
            )

            # Advance clock to +135s (>120s ordinary TTL, <600s pinned TTL)
            clock_offset[0] = 135.0
            with up.hits_lock:
                snap1 = len(up.hits)

            # Pinned stream MUST still hit RAM at +135s and +405s
            assert _http_req(pin_url)[0] == 200
            clock_offset[0] = 405.0
            assert _http_req(pin_url)[0] == 200
            with up.hits_lock:
                assert len(up.hits) == snap1, "Pinned stream unexpectedly re-fetched manifest before 600s"

            # Unpinned ordinary stream MUST have expired after 120s and re-fetch upstream
            assert _http_req(unpin_url)[0] == 200
            with up.hits_lock:
                assert any(p == "/unpin.m3u8" for _m, p, _r in up.hits[snap1:])
        finally:
            assert proxy.shutdown(timeout=1.5) is True


# ==============================================================================
# 2A. HLS AES-128 Key Prefetch (Master->Child, Ad-Strip, Live/no-store, SSRF)
# ==============================================================================


def test_e12_prewarm_hls_aes128_key_master_to_child_skips_stripped_ad_key() -> None:
    main_key = b"MAIN_AES128_KY16"
    ad_key = b"AD_NEVER_FETCH16"
    seg_body = _make_ts_packets(3, tag=b"MV")
    master_pl = (
        "#EXTM3U\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=2400000,RESOLUTION=1280x720\n"
        "vod/720p.m3u8\n"
    ).encode("utf-8")
    child_pl = (
        "#EXTM3U\n"
        "#EXT-X-VERSION:3\n"
        "#EXT-X-TARGETDURATION:6\n"
        '#EXT-X-KEY:METHOD=AES-128,URI="main.key"\n'
        "#EXTINF:6.0,\ns0.ts\n"
        "#EXTINF:6.0,\ns1.ts\n"
        "#EXTINF:6.0,\ns2.ts\n"
        "#EXTINF:6.0,\ns3.ts\n"
        "#EXT-X-DISCONTINUITY\n"
        '#EXT-X-KEY:METHOD=AES-128,URI="/adjump/ad.key"\n'
        "#EXTINF:5.0,\n/adjump/ad0.ts\n"
        "#EXT-X-DISCONTINUITY\n"
        "#EXTINF:6.0,\ns4.ts\n"
        "#EXT-X-ENDLIST\n"
    ).encode("utf-8")

    routes = {
        "/master.m3u8": (200, {"Content-Type": "application/vnd.apple.mpegurl"}, master_pl),
        "/vod/720p.m3u8": (200, {"Content-Type": "application/vnd.apple.mpegurl"}, child_pl),
        "/vod/main.key": (200, {"Content-Type": "application/octet-stream"}, main_key),
        "/adjump/ad.key": (200, {"Content-Type": "application/octet-stream"}, ad_key),
        "/vod/s0.ts": (200, {"Content-Type": "video/mp2t"}, seg_body),
        "/vod/s1.ts": (200, {"Content-Type": "video/mp2t"}, seg_body),
        "/vod/s2.ts": (200, {"Content-Type": "video/mp2t"}, seg_body),
        "/vod/s3.ts": (200, {"Content-Type": "video/mp2t"}, seg_body),
        "/vod/s4.ts": (200, {"Content-Type": "video/mp2t"}, seg_body),
    }

    with _serve_range_and_routes(routes) as up:
        proxy = LocalCinemaProxy()
        try:
            master_proxy_url = proxy.prewarm_next_stream(
                f"http://127.0.0.1:{up.port}/master.m3u8", filter_ads=True, public_only=False
            )
            assert _wait_until(
                lambda: all(
                    any(p == want for _m, p, _r in up.hits)
                    for want in ("/vod/s0.ts", "/vod/s1.ts", "/vod/s2.ts", "/vod/main.key")
                ),
                timeout=4.0,
            )

            # Ad-owned key MUST NEVER be prefetched
            with up.hits_lock:
                assert not any(p == "/adjump/ad.key" for _m, p, _r in up.hits)
                hits_after_prewarm = len(up.hits)

            # Fetching master -> child -> main.key hits RAM with ZERO upstream requests
            st_m, _hm, body_m = _http_req(master_proxy_url)
            assert st_m == 200
            child_proxy_url = next(
                ln.strip() for ln in body_m.decode("utf-8").splitlines() if ln.strip().startswith("http://127.0.0.1:")
            )
            st_c, _hc, body_c = _http_req(child_proxy_url)
            assert st_c == 200
            child_txt = body_c.decode("utf-8")
            assert "ad.key" not in child_txt and "ad0.ts" not in child_txt
            k_match = re.search(r'#EXT-X-KEY:METHOD=AES-128,URI="([^"]+)"', child_txt)
            assert k_match is not None
            st_k, _hk, body_k = _http_req(k_match.group(1))
            assert st_k == 200 and body_k == main_key

            with up.hits_lock:
                assert len(up.hits) == hits_after_prewarm
        finally:
            assert proxy.shutdown(timeout=1.5) is True


def test_e12_prewarm_hls_aes128_key_skips_live_and_no_store_keys() -> None:
    live_key = b"LIVE_KEY_16BYTES"
    nostore_key = b"NOSTORE_KEY_16BY"
    seg_body = _make_ts_packets(2, tag=b"LV")
    live_pl = (
        "#EXTM3U\n"
        "#EXT-X-TARGETDURATION:4\n"
        "#EXT-X-MEDIA-SEQUENCE:10\n"
        '#EXT-X-KEY:METHOD=AES-128,URI="live.key"\n'
        "#EXTINF:4.0,\nl0.ts\n"
        "#EXTINF:4.0,\nl1.ts\n"
    ).encode("utf-8")
    vod_nostore_pl = (
        "#EXTM3U\n"
        "#EXT-X-TARGETDURATION:6\n"
        '#EXT-X-KEY:METHOD=AES-128,URI="nostore.key"\n'
        "#EXTINF:6.0,\nv0.ts\n"
        "#EXT-X-ENDLIST\n"
    ).encode("utf-8")

    routes = {
        "/live.m3u8": (200, {"Content-Type": "application/vnd.apple.mpegurl"}, live_pl),
        "/live.key": (200, {"Content-Type": "application/octet-stream"}, live_key),
        "/l0.ts": (200, {"Content-Type": "video/mp2t"}, seg_body),
        "/l1.ts": (200, {"Content-Type": "video/mp2t"}, seg_body),
        "/vod_ns.m3u8": (200, {"Content-Type": "application/vnd.apple.mpegurl"}, vod_nostore_pl),
        "/nostore.key": (200, {"Content-Type": "application/octet-stream", "Cache-Control": "no-store"}, nostore_key),
        "/v0.ts": (200, {"Content-Type": "video/mp2t"}, seg_body),
    }

    with _serve_range_and_routes(routes) as up:
        proxy = LocalCinemaProxy()
        try:
            live_p = proxy.prewarm_next_stream(f"http://127.0.0.1:{up.port}/live.m3u8", public_only=False)
            live_tok = proxy._extract_token(live_p)
            assert _wait_until(lambda: any(p == "/l1.ts" for _m, p, _r in up.hits), timeout=3.0)
            assert proxy._meta_cache.get(f"{live_tok}|http://127.0.0.1:{up.port}/live.key", ttl=600.0) is None
            with up.hits_lock:
                assert not any(p == "/live.key" for _m, p, _r in up.hits)

            ns_p = proxy.prewarm_next_stream(f"http://127.0.0.1:{up.port}/vod_ns.m3u8", public_only=False)
            ns_tok = proxy._extract_token(ns_p)
            assert _wait_until(lambda: any(p == "/v0.ts" for _m, p, _r in up.hits), timeout=3.0)
            assert proxy._meta_cache.get(f"{ns_tok}|http://127.0.0.1:{up.port}/nostore.key", ttl=600.0) is None
        finally:
            assert proxy.shutdown(timeout=1.5) is True


def test_e12_prewarm_hls_aes128_key_enforces_full_ssrf_public_ip_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_key = b"INTERNAL_SECRET!"
    valid_key = b"PUBLIC_VALID_K16"
    seg_body = _make_ts_packets(3, tag=b"PK")

    with _serve_range_and_routes({"/secret.key": (200, {}, secret_key)}) as secret_srv:
        pub_routes = {
            "/literal_ssrf.m3u8": (
                200,
                {"Content-Type": "application/vnd.apple.mpegurl"},
                (
                    "#EXTM3U\n#EXT-X-TARGETDURATION:6\n"
                    f'#EXT-X-KEY:METHOD=AES-128,URI="http://127.0.0.1:{secret_srv.port}/secret.key"\n'
                    "#EXTINF:6.0,\nseg0.ts\n#EXT-X-ENDLIST\n"
                ).encode("utf-8"),
            ),
            "/redir_ssrf.m3u8": (
                200,
                {"Content-Type": "application/vnd.apple.mpegurl"},
                (
                    "#EXTM3U\n#EXT-X-TARGETDURATION:6\n"
                    '#EXT-X-KEY:METHOD=AES-128,URI="/redir.key"\n'
                    "#EXTINF:6.0,\nseg0.ts\n#EXT-X-ENDLIST\n"
                ).encode("utf-8"),
            ),
            "/redir.key": (
                302,
                {"Location": f"http://rebound.internal.test:{secret_srv.port}/secret.key"},
                b"",
            ),
            "/ok_public.m3u8": (
                200,
                {"Content-Type": "application/vnd.apple.mpegurl"},
                (
                    "#EXTM3U\n#EXT-X-TARGETDURATION:6\n"
                    '#EXT-X-KEY:METHOD=AES-128,URI="/valid.key"\n'
                    "#EXTINF:6.0,\nseg0.ts\n#EXT-X-ENDLIST\n"
                ).encode("utf-8"),
            ),
            "/valid.key": (200, {"Content-Type": "application/octet-stream"}, valid_key),
            "/seg0.ts": (200, {"Content-Type": "video/mp2t"}, seg_body),
        }

        with _serve_range_and_routes(pub_routes) as pub_srv:
            def _fixture_resolve(host: str, port: int, **_kw):
                if host == "cdn.public.test":
                    return ((socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, ("127.0.0.1", port)),)
                raise live_catalog.PublicHTTPURLError(f"private host rejected: {host}")

            monkeypatch.setattr(live_catalog, "resolve_public_addresses", _fixture_resolve)

            proxy = LocalCinemaProxy()
            try:
                # Case A: Direct literal private IP in #EXT-X-KEY URI -> rejected (403), 0 secret hits
                u_lit = proxy.prewarm_next_stream(
                    f"http://cdn.public.test:{pub_srv.port}/literal_ssrf.m3u8", public_only=True
                )
                assert _wait_until(
                    lambda: proxy.stream_health_hint(u_lit)["manifest_http_status"] == 403, timeout=3.0
                )
                assert secret_srv.hits == []

                # Case B: Key URI passes initial check, then 302-redirects to private host -> blocked!
                u_red = proxy.prewarm_next_stream(
                    f"http://cdn.public.test:{pub_srv.port}/redir_ssrf.m3u8", public_only=True
                )
                tok_red = proxy._extract_token(u_red)
                assert _wait_until(
                    lambda: any(p == "/redir.key" for _m, p, _r in pub_srv.hits)
                    and any(p == "/seg0.ts" for _m, p, _r in pub_srv.hits),
                    timeout=3.0,
                )
                assert secret_srv.hits == []
                assert (
                    proxy._meta_cache.get(f"{tok_red}|http://cdn.public.test:{pub_srv.port}/redir.key", ttl=600.0)
                    is None
                )

                # Case C: Valid public AES-128 key -> validated, prefetched, cached with 600s TTL!
                u_ok = proxy.prewarm_next_stream(
                    f"http://cdn.public.test:{pub_srv.port}/ok_public.m3u8", public_only=True
                )
                tok_ok = proxy._extract_token(u_ok)
                key_origin = f"http://cdn.public.test:{pub_srv.port}/valid.key"
                assert _wait_until(
                    lambda: proxy._meta_cache.get(f"{tok_ok}|{key_origin}", ttl=600.0) is not None,
                    timeout=3.0,
                )
                cached_key, cached_ct = proxy._meta_cache.get(f"{tok_ok}|{key_origin}", ttl=600.0)
                assert cached_key == valid_key and cached_ct == "application/octet-stream"

                # Serving signed key URL uses RAM cache (0 additional upstream /valid.key requests)
                with pub_srv.hits_lock:
                    valid_key_hits_before = sum(1 for _m, p, _r in pub_srv.hits if p == "/valid.key")
                signed_k = proxy._seg_proxy_url(tok_ok, key_origin, is_key=True, is_playlist=False)
                st_k, _hk, body_k = _http_req(signed_k)
                assert st_k == 200 and body_k == valid_key
                with pub_srv.hits_lock:
                    valid_key_hits_after = sum(1 for _m, p, _r in pub_srv.hits if p == "/valid.key")
                assert valid_key_hits_after == valid_key_hits_before
            finally:
                assert proxy.shutdown(timeout=1.5) is True


# ==============================================================================
# 2B. Direct .mp4 Range: bytes=0-524287 (512 KB Header) Prefetch & <250ms Start
# ==============================================================================


def test_e12_prewarm_direct_mp4_512kb_header_fast_start_600s_ttl_and_tail_splice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_monotonic = time.monotonic
    clock_offset = [0.0]
    monkeypatch.setattr(cinema_proxy.time, "monotonic", lambda: real_monotonic() + clock_offset[0])

    total_len = 1_572_864  # 1.5 MiB (> 512 KiB)
    mp4_bytes = _make_synthetic_mp4_bytes(total_len)
    slow_upstream = threading.Event()

    routes = {
        "/ep2.mp4": (200, {"Content-Type": "video/mp4"}, mp4_bytes),
    }
    with _serve_range_and_routes(routes, delay_by_path={"/ep2.mp4": 0.35}, delay_enabled=slow_upstream) as up:
        proxy = LocalCinemaProxy()
        try:
            origin_mp4 = f"http://127.0.0.1:{up.port}/ep2.mp4"
            proxy_url = proxy.prewarm_next_stream(origin_mp4, public_only=False)
            tok = proxy._extract_token(proxy_url)
            ckey = f"{tok}|{origin_mp4}"

            assert _wait_until(lambda: proxy._seg_cache.get(ckey, ttl=600.0) is not None, timeout=4.0)
            cached_hdr, cached_ct = proxy._seg_cache.get(ckey, ttl=600.0)
            assert len(cached_hdr) == 524_288
            assert cached_hdr == mp4_bytes[:524_288]
            assert cached_ct == "video/mp4"

            # Verify upstream received exact Range: bytes=0-524287 during prewarm!
            with up.hits_lock:
                assert len(up.hits) == 1
                assert up.hits[0] == ("GET", "/ep2.mp4", "bytes=0-524287")

            # Simulate 6.75 minutes (405s) elapsed + active episode filling LRU + slow 350ms CDN!
            for idx in range(25):
                proxy._seg_cache.put(
                    f"ep1_tok|http://127.0.0.1:{up.port}/ep1_{idx}.ts",
                    _make_ts_packets(2, tag=b"E1"),
                    "video/mp2t",
                    pinned=False,
                )
            clock_offset[0] = 405.0
            slow_upstream.set()

            # 1) HEAD served straight from cache metadata (<50ms, 0 new upstream hits)
            t0 = time.perf_counter()
            st_head, h_head, b_head = _http_req(proxy_url, method="HEAD")
            head_ms = (time.perf_counter() - t0) * 1000.0
            assert st_head == 200 and b_head == b""
            assert int(h_head["content-length"]) == total_len
            assert h_head.get("accept-ranges") == "bytes"
            assert head_ms < 250.0
            with up.hits_lock:
                assert len(up.hits) == 1

            # 2) Bounded Range inside 512 KB -> 100% RAM HIT (<50ms, 0 new upstream hits)
            t0 = time.perf_counter()
            st_r1, h_r1, b_r1 = _http_req(proxy_url, headers={"Range": "bytes=0-524287"})
            r1_ms = (time.perf_counter() - t0) * 1000.0
            assert st_r1 == 206
            assert b_r1 == mp4_bytes[:524_288]
            assert h_r1["content-range"] == f"bytes 0-524287/{total_len}"
            assert r1_ms < 250.0, f"Cached MP4 header took {r1_ms:.1f}ms (budget <250ms)"

            st_r2, h_r2, b_r2 = _http_req(proxy_url, headers={"Range": "bytes=1024-65535"})
            assert st_r2 == 206 and b_r2 == mp4_bytes[1024:65536]
            assert h_r2["content-range"] == f"bytes 1024-65535/{total_len}"
            with up.hits_lock:
                assert len(up.hits) == 1, "Bounded Range inside 512KB header must not hit upstream"

            # 3) Open-ended Range: bytes=0- (FFmpeg/QMediaPlayer startup):
            #    first 512 KB MUST arrive in <250ms even while upstream sleeps 350ms,
            #    and spliced tail produces exact byte-for-byte 1.5 MiB MP4!
            req_open = urllib.request.Request(proxy_url, headers={"Range": "bytes=0-"})
            t_start = time.perf_counter()
            with urllib.request.urlopen(req_open, timeout=5.0) as resp_open:
                assert resp_open.status == 206
                assert resp_open.headers["Content-Range"] == f"bytes 0-{total_len - 1}/{total_len}"
                assert int(resp_open.headers["Content-Length"]) == total_len
                first_512k = bytearray()
                while len(first_512k) < 524_288:
                    chunk = resp_open.read(524_288 - len(first_512k))
                    assert chunk
                    first_512k.extend(chunk)
                first_512k_ms = (time.perf_counter() - t_start) * 1000.0
                tail = resp_open.read()
            assert first_512k_ms < 250.0, (
                f"Direct MP4 instant start took {first_512k_ms:.1f}ms (budget <250ms)"
            )
            assert bytes(first_512k) + tail == mp4_bytes
            with up.hits_lock:
                assert up.hits[-1] == ("GET", "/ep2.mp4", f"bytes=524288-{total_len - 1}")

            # 4) Full GET without Range header also starts in <250ms and splices byte-identically
            t_full = time.perf_counter()
            with urllib.request.urlopen(proxy_url, timeout=5.0) as resp_full:
                assert resp_full.status == 200
                assert int(resp_full.headers["Content-Length"]) == total_len
                hdr_chunk = resp_full.read(65536)
                ttfb_ms = (time.perf_counter() - t_full) * 1000.0
                rest = resp_full.read()
            assert ttfb_ms < 250.0
            assert hdr_chunk + rest == mp4_bytes

            # 5) Seek past 512 KB seamlessly proxies upstream Range request
            st_seek, h_seek, b_seek = _http_req(proxy_url, headers={"Range": "bytes=1000000-1065535"})
            assert st_seek == 206 and b_seek == mp4_bytes[1_000_000:1_065_536]
            assert h_seek["content-range"] == f"bytes 1000000-1065535/{total_len}"
        finally:
            assert proxy.shutdown(timeout=1.5) is True


def test_e12_prewarm_direct_mp4_small_complete_and_ssrf_blocked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    small_mp4 = _make_synthetic_mp4_bytes(131_072)  # 128 KiB (< 512 KiB)
    with _serve_range_and_routes({"/small.mp4": (200, {"Content-Type": "video/mp4"}, small_mp4)}) as up:
        proxy = LocalCinemaProxy()
        try:
            origin = f"http://127.0.0.1:{up.port}/small.mp4"
            purl = proxy.prewarm_next_stream(origin, public_only=False)
            tok = proxy._extract_token(purl)
            assert _wait_until(lambda: proxy._seg_cache.get(f"{tok}|{origin}", ttl=600.0) is not None, timeout=3.0)
            with up.hits_lock:
                assert len(up.hits) == 1

            # Full GET, open Range, and suffix Range all served 100% from RAM with 0 upstream hits
            assert _http_req(purl)[2] == small_mp4
            st_suf, h_suf, b_suf = _http_req(purl, headers={"Range": "bytes=-4096"})
            assert st_suf == 206 and b_suf == small_mp4[-4096:]
            assert h_suf["content-range"] == f"bytes {len(small_mp4) - 4096}-{len(small_mp4) - 1}/{len(small_mp4)}"
            with up.hits_lock:
                assert len(up.hits) == 1

            # SSRF guard on public_only=True direct MP4 prewarm (private DNS rejected)
            monkeypatch.setattr(
                live_catalog,
                "resolve_public_addresses",
                lambda host, _port, **_kw: (_ for _ in ()).throw(live_catalog.PublicHTTPURLError("private")),
            )
            bad_mp4 = proxy.prewarm_next_stream("http://private-mp4.internal.test:8080/secret.mp4", public_only=True)
            assert _wait_until(
                lambda: proxy.stream_health_hint(bad_mp4)["manifest_http_status"] == 403, timeout=3.0
            )
            bad_tok = proxy._extract_token(bad_mp4)
            assert proxy._seg_cache.get(f"{bad_tok}|http://private-mp4.internal.test:8080/secret.mp4", ttl=600.0) is None
        finally:
            assert proxy.shutdown(timeout=1.5) is True


# ==============================================================================
# 3. Zero-Transcode FFmpeg -itsoffset Audio Sync (Unit + Real FFmpeg End-to-End)
# ==============================================================================


def test_e12_build_itsoffset_remux_args_positive_negative_zero_seek_and_headers() -> None:
    http_src = "http://127.0.0.1:19000/stream/tok/media.mp4"

    # Positive offset (+500ms) -> dual-input with -itsoffset 0.500 and -c copy (zero transcode)
    pos_args = build_itsoffset_remux_args(
        http_src,
        audio_offset_ms=500,
        start_sec=42.5,
        headers={"Referer": "https://cdn.example.com/", "User-Agent": "TestUA", "Injected": "a\r\nb"},
    )
    assert pos_args.count("-i") == 2
    assert pos_args.count(http_src) == 2
    assert pos_args.count("-ss") == 2 and pos_args.count("42.500") == 2
    assert pos_args.count("-headers") == 2
    hdr_val = pos_args[pos_args.index("-headers") + 1]
    assert "Referer: https://cdn.example.com/" in hdr_val
    assert "User-Agent: TestUA" in hdr_val
    assert "Injected" not in hdr_val
    its_idx = pos_args.index("-itsoffset")
    first_i = pos_args.index("-i")
    second_i = pos_args.index("-i", first_i + 1)
    assert first_i < its_idx < second_i
    assert pos_args[its_idx + 1] == "0.500"
    assert "-map" in pos_args and "0:v?" in pos_args and "1:a?" in pos_args
    c_idx = pos_args.index("-c")
    assert pos_args[c_idx + 1] == "copy"
    assert "aac" not in pos_args  # strictly zero-transcode!
    assert pos_args[-3:] == ["-f", "mpegts", "pipe:1"]

    # Negative offset (-750ms) -> dual-input with -itsoffset -0.750 and -c copy
    neg_args = build_itsoffset_remux_args(http_src, audio_offset_ms=-750)
    assert neg_args.count("-i") == 2
    n_its = neg_args.index("-itsoffset")
    assert neg_args[n_its + 1] == "-0.750"
    assert neg_args[neg_args.index("-c") + 1] == "copy"
    assert "-ss" not in neg_args

    # Zero offset -> single-input zero-transcode stream copy (no -itsoffset)
    zero_args = build_itsoffset_remux_args(http_src, audio_offset_ms=0)
    assert zero_args.count("-i") == 1
    assert "-itsoffset" not in zero_args
    assert "0:v?" in zero_args and "0:a?" in zero_args
    assert zero_args[zero_args.index("-c") + 1] == "copy"

    # Local file path omits HTTP-only flags (-reconnect, -rw_timeout) and clamps extreme offset
    local_args = build_itsoffset_remux_args("C:/videos/sample.mp4", audio_offset_ms=999_999)
    assert "-reconnect" not in local_args and "-rw_timeout" not in local_args
    assert local_args[local_args.index("-itsoffset") + 1] == "30.000"

    # Rejects control characters / empty URL
    with pytest.raises(ValueError):
        build_itsoffset_remux_args("http://example.com/a.mp4\r\nX-Evil: 1", audio_offset_ms=200)
    with pytest.raises(ValueError):
        build_itsoffset_remux_args("", audio_offset_ms=200)


@pytest.fixture(scope="module")
def e12_real_av_mp4(tmp_path_factory: pytest.TempPathFactory) -> tuple[str, Path]:
    exe = resolve_ffmpeg_exe()
    assert exe and Path(exe).is_file(), "Bundled FFmpeg executable required for E12 itsoffset verification"
    td = tmp_path_factory.mktemp("e12_itsoffset_fixture")
    src_mp4 = td / "av_sync_src.mp4"
    cmd = [
        exe,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        "testsrc=size=160x90:rate=15",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:sample_rate=44100",
        "-t",
        "3.0",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-g",
        "15",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "96k",
        "-movflags",
        "+faststart",
        str(src_mp4),
    ]
    res = subprocess.run(cmd, capture_output=True, timeout=30, creationflags=ffmpeg_creationflags())
    assert res.returncode == 0 and src_mp4.is_file() and src_mp4.stat().st_size > 16384
    return exe, src_mp4


def _first_stream_pts_ticks(exe: str, ts_path: Path) -> tuple[int, int]:
    """Return (first_video_pts_90khz, first_audio_pts_90khz) via FFmpeg zero-decode framecrc."""
    res = subprocess.run(
        [exe, "-nostdin", "-hide_banner", "-loglevel", "error", "-i", str(ts_path), "-c", "copy", "-f", "framecrc", "-"],
        capture_output=True,
        text=True,
        timeout=15,
        creationflags=ffmpeg_creationflags(),
    )
    assert res.returncode == 0, res.stderr
    v_pts = None
    a_pts = None
    for ln in res.stdout.splitlines():
        if not ln or ln.startswith("#"):
            continue
        cols = [c.strip() for c in ln.split(",")]
        if len(cols) < 3:
            continue
        if cols[0] == "0" and v_pts is None:
            v_pts = int(cols[2])
        elif cols[0] == "1" and a_pts is None:
            a_pts = int(cols[2])
        if v_pts is not None and a_pts is not None:
            break
    assert v_pts is not None and a_pts is not None, f"Missing v/a streams in framecrc:\n{res.stdout[:400]}"
    return v_pts, a_pts


def test_e12_register_remux_stream_itsoffset_end_to_end_real_ffmpeg_pos_and_neg(
    e12_real_av_mp4: tuple[str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exe, src_mp4 = e12_real_av_mp4
    mp4_bytes = src_mp4.read_bytes()

    spawned_sessions: list[LiveFFmpegRemuxSession] = []
    orig_cls = live_ffmpeg_bridge.LiveFFmpegRemuxSession

    class _SpyRemuxSession(orig_cls):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            spawned_sessions.append(self)

    monkeypatch.setattr(live_ffmpeg_bridge, "LiveFFmpegRemuxSession", _SpyRemuxSession)

    with _serve_range_and_routes({"/episode.mp4": (200, {"Content-Type": "video/mp4"}, mp4_bytes)}) as up:
        proxy = LocalCinemaProxy()
        try:
            # 1) Positive +500ms audio delay via LocalCinemaProxy.register_remux_stream
            remux_pos = proxy.register_remux_stream(
                f"http://127.0.0.1:{up.port}/episode.mp4",
                public_only=False,
                audio_offset_ms=500,
            )
            st_p, hdr_p, ts_pos = _http_req(remux_pos, timeout=15.0)
            assert st_p == 200
            assert hdr_p.get("content-type") == "video/mp2t"
            assert len(ts_pos) > 16384 and ts_pos[0] == 0x47 and ts_pos[188] == 0x47

            pos_path = tmp_path / "remux_pos500.ts"
            pos_path.write_bytes(ts_pos)
            v_pts_pos, a_pts_pos = _first_stream_pts_ticks(exe, pos_path)
            delta_pos_sec = (a_pts_pos - v_pts_pos) / 90000.0
            assert 0.40 <= delta_pos_sec <= 0.60, f"Expected +0.50s audio delay, got {delta_pos_sec:+.3f}s"

            # 2) Negative -500ms audio advance via LocalCinemaProxy.register_remux_stream
            remux_neg = proxy.register_remux_stream(
                f"http://127.0.0.1:{up.port}/episode.mp4",
                public_only=False,
                audio_offset_ms=-500,
            )
            st_n, _hdr_n, ts_neg = _http_req(remux_neg, timeout=15.0)
            assert st_n == 200
            assert len(ts_neg) > 16384 and ts_neg[0] == 0x47 and ts_neg[188] == 0x47

            neg_path = tmp_path / "remux_neg500.ts"
            neg_path.write_bytes(ts_neg)
            v_pts_neg, a_pts_neg = _first_stream_pts_ticks(exe, neg_path)
            delta_neg_sec = (a_pts_neg - v_pts_neg) / 90000.0
            assert -0.60 <= delta_neg_sec <= -0.40, f"Expected -0.50s audio advance, got {delta_neg_sec:+.3f}s"

            # Verify zero-transcode args + CREATE_NO_WINDOW on spawned FFmpeg sessions
            assert len(spawned_sessions) == 2
            for sess, expected_off in zip(spawned_sessions, ("0.500", "-0.500")):
                assert "-itsoffset" in sess.cmd
                assert sess.cmd[sess.cmd.index("-itsoffset") + 1] == expected_off
                assert sess.cmd[sess.cmd.index("-c") + 1] == "copy"
                assert "aac" not in sess.cmd
                if os.name == "nt":
                    assert (sess.creationflags_used & WIN_CREATE_NO_WINDOW) == WIN_CREATE_NO_WINDOW
        finally:
            t0 = time.perf_counter()
            assert proxy.shutdown(timeout=1.5) is True
            assert (time.perf_counter() - t0) * 1000.0 < 150.0
            assert proxy.active_worker_count() == 0
            assert wait_pending_reapers(timeout=3.0) is True


def test_e12_register_remux_stream_with_audio_offset_never_calls_ui_dns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _forbid_dns(*args, **kwargs):
        raise AssertionError(f"UI-thread DNS forbidden: {args!r} {kwargs!r}")

    monkeypatch.setattr(socket, "getaddrinfo", _forbid_dns)
    monkeypatch.setattr(live_catalog.socket, "getaddrinfo", _forbid_dns)
    monkeypatch.setattr(socket, "getfqdn", _forbid_dns)

    proxy = LocalCinemaProxy()
    try:
        u = proxy.register_remux_stream(
            "https://cdn.example.com/ep.mp4",
            public_only=True,
            audio_offset_ms=-350,
            start_sec=12.0,
        )
        assert u.startswith("http://127.0.0.1:") and "/remux/" in u
        reg = proxy._get_stream(proxy._extract_token(u))
        assert reg is not None and reg.audio_offset_ms == -350 and reg.start_sec == pytest.approx(12.0)

        # Literal private IP still rejected syntactically without DNS
        with pytest.raises(live_catalog.PublicHTTPURLError):
            proxy.register_remux_stream("http://127.0.0.1/private.mp4", public_only=True, audio_offset_ms=250)
    finally:
        assert proxy.shutdown(timeout=1.5) is True


# ==============================================================================
# 4. Invariants Check (Pool=96, Disguised TS, <150ms Drain, 0 Broad Excepts)
# ==============================================================================


def test_e12_invariants_zero_broad_excepts_pool96_ts_strip_and_fast_drain() -> None:
    # AST invariant: 0 bare except: and 0 broad `except Exception` in cozone/core/cinema_proxy.py
    tree = ast.parse(Path(cinema_proxy.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not isinstance(node, ast.ExceptHandler):
            continue
        assert node.type is not None, f"Bare except at line {node.lineno}"
        names = (
            [ast.unparse(e) for e in node.type.elts]
            if isinstance(node.type, ast.Tuple)
            else [ast.unparse(node.type)]
        )
        assert "Exception" not in names, f"Broad except Exception at line {node.lineno}"

    # AST invariant: 0 bare except: or silent `except Exception: pass` in build_itsoffset_remux_args
    bridge_tree = ast.parse(Path(live_ffmpeg_bridge.__file__).read_text(encoding="utf-8"))
    fn_node = next(
        n for n in bridge_tree.body if isinstance(n, ast.FunctionDef) and n.name == "build_itsoffset_remux_args"
    )
    for node in ast.walk(fn_node):
        if isinstance(node, ast.ExceptHandler):
            assert node.type is not None
            names = (
                [ast.unparse(e) for e in node.type.elts]
                if isinstance(node.type, ast.Tuple)
                else [ast.unparse(node.type)]
            )
            assert "Exception" not in names

    # Pool size >= 96, disguised TS stripping, and <150ms drain
    proxy = LocalCinemaProxy()
    try:
        sess = proxy._get_http_session(None, public_only=True)
        for scheme in ("http://", "https://"):
            adapter = sess.get_adapter(f"{scheme}example.com/")
            assert adapter._pool_connections >= 96
            assert adapter._pool_maxsize >= 96
        ts_pkt = _make_ts_packets(4, tag=b"DG")
        assert strip_disguised_ts_prefix(b"\x89PNG\r\n\x1a\n" + b"\x00" * 128 + ts_pkt) == ts_pkt
        proxy.start()
        t0 = time.perf_counter()
        assert proxy.shutdown(timeout=1.0) is True
        assert (time.perf_counter() - t0) * 1000.0 < 150.0
        assert proxy.active_worker_count() == 0
    finally:
        proxy.shutdown(timeout=1.0)
