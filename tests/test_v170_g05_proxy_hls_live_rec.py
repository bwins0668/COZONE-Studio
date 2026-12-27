"""v1.7.0 WS-D5 (G05) regression tests: HLS tag classification, live master pruning,
Hi-Res audio loopback transcode & lifecycle cleanup, and LiveFFmpegRemuxSession / LiveMP4Recorder fixes.
"""
from __future__ import annotations

import http.client
import socket
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from cozone.core import cinema_proxy, live_catalog, live_ffmpeg_bridge
from cozone.core.cinema_proxy import LocalCinemaProxy, rewrite_m3u8_manifest
from cozone.core.live_ffmpeg_bridge import (
    LiveFFmpegRemuxSession,
    LiveMP4Recorder,
    WIN_CREATE_NO_WINDOW,
    _normalize_ffmpeg_input,
    resolve_ffmpeg_exe,
)


@contextmanager
def _http_fixture(route_fn, *, host: str = "127.0.0.1"):
    state = SimpleNamespace(
        port=0,
        host=host,
        requests=[],
        lock=threading.Lock(),
    )

    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:  # noqa: N802
            with state.lock:
                state.requests.append((self.command, self.path, {k.lower(): v for k, v in self.headers.items()}))
            route_fn(self, state)

        def do_HEAD(self) -> None:  # noqa: N802
            with state.lock:
                state.requests.append((self.command, self.path, {k.lower(): v for k, v in self.headers.items()}))
            route_fn(self, state)

        def log_message(self, fmt: str, *args) -> None:
            return

    srv = ThreadingHTTPServer((host, 0), _Handler)
    srv.daemon_threads = True
    state.port = int(srv.server_address[1])
    th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    th.start()
    try:
        yield state
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)


def _http_fetch(url: str, *, method: str = "GET", timeout: float = 5.0) -> tuple[int, dict[str, str], bytes]:
    sp = urlsplit(url)
    conn = http.client.HTTPConnection(sp.hostname or "127.0.0.1", sp.port or 80, timeout=timeout)
    try:
        path = sp.path + (f"?{sp.query}" if sp.query else "")
        conn.request(method, path)
        resp = conn.getresponse()
        body = b"" if method == "HEAD" else resp.read()
        hdrs = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, hdrs, body
    finally:
        conn.close()


