"""COZONE Studio v1.3.0 S11 offline verification suite:
1. Disguised-image TS prefix stripping (`strip_disguised_ts_prefix`) for PNG/GIF/BMP/JPEG/padding
   within first 4096 bytes while leaving normal TS, fMP4 (`ftyp`/`moof`/`styp`), ID3/AAC, and
   AES-128 ciphertext untouched, both unit-level and end-to-end through `LocalCinemaProxy`.
2. Hardened AES-128 key rotation across `#EXT-X-DISCONTINUITY` boundaries (multi-key VOD,
   ad-strip + key switch + `METHOD=NONE` preservation + implicit-IV calculation, live same-URI rotation).
3. Zero bare `except:` and zero silent `except Exception: pass` blocks in `cozone/core/cinema_proxy.py`.
4. Deterministic `<150ms` session/socket teardown on stream switch and `LocalCinemaProxy.shutdown()`.
5. All 54 pre-configured cinema sources intact + fast-failure demotion on malformed HTML/JSON/XML.
"""
from __future__ import annotations

import ast
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import re
import socket
import struct
import threading
import time
import urllib.error
import urllib.request

import pytest

from cozone.core import cinema_providers, cinema_proxy, cinema_sources
from cozone.core.cinema_models import CinemaSource
from cozone.core.cinema_providers import (
    MalformedUpstreamError,
    _save_disk_source_health,
    fetch_cinema_catalog,
    get_source_health,
    partition_search_waves,
    rank_sources_by_health,
    record_source_health,
    reset_source_health,
    validate_maccms_json_payload,
)
from cozone.core.cinema_proxy import (
    LocalCinemaProxy,
    rewrite_m3u8_manifest,
    strip_disguised_ts_prefix,
)
from cozone.core.cinema_sources import (
    default_cinema_sources,
    is_health_entry_demoted,
    load_cached_source_latencies,
    parse_imported_vod_json,
)


def _make_ts_packets(count: int = 6, tag: bytes = b"TS") -> bytes:
    out = bytearray()
    for i in range(count):
        body = (tag + f"{i:02d}".encode("ascii") + bytes([(i * 17 + 3) % 256]) * 187)[:187]
        out.append(0x47)
        out.extend(body)
    return bytes(out)


def _embed_triple_sync_trap(prefix: bytes, total_len: int = 1024) -> bytes:
    """Build a valid non-TS container payload that purposefully embeds 0x47 at +188/+376 inside body."""
    buf = bytearray(prefix)
    if len(buf) < total_len:
        buf.extend(b"\x11" * (total_len - len(buf)))
    trap_off = max(len(prefix) + 8, 40)
    buf[trap_off] = 0x47
    buf[trap_off + 188] = 0x47
    buf[trap_off + 376] = 0x47
    return bytes(buf)


def _start_http_server(handler_cls: type[BaseHTTPRequestHandler]) -> tuple[ThreadingHTTPServer, int, threading.Thread]:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    srv.daemon_threads = True
    port = int(srv.server_address[1])
    th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    th.start()
    return srv, port, th


def _stop_http_server(srv: ThreadingHTTPServer, th: threading.Thread) -> None:
    srv.shutdown()
    srv.server_close()
    th.join(timeout=2.0)


# ==============================================================================
# 1. Disguised-Image TS Prefix Stripping (Unit + Proxy End-to-End)
# ==============================================================================


