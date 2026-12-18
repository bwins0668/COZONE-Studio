"""Regression suite for v1.2.1 Live Hub comprehensive playback audit.

Covers:
1. LocalCinemaProxy radio streaming (audio/* Content-Type preservation, low-latency 4KB first chunk,
   duplicate Content-Type normalization, .pls/.m3u radio playlist following, no timeshift capture).
2. LocalCinemaProxy YouTube Live HLS segment routing (path containing /playlist/index.m3u8/.../file/seg.ts
   must NOT be misclassified as a playlist or rejected with 403).
3. live_probe mid-frame Icecast/Shoutcast MP3 & .pls playlist recognition without false positives.
4. live_youtube_resolver ID extraction, master HLS manifest selection, caching, offline detection, cancel.
5. LiveWebPlayerWidget replacing MediaCapturePanel (zero 网页嗅探 UI, Referer protection, media focus).
6. LiveHubPage zero-conflict switching (rapid A->B->C cancellation, probe pause during playback,
   radio stage activation, audio-only confirmation, player-aware failover watchdog, durable recents).
7. live_epg progressive cache trimming under MAX_EPG_CACHE_BYTES.
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
import threading
import time
from types import SimpleNamespace

import pytest
import requests

from cozone.core import live_epg, live_probe, live_youtube_resolver
from cozone.core.cinema_proxy import (
    LocalCinemaProxy,
    _extract_radio_playlist_url,
    _is_m3u8_url,
    _normalize_content_type,
    _proxy_filename,
)
from cozone.core.live_catalog import LiveChannel
from cozone.core.live_epg import EpgProgram, LiveEpgService
from cozone.core.live_health import LiveHealthStore
from cozone.core.live_youtube_resolver import (
    YouTubeLiveResolveResult,
    clear_youtube_resolve_cache,
    extract_youtube_video_id,
    is_youtube_live_embed_url,
    resolve_youtube_live_hls,
)
from cozone.core.settings import Settings
from cozone.gui.studio.live_web_player import LiveWebPlayerWidget, _prepare_embed_url


def _make_valid_mp3_frame() -> bytes:
    """Build one valid MPEG-1 Layer III 128kbps 44.1kHz stereo frame (417 bytes)."""
    # Header: 0xFF 0xFB (MPEG1, Layer3, no CRC), 0x90 (128kbps, 44100Hz, pad=0), 0x00 (stereo)
    return bytes([0xFF, 0xFB, 0x90, 0x00]) + (b"\x55" * 413)


def _make_ts_packet() -> bytes:
    """Build a valid 188-byte MPEG-TS packet."""
    return bytes([0x47, 0x40, 0x00, 0x10]) + (b"\xAA" * 184)


def test_cinema_proxy_url_classification_and_helpers():
    yt_seg = (
        "https://rr5---sn-ajoguc.googlevideo.com/videoplayback/id/abc/playlist/index.m3u8"
        "/sq/1560433/dur/5.000/file/seg.ts"
    )
    assert _is_m3u8_url(yt_seg) is False
    assert _proxy_filename(yt_seg, is_hls_segment=True) == "media.ts"

    yt_pl = "https://manifest.googlevideo.com/api/manifest/hls_playlist/id/abc/playlist/index.m3u8"
    assert _is_m3u8_url(yt_pl) is True
    assert _proxy_filename(yt_pl, is_hls_segment=True) == "playlist.m3u8"

    # Top-level direct radio URLs must NOT become chunk.ts
    assert _proxy_filename("https://playerservices.streamtheworld.com/api/livestream-redirect/977_80_SC") == "stream.bin"
    assert _proxy_filename("https://vinylstacks.uncool.club/vinyl-stacks.mp3") == "media.mp3"
    assert _proxy_filename("https://radio.example/live.ogg") == "media.ogg"
    # Disguised HLS segment inside m3u8 still becomes chunk.ts
    assert _proxy_filename("https://cdn.example/seg/001.png", is_hls_segment=True) == "chunk.ts"

    # Duplicate Content-Type normalization
    assert _normalize_content_type("audio/mpeg, audio/mpeg") == "audio/mpeg"
    assert _normalize_content_type("audio/aac") == "audio/aac"

    # .pls and plain .m3u radio playlist extraction
    pls = b"[playlist]\nNumberOfEntries=1\nFile1=https://stream.example/radio.mp3\nTitle1=Test\n"
    assert _extract_radio_playlist_url(pls, "https://radio.example/listen.pls") == "https://stream.example/radio.mp3"
    m3u = b"#EXTINF:-1,Station\nhttps://stream.example/live.aac\n"
    assert _extract_radio_playlist_url(m3u, "https://radio.example/listen.m3u") == "https://stream.example/live.aac"
    # HLS #EXTM3U and HTML must not be misread as radio playlists
    assert _extract_radio_playlist_url(b"#EXTM3U\n#EXT-X-VERSION:3\nseg1.ts\n", "https://a/b.m3u8") == ""
    assert _extract_radio_playlist_url(b"<html><body>Not radio</body></html>", "https://a/b.pls") == ""


def test_local_cinema_proxy_radio_low_latency_pls_and_yt_hls_segments():
    mp3_payload = _make_valid_mp3_frame() * 20  # ~8.3 KB (< 64 KB!)
    ts_payload = _make_ts_packet() * 4

    class _Upstream(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # noqa: A002
            return

        def do_GET(self):  # noqa: N802
            if self.path == "/radio/extensionless":
                self.send_response(200)
                self.send_header("Content-Type", "audio/mpeg, audio/mpeg")
                self.send_header("icy-name", "Test Radio")
                self.end_headers()
                # Only 5 KB — previously blocked forever / delayed waiting for 64 KB!
                self.wfile.write(mp3_payload[:5000])
                self.wfile.flush()
                return
            if self.path == "/radio/listen.pls":
                body = f"[playlist]\nFile1=http://127.0.0.1:{self.server.server_port}/radio/extensionless\n".encode()
                self.send_response(200)
                self.send_header("Content-Type", "audio/x-scpls")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/yt/sub.m3u8":
                base = f"http://127.0.0.1:{self.server.server_port}"
                body = (
                    "#EXTM3U\n"
                    "#EXT-X-VERSION:3\n"
                    "#EXT-X-TARGETDURATION:5\n"
                    "#EXTINF:5.0,\n"
                    f"{base}/videoplayback/playlist/index.m3u8/sq/100/file/seg.ts\n"
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/videoplayback/playlist/index.m3u8/sq/100/file/seg.ts":
                self.send_response(200)
                self.send_header("Content-Type", "video/MP2T")
                self.send_header("Content-Length", str(len(ts_payload)))
                self.end_headers()
                self.wfile.write(ts_payload)
                return
            self.send_error(404)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
    port = srv.server_port
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    proxy = LocalCinemaProxy()
    try:
        # 1) Extensionless Icecast radio stream preserves audio/mpeg & delivers immediately
        radio_proxy_url = proxy.register_stream(f"http://127.0.0.1:{port}/radio/extensionless", public_only=False)
        assert radio_proxy_url.endswith("/stream.bin")
        r = requests.get(radio_proxy_url, timeout=4)
        assert r.status_code == 200
        assert r.headers.get("Content-Type") == "audio/mpeg"
        assert r.content == mp3_payload[:5000]
        assert proxy.has_recent_stream_activity(radio_proxy_url, max_age_sec=5.0) is True

        # 2) .pls radio playlist transparently follows to audio/mpeg stream
        pls_proxy_url = proxy.register_stream(f"http://127.0.0.1:{port}/radio/listen.pls", public_only=False)
        r_pls = requests.get(pls_proxy_url, timeout=4)
        assert r_pls.status_code == 200
        assert r_pls.headers.get("Content-Type") == "audio/mpeg"
        assert r_pls.content == mp3_payload[:5000]

        # 3) YouTube-style HLS sub-playlist with /playlist/index.m3u8/.../file/seg.ts serves cleanly
        yt_proxy_url = proxy.register_stream(f"http://127.0.0.1:{port}/yt/sub.m3u8", public_only=False)
        r_m3u8 = requests.get(yt_proxy_url, timeout=4)
        assert r_m3u8.status_code == 200
        seg_lines = [ln.strip() for ln in r_m3u8.text.splitlines() if ln.strip().startswith("http://")]
        assert len(seg_lines) == 1
        assert "/media.ts?" in seg_lines[0]
        r_seg = requests.get(seg_lines[0], timeout=4)
        assert r_seg.status_code == 200
        assert r_seg.content == ts_payload
    finally:
        proxy.shutdown()
        srv.shutdown()
        srv.server_close()


def test_live_probe_midstream_mp3_and_pls_without_false_positives():
    # Mid-frame Icecast join: 155 arbitrary tail bytes + 3 valid MP3 frames
    midstream = (b"\x12\x34\x56\x78\x9a" * 31) + (_make_valid_mp3_frame() * 3)
    resp_ok = SimpleNamespace(status=200, content_type="audio/mpeg", body=midstream, body_truncated=True)
    ok, err = live_probe._valid_payload(resp_ok)
    assert ok is True and err == ""

    # Garbage bytes claiming audio/mpeg must STILL fail
    resp_bad = SimpleNamespace(status=200, content_type="audio/mpeg", body=b"\x01\x02\x03\x04" * 400, body_truncated=True)
    ok_bad, err_bad = live_probe._valid_payload(resp_bad)
    assert ok_bad is False and "结构无效" in err_bad

    # .pls radio playlist accepted
    pls = b"[playlist]\nNumberOfEntries=1\nFile1=https://stream.example/radio.mp3\n"
    resp_pls = SimpleNamespace(status=200, content_type="audio/x-scpls", body=pls, body_truncated=False)
    ok_pls, err_pls = live_probe._valid_payload(resp_pls)
    assert ok_pls is True and err_pls == ""


def test_youtube_live_resolver_id_manifest_cache_and_offline(monkeypatch):
    clear_youtube_resolve_cache()
    assert extract_youtube_video_id("https://www.youtube-nocookie.com/embed/r8N6IsoIkTk") == "r8N6IsoIkTk"
    assert extract_youtube_video_id("https://www.youtube.com/watch?v=QtXV_YsPeh4&t=5") == "QtXV_YsPeh4"
    assert extract_youtube_video_id("https://youtu.be/C6LcLuSlLuE") == "C6LcLuSlLuE"
    assert extract_youtube_video_id("https://www.youtube.com/live/rwS7fw307n4") == "rwS7fw307n4"
    assert is_youtube_live_embed_url("https://plus.nhk.jp/") is False

    calls = []

    class _FakeYDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download=False):
            calls.append(url)
            if "OFFLINE1234" in url:
                return {"title": "Ended Cam", "is_live": False, "live_status": "was_live", "formats": []}
            return {
                "title": "Venice 4K Live",
                "is_live": True,
                "live_status": "is_live",
                "manifest_url": "https://manifest.googlevideo.com/api/manifest/hls_variant/id/r8N6IsoIkTk/index.m3u8",
                "formats": [],
            }

    import yt_dlp

    monkeypatch.setattr(yt_dlp, "YoutubeDL", _FakeYDL)
    monkeypatch.setattr(live_youtube_resolver.live_catalog, "validate_public_http_url", lambda u: u)

    r1 = resolve_youtube_live_hls("https://www.youtube-nocookie.com/embed/r8N6IsoIkTk")
    assert r1.ok is True
    assert "manifest.googlevideo.com" in r1.hls_url
    assert r1.is_live is True
    assert len(calls) == 1

    # Cache hit avoids second yt-dlp invocation
    r2 = resolve_youtube_live_hls("https://www.youtube-nocookie.com/embed/r8N6IsoIkTk")
    assert r2.ok is True and r2.hls_url == r1.hls_url
    assert len(calls) == 1

    # Offline webcam cleanly flagged as offline=True
    r_off = resolve_youtube_live_hls("https://www.youtube-nocookie.com/embed/OFFLINE1234")
    assert r_off.ok is False and r_off.offline is True

    # Cancel event short-circuits before calling yt-dlp
    r_cancel = resolve_youtube_live_hls("https://www.youtube-nocookie.com/embed/CANCELLED11", cancel=lambda: True)
    assert r_cancel.ok is False and len(calls) == 2


def _ensure_qapp():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def test_live_web_player_replaces_sniffer_and_prepares_embed_urls():
    _ensure_qapp()
    assert "autoplay=1" in _prepare_embed_url("https://www.youtube-nocookie.com/embed/r8N6IsoIkTk")
    assert _prepare_embed_url("https://plus.nhk.jp/") == "https://plus.nhk.jp/"

    # Build without starting real Chromium renderer so unit test stays fast and deterministic
    w = LiveWebPlayerWidget(enable_webengine=False)
    try:
        texts = " ".join(lbl.text() for lbl in w.findChildren(type(w._title_lbl)))
        btn_texts = " ".join(btn.text() for btn in w.findChildren(type(w._ext_btn)))
        combined = texts + " " + btn_texts
        for forbidden in ("分析页面", "录制播放", "尚未分析", "保存所选", "网页嗅探"):
            assert forbidden not in combined
        w.set_channel_title("NHK 総合")
        w.url_edit.setText("https://plus.nhk.jp/")
        w.open_in_browser()
        assert w._current_url == "https://plus.nhk.jp/"
        w.cancel_capture()
    finally:
        w.close_capture()
        w.close()


def test_live_hub_page_webcam_native_hls_radio_stage_and_zero_conflict(tmp_path, monkeypatch):
    app = _ensure_qapp()
    from cozone.gui.studio.page_live import DEFAULT_FAILOVER_TIMEOUT_SEC, LiveHubPage

    class _FakeHost:
        def __init__(self):
            self.s = Settings()

    class _FakePlayer:
        def __init__(self):
            self.played = []
            self.audio_stage_calls = []
            self.prewarm_calls = []
            self.stopped = 0
            self.paused = 0
            self._live_mode = True
            self._actively_loading = False
            self._pos = 0

        def set_live_mode(self, enabled):
            self._live_mode = enabled

        def set_live_channel(self, title, status="LIVE"):
            pass

        def set_live_audio_stage(self, enabled, subtitle=""):
            self.audio_stage_calls.append((bool(enabled), str(subtitle)))

        def set_live_lines(self, lines, active_key=""):
            pass

        def set_live_proxy(self, url):
            pass

        def play_episode(self, item, route, ep, headers=None):
            self.played.append((item.title, ep.url))
            return True

        def stop_playback(self, keep_fullscreen=False):
            self.stopped += 1

        def pause_if_playing(self):
            self.paused += 1

        def is_playing(self):
            return True

        def is_actively_loading_or_buffering(self):
            return self._actively_loading

        def current_position_ms(self):
            return self._pos

        def prewarm_live_channel(self, url, headers=None):
            self.prewarm_calls.append(url)
            return url

        def shutdown(self):
            pass

    page = LiveHubPage(
        _FakeHost(),
        health_store=LiveHealthStore(tmp_path / "health.json"),
        epg_service=LiveEpgService(cache_path=tmp_path / "epg.json"),
        auto_probe=False,
    )
    try:
        assert page.failover_timeout_sec == pytest.approx(DEFAULT_FAILOVER_TIMEOUT_SEC)

        # 1) _ensure_browser returns LiveWebPlayerWidget (NOT MediaCapturePanel!)
        monkeypatch.setattr("cozone.gui.studio.live_web_player._HAS_WEBENGINE", False)
        browser = page._ensure_browser()
        assert isinstance(browser, LiveWebPlayerWidget)
        assert type(browser).__name__ != "MediaCapturePanel"

        # 2) Inject fake player widget for fast deterministic playback assertions
        from PySide6.QtWidgets import QWidget

        fake_player_w = QWidget(page.stage)
        fake = _FakePlayer()
        for attr in dir(fake):
            if not attr.startswith("__"):
                setattr(fake_player_w, attr, getattr(fake, attr))
        page._player = fake_player_w
        page.stage.addWidget(fake_player_w)

        # 3) Radio channel activates radio stage AND is NEVER hover-prewarmed
        radio_ch = LiveChannel(
            key="fl-radio-test1",
            name="Groove Salad",
            provider="Famelack Radio",
            country="美国",
            language="英语",
            category="广播电台",
            url="https://ice1.somafm.com/groovesalad-128-mp3",
            source_type="stream",
        )
        assert page.prewarm_channel(radio_ch) == ""
        assert fake.prewarm_calls == []

        page.play_channel(radio_ch)
        assert fake.played[-1] == ("Groove Salad", "https://ice1.somafm.com/groovesalad-128-mp3")
        assert fake.audio_stage_calls[-1][0] is True

        # 4) Player-aware failover watchdog grants active buffering grace when player reports active loading
        page._failover_timeout_sec = 0.2
        page._attempt_started_at = time.monotonic() - 0.5  # > 0.2s, < 10.0s
        fake_player_w.is_actively_loading_or_buffering = lambda: True
        page._playback_confirmed = False
        page._on_failover_watchdog_tick()
        assert page._current_channel is radio_ch  # NOT prematurely killed while buffering!

        # 5) YouTube webcam resolves via background worker -> native CinemaPlayerWidget HLS
        #    and saves durable youtube-nocookie URL in last_watched_channel!
        webcam_ch = LiveChannel(
            key="fl-webcams-venice",
            name="Grand Canal Venice",
            provider="Famelack Webcams",
            country="意大利",
            language="",
            category="街景",
            url="https://www.youtube-nocookie.com/embed/r8N6IsoIkTk",
            source_type="official_web",
        )

        def _fake_resolve(url, **kwargs):
            return YouTubeLiveResolveResult(
                ok=True,
                hls_url="https://manifest.googlevideo.com/api/manifest/hls_variant/id/r8N6IsoIkTk/index.m3u8",
                video_id="r8N6IsoIkTk",
                title="Venice Live",
                is_live=True,
            )

        monkeypatch.setattr("cozone.gui.studio.page_live.resolve_youtube_live_hls", _fake_resolve)
        page.play_channel(webcam_ch)
        deadline = time.monotonic() + 3.0
        while len(fake.played) < 2 and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.02)
        assert fake.played[-1][0] == "Grand Canal Venice"
        assert "manifest.googlevideo.com" in fake.played[-1][1]
        assert fake.audio_stage_calls[-1][0] is False
        # Confirm playback -> durable URL persisted in last_watched_snapshot, NOT expiring googlevideo manifest!
        page._on_playback_started()
        assert page._last_watched_snapshot is not None
        assert page._last_watched_snapshot["url"] == "https://www.youtube-nocookie.com/embed/r8N6IsoIkTk"
        assert page._last_watched_snapshot["source_type"] == "official_web"

        # 6) Rapid A -> B switching cancels A so stale resolve callback never hijacks B!
        slow_gate = threading.Event()
        cam_a = LiveChannel(
            key="fl-webcams-slowA",
            name="Slow Cam A",
            provider="Famelack Webcams",
            country="日本",
            language="",
            category="街景",
            url="https://www.youtube-nocookie.com/embed/SLOWCAMA123",
            source_type="official_web",
        )
        cam_b = LiveChannel(
            key="fl-webcams-fastB",
            name="Fast Cam B",
            provider="Famelack Webcams",
            country="意大利",
            language="",
            category="街景",
            url="https://www.youtube-nocookie.com/embed/FASTCAMB123",
            source_type="official_web",
        )

        def _raced_resolve(url, **kwargs):
            if "SLOWCAMA123" in url:
                slow_gate.wait(timeout=1.5)
                return YouTubeLiveResolveResult(
                    ok=True,
                    hls_url="https://manifest.googlevideo.com/api/manifest/hls_variant/id/SLOWCAMA123/index.m3u8",
                    video_id="SLOWCAMA123",
                    is_live=True,
                )
            return YouTubeLiveResolveResult(
                ok=True,
                hls_url="https://manifest.googlevideo.com/api/manifest/hls_variant/id/FASTCAMB123/index.m3u8",
                video_id="FASTCAMB123",
                is_live=True,
            )

        monkeypatch.setattr("cozone.gui.studio.page_live.resolve_youtube_live_hls", _raced_resolve)
        played_before = len(fake.played)
        page.play_channel(cam_a)
        page.play_channel(cam_b)
        slow_gate.set()
        deadline = time.monotonic() + 3.0
        while len(fake.played) <= played_before and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.02)
        for _ in range(10):
            app.processEvents()
            time.sleep(0.01)
        assert fake.played[-1][0] == "Fast Cam B"
        assert all(title != "Slow Cam A" for title, _u in fake.played[played_before:])

        # 7) Offline webcam shows friendly message instead of opening web sniffer
        offline_cam = LiveChannel(
            key="fl-webcams-off",
            name="Offline Cam",
            provider="Famelack Webcams",
            country="美国",
            language="",
            category="街景",
            url="https://www.youtube-nocookie.com/embed/OFFCAM12345",
            source_type="official_web",
        )
        monkeypatch.setattr(
            "cozone.gui.studio.page_live.resolve_youtube_live_hls",
            lambda url, **kw: YouTubeLiveResolveResult(ok=False, offline=True, error="该实景/直播当前未开播或已结束"),
        )
        page.play_channel(offline_cam)
        deadline = time.monotonic() + 2.0
        while page._is_resolving_youtube and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.02)
        assert page.stage.currentWidget() is page.placeholder
        assert "未开播" in page._failure_message

        # 8) pause_if_playing pauses BOTH player AND embedded web player (zero audio leak!)
        web_paused = []
        monkeypatch.setattr(browser, "pause_playback", lambda: web_paused.append(True))
        page.pause_if_playing()
        assert web_paused == [True]

        # 9) Synthetic Qt6 hideEvent during first QWebEngineView surface upgrade must NOT abort open_official
        from PySide6.QtGui import QHideEvent

        page._catalog_mode = "radio"
        official_nhk = LiveChannel(
            key="official-nhk",
            name="NHK 総合",
            provider="NHK",
            country="日本",
            language="日本語",
            category="官方",
            url="https://plus.nhk.jp/",
            source_type="official_web",
        )
        assert page._is_radio_channel(official_nhk) is False
        monkeypatch.setattr(browser, "_browser_supported", True)
        orig_open_in_browser = browser.open_in_browser

        def _open_with_synthetic_hide():
            page.hideEvent(QHideEvent())
            return orig_open_in_browser()

        monkeypatch.setattr(browser, "open_in_browser", _open_with_synthetic_hide)
        page.open_official(official_nhk)
        assert page._current_channel is official_nhk
        assert page.stage.currentWidget() is browser
        assert "实时电台广播" not in page.epg_now_lbl.text()

        # 10) Radio & webcam channels suppress TV XMLTV EPG lookup
        page._current_channel = radio_ch
        page._update_epg_and_detail_cards()
        assert "实时电台广播" in page.epg_now_lbl.text()
        page._current_channel = offline_cam
        page._update_epg_and_detail_cards()
        assert "实时实景镜头" in page.epg_now_lbl.text()
    finally:
        page.shutdown()
        page.close()


def test_live_web_player_youtube_embed_uses_https_iframe_wrapper():
    _ensure_qapp()
    w = LiveWebPlayerWidget(enable_webengine=False)
    try:
        captured = {}

        class _FakePage:
            def setAudioMuted(self, flag):
                captured["muted"] = flag

        class _FakeView:
            def setHtml(self, html, base_url):
                captured["html"] = html
                captured["base_url"] = base_url.toString()

            def setUrl(self, url):
                captured["url"] = url.toString()

        w._page = _FakePage()
        w._view = _FakeView()
        w.url_edit.setText("https://www.youtube-nocookie.com/embed/r8N6IsoIkTk")
        w.open_in_browser()
        assert captured.get("base_url") == "https://famelack.com/"
        assert "<iframe" in captured.get("html", "")
        assert "r8N6IsoIkTk" in captured.get("html", "")
        assert "url" not in captured
    finally:
        w.close_capture()
        w.close()


def test_live_epg_progressive_cache_trim_under_cap(tmp_path, monkeypatch):
    now = 1_800_000_000.0
    svc = LiveEpgService(cache_path=tmp_path / "epg_trim.json")
    try:
        with svc._lock:
            svc._channels["ch1"] = {"names": ["Test TV"], "icon": ""}
            # 100 programs spanning 100 hours -> exceeds tight cap unless trimmed to shorter horizon
            svc._programmes["ch1"] = [
                EpgProgram(
                    title=f"Program {i} " + ("X" * 180),
                    start_ts=now + i * 3600.0,
                    stop_ts=now + (i + 1) * 3600.0,
                )
                for i in range(100)
            ]
        # Tighten cap so untrimmed (~25 KB) exceeds cap, while 6h-12h trimmed (<4 KB) fits cleanly
        monkeypatch.setattr(live_epg, "MAX_EPG_CACHE_BYTES", 8000)
        saved = svc.save_cache(now_ts=now)
        assert saved is True
        assert svc.cache_path.is_file()
        assert svc.cache_path.stat().st_size <= 8000
    finally:
        svc.shutdown()


def test_live_ui_files_have_no_bom_crlf_or_hardcoded_hex_colors():
    root = Path(__file__).resolve().parents[1]
    hex_re = re.compile(r"#[0-9a-fA-F]{6}\b")
    for rel in (
        "cozone/gui/studio/page_live.py",
        "cozone/gui/studio/live_web_player.py",
        "cozone/core/live_youtube_resolver.py",
    ):
        raw = (root / rel).read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"BOM found in {rel}"
        assert b"\r\n" not in raw, f"CRLF found in {rel}"
        text = raw.decode("utf-8")
        assert not hex_re.search(text), f"Hardcoded hex color found in {rel}"