def _wait_until(pred, *, timeout: float = 4.0, interval: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(interval)
    return bool(pred())


# ---------------------------------------------------------------------------
# 1. HLS tag classification (#EXT-X-SESSION-KEY, #EXT-X-I-FRAME-STREAM-INF,
#    #EXT-X-SESSION-DATA, #EXT-X-MAP) + prewarm_next_stream descent & seg_index
# ---------------------------------------------------------------------------


def test_rewrite_m3u8_classifies_session_key_iframe_session_data_and_map() -> None:
    master = "\n".join(
        [
            "#EXTM3U",
            "#EXT-X-VERSION:7",
            '#EXT-X-SESSION-KEY:METHOD=AES-128,URI="keys/session.key"',
            '#EXT-X-SESSION-DATA:DATA-ID="com.example.meta",URI="meta/info.json"',
            '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="Main",URI="audio/main.m3u8"',
            '#EXT-X-I-FRAME-STREAM-INF:BANDWIDTH=120000,URI="video/iframe.m3u8"',
            "#EXT-X-STREAM-INF:BANDWIDTH=2400000,RESOLUTION=1280x720,AUDIO=\"aud\"",
            "video/720p.m3u8",
        ]
    )
    calls: list[tuple[str, bool, bool, bool]] = []

    def _spy(u: str, is_key: bool = False, is_playlist: bool = False, is_init_map: bool = False) -> str:
        calls.append((u, is_key, is_playlist, is_init_map))
        tag = "key" if is_key else ("pl" if is_playlist else ("map" if is_init_map else "seg"))
        return f"http://127.0.0.1:9999/{tag}?u={u}"

    stats: dict[str, int | float] = {}
    rw, has_drm = rewrite_m3u8_manifest(
        master,
        "https://cdn.example.com/hls/master.m3u8",
        sign_url_fn=_spy,
        stats_out=stats,
    )
    assert has_drm is False
    assert stats["aes_key_rotations"] == 0

    by_url = {u: (k, pl, mp) for u, k, pl, mp in calls}
    assert by_url["https://cdn.example.com/hls/keys/session.key"] == (True, False, False)
    assert by_url["https://cdn.example.com/hls/audio/main.m3u8"] == (False, True, False)
    assert by_url["https://cdn.example.com/hls/video/iframe.m3u8"] == (False, True, False)
    assert by_url["https://cdn.example.com/hls/video/720p.m3u8"] == (False, True, False)
    # #EXT-X-SESSION-DATA URI must never be tracked as a fake segment or signed
    assert "https://cdn.example.com/hls/meta/info.json" not in by_url
    assert '#EXT-X-SESSION-DATA:DATA-ID="com.example.meta",URI="meta/info.json"' in rw
    # Zero media segments on a master playlist
    assert [u for u, k, pl, mp in calls if not k and not pl and not mp] == []

    # fMP4 variant playlist: #EXT-X-MEDIA-SEQUENCE must NOT be treated as media playlist; #EXT-X-MAP -> is_init_map=True
    variant = "\n".join(
        [
            "#EXTM3U",
            "#EXT-X-VERSION:7",
            "#EXT-X-TARGETDURATION:4",
            "#EXT-X-MEDIA-SEQUENCE:100",
            '#EXT-X-MAP:URI="init.mp4"',
            "#EXTINF:4.0,",
            "seg0.m4s",
            "#EXTINF:4.0,",
            "seg1.m4s",
            "#EXT-X-ENDLIST",
        ]
    )
    v_calls: list[tuple[str, bool, bool, bool]] = []

    def _vspy(u: str, is_key: bool = False, is_playlist: bool = False, is_init_map: bool = False) -> str:
        v_calls.append((u, is_key, is_playlist, is_init_map))
        return f"http://127.0.0.1:9999/x?u={u}"

    v_rw, v_drm = rewrite_m3u8_manifest(variant, "https://cdn.example.com/hls/video/720p.m3u8", sign_url_fn=_vspy)
    assert v_drm is False
    v_by_url = {u: (k, pl, mp) for u, k, pl, mp in v_calls}
    assert v_by_url["https://cdn.example.com/hls/video/init.mp4"] == (False, False, True)
    assert v_by_url["https://cdn.example.com/hls/video/seg0.m4s"] == (False, False, False)
    assert v_by_url["https://cdn.example.com/hls/video/seg1.m4s"] == (False, False, False)
    assert "#EXT-X-MEDIA-SEQUENCE:100" in v_rw
    assert 'URI="http://127.0.0.1:9999/x?u=https://cdn.example.com/hls/video/init.mp4"' in v_rw

    # Legacy 1-arg and 3-arg sign_url_fn backward compatibility
    rw1, _ = rewrite_m3u8_manifest(variant, "https://cdn.example.com/hls/video/720p.m3u8", sign_url_fn=lambda u: f"p://{u}")
    assert 'URI="p://https://cdn.example.com/hls/video/init.mp4"' in rw1
    rw3, _ = rewrite_m3u8_manifest(
        variant,
        "https://cdn.example.com/hls/video/720p.m3u8",
        sign_url_fn=lambda u, is_key=False, is_playlist=False: f"p3://{u}",
    )
    assert 'URI="p3://https://cdn.example.com/hls/video/init.mp4"' in rw3


def test_prewarm_master_with_iframe_session_tags_descends_into_fmp4_variant_without_shifting_seg_index() -> None:
    session_key_bytes = b"0123456789abcdef"
    init_mp4_bytes = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 64
    seg_bytes = {
        "/seg0.m4s": b"SEG0_PAYLOAD_DATA",
        "/seg1.m4s": b"SEG1_PAYLOAD_DATA",
        "/seg2.m4s": b"SEG2_PAYLOAD_DATA",
    }

    master_m3u8 = "\n".join(
        [
            "#EXTM3U",
            "#EXT-X-VERSION:7",
            '#EXT-X-SESSION-KEY:METHOD=AES-128,URI="/session.key"',
            '#EXT-X-SESSION-DATA:DATA-ID="com.cozone.meta",URI="/meta.json"',
            '#EXT-X-I-FRAME-STREAM-INF:BANDWIDTH=90000,URI="/iframe.m3u8"',
            "#EXT-X-STREAM-INF:BANDWIDTH=2000000,RESOLUTION=1280x720",
            "/variant.m3u8",
        ]
    ).encode("utf-8")

    variant_m3u8 = "\n".join(
        [
            "#EXTM3U",
            "#EXT-X-VERSION:7",
            "#EXT-X-TARGETDURATION:4",
            "#EXT-X-MEDIA-SEQUENCE:0",
            '#EXT-X-MAP:URI="/init.mp4"',
            "#EXTINF:4.0,",
            "/seg0.m4s",
            "#EXTINF:4.0,",
            "/seg1.m4s",
            "#EXTINF:4.0,",
            "/seg2.m4s",
            "#EXT-X-ENDLIST",
        ]
    ).encode("utf-8")

    def _route(handler: BaseHTTPRequestHandler, _state) -> None:
        p = urlsplit(handler.path).path
        if p == "/master.m3u8":
            body, ctype = master_m3u8, "application/vnd.apple.mpegurl"
        elif p == "/variant.m3u8":
            body, ctype = variant_m3u8, "application/vnd.apple.mpegurl"
        elif p == "/session.key":
            body, ctype = session_key_bytes, "application/octet-stream"
        elif p == "/init.mp4":
            body, ctype = init_mp4_bytes, "video/mp4"
        elif p in seg_bytes:
            body, ctype = seg_bytes[p], "video/iso.segment"
        elif p == "/iframe.m3u8":
            body, ctype = b"#EXTM3U\n#EXT-X-I-FRAMES-ONLY\n#EXT-X-ENDLIST\n", "application/vnd.apple.mpegurl"
        else:
            handler.send_response(404)
            handler.send_header("Content-Length", "0")
            handler.end_headers()
            return
        handler.send_response(200)
        handler.send_header("Content-Type", ctype)
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)

    with _http_fixture(_route) as up:
        base = f"http://127.0.0.1:{up.port}"
        proxy = LocalCinemaProxy()
        try:
            prewarm_url = proxy.prewarm_next_stream(f"{base}/master.m3u8", public_only=False)
            root_tok = proxy._extract_token(prewarm_url)

            def _ready() -> bool:
                reg = proxy._get_stream(root_tok)
                if reg is None or len(reg.segments) != 3 or not reg.init_map_url:
                    return False
                child_tok = reg._child_tokens.get(f"{base}/variant.m3u8", "")
                if not child_tok:
                    return False
                has_key = proxy._meta_cache.get(f"{root_tok}|{base}/session.key", ttl=600.0) is not None
                has_init = proxy._seg_cache.get(f"{child_tok}|{base}/init.mp4", ttl=600.0) is not None
                has_seg0 = proxy._seg_cache.get(f"{child_tok}|{base}/seg0.m4s", ttl=600.0) is not None
                return has_key and has_init and has_seg0

            assert _wait_until(_ready, timeout=5.0), f"Prewarm did not finish cleanly; requests={up.requests}"

            root_reg = proxy._get_stream(root_tok)
            assert root_reg is not None
            # Must descend into variant.m3u8 (not stop early on master or pick iframe.m3u8)
            assert root_reg.init_map_url == f"{base}/init.mp4"
            assert root_reg.segments == [f"{base}/seg0.m4s", f"{base}/seg1.m4s", f"{base}/seg2.m4s"]
            # init.mp4 MUST NOT consume or shift seg_index!
            assert root_reg.seg_index == {
                f"{base}/seg0.m4s": 0,
                f"{base}/seg1.m4s": 1,
                f"{base}/seg2.m4s": 2,
            }
            assert f"{base}/init.mp4" not in root_reg.seg_index
            assert f"{base}/iframe.m3u8" not in root_reg.seg_index
            assert f"{base}/meta.json" not in root_reg.seg_index

            with up.lock:
                seen_paths = [p for _m, p, _h in up.requests]
            assert "/variant.m3u8" in seen_paths
            assert "/session.key" in seen_paths
            assert "/init.mp4" in seen_paths
            assert "/seg0.m4s" in seen_paths
            assert "/meta.json" not in seen_paths
            assert "/iframe.m3u8" not in seen_paths

            # Also verify _serve_rewritten_manifest path on direct variant registration keeps seg_index unshifted
            direct_url = proxy.register_stream(f"{base}/variant.m3u8", public_only=False)
            direct_tok = proxy._extract_token(direct_url)
            status, _hdrs, body = _http_fetch(direct_url)
            assert status == 200
            rw_text = body.decode("utf-8")
            assert "/seg/" in rw_text and "init.mp4" in rw_text
            direct_reg = proxy._get_stream(direct_tok)
            assert direct_reg is not None
            assert direct_reg.init_map_url == f"{base}/init.mp4"
            assert direct_reg.seg_index == {
                f"{base}/seg0.m4s": 0,
                f"{base}/seg1.m4s": 1,
                f"{base}/seg2.m4s": 2,
            }
        finally:
            proxy.shutdown(timeout=3.0)