@pytest.mark.parametrize(
    ("label", "fake_prefix"),
    [
        ("png_small_64b", b"\x89PNG\r\n\x1a\n" + b"\x00" * 56),
        ("png_decoy_0x47_512b", b"\x89PNG\r\n\x1a\n" + b"\x00" * 16 + b"\x47" + b"\xaa" * 487),
        ("png_deep_2048b", b"\x89PNG\r\n\x1a\n" + b"\x12\x34" * 1020),
        ("png_edge_4095b", b"\x89PNG\r\n\x1a\n" + b"\x00" * (4095 - 8)),
        ("gif89a", b"GIF89a\x01\x00\x01\x00\x80\x00\x00" + b"\x00" * 115),
        ("gif87a", b"GIF87a" + b"\x22" * 250),
        ("bmp", b"BM" + struct.pack("<I", 512) + b"\x00" * 506),
        ("jpeg", b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01" + b"\x55" * 300),
        ("zero_padding", b"\x00" * 333),
        ("junk_padding", b"CDN_WRAPPER_PAD_" * 40),
        ("ff_padding", b"\xff" * 128),
    ],
)
def test_s11_strip_disguised_ts_prefix_strips_images_and_padding(label: str, fake_prefix: bytes) -> None:
    ts = _make_ts_packets(6, tag=label[:4].encode("ascii", errors="ignore"))
    disguised = fake_prefix + ts
    stripped = strip_disguised_ts_prefix(disguised)
    assert stripped == ts, f"{label}: expected exact TS payload after stripping {len(fake_prefix)}B prefix"
    assert stripped[0] == 0x47 and stripped[188] == 0x47 and stripped[376] == 0x47


def test_s11_strip_disguised_ts_prefix_respects_4096_scan_limit_and_short_inputs() -> None:
    ts = _make_ts_packets(4)
    # Prefix >= 4096 bytes must NOT be stripped (scan is bounded strictly to first 4096 bytes)
    too_deep = b"\x89PNG\r\n\x1a\n" + (b"\x00" * 4200) + ts
    assert strip_disguised_ts_prefix(too_deep) == too_deep

    # Pure PNG without TS sync bytes remains untouched
    pure_png = b"\x89PNG\r\n\x1a\n" + (b"\x10" * 900)
    assert strip_disguised_ts_prefix(pure_png) == pure_png

    # Empty or tiny inputs remain untouched
    assert strip_disguised_ts_prefix(b"") == b""
    tiny = b"\x89PNG\r\n\x1a\n" + b"\x47" + b"\x00" * 187 + b"\x47"
    assert strip_disguised_ts_prefix(tiny) == tiny


@pytest.mark.parametrize(
    ("label", "payload"),
    [
        ("normal_ts", _make_ts_packets(5)),
        ("fmp4_ftyp", _embed_triple_sync_trap(b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2")),
        ("fmp4_moof", _embed_triple_sync_trap(b"\x00\x00\x00\x20moof\x00\x00\x00\x10mfhd\x00\x00\x00\x00")),
        ("fmp4_styp", _embed_triple_sync_trap(b"\x00\x00\x00\x18stypmsdh\x00\x00\x00\x00msdhmsix")),
        ("id3_aac", _embed_triple_sync_trap(b"ID3\x04\x00\x00\x00\x00\x00\x20PRIV\x00\x00\x00\x10")),
        ("adts_aac_mpeg4", _embed_triple_sync_trap(b"\xff\xf1\x50\x80\x02\x1f\xfc")),
        ("adts_aac_mpeg2", _embed_triple_sync_trap(b"\xff\xf9\x4c\x80\x02\x1f\xfc")),
    ],
)
def test_s11_strip_disguised_ts_prefix_leaves_valid_ts_fmp4_id3_aac_untouched(label: str, payload: bytes) -> None:
    assert strip_disguised_ts_prefix(payload) == payload, f"{label} must remain byte-for-byte untouched"


def test_s11_proxy_strips_disguised_hls_segments_and_preserves_fmp4_and_ciphertext() -> None:
    ts_png = _make_ts_packets(6, tag=b"PN")
    ts_gif = _make_ts_packets(6, tag=b"GF")
    ts_bmp = _make_ts_packets(6, tag=b"BM")
    png_wrapped = b"\x89PNG\r\n\x1a\n" + (b"\x00" * 2040) + ts_png  # 2048B prefix -> exceeds 512B legacy window
    gif_wrapped = b"GIF89a" + (b"\x22" * 600) + ts_gif
    bmp_wrapped = b"BM" + (b"\x33" * 900) + ts_bmp
    fmp4_seg = _embed_triple_sync_trap(b"\x00\x00\x00\x18moof\x00\x00\x00\x10mfhd\x00\x00\x00\x00")
    aes_ciphertext = _embed_triple_sync_trap(b"\x89PNG\r\n\x1a\n" + b"\xde\xad\xbe\xef" * 12)
    aes_key = b"0123456789abcdef"

    manifest = (
        "#EXTM3U\n"
        "#EXT-X-VERSION:3\n"
        "#EXT-X-TARGETDURATION:6\n"
        "#EXTINF:6.0,\nseg_png.png\n"
        "#EXTINF:6.0,\nseg_gif.gif\n"
        "#EXTINF:6.0,\nseg_bmp.bmp\n"
        "#EXTINF:6.0,\nseg_fmp4.m4s\n"
        "#EXT-X-DISCONTINUITY\n"
        '#EXT-X-KEY:METHOD=AES-128,URI="enc.key"\n'
        "#EXTINF:6.0,\nseg_enc.ts\n"
        "#EXT-X-ENDLIST\n"
    ).encode("utf-8")

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, _fmt, *_args):
            return

        def do_GET(self):  # noqa: N802
            if self.path == "/index.m3u8":
                self._send(manifest, "application/vnd.apple.mpegurl")
                return
            if self.path == "/enc.key":
                self._send(aes_key, "application/octet-stream")
                return
            if self.path == "/seg_png.png":
                # Stream in small 512B chunks so prefix spans multiple upstream reads
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(png_wrapped)))
                self.end_headers()
                for pos in range(0, len(png_wrapped), 512):
                    self.wfile.write(png_wrapped[pos : pos + 512])
                    self.wfile.flush()
                return
            if self.path == "/seg_gif.gif":
                self._send(gif_wrapped, "image/gif")
                return
            if self.path == "/seg_bmp.bmp":
                self._send(bmp_wrapped, "image/bmp")
                return
            if self.path == "/seg_fmp4.m4s":
                self._send(fmp4_seg, "video/iso.segment")
                return
            if self.path == "/seg_enc.ts":
                self._send(aes_ciphertext, "video/mp2t")
                return
            self.send_error(404)

        def _send(self, body: bytes, ctype: str) -> None:
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv, up_port, t_srv = _start_http_server(_Handler)
    proxy = LocalCinemaProxy()
    try:
        m3u8_url = proxy.register_stream(f"http://127.0.0.1:{up_port}/index.m3u8", public_only=False)
        with urllib.request.urlopen(m3u8_url, timeout=4.0) as resp:
            rewritten = resp.read().decode("utf-8")

        seg_urls = [ln.strip() for ln in rewritten.splitlines() if ln.strip().startswith("http://127.0.0.1:")]
        assert len(seg_urls) == 5

        with urllib.request.urlopen(seg_urls[0], timeout=4.0) as r_png:
            assert r_png.headers["Content-Type"] == "video/mp2t"
            body_png = r_png.read()
            assert body_png == ts_png
            assert int(r_png.headers["Content-Length"]) == len(ts_png)

        with urllib.request.urlopen(seg_urls[1], timeout=4.0) as r_gif:
            assert r_gif.headers["Content-Type"] == "video/mp2t"
            assert r_gif.read() == ts_gif

        with urllib.request.urlopen(seg_urls[2], timeout=4.0) as r_bmp:
            assert r_bmp.headers["Content-Type"] == "video/mp2t"
            assert r_bmp.read() == ts_bmp

        with urllib.request.urlopen(seg_urls[3], timeout=4.0) as r_fmp4:
            assert r_fmp4.read() == fmp4_seg

        # Encrypted AES-128 segment must NEVER be stripped even with deceptive bytes inside ciphertext
        with urllib.request.urlopen(seg_urls[4], timeout=4.0) as r_enc:
            assert r_enc.read() == aes_ciphertext
    finally:
        assert proxy.shutdown(timeout=2.0) is True
        _stop_http_server(srv, t_srv)