# ---------------------------------------------------------------------------
# 2. Live master playlist pruned BEFORE rewrite_m3u8_manifest + _live_meta_keys lock
# ---------------------------------------------------------------------------


def test_live_master_pruned_before_rewrite_registers_only_kept_variants(monkeypatch) -> None:
    variant_lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:3",
        '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud_hi",NAME="High",DEFAULT=YES,URI="https://kept-audio.example.net/a_hi.m3u8"',
        '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud_lo",NAME="Low",URI="https://dropped-audio.example.net/a_lo.m3u8"',
    ]
    # Best playable HD H.264 variant (1080p avc1)
    variant_lines.append('#EXT-X-STREAM-INF:BANDWIDTH=4800000,RESOLUTION=1920x1080,CODECS="avc1.640028",AUDIO="aud_hi"')
    variant_lines.append("https://kept-hd.example.net/1080p.m3u8")
    # 12 discarded lower-res / 4K / HEVC variants on distinct hosts
    for i in range(12):
        res = f"{320 + i * 32}x{180 + i * 18}"
        bw = 250_000 + i * 100_000
        variant_lines.append(f'#EXT-X-STREAM-INF:BANDWIDTH={bw},RESOLUTION={res},CODECS="avc1.42e01e",AUDIO="aud_lo"')
        variant_lines.append(f"https://dropped-{i}.example.net/v{i}.m3u8")
    master_bytes = ("\n".join(variant_lines) + "\n").encode("utf-8")

    def _route(handler: BaseHTTPRequestHandler, _state) -> None:
        handler.send_response(200)
        handler.send_header("Content-Type", "application/vnd.apple.mpegurl")
        handler.send_header("Content-Length", str(len(master_bytes)))
        handler.end_headers()
        handler.wfile.write(master_bytes)

    validated_urls: list[str] = []

    def _fake_validate(u: str, **_kw):
        validated_urls.append(str(u))
        return str(u)

    monkeypatch.setattr(live_catalog, "validate_public_http_url", _fake_validate)
    monkeypatch.setattr(cinema_proxy, "_validate_public_url_syntactic", lambda u: str(u))

    with _http_fixture(_route) as up:
        # Use _PublicSession/adapter bypass so local test server responds while public_only=True
        monkeypatch.setattr(
            LocalCinemaProxy,
            "_get_http_session",
            lambda self, proxy_url, *, public_only=False, trusted_proxy=None: cinema_proxy._SafeProxySession(),
        )
        proxy = LocalCinemaProxy()
        try:
            live_url = proxy.register_stream(f"http://127.0.0.1:{up.port}/live_master.m3u8", public_only=True)
            status, _hdrs, body = _http_fetch(live_url)
            assert status == 200
            rw_text = body.decode("utf-8")
            assert "1080p.m3u8" in rw_text
            assert "a_hi.m3u8" in rw_text
            for i in range(12):
                assert f"dropped-{i}.example.net" not in rw_text
            assert "dropped-audio.example.net" not in rw_text

            # Discarded variants must NEVER have been DNS-validated or registered as child streams!
            for i in range(12):
                assert not any(f"dropped-{i}.example.net" in u for u in validated_urls), (
                    f"Discarded variant {i} was validated before pruning!"
                )
            assert not any("dropped-audio.example.net" in u for u in validated_urls)

            # Only root + kept 1080p video + kept audio group registered (3 total, NOT 16!)
            with proxy._lock:
                reg_urls = [r.url for r in proxy._streams.values()]
            assert len(reg_urls) == 3, f"Expected only root + kept variants registered, got {reg_urls}"
            assert "https://kept-hd.example.net/1080p.m3u8" in reg_urls
            assert "https://kept-audio.example.net/a_hi.m3u8" in reg_urls
        finally:
            proxy.shutdown(timeout=3.0)