# ==============================================================================
# 2. AES-128 Key Rotation Across #EXT-X-DISCONTINUITY Boundaries
# ==============================================================================


def test_s11_aes128_discontinuity_key_rotation_ad_strip_and_method_none() -> None:
    # Scenario A: Ad block with METHOD=NONE stripped between key1 (implicit IV) and rotated key2 (implicit IV),
    # with extra #EXT-X-PROGRAM-DATE-TIME metadata before #EXTINF.
    manifest_rotate = (
        "#EXTM3U\n"
        "#EXT-X-VERSION:3\n"
        "#EXT-X-TARGETDURATION:6\n"
        "#EXT-X-MEDIA-SEQUENCE:20\n"
        '#EXT-X-KEY:METHOD=AES-128,URI="https://cdn.example.com/keys/k1.key"\n'
        "#EXTINF:6.0,\nhttps://cdn.example.com/vod/seg0.ts\n"
        "#EXTINF:6.0,\nhttps://cdn.example.com/vod/seg1.ts\n"
        "#EXTINF:6.0,\nhttps://cdn.example.com/vod/seg2.ts\n"
        "#EXTINF:6.0,\nhttps://cdn.example.com/vod/seg3.ts\n"
        "#EXT-X-DISCONTINUITY\n"
        "#EXT-X-KEY:METHOD=NONE\n"
        "#EXTINF:5.0,\nhttps://ads.foreign.example.net/promo/ad0.ts\n"
        "#EXTINF:5.0,\nhttps://ads.foreign.example.net/promo/ad1.ts\n"
        "#EXT-X-DISCONTINUITY\n"
        '#EXT-X-KEY:METHOD=AES-128,URI="https://cdn.example.com/keys/k2.key"\n'
        "#EXT-X-PROGRAM-DATE-TIME:2026-12-24T12:00:00Z\n"
        "#EXTINF:6.0,\nhttps://cdn.example.com/vod/seg4.ts\n"
        "#EXTINF:6.0,\nhttps://cdn.example.com/vod/seg5.ts\n"
        "#EXT-X-DISCONTINUITY\n"
        "#EXT-X-KEY:METHOD=NONE\n"
        "#EXTINF:6.0,\nhttps://cdn.example.com/vod/seg6_plain.ts\n"
        "#EXT-X-ENDLIST\n"
    )
    stats: dict[str, int | float] = {}
    enc_segs: set[str] = set()
    rewritten, has_drm = rewrite_m3u8_manifest(
        manifest_rotate,
        "https://cdn.example.com/vod/index.m3u8",
        sign_url_fn=lambda u, is_key=False, is_playlist=False: f"http://127.0.0.1:9/{'k' if is_key else 's'}?u={u}",
        filter_discontinuity_ads=True,
        stats_out=stats,
        encrypted_segs_out=enc_segs,
    )
    assert has_drm is False
    assert stats["ads_stripped_segments"] == 2
    assert stats["aes_key_rotations"] >= 2
    assert "ad0.ts" not in rewritten and "ad1.ts" not in rewritten

    # Post-ad seg4 had original seq 20 + 6 = 26 (0x1a) under k2.key; seg5 had 27 (0x1b) under k2.key!
    lines = rewritten.splitlines()
    idx_seg4 = next(i for i, ln in enumerate(lines) if "seg4.ts" in ln)
    idx_seg5 = next(i for i, ln in enumerate(lines) if "seg5.ts" in ln)
    idx_seg6 = next(i for i, ln in enumerate(lines) if "seg6_plain.ts" in ln)
    ctx_seg4 = "\n".join(lines[max(0, idx_seg4 - 4) : idx_seg4])
    ctx_seg5 = "\n".join(lines[max(0, idx_seg5 - 3) : idx_seg5])
    ctx_seg6 = "\n".join(lines[max(0, idx_seg6 - 3) : idx_seg6])
    assert "k2.key" in ctx_seg4 and f"IV=0x{26:032x}" in ctx_seg4
    assert ctx_seg4.count("#EXT-X-KEY:") == 1, "Must replace un-IV'd key tag instead of duplicating"
    assert "k2.key" in ctx_seg5 and f"IV=0x{27:032x}" in ctx_seg5
    assert "#EXT-X-KEY:METHOD=NONE" in ctx_seg6

    # Encrypted segment tracking accurately includes seg0..seg5 and excludes seg6_plain
    assert "https://cdn.example.com/vod/seg0.ts" in enc_segs
    assert "https://cdn.example.com/vod/seg4.ts" in enc_segs
    assert "https://cdn.example.com/vod/seg6_plain.ts" not in enc_segs

    # Scenario B: Stripped ad block switches to METHOD=NONE and post-ad block inherits it without repeating tag
    manifest_inherit_none = (
        "#EXTM3U\n"
        "#EXT-X-MEDIA-SEQUENCE:0\n"
        '#EXT-X-KEY:METHOD=AES-128,URI="https://cdn.example.com/keys/k1.key"\n'
        "#EXTINF:6.0,\nhttps://cdn.example.com/vod/s0.ts\n"
        "#EXTINF:6.0,\nhttps://cdn.example.com/vod/s1.ts\n"
        "#EXTINF:6.0,\nhttps://cdn.example.com/vod/s2.ts\n"
        "#EXTINF:6.0,\nhttps://cdn.example.com/vod/s3.ts\n"
        "#EXT-X-DISCONTINUITY\n"
        "#EXT-X-KEY:METHOD=NONE\n"
        "#EXTINF:5.0,\nhttps://ads.foreign.example.net/ad/a0.ts\n"
        "#EXT-X-DISCONTINUITY\n"
        "#EXTINF:6.0,\nhttps://cdn.example.com/vod/s4_plain.ts\n"
        "#EXT-X-ENDLIST\n"
    )
    enc_b: set[str] = set()
    rw_b, _ = rewrite_m3u8_manifest(
        manifest_inherit_none,
        "https://cdn.example.com/vod/index.m3u8",
        sign_url_fn=lambda u, is_key=False, is_playlist=False: u,
        filter_discontinuity_ads=True,
        encrypted_segs_out=enc_b,
    )
    assert "a0.ts" not in rw_b
    b_lines = rw_b.splitlines()
    idx_s4 = next(i for i, ln in enumerate(b_lines) if "s4_plain.ts" in ln)
    assert "#EXT-X-KEY:METHOD=NONE" in "\n".join(b_lines[max(0, idx_s4 - 3) : idx_s4])
    assert "https://cdn.example.com/vod/s4_plain.ts" not in enc_b

    # Scenario C: Stripped ad block sets rotated key with explicit IV inherited by post-ad block
    manifest_inherit_explicit = (
        "#EXTM3U\n"
        "#EXT-X-MEDIA-SEQUENCE:0\n"
        '#EXT-X-KEY:METHOD=AES-128,URI="https://cdn.example.com/keys/k1.key"\n'
        "#EXTINF:6.0,\nhttps://cdn.example.com/vod/s0.ts\n"
        "#EXTINF:6.0,\nhttps://cdn.example.com/vod/s1.ts\n"
        "#EXTINF:6.0,\nhttps://cdn.example.com/vod/s2.ts\n"
        "#EXTINF:6.0,\nhttps://cdn.example.com/vod/s3.ts\n"
        "#EXT-X-DISCONTINUITY\n"
        '#EXT-X-KEY:METHOD=AES-128,URI="https://cdn.example.com/keys/k2.key",IV=0x00000000000000000000000000000077\n'
        "#EXTINF:5.0,\nhttps://ads.foreign.example.net/ad/a0.ts\n"
        "#EXT-X-DISCONTINUITY\n"
        "#EXTINF:6.0,\nhttps://cdn.example.com/vod/s4.ts\n"
        "#EXT-X-ENDLIST\n"
    )
    rw_c, _ = rewrite_m3u8_manifest(
        manifest_inherit_explicit,
        "https://cdn.example.com/vod/index.m3u8",
        sign_url_fn=lambda u, is_key=False, is_playlist=False: u,
        filter_discontinuity_ads=True,
    )
    assert "a0.ts" not in rw_c
    c_lines = rw_c.splitlines()
    idx_c4 = next(i for i, ln in enumerate(c_lines) if "s4.ts" in ln)
    ctx_c4 = "\n".join(c_lines[max(0, idx_c4 - 3) : idx_c4])
    assert "k2.key" in ctx_c4 and "IV=0x00000000000000000000000000000077" in ctx_c4


def test_s11_proxy_end_to_end_aes128_discontinuity_key_switch_and_live_rotation() -> None:
    key_v1 = b"KEY_VERSION_0001"
    key_v2 = b"KEY_VERSION_0002"
    live_key_calls = 0
    live_keys = [b"LIVE_ROTATE_0001", b"LIVE_ROTATE_0002"]

    vod_manifest = (
        "#EXTM3U\n"
        "#EXT-X-VERSION:3\n"
        "#EXT-X-TARGETDURATION:6\n"
        '#EXT-X-KEY:METHOD=AES-128,URI="k1.key",IV=0x00000000000000000000000000000001\n'
        "#EXTINF:6.0,\nseg0.ts\n"
        "#EXT-X-DISCONTINUITY\n"
        '#EXT-X-KEY:METHOD=AES-128,URI="k2.key",IV=0x00000000000000000000000000000002\n'
        "#EXTINF:6.0,\nseg1.ts\n"
        "#EXT-X-ENDLIST\n"
    ).encode("utf-8")

    live_manifest = (
        "#EXTM3U\n"
        "#EXT-X-VERSION:3\n"
        "#EXT-X-TARGETDURATION:4\n"
        "#EXT-X-MEDIA-SEQUENCE:100\n"
        '#EXT-X-KEY:METHOD=AES-128,URI="live.key"\n'
        "#EXTINF:4.0,\nlive0.ts\n"
        "#EXT-X-DISCONTINUITY\n"
        '#EXT-X-KEY:METHOD=AES-128,URI="live.key"\n'
        "#EXTINF:4.0,\nlive1.ts\n"
    ).encode("utf-8")

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, _fmt, *_args):
            return

        def do_GET(self):  # noqa: N802
            nonlocal live_key_calls
            if self.path == "/vod.m3u8":
                self._send(vod_manifest, "application/vnd.apple.mpegurl")
            elif self.path == "/live.m3u8":
                self._send(live_manifest, "application/vnd.apple.mpegurl")
            elif self.path == "/k1.key":
                self._send(key_v1, "application/octet-stream")
            elif self.path == "/k2.key":
                self._send(key_v2, "application/octet-stream")
            elif self.path == "/live.key":
                body = live_keys[min(live_key_calls, len(live_keys) - 1)]
                live_key_calls += 1
                self._send(body, "application/octet-stream")
            elif self.path.endswith(".ts"):
                self._send(_make_ts_packets(3), "video/mp2t")
            else:
                self.send_error(404)

        def _send(self, body: bytes, ctype: str) -> None:
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv, up_port, t_srv = _start_http_server(_Handler)
    proxy = LocalCinemaProxy()
    try:
        # 1) VOD distinct keys across #EXT-X-DISCONTINUITY
        vod_url = proxy.register_stream(f"http://127.0.0.1:{up_port}/vod.m3u8", public_only=False)
        with urllib.request.urlopen(vod_url, timeout=4.0) as resp:
            vod_txt = resp.read().decode("utf-8")
        key_urls = re.findall(r'URI="([^"]+)"', vod_txt)
        assert len(key_urls) == 2 and key_urls[0] != key_urls[1]
        assert all(".key?" in ku for ku in key_urls)
        with urllib.request.urlopen(key_urls[0], timeout=4.0) as rk1:
            assert rk1.read() == key_v1
        with urllib.request.urlopen(key_urls[1], timeout=4.0) as rk2:
            assert rk2.read() == key_v2

        # 2) Live stream rotating key on the SAME URI must NOT serve stale cached key
        live_url = proxy.register_stream(f"http://127.0.0.1:{up_port}/live.m3u8", public_only=False)
        with urllib.request.urlopen(live_url, timeout=4.0) as resp:
            live_txt = resp.read().decode("utf-8")
        live_key_urls = re.findall(r'URI="([^"]+)"', live_txt)
        assert len(live_key_urls) == 2
        with urllib.request.urlopen(live_key_urls[0], timeout=4.0) as lk1:
            assert lk1.read() == live_keys[0]
        with urllib.request.urlopen(live_key_urls[1], timeout=4.0) as lk2:
            assert lk2.read() == live_keys[1]
        assert live_key_calls == 2
    finally:
        assert proxy.shutdown(timeout=2.0) is True
        _stop_http_server(srv, t_srv)