def test_live_meta_keys_concurrent_thread_safety() -> None:
    live_m3u8 = b"#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:4\n#EXT-X-MEDIA-SEQUENCE:1\n#EXTINF:4.0,\nseg1.ts\n"

    def _route(handler: BaseHTTPRequestHandler, _state) -> None:
        handler.send_response(200)
        handler.send_header("Content-Type", "application/vnd.apple.mpegurl")
        handler.send_header("Content-Length", str(len(live_m3u8)))
        handler.end_headers()
        handler.wfile.write(live_m3u8)

    with _http_fixture(_route) as up:
        proxy = LocalCinemaProxy()
        try:
            url = proxy.register_stream(f"http://127.0.0.1:{up.port}/live.m3u8", public_only=False)
            tok = proxy._extract_token(url)
            reg = proxy._get_stream(tok)
            assert reg is not None

            stop_ev = threading.Event()
            errors: list[BaseException] = []

            def _writer() -> None:
                i = 0
                try:
                    while not stop_ev.is_set():
                        proxy._mark_live_manifest(reg, f"{tok}|http://127.0.0.1:{up.port}/k{i % 700}.m3u8")
                        i += 1
                except BaseException as exc:  # noqa: BLE001
                    errors.append(exc)

            def _reader() -> None:
                try:
                    for _ in range(12):
                        st, _h, _b = _http_fetch(url, timeout=3.0)
                        assert st == 200
                except BaseException as exc:  # noqa: BLE001
                    errors.append(exc)

            w_threads = [threading.Thread(target=_writer, daemon=True) for _ in range(3)]
            r_threads = [threading.Thread(target=_reader, daemon=True) for _ in range(3)]
            for th in w_threads + r_threads:
                th.start()
            for th in r_threads:
                th.join(timeout=8.0)
            stop_ev.set()
            for th in w_threads:
                th.join(timeout=3.0)
            assert errors == [], f"Concurrent _live_meta_keys race errors: {errors}"
        finally:
            proxy.shutdown(timeout=3.0)