# ==============================================================================
# 3. Zero Bare / Silent `except Exception: pass` in `cozone/core/cinema_proxy.py`
# ==============================================================================


def test_s11_zero_silent_broad_excepts_in_cinema_proxy() -> None:
    src_path = Path(cinema_proxy.__file__)
    tree = ast.parse(src_path.read_text(encoding="utf-8"))

    bare_excepts: list[int] = []
    broad_exception_handlers: list[tuple[int, list[str]]] = []
    silent_base_excepts: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.ExceptHandler):
            continue
        if node.type is None:
            bare_excepts.append(node.lineno)
            continue
        exc_types: list[str] = []
        if isinstance(node.type, ast.Tuple):
            exc_types = [ast.unparse(elt) for elt in node.type.elts]
        else:
            exc_types = [ast.unparse(node.type)]
        body_types = [type(stmt).__name__ for stmt in node.body]
        if "Exception" in exc_types:
            broad_exception_handlers.append((node.lineno, body_types))
        if "BaseException" in exc_types and "Raise" not in body_types:
            silent_base_excepts.append(node.lineno)

    assert bare_excepts == [], f"Found bare except: at lines {bare_excepts}"
    assert broad_exception_handlers == [], (
        f"Found broad `except Exception` handlers in cinema_proxy.py: {broad_exception_handlers}"
    )
    assert silent_base_excepts == [], f"Found non-reraising BaseException handlers at lines {silent_base_excepts}"


# ==============================================================================
# 4. Deterministic <150ms Session/Socket Teardown on Switch AND Shutdown
# ==============================================================================


def test_s11_deterministic_under_150ms_teardown_on_switch_and_shutdown() -> None:
    release_all = threading.Event()
    held_conns: list[socket.socket] = []
    held_lock = threading.Lock()
    upstream_a_hit = threading.Event()
    upstream_a_aborted = threading.Event()

    up_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    up_srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    up_srv.bind(("127.0.0.1", 0))
    up_srv.listen(32)
    up_port = up_srv.getsockname()[1]

    def _serve_conn(conn: socket.socket) -> None:
        try:
            conn.settimeout(2.0)
            req = conn.recv(4096).decode("latin1", errors="ignore")
            first = req.splitlines()[0] if req else ""
            path = first.split(" ")[1] if len(first.split(" ")) >= 2 else "/"
            if path in ("/stream_a.ts", "/stall.ts"):
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Type: video/mp2t\r\nContent-Length: 4194304\r\n\r\n"
                    + _make_ts_packets(400, tag=b"SA")
                )
                if path == "/stream_a.ts":
                    upstream_a_hit.set()
                conn.settimeout(4.0)
                try:
                    if conn.recv(64) == b"":
                        if path == "/stream_a.ts":
                            upstream_a_aborted.set()
                except OSError:
                    if path == "/stream_a.ts":
                        upstream_a_aborted.set()
                return
            if path == "/stream_b.ts":
                body = _make_ts_packets(4, tag=b"SB")
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Type: video/mp2t\r\n"
                    + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode("ascii")
                    + body
                )
                conn.close()
                return
            conn.sendall(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            conn.close()
        except OSError:
            pass

    def _accept_loop() -> None:
        up_srv.settimeout(0.05)
        while not release_all.is_set():
            try:
                c, _ = up_srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with held_lock:
                held_conns.append(c)
            threading.Thread(target=_serve_conn, args=(c,), daemon=True).start()

    t_up = threading.Thread(target=_accept_loop, daemon=True)
    t_up.start()

    proxy = LocalCinemaProxy()
    keepalive_socks: list[socket.socket] = []
    try:
        # Part A: Stream switch teardown <150ms
        url_a = proxy.register_stream(f"http://127.0.0.1:{up_port}/stream_a.ts", public_only=False)
        got_a = threading.Event()
        client_a_done = threading.Event()

        def _client_a() -> None:
            try:
                with urllib.request.urlopen(url_a, timeout=5.0) as resp:
                    if resp.read(188):
                        got_a.set()
                    resp.read()
            except (OSError, urllib.error.URLError, HTTPException):
                pass
            finally:
                client_a_done.set()

        t_ca = threading.Thread(target=_client_a, daemon=True)
        t_ca.start()
        assert upstream_a_hit.wait(timeout=2.0)
        assert got_a.wait(timeout=2.0)

        t_sw0 = time.perf_counter()
        url_b = proxy.register_stream(f"http://127.0.0.1:{up_port}/stream_b.ts", public_only=False)
        proxy.cancel_stream(url_a)
        assert client_a_done.wait(timeout=0.15), "Client A did not unblock within 150ms on stream switch"
        assert upstream_a_aborted.wait(timeout=0.15), "Upstream A socket not aborted within 150ms on switch"
        switch_ms = (time.perf_counter() - t_sw0) * 1000.0
        assert switch_ms < 150.0, f"Stream switch teardown took {switch_ms:.1f}ms (budget <150ms)"
        t_ca.join(timeout=0.5)

        # New stream B plays cleanly right after switch
        with urllib.request.urlopen(url_b, timeout=2.0) as resp_b:
            assert resp_b.read() == _make_ts_packets(4, tag=b"SB")

        # Part B: 3 deterministic shutdown(timeout=1.0) cycles each draining to 0 workers in <150ms!
        for cycle in range(3):
            if not proxy.running:
                proxy.start()
            stall_url = proxy.register_stream(f"http://127.0.0.1:{up_port}/stall.ts", public_only=False)
            bound_port = proxy.port
            ka = socket.create_connection(("127.0.0.1", bound_port), timeout=1.0)
            keepalive_socks.append(ka)

            got_first = threading.Event()
            done_evt = threading.Event()

            def _stall_reader(u: str = stall_url, gf: threading.Event = got_first, de: threading.Event = done_evt) -> None:
                try:
                    with urllib.request.urlopen(u, timeout=5.0) as resp:
                        if resp.read(188):
                            gf.set()
                        resp.read()
                except (OSError, urllib.error.URLError, HTTPException):
                    pass
                finally:
                    de.set()

            t_reader = threading.Thread(target=_stall_reader, daemon=True)
            t_reader.start()
            assert got_first.wait(timeout=2.0)

            t0 = time.perf_counter()
            drained = proxy.shutdown(timeout=1.0)
            drain_ms = (time.perf_counter() - t0) * 1000.0
            assert drained is True, f"cycle {cycle}: shutdown did not drain cleanly"
            assert proxy.active_worker_count() == 0
            assert proxy.port == 0 and proxy.running is False
            assert drain_ms < 150.0, f"cycle {cycle}: shutdown drain took {drain_ms:.1f}ms (budget <150ms)"
            assert done_evt.wait(timeout=0.5)
            t_reader.join(timeout=0.5)
    finally:
        release_all.set()
        for ks in keepalive_socks:
            try:
                ks.close()
            except OSError:
                pass
        with held_lock:
            for c in held_conns:
                try:
                    c.close()
                except OSError:
                    pass
        try:
            up_srv.close()
        except OSError:
            pass
        proxy.shutdown(timeout=1.0)
        t_up.join(timeout=1.5)


# ==============================================================================
# 5. All 54 Cinema Sources Intact + Fast Failure Demotion on Malformed HTML/JSON/XML
# ==============================================================================


class _MockResp:
    def __init__(self, body: str, *, status_code: int = 200, content_type: str = "application/json; charset=utf-8"):
        self._buf = io.BytesIO(body.encode("utf-8"))
        self.status_code = status_code
        self.headers = {"Content-Type": content_type}
        self.encoding = "utf-8"

    def iter_content(self, chunk_size: int = 32768):
        while True:
            ch = self._buf.read(chunk_size)
            if not ch:
                break
            yield ch

    def close(self) -> None:
        return None


def test_s11_all_54_sources_intact_and_validate_maccms_json_payload() -> None:
    sources = default_cinema_sources()
    assert len(sources) == 54, f"Must preserve all 54 pre-configured cinema sources, got {len(sources)}"
    assert len({s.id for s in sources}) == 54
    assert sum(1 for s in sources if s.enabled) == 52

    # Valid MacCMS JSON payloads
    valid_payload = json.dumps(
        {"code": 1, "msg": "数据列表", "list": [{"vod_id": 1, "vod_name": "测试影片", "vod_play_url": "正片$https://a.example/1.m3u8"}]}
    )
    assert validate_maccms_json_payload(valid_payload)["code"] == 1
    assert validate_maccms_json_payload('{"code": 1, "list": []}')["list"] == []

    # Malformed HTML / JSON payloads must raise MalformedUpstreamError
    for bad_body, ctype in (
        ("", "application/json"),
        ("   \r\n  ", "text/plain"),
        ("<!DOCTYPE html><html><body>Just a moment...</body></html>", "text/html"),
        ("<html><head><title>502 Bad Gateway</title></head></html>", "text/html"),
        ("<br /><b>Fatal error</b>: Uncaught Error", "text/html"),
        ("{truncated json", "application/json"),
        ("[]", "application/json"),
        ('"plain string"', "application/json"),
        ('{"error": "rate_limited", "code": 429}', "application/json"),
        ('{"code": 1, "list": "not-a-list"}', "application/json"),
        ('{"code": 1, "list": [{"foo": "bar"}]}', "application/json"),
        ('{"code": 500, "msg": "db down", "list": []}', "application/json"),
    ):
        with pytest.raises(MalformedUpstreamError):
            validate_maccms_json_payload(bad_body, content_type=ctype)

    # Imported subscription JSON also rejects HTML pages crisply
    parsed_src, errs = parse_imported_vod_json("<!DOCTYPE html><html><body>404</body></html>")
    assert parsed_src == [] and errs and "HTML" in errs[0]


@pytest.mark.parametrize(
    ("kind", "bad_body", "ctype"),
    [
        ("maccms_json", "<!DOCTYPE html><html><body>Cloudflare Challenge</body></html>", "text/html; charset=utf-8"),
        ("maccms_json", '{"error": "maintenance", "status": "down"}', "application/json"),
        ("maccms_json", "{broken_json_payload", "application/json"),
        ("maccms_xml", "<!DOCTYPE html><html><body>502 Bad Gateway</body></html>", "text/html; charset=utf-8"),
        ("maccms_xml", "<?xml version='1.0'?><broken><xml>", "application/xml"),
    ],
)
def test_s11_single_malformed_upstream_immediately_demotes_out_of_wave1_and_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    bad_body: str,
    ctype: str,
) -> None:
    monkeypatch.setattr(cinema_providers, "_health_file_path", lambda: tmp_path / "cinema_health.json")
    reset_source_health()
    try:
        bad_src = CinemaSource("vod_fast_broken", "原快源", kind, "https://broken.example.org/api.php/provide/vod/")
        peers = [
            CinemaSource(f"vod_peer_{i}", f"健康源{i}", "maccms_json", f"https://p{i}.example.org/api.php/provide/vod/")
            for i in range(7)
        ]
        # Seed bad_src as previously #1 fastest healthy node (100ms, ok_cnt=5)
        for _ in range(5):
            record_source_health(bad_src.id, ok=True, latency_ms=100)
        for idx, p in enumerate(peers):
            record_source_health(p.id, ok=True, latency_ms=220 + idx * 90)

        w1_before, _w2_before = partition_search_waves([bad_src, *peers], wave1_size=6)
        assert w1_before[0].id == bad_src.id

        class _BadSession:
            def get(self, _url: str, **_kw):
                return _MockResp(bad_body, status_code=200, content_type=ctype)

        monkeypatch.setattr(cinema_providers, "_make_session", lambda _src, proxy=None: (_BadSession(), {}, False))
        with pytest.raises((MalformedUpstreamError, ValueError)):
            fetch_cinema_catalog(bad_src, keyword="测试", page=1)

        # Immediately after ONE malformed payload: demoted to tail of ranking AND evicted from Wave-1 Top-6!
        st = get_source_health(bad_src.id)
        assert st["malformed_fail"] >= 1.0
        assert st["cooldown_until"] > time.monotonic()

        ranked = rank_sources_by_health([bad_src, *peers])
        assert ranked[-1].id == bad_src.id

        w1_after, w2_after = partition_search_waves([bad_src, *peers], wave1_size=6)
        assert bad_src.id not in [s.id for s in w1_after]
        assert bad_src.id in [s.id for s in w2_after]
        assert len(w1_after) == 6

        # Persisted cinema_health.json marks demotion so cinema_sources.load_cached_source_latencies excludes it
        _save_disk_source_health(force=True)
        raw_health = json.loads((tmp_path / "cinema_health.json").read_text(encoding="utf-8"))
        assert is_health_entry_demoted(raw_health[bad_src.id]) is True
        cached_lat = load_cached_source_latencies(tmp_path)
        assert bad_src.id not in cached_lat
        assert peers[0].id in cached_lat

        # Clean recovery once upstream returns healthy again: re-enters Wave-1 Top-6 & cached latencies
        record_source_health(bad_src.id, ok=True, latency_ms=140)
        st_rec = get_source_health(bad_src.id)
        assert st_rec["malformed_fail"] == 0.0
        assert st_rec["cooldown_until"] == 0.0
        w1_recovered, _ = partition_search_waves([bad_src, *peers], wave1_size=6)
        assert bad_src.id in [s.id for s in w1_recovered]
        _save_disk_source_health(force=True)
        assert bad_src.id in load_cached_source_latencies(tmp_path)
    finally:
        reset_source_health()