# ---------------------------------------------------------------------------
# 3. Hi-Res Audio rapid track-switch FFmpeg reap + loopback child cross-origin
#    Cookie/Authorization stripping + socks5 proxy propagation
# ---------------------------------------------------------------------------


def test_audio_rapid_track_switch_reaps_prior_sessions_and_loopback_strips_cross_origin_auth(monkeypatch) -> None:
    audio_payload = b"RIFF" + b"\x00" * 40 + b"WAVE_FAKE_DATA"

    # Server B on "localhost" (distinct hostname from "127.0.0.1" -> cross-origin!)
    def _route_b(handler: BaseHTTPRequestHandler, _state) -> None:
        handler.send_response(200)
        handler.send_header("Content-Type", "audio/flac")
        handler.send_header("Content-Length", str(len(audio_payload)))
        handler.end_headers()
        handler.wfile.write(audio_payload)

    with _http_fixture(_route_b, host="127.0.0.1") as srv_b:
        # Server A on 127.0.0.1 redirects 302 to http://localhost:<srv_b.port>/final.flac
        def _route_a(handler: BaseHTTPRequestHandler, _state) -> None:
            handler.send_response(302)
            handler.send_header("Location", f"http://localhost:{srv_b.port}/final.flac")
            handler.send_header("Content-Length", "0")
            handler.end_headers()

        with _http_fixture(_route_a, host="127.0.0.1") as srv_a:
            created_sessions: list[object] = []
            session_started_evs: list[threading.Event] = []

            class _FakeAudioWavSession:
                def __init__(self, url: str, *, headers=None, http_proxy=None, ffmpeg_exe=None) -> None:
                    self.url = url
                    self.headers = headers
                    self.http_proxy = http_proxy
                    self.closed = False
                    self._ev = threading.Event()
                    created_sessions.append(self)
                    # Verify loopback proxy URL actually fetches upstream & strips cross-origin auth
                    if len(created_sessions) == 1:
                        st, _h, body = _http_fetch(self.url, timeout=4.0)
                        self.loopback_status = st
                        self.loopback_body = body
                    if session_started_evs:
                        session_started_evs[-1].set()

                def iter_chunks(self, chunk_size: int = 32768):
                    yield b"RIFF\x24\x00\x00\x00WAVE"
                    self._ev.wait(timeout=10.0)

                def close(self) -> None:
                    self.closed = True
                    self._ev.set()

            monkeypatch.setattr(cinema_proxy, "_AudioWavTranscodeSession", _FakeAudioWavSession)

            proxy = LocalCinemaProxy()
            try:
                client_threads: list[threading.Thread] = []
                for idx in range(4):
                    ev = threading.Event()
                    session_started_evs.append(ev)
                    audio_url = proxy.register_audio_stream(
                        f"http://127.0.0.1:{srv_a.port}/track_{idx}.dsf",
                        headers={
                            "Cookie": "session_id=topsecret_cookie",
                            "Authorization": "Bearer topsecret_jwt",
                            "Referer": f"http://127.0.0.1:{srv_a.port}/player",
                        },
                        force_ffmpeg_wav=True,
                        proxy="socks5://127.0.0.1:1080" if idx == 3 else None,
                    )

                    if idx < 3:
                        def _pull(u=audio_url) -> None:
                            try:
                                sp = urlsplit(u)
                                conn = http.client.HTTPConnection(sp.hostname, sp.port, timeout=3.0)
                                conn.request("GET", sp.path)
                                resp = conn.getresponse()
                                resp.read(16)
                                # Hold open briefly until track switch cancels it
                                while resp.read(64):
                                    pass
                                conn.close()
                            except OSError:
                                pass

                        th = threading.Thread(target=_pull, daemon=True)
                        th.start()
                        client_threads.append(th)
                        assert ev.wait(timeout=3.0), f"Audio WAV session {idx} did not start"

                        # Every prior session must ALREADY have been closed by register_audio_stream!
                        for prev_s in created_sessions[:-1]:
                            assert prev_s.closed is True, "Prior _AudioWavTranscodeSession leaked on track switch!"

                # Track 3 registration must have closed track 2's session too!
                assert len(created_sessions) == 3
                assert all(s.closed for s in created_sessions), "Active _AudioWavTranscodeSession was not reaped!"

                # Verify loopback child stream routing + zero raw credentials passed to FFmpeg
                s0 = created_sessions[0]
                assert s0.url.startswith(f"http://127.0.0.1:{proxy.port}/stream/")
                assert s0.headers is None
                assert s0.http_proxy is None
                assert s0.loopback_status == 200
                assert s0.loopback_body == audio_payload

                # Verify Server A (origin) got Cookie & Authorization, while Server B (cross-origin) had BOTH stripped!
                with srv_a.lock:
                    assert len(srv_a.requests) >= 1
                    hdrs_a = srv_a.requests[0][2]
                assert hdrs_a.get("cookie") == "session_id=topsecret_cookie"
                assert hdrs_a.get("authorization") == "Bearer topsecret_jwt"

                with srv_b.lock:
                    assert len(srv_b.requests) >= 1
                    hdrs_b = srv_b.requests[0][2]
                assert "cookie" not in hdrs_b, f"Cross-origin Cookie leaked: {hdrs_b}"
                assert "authorization" not in hdrs_b, f"Cross-origin Authorization leaked: {hdrs_b}"

                # Verify socks5 proxy on track 3 is preserved on the registered audio stream
                t3_tok = proxy._extract_token(audio_url)
                t3_reg = proxy._get_stream(t3_tok)
                assert t3_reg is not None and t3_reg.proxy == "socks5://127.0.0.1:1080"

                # Verify proxy.stop() immediately closes any active audio session synchronously
                ev_last = threading.Event()
                session_started_evs.append(ev_last)
                last_url = proxy.register_audio_stream(
                    f"http://127.0.0.1:{srv_b.port}/final_hold.dsf",
                    force_ffmpeg_wav=True,
                )

                def _pull_last() -> None:
                    try:
                        _http_fetch(last_url, timeout=3.0)
                    except OSError:
                        pass

                th_last = threading.Thread(target=_pull_last, daemon=True)
                th_last.start()
                client_threads.append(th_last)
                assert ev_last.wait(timeout=3.0)
                active_sess = created_sessions[-1]
                assert active_sess.closed is False

                proxy.stop()
                assert active_sess.closed is True, "proxy.stop() did not close active _AudioWavTranscodeSession!"

                for th in client_threads:
                    th.join(timeout=3.0)
            finally:
                proxy.shutdown(timeout=3.0)


# ---------------------------------------------------------------------------
# 4. LiveFFmpegRemuxSession (file:// audio_offset_ms == 0) & LiveMP4Recorder
#    double-start safety + wait_finished(timeout=...) non-destructive poll
# ---------------------------------------------------------------------------


def test_live_ffmpeg_remux_file_uri_default_branch_omits_http_opts(monkeypatch, tmp_path: Path) -> None:
    captured: list[tuple[list[str], int]] = []

    class _FakeProc:
        def __init__(self, cmd, **kwargs) -> None:
            captured.append((list(cmd), int(kwargs.get("creationflags", 0))))
            self.stdout = None
            self.stdin = None
            self.stderr = None
            self.returncode = 0

        def poll(self):
            return 0

        def kill(self) -> None:
            return None

    monkeypatch.setattr(live_ffmpeg_bridge.subprocess, "Popen", _FakeProc)

    local_ts = tmp_path / "sample_clip.ts"
    local_ts.write_bytes(b"\x47" * 188)

    sess_file = LiveFFmpegRemuxSession(
        local_ts.as_uri(),
        public_only=False,
        audio_offset_ms=0,
        headers={"Referer": "https://example.com", "User-Agent": "TestUA"},
        http_proxy="http://127.0.0.1:8080",
        ffmpeg_exe="ffmpeg-mock",
    )
    try:
        cmd_file, flags_file = captured[-1]
        for forbidden in ("-reconnect", "-reconnect_streamed", "-reconnect_delay_max", "-rw_timeout", "-http_proxy", "-headers"):
            assert forbidden not in cmd_file, f"file:// remux must not pass {forbidden}: {cmd_file}"
        i_idx = cmd_file.index("-i")
        assert cmd_file[i_idx + 1] == _normalize_ffmpeg_input(local_ts.as_uri())
        assert not cmd_file[i_idx + 1].startswith("file://")
        if sys.platform == "win32":
            assert (flags_file & WIN_CREATE_NO_WINDOW) == WIN_CREATE_NO_WINDOW
    finally:
        sess_file.close()

    # HTTP(S) default branch still injects reconnect + rw_timeout + proxy + headers
    sess_http = LiveFFmpegRemuxSession(
        "https://93.184.216.34/live.m3u8",
        public_only=False,
        audio_offset_ms=0,
        headers={"Referer": "https://example.com"},
        http_proxy="http://127.0.0.1:8080",
        ffmpeg_exe="ffmpeg-mock",
    )
    try:
        cmd_http, _ = captured[-1]
        assert "-reconnect" in cmd_http
        assert "-rw_timeout" in cmd_http
        assert "-http_proxy" in cmd_http
        assert "-headers" in cmd_http
    finally:
        sess_http.close()


def test_live_mp4_recorder_double_start_safety_and_wait_finished_timeout_keeps_recording_alive(
    monkeypatch, tmp_path: Path
) -> None:
    spawned: list[object] = []

    class _ControllableProc:
        def __init__(self, cmd, **kwargs) -> None:
            self.cmd = list(cmd)
            self.creationflags = int(kwargs.get("creationflags", 0))
            self.stdin = SimpleNamespace(write=lambda _b: None, flush=lambda: None, close=lambda: None)
            self.stdout = None
            self.stderr = None
            self._done = threading.Event()
            self.returncode: int | None = None
            self.killed = False
            self.terminated = False
            spawned.append(self)

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            if self._done.wait(timeout=timeout):
                return self.returncode if self.returncode is not None else 0
            raise subprocess.TimeoutExpired(self.cmd, timeout or 0.0)

        def finish_cleanly(self, rc: int = 0) -> None:
            self.returncode = rc
            self._done.set()

        def terminate(self) -> None:
            self.terminated = True
            self.finish_cleanly(0)

        def kill(self) -> None:
            self.killed = True
            self.finish_cleanly(-9)

    monkeypatch.setattr(live_ffmpeg_bridge.subprocess, "Popen", _ControllableProc)

    out_ts = tmp_path / "live_rec.ts"
    rec = LiveMP4Recorder((tmp_path / "src.ts").as_uri(), out_ts, ffmpeg_exe="ffmpeg-mock")
    try:
        p1 = rec.start()
        assert p1 == out_ts
        assert len(spawned) == 1
        proc1 = spawned[0]
        assert rec.active is True
        if sys.platform == "win32":
            assert (proc1.creationflags & WIN_CREATE_NO_WINDOW) == WIN_CREATE_NO_WINDOW

        # Double-start while running MUST NOT spawn a second orphan process or overwrite _proc!
        p2 = rec.start()
        assert p2 == out_ts
        assert len(spawned) == 1
        assert rec._proc is proc1
        assert proc1.killed is False and proc1.terminated is False

        # wait_finished(timeout=0.05) on an active recording MUST return False and KEEP recording alive!
        res_poll = rec.wait_finished(timeout=0.05)
        assert res_poll is False
        assert rec.active is True
        assert rec._proc is proc1
        assert proc1.poll() is None
        assert proc1.killed is False and proc1.terminated is False

        # Once the process finishes naturally, wait_finished finalizes & returns (path, size, dur)
        out_ts.write_bytes(b"\x47" + b"\x00" * 187)
        proc1.finish_cleanly(0)
        res_done = rec.wait_finished(timeout=1.0)
        assert isinstance(res_done, tuple)
        assert res_done[0] == out_ts
        assert rec.active is False

        # Starting again after prior process exited cleanly spawns a fresh process without leaking prior
        rec.start()
        assert len(spawned) == 2
        assert rec.active is True
        rec.stop(cancel=True)
        assert rec.active is False
    finally:
        rec.stop(cancel=True)


def test_real_ffmpeg_file_uri_remux_default_branch_if_available(tmp_path: Path) -> None:
    exe = resolve_ffmpeg_exe()
    if not exe:
        pytest.skip("bundled ffmpeg not available")

    src_ts = tmp_path / "clip.ts"
    gen = subprocess.run(
        [
            exe,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:s=160x120:d=0.6:r=15",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=0.6",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-f",
            "mpegts",
            str(src_ts),
        ],
        capture_output=True,
        timeout=20,
        creationflags=live_ffmpeg_bridge.ffmpeg_creationflags(),
    )
    if gen.returncode != 0 or not src_ts.is_file():
        pytest.skip("could not synthesize clip.ts with local ffmpeg")

    sess = LiveFFmpegRemuxSession(src_ts.as_uri(), public_only=False, audio_offset_ms=0, ffmpeg_exe=exe)
    try:
        chunks = []
        for ch in sess.iter_chunks(8192):
            chunks.append(ch)
            if sum(len(c) for c in chunks) >= 188 * 4:
                break
        data = b"".join(chunks)
        assert len(data) >= 188
        assert data[0] == 0x47
    finally:
        sess.close()
