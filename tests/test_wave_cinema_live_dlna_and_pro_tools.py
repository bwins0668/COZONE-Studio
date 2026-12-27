"""Comprehensive offline verification for Worker 3:
- Cinema VOD, Live TV, LocalCinemaProxy bug fixes & security hardening
- 1-Click DLNA / UPnP Smart-TV Casting
- Theater Pro Toolkit (SleepTimer, FrameTransform, AbLoop, FrameStepper, BookmarkList)
"""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
import socket
import threading
import time
from types import SimpleNamespace

import pytest
import requests
from PySide6.QtCore import QEvent, QObject, Qt, Signal
from PySide6.QtGui import QKeyEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QListWidget, QMenu, QPushButton

from cozone.core import cinema_proxy as cp
from cozone.core import dlna_cast, live_catalog
from cozone.core.cinema_models import CinemaItem, PlayEpisode, PlayRoute
from cozone.core.cinema_proxy import LocalCinemaProxy, rewrite_m3u8_manifest
from cozone.core.live_catalog import LiveChannel, PublicHTTPURLError
from cozone.core.live_epg import ChannelEpgSnapshot, EpgProgram
from cozone.core.live_ffmpeg_bridge import LiveMP4Recorder
from cozone.gui.studio.cinema_player import CinemaPlayerWidget
from cozone.gui.studio.cinema_poster_wall import _CinemaHeroBanner, _PosterCache
from cozone.gui.studio.cinema_sources_dialog import CinemaSourcesPanel
from cozone.gui.studio.page_cinema import CinemaHubPage
from cozone.gui.studio.page_live import LiveHubPage
from cozone.gui.studio.pip_window import MiniPiPWindow
from cozone.gui.studio.theme import studio_theme


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _wait_until(qapp, pred, timeout_s: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        qapp.processEvents()
        if pred():
            return True
        time.sleep(0.02)
    qapp.processEvents()
    return bool(pred())


class _FakeHost:
    def __init__(self, out_dir: Path):
        self.s = SimpleNamespace(
            out_dir=str(out_dir),
            proxy_for=lambda _scope="sites": "",
            live_proxy_url="",
            proxy="",
        )
        self.toasts: list[str] = []

        class _Sig:
            def __init__(self, sink):
                self._sink = sink

            def emit(self, msg):
                self._sink.append(str(msg))

        self.toast_requested = _Sig(self.toasts)


class _FakeMediaPlayer(QObject):
    playbackStateChanged = Signal(object)
    positionChanged = Signal(int)
    durationChanged = Signal(int)
    mediaStatusChanged = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.sources: list[str] = []
        self.playing = False
        self.stopped = False
        self.paused = False
        self.pos = 0
        self.dur = 300_000
        self.rate = 1.0
        self._sink = None

    def setSource(self, url):
        self.sources.append(url.toString() if hasattr(url, "toString") else str(url))

    def play(self):
        self.playing = True
        self.paused = False
        self.stopped = False
        self.playbackStateChanged.emit(self.playbackState())

    def pause(self):
        self.playing = False
        self.paused = True
        self.playbackStateChanged.emit(self.playbackState())

    def stop(self):
        self.playing = False
        self.stopped = True
        self.playbackStateChanged.emit(self.playbackState())

    def playbackState(self):
        from PySide6.QtMultimedia import QMediaPlayer

        if self.playing:
            return QMediaPlayer.PlaybackState.PlayingState
        if self.paused:
            return QMediaPlayer.PlaybackState.PausedState
        return QMediaPlayer.PlaybackState.StoppedState

    def setPlaybackRate(self, rate: float):
        self.rate = float(rate)

    def position(self) -> int:
        return int(self.pos)

    def duration(self) -> int:
        return int(self.dur)

    def setPosition(self, ms: int):
        self.pos = int(ms)

    def hasVideo(self) -> bool:
        return True

    def metaData(self):
        return SimpleNamespace(value=lambda _k: 0, Key=SimpleNamespace(VideoFrameRate="fps"))

    def videoSink(self):
        return self._sink

    def setVideoSink(self, sink):
        self._sink = sink

    def setVideoOutput(self, _widget):
        self._sink = None


def _start_local_http_server(handler_cls):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    srv.daemon_threads = True
    port = int(srv.server_address[1])
    th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    th.start()
    return srv, port


# ==============================================================================
# A.1 Live Timeshift no-410 Stream cancelled
# ==============================================================================
def test_timeshift_abort_stream_sockets_cancel_stream_false_no_410(qapp):
    proxy = LocalCinemaProxy()
    try:
        url = proxy.register_stream("https://93.184.216.34/live/index.m3u8", public_only=False)
        tok = proxy._extract_token(url)
        reg = proxy._get_stream(tok)
        assert reg is not None
        reg.is_live = True
        reg.target_duration = 5.0
        for i in range(10):
            reg.timeshift_ring[f"https://93.184.216.34/live/seg_{i}.ts"] = {
                "dur": 5.0,
                "seq": 100 + i,
                "data": b"\x47" * 188 * 3,
                "ctype": "video/mp2t",
                "size": 188 * 3,
            }

        gen_before = reg.prefetch_gen
        proxy.abort_stream_sockets(url, cancel_stream=False)
        assert reg.cancelled is False
        assert reg.prefetch_gen == gen_before + 1

        # Immediate timeshift request MUST return 200 OK (not 410 Stream cancelled!)
        r = requests.get(f"{url}?timeshift=15", timeout=3.0)
        assert r.status_code == 200
        assert "#EXTM3U" in r.text
        assert "/seg/" in r.text

        # Default cancel_stream=True still cancels and returns 410
        proxy.abort_stream_sockets(url)
        assert reg.cancelled is True
        r410 = requests.get(f"{url}?timeshift=15", timeout=3.0)
        assert r410.status_code == 410
    finally:
        proxy.stop()


def test_player_set_live_timeshift_uses_cancel_stream_false(qapp, tmp_path):
    host = _FakeHost(tmp_path)
    player = CinemaPlayerWidget(host, live_mode=True)
    try:
        fake_mp = _FakeMediaPlayer(player)
        player._mp = fake_mp
        url = player._proxy.register_stream("https://93.184.216.34/live/ch.m3u8", public_only=False)
        tok = player._proxy._extract_token(url)
        reg = player._proxy._get_stream(tok)
        assert reg is not None
        reg.is_live = True
        for i in range(8):
            reg.timeshift_ring[f"https://93.184.216.34/live/s{i}.ts"] = {
                "dur": 4.0,
                "seq": 20 + i,
                "data": b"\x47" * 188 * 3,
                "ctype": "video/mp2t",
                "size": 188 * 3,
            }
        player._base_live_proxy_url = url
        player._cur_proxy_url = url

        res = player.set_live_timeshift(15)
        assert res == 15
        assert reg.cancelled is False
        r = requests.get(player._cur_proxy_url, timeout=3.0)
        assert r.status_code == 200
        assert "#EXTM3U" in r.text
    finally:
        player.shutdown()


# ==============================================================================
# A.2 QueuedConnection on subtitle FnWorker
# ==============================================================================
def test_subtitle_worker_delivers_on_gui_thread(qapp, tmp_path):
    from cozone.core.cinema_subtitles import SubtitleCue, SubtitleTrack

    host = _FakeHost(tmp_path)
    player = CinemaPlayerWidget(host)
    main_tid = threading.get_ident()
    observed: list[tuple[int, int]] = []
    try:
        orig_loaded = player._on_ext_sub_loaded

        def _spy_loaded(*args, **kwargs):
            observed.append((threading.get_ident(), main_tid))
            return orig_loaded(*args, **kwargs)

        player._on_ext_sub_loaded = _spy_loaded  # type: ignore[method-assign]

        def _fake_fetch(_u, **_kw):
            return SubtitleTrack(
                cues=(SubtitleCue(start_ms=0, end_ms=5000, text="Hello"),),
                source_name="TestSub",
            )

        player.set_external_subtitles(
            [("zh", "中文字幕", "https://subs.example.com/1.srt")],
            fetcher=_fake_fetch,
        )
        assert player.select_external_subtitle(0) is True
        assert _wait_until(qapp, lambda: bool(observed), timeout_s=3.0)
        assert observed[0][0] == main_tid
        assert player._sub_track is not None
    finally:
        player.shutdown()


# ==============================================================================
# A.3 SSRF in LiveMP4Recorder, _serve_remux loopback proxy, EPG scheduled recorder
# ==============================================================================
def test_live_mp4_recorder_ssrf_blocks_private_and_allows_proxy_and_local(tmp_path):
    out = tmp_path / "rec.mp4"
    for bad in (
        "http://169.254.169.254/latest/meta-data/",
        "http://192.168.1.5/stream.m3u8",
        "http://10.0.0.1/live.ts",
        "http://localhost:8080/live.m3u8",
        "http://127.0.0.1:8080/admin/secret",
    ):
        with pytest.raises(PublicHTTPURLError):
            LiveMP4Recorder(bad, out, ffmpeg_exe="ffmpeg-fake")

    # Loopback LocalCinemaProxy routes, public IP, and file:// / local paths are allowed
    rec_proxy = LiveMP4Recorder("http://127.0.0.1:19876/stream/tok123/playlist.m3u8", out, ffmpeg_exe="ffmpeg-fake")
    assert rec_proxy.url.startswith("http://127.0.0.1:19876/stream/")
    rec_pub = LiveMP4Recorder("https://93.184.216.34/live.m3u8", out, ffmpeg_exe="ffmpeg-fake")
    assert rec_pub.url == "https://93.184.216.34/live.m3u8"
    rec_file = LiveMP4Recorder((tmp_path / "local.ts").as_uri(), out, ffmpeg_exe="ffmpeg-fake")
    assert rec_file.url.startswith("file:")


def test_serve_remux_routes_ffmpeg_through_local_proxy(monkeypatch):
    from cozone.core import live_ffmpeg_bridge

    seen_calls: list[dict] = []

    class _FakeRemux:
        def __init__(self, url, *, headers=None, public_only=True, http_proxy=None, **_kw):
            seen_calls.append({"url": url, "headers": headers, "public_only": public_only, "http_proxy": http_proxy})
            self.closed = False

        def iter_chunks(self, _sz=32768):
            yield b"\x47" * 188

        def close(self):
            self.closed = True

    monkeypatch.setattr(live_ffmpeg_bridge, "LiveFFmpegRemuxSession", _FakeRemux)

    proxy = LocalCinemaProxy()
    try:
        remux_url = proxy.register_remux_stream(
            "https://93.184.216.34/live.m3u8",
            headers={"Referer": "https://93.184.216.34/"},
            public_only=True,
        )
        r = requests.get(remux_url, timeout=3.0)
        assert r.status_code == 200
        assert r.content == b"\x47" * 188
        assert len(seen_calls) == 1
        # Must pass loopback /stream/ proxy URL, never raw upstream URL directly to ffmpeg!
        assert seen_calls[0]["url"].startswith(f"http://127.0.0.1:{proxy.port}/stream/")
        assert seen_calls[0]["public_only"] is False
    finally:
        proxy.stop()


def test_epg_scheduled_recorder_uses_proxy_and_stops_on_shutdown(qapp, tmp_path, monkeypatch):
    from cozone.core import live_ffmpeg_bridge

    created_recorders: list[object] = []

    class _FakeRecorder:
        def __init__(self, url, output_path, headers=None, ffmpeg_exe=None):
            self.url = url
            self.output_path = Path(output_path)
            self.headers = headers
            self.started = False
            self.stopped = False
            created_recorders.append(self)

        def start(self):
            self.started = True
            return self.output_path

        def stop(self):
            self.stopped = True
            return self.output_path, 0, 0.0

    monkeypatch.setattr(live_ffmpeg_bridge, "LiveMP4Recorder", _FakeRecorder)

    host = _FakeHost(tmp_path)
    now_ts = time.time()
    ch = LiveChannel(
        key="ch-epg-1",
        name="CCTV1",
        provider="test",
        country="中国大陆",
        language="中文",
        category="综合",
        url="https://93.184.216.34/cctv1/index.m3u8",
        source_type="hls",
        referrer="https://93.184.216.34/",
    )
    page = LiveHubPage(host, auto_probe=False)
    page._channels = [ch]
    try:
        prog = EpgProgram(title="晚间新闻", start_ts=now_ts + 0.01, stop_ts=now_ts + 3600.0)
        monkeypatch.setattr(
            page.epg_service,
            "get_snapshot",
            lambda _c: ChannelEpgSnapshot(now_playing=None, next_playing=prog),
        )
        assert page.schedule_next_program(ch, record=True) is True
        rem_key = f"{ch.key}:{int(prog.start_ts)}"
        page._on_epg_reminder_fired(rem_key)

        assert len(created_recorders) == 1
        rec = created_recorders[0]
        assert rec.started is True
        # Must go through LocalCinemaProxy, never raw channel.url
        assert rec.url.startswith("http://127.0.0.1:") and "/stream/" in rec.url
        assert rec in page._scheduled_recorders

        page.shutdown()
        assert rec.stopped is True
        assert page._scheduled_recorders == []
    finally:
        page.shutdown()


# ==============================================================================
# A.4 Cross-Origin Cookie / Authorization Header Strip
# ==============================================================================
def test_cross_origin_cookie_and_authorization_stripped():
    # Direct helper check (case-insensitive)
    hdrs = {
        "User-Agent": "TestUA",
        "Cookie": "sid=secret",
        "AUTHORIZATION": "Bearer topsecret",
        "Referer": "https://a.example.com/",
    }
    same = cp._strip_cross_origin_auth_headers(hdrs, "https://a.example.com/m.m3u8", "https://a.example.com/s1.ts")
    assert "Cookie" in same and "AUTHORIZATION" in same

    cross = cp._strip_cross_origin_auth_headers(hdrs, "https://a.example.com/m.m3u8", "https://cdn-b.example.net/s1.ts")
    assert "Cookie" not in cross and "AUTHORIZATION" not in cross
    assert cross["User-Agent"] == "TestUA"

    # End-to-end proxy test: 127.0.0.1 origin vs localhost target (different hostnames!)
    received_headers: list[dict[str, str]] = []

    class _UpHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_GET(self):
            received_headers.append({k.lower(): v for k, v in self.headers.items()})
            if self.path == "/redir":
                self.send_response(302)
                self.send_header("Location", f"http://localhost:{self.server.server_address[1]}/after_redir.ts")
                self.end_headers()
                return
            body = b"\x47" * 188 * 3
            self.send_response(200)
            self.send_header("Content-Type", "video/mp2t")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv, up_port = _start_local_http_server(_UpHandler)
    proxy = LocalCinemaProxy()
    try:
        stream_url = proxy.register_stream(
            f"http://127.0.0.1:{up_port}/index.m3u8",
            headers={"Cookie": "token=abc", "Authorization": "Bearer xyz"},
            public_only=False,
        )
        tok = proxy._extract_token(stream_url)

        # 1) Same-origin /seg -> keeps Cookie & Authorization
        same_seg = proxy._seg_proxy_url(tok, f"http://127.0.0.1:{up_port}/seg0.ts")
        r1 = requests.get(same_seg, timeout=3.0)
        assert r1.status_code == 200
        assert received_headers[-1].get("cookie") == "token=abc"
        assert received_headers[-1].get("authorization") == "Bearer xyz"

        # 2) Cross-origin /seg (localhost != 127.0.0.1) -> strips Cookie & Authorization
        cross_seg = proxy._seg_proxy_url(tok, f"http://localhost:{up_port}/seg1.ts")
        r2 = requests.get(cross_seg, timeout=3.0)
        assert r2.status_code == 200
        assert "cookie" not in received_headers[-1]
        assert "authorization" not in received_headers[-1]

        # 3) Cross-host 302 redirect (127.0.0.1 -> localhost) -> strips Cookie & Authorization on 2nd hop
        received_headers.clear()
        redir_seg = proxy._seg_proxy_url(tok, f"http://127.0.0.1:{up_port}/redir")
        r3 = requests.get(redir_seg, timeout=3.0)
        assert r3.status_code == 200
        assert len(received_headers) == 2
        assert received_headers[0].get("cookie") == "token=abc"
        assert "cookie" not in received_headers[1]
        assert "authorization" not in received_headers[1]

        # 4) Child playlist on different hostname strips Cookie & Authorization in child_reg.headers
        reg = proxy._get_stream(tok)
        child_reg = proxy._register_child_stream(reg, f"http://localhost:{up_port}/variant.m3u8")
        assert all(k.lower() not in ("cookie", "authorization") for k in child_reg.headers)
    finally:
        proxy.stop()
        srv.shutdown()
        srv.server_close()


# ==============================================================================
# A.5 Active Stream Pinning vs Hover-Prewarm Eviction
# ==============================================================================
def test_active_stream_pinned_against_hover_prewarm_eviction(qapp, tmp_path):
    proxy = LocalCinemaProxy()
    try:
        active_url = proxy.register_stream("https://93.184.216.34/active.m3u8", public_only=False)
        active_tok = proxy._extract_token(active_url)
        active_reg = proxy._get_stream(active_tok)
        child_reg = proxy._register_child_stream(active_reg, "https://93.184.216.34/active_720.m3u8")
        proxy.pin_stream(active_url)

        # Register 80 unpinned hover-prewarm / audio / remux streams (> 64 capacity)
        for i in range(70):
            proxy.register_stream(
                f"https://93.184.216.34/hover_{i}.m3u8",
                clear_seg_cache=False,
                public_only=False,
            )
        proxy.register_audio_stream("https://93.184.216.34/track.flac")
        proxy.register_remux_stream("https://93.184.216.34/remux.m3u8", public_only=False)

        # Active stream AND its child variant MUST still be registered!
        assert proxy._get_stream(active_tok) is active_reg
        assert proxy._get_stream(child_reg.token) is child_reg

        # After unpinning, new registrations can evict it once it's oldest
        proxy.unpin_stream(active_url)
        active_reg.last_access_ts = 0.0
        child_reg.last_access_ts = 0.0
        for i in range(10):
            proxy.register_stream(
                f"https://93.184.216.34/new_{i}.m3u8",
                clear_seg_cache=False,
                public_only=False,
            )
        assert proxy._get_stream(active_tok) is None
    finally:
        proxy.stop()


def test_cinema_player_pins_and_unpins_active_stream(qapp, tmp_path):
    host = _FakeHost(tmp_path)
    player = CinemaPlayerWidget(host)
    try:
        fake_mp = _FakeMediaPlayer(player)
        player._mp = fake_mp
        ep = PlayEpisode(name="第1集", url="https://93.184.216.34/ep1.m3u8", index=0)
        rt = PlayRoute(name="路线1", source_id="s1", source_name="S1", episodes=(ep,))
        item = CinemaItem(key="k1", title="测试片", source_id="s1", source_name="S1", routes=(rt,))

        assert player.play_episode(item, rt, ep) is True
        tok = player._proxy._extract_token(player._cur_proxy_url)
        assert tok in player._proxy._pinned_roots

        player.stop_playback()
        assert tok not in player._proxy._pinned_roots
    finally:
        player.shutdown()


# ==============================================================================
# A.6 Atomic .mp4.part Episode Caching + Dedicated Proxy Token + Delete/Re-Cache
# ==============================================================================
def test_cinema_episode_cache_atomic_part_and_no_poisoning(qapp, tmp_path, monkeypatch):
    from cozone.core import live_ffmpeg_bridge

    host = _FakeHost(tmp_path)
    page = CinemaHubPage(host)
    try:
        ep = PlayEpisode(name="第01集", url="https://93.184.216.34/ep1.m3u8", index=0)
        rt = PlayRoute(name="主线", source_id="s1", source_name="S1", episodes=(ep,))
        item = CinemaItem(key="k_cache", title="测试剧集", source_id="s1", source_name="S1", routes=(rt,))
        page._cur_item = item
        page._cur_route_idx = 0
        page._cur_ep_idx = 0
        page.player._cur_proxy_url = "http://127.0.0.1:12345/stream/PLAYER_OWN_TOK/playlist.m3u8"

        recorded_urls: list[str] = []
        recorded_paths: list[Path] = []
        mode = {"rc": 1, "size": 512 * 1024}

        class _MockRec:
            def __init__(self, url, output_path, **_kw):
                self.url = url
                self.output_path = Path(output_path)
                self.active = False
                self.returncode = mode["rc"]
                recorded_urls.append(url)
                recorded_paths.append(self.output_path)

            def start(self):
                self.output_path.parent.mkdir(parents=True, exist_ok=True)
                self.output_path.write_bytes(b"0" * mode["size"])
                return self.output_path

            def stop(self):
                sz = self.output_path.stat().st_size if self.output_path.is_file() else 0
                return self.output_path, sz, 2.0

        monkeypatch.setattr(live_ffmpeg_bridge, "LiveMP4Recorder", _MockRec)

        # Case 1: non-zero returncode -> MUST NOT poison final .mp4, MUST unlink .mp4.part!
        out_path = page._local_cache_path(item, ep)
        part_path = out_path.with_suffix(".mp4.part")
        page._cache_current_episode_local()
        assert _wait_until(qapp, lambda: page.local_cache_btn.isEnabled(), timeout_s=3.0)
        assert recorded_urls[-1] != page.player._cur_proxy_url
        assert "/stream/" in recorded_urls[-1]
        assert recorded_paths[-1] == part_path
        assert not out_path.exists()
        assert not part_path.exists()

        # Case 2: returncode == 0 and size > 256KB -> atomic replace to .mp4!
        mode["rc"] = 0
        mode["size"] = 300 * 1024
        page._cache_current_episode_local()
        assert _wait_until(qapp, lambda: page.local_cache_btn.isEnabled(), timeout_s=3.0)
        assert out_path.is_file() and out_path.stat().st_size == 300 * 1024
        assert not part_path.exists()
        assert page._has_local_cache(item, ep) == out_path

        # Case 3: Delete & re-cache
        assert page.delete_episode_cache(item, ep) is True
        assert not out_path.exists()
        mode["size"] = 320 * 1024
        page.recache_current_episode_local()
        assert _wait_until(qapp, lambda: page.local_cache_btn.isEnabled(), timeout_s=3.0)
        assert out_path.is_file() and out_path.stat().st_size == 320 * 1024
    finally:
        page.shutdown()


# ==============================================================================
# A.7.1 DNS _EGRESS_DEADLINE
# ==============================================================================
def test_validate_public_http_url_respects_egress_deadline(monkeypatch):
    def _slow_getaddrinfo(*_args, **_kwargs):
        time.sleep(2.0)
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", 443))]

    monkeypatch.setattr(live_catalog.socket, "getaddrinfo", _slow_getaddrinfo)
    cp._EGRESS_DEADLINE.value = time.monotonic() + 0.15
    t0 = time.monotonic()
    try:
        with pytest.raises(PublicHTTPURLError):
            live_catalog.validate_public_http_url("https://dead-iptv-domain.example.invalid/live.m3u8")
        elapsed = time.monotonic() - t0
        assert elapsed < 1.0
    finally:
        cp._EGRESS_DEADLINE.value = None


# ==============================================================================
# A.7.2 Multi-Variant HLS Child->Parent Health & Timeshift RAM Sync
# ==============================================================================
def test_multivariant_child_health_and_timeshift_ram_sync():
    proxy = LocalCinemaProxy()
    try:
        root_url = proxy.register_stream("https://93.184.216.34/master.m3u8", public_only=False)
        root_tok = proxy._extract_token(root_url)
        root_reg = proxy._get_stream(root_tok)
        child_reg = proxy._register_child_stream(root_reg, "https://93.184.216.34/v1080/index.m3u8")

        # Shared timeshift RAM box
        assert root_reg._timeshift_ram_box is child_reg._timeshift_ram_box
        proxy._store_timeshift_segment_bytes(child_reg, "https://93.184.216.34/v1080/s1.ts", b"\x47" * 2048)
        assert child_reg.timeshift_ram_bytes == 2048
        assert root_reg.timeshift_ram_bytes == 2048

        # Propagated health metrics
        with proxy._lock:
            proxy._sync_health_to_root_locked(
                child_reg,
                seg_err_delta=3,
                manifest_status=503,
                manifest_error="HTTP 503",
                seq_rollback=True,
                media_seq=42,
            )
        hint = proxy.stream_health_hint(root_url)
        assert hint["consecutive_seg_errors"] == 3
        assert hint["manifest_http_status"] == 503
        assert hint["last_manifest_error"] == "HTTP 503"
        assert hint["seq_rollbacks"] == 1
        assert hint["last_media_seq"] == 42
    finally:
        proxy.stop()


# ==============================================================================
# A.7.3 AES-128 Implicit-IV Ad-Strip Preservation (RFC 8216 §5.2)
# ==============================================================================
def test_aes128_implicit_iv_preserved_after_ad_strip():
    manifest = (
        "#EXTM3U\n"
        "#EXT-X-VERSION:3\n"
        "#EXT-X-TARGETDURATION:6\n"
        "#EXT-X-MEDIA-SEQUENCE:10\n"
        '#EXT-X-KEY:METHOD=AES-128,URI="https://cdn.example.com/enc.key"\n'
        "#EXTINF:6.0,\n"
        "https://cdn.example.com/main/seg0.ts\n"
        "#EXTINF:6.0,\n"
        "https://cdn.example.com/main/seg1.ts\n"
        "#EXTINF:6.0,\n"
        "https://cdn.example.com/main/seg2.ts\n"
        "#EXTINF:6.0,\n"
        "https://cdn.example.com/main/seg3.ts\n"
        "#EXT-X-DISCONTINUITY\n"
        "#EXTINF:5.0,\n"
        "https://ad.tracker.example.net/ads/ad0.ts\n"
        "#EXTINF:5.0,\n"
        "https://ad.tracker.example.net/ads/ad1.ts\n"
        "#EXT-X-DISCONTINUITY\n"
        "#EXTINF:6.0,\n"
        "https://cdn.example.com/main/seg4.ts\n"
        "#EXTINF:6.0,\n"
        "https://cdn.example.com/main/seg5.ts\n"
        "#EXT-X-ENDLIST\n"
    )
    stats: dict[str, int | float] = {}
    rewritten, has_drm = rewrite_m3u8_manifest(
        manifest,
        "https://cdn.example.com/main/index.m3u8",
        sign_url_fn=lambda u, **_kw: f"http://127.0.0.1:9999/p?u={u}",
        filter_discontinuity_ads=True,
        stats_out=stats,
    )
    assert has_drm is False
    assert stats["ads_stripped_segments"] == 2
    assert "ad0.ts" not in rewritten and "ad1.ts" not in rewritten
    # seg4 had original seq 10 + 6 = 16 (0x10), seg5 had original seq 10 + 7 = 17 (0x11)
    assert f"IV=0x{16:032x}" in rewritten
    assert f"IV=0x{17:032x}" in rewritten
    # Ensure each explicit IV appears right before its corresponding post-ad segment
    lines = rewritten.splitlines()
    idx_seg4 = next(i for i, ln in enumerate(lines) if "seg4.ts" in ln)
    idx_seg5 = next(i for i, ln in enumerate(lines) if "seg5.ts" in ln)
    assert f"IV=0x{16:032x}" in "\n".join(lines[max(0, idx_seg4 - 2) : idx_seg4])
    assert f"IV=0x{17:032x}" in "\n".join(lines[max(0, idx_seg5 - 2) : idx_seg5])


# ==============================================================================
# A.7.4 206 Content-Range Framing when fake PNG header stripped from TS chunk
# ==============================================================================
def test_206_content_range_adjusted_when_fake_png_header_stripped():
    fake_png_prefix = b"\x89PNG\r\n\x1a\n" + (b"\x00" * 56)  # 64 bytes
    ts_payload = b"".join(b"\x47" + bytes([i % 256]) * 187 for i in range(6))  # 1128 bytes
    full_body = fake_png_prefix + ts_payload  # 1192 bytes

    class _RangeHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_GET(self):
            if self.path == "/partial.ts":
                # Partial slice 0..799 of 1192
                chunk = full_body[:800]
                self.send_response(206)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(chunk)))
                self.send_header("Content-Range", f"bytes 0-{len(chunk) - 1}/{len(full_body)}")
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()
                self.wfile.write(chunk)
                return
            # Full 0..1191/1192 as 206
            self.send_response(206)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(full_body)))
            self.send_header("Content-Range", f"bytes 0-{len(full_body) - 1}/{len(full_body)}")
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            self.wfile.write(full_body)

    srv, up_port = _start_local_http_server(_RangeHandler)
    proxy = LocalCinemaProxy()
    try:
        surl = proxy.register_stream(f"http://127.0.0.1:{up_port}/index.m3u8", public_only=False)
        tok = proxy._extract_token(surl)

        # Partial 206 -> Content-Range & Content-Length both adjusted by -64
        p_url = proxy._seg_proxy_url(tok, f"http://127.0.0.1:{up_port}/partial.ts")
        r1 = requests.get(p_url, headers={"Range": "bytes=0-799"}, timeout=3.0)
        assert r1.status_code == 206
        assert r1.content.startswith(b"\x47")
        assert len(r1.content) == 800 - 64
        assert int(r1.headers["Content-Length"]) == 800 - 64
        assert r1.headers["Content-Range"] == f"bytes 0-{800 - 64 - 1}/{len(full_body) - 64}"

        # Full 0..end/total 206 -> downgraded cleanly to 200 without mismatched Content-Range
        f_url = proxy._seg_proxy_url(tok, f"http://127.0.0.1:{up_port}/full.ts")
        r2 = requests.get(f_url, headers={"Range": "bytes=0-"}, timeout=3.0)
        assert r2.status_code == 200
        assert "Content-Range" not in r2.headers
        assert r2.content == ts_payload
        assert int(r2.headers["Content-Length"]) == len(ts_payload)
    finally:
        proxy.stop()
        srv.shutdown()
        srv.server_close()


# ==============================================================================
# A.7.5 MiniPiPWindow closeEvent, initial mute sync, playbackStateChanged & set_title
# ==============================================================================
def test_pip_window_close_event_mute_sync_state_sync_and_set_title(qapp, tmp_path):
    host = _FakeHost(tmp_path)
    player = CinemaPlayerWidget(host)
    pip = MiniPiPWindow()
    closed_events: list[str] = []
    pip.closed_by_user.connect(closed_events.append)
    try:
        fake_mp = _FakeMediaPlayer(player)
        player._mp = fake_mp
        player.mute_btn.setChecked(True)

        pip.attach("cinema", player, "影片 A · 第1集")
        assert pip.is_active is True
        assert pip.title_lbl.text() == "影片 A · 第1集"
        assert pip._mp_connected is fake_mp

        # playbackStateChanged syncs play/pause icon without crashing
        fake_mp.play()
        qapp.processEvents()
        fake_mp.pause()
        qapp.processEvents()

        # set_title updates title cleanly
        pip.set_title("影片 A · 第2集")
        assert pip.title_lbl.text() == "影片 A · 第2集"

        # Prev/Next updates title from player.now_lbl
        player.next_episode_requested.connect(lambda: player.now_lbl.setText("影片 A · 第3集"))
        pip._on_next()
        qapp.processEvents()
        assert pip.title_lbl.text() == "影片 A · 第3集"

        # OS closeEvent detaches & emits closed_by_user
        pip.close()
        qapp.processEvents()
        assert pip.is_active is False
        assert closed_events == ["cinema"]
    finally:
        pip.detach()
        player.shutdown()


# ==============================================================================
# A.7.6 Hold-Right boost with focus on child button + A.7.7 Watchlist & Theme Weakref
# ==============================================================================
def test_hold_right_boost_works_from_focused_child_control(qapp, tmp_path):
    host = _FakeHost(tmp_path)
    player = CinemaPlayerWidget(host)
    try:
        fake_mp = _FakeMediaPlayer(player)
        fake_mp.playing = True
        player._mp = fake_mp
        player._dur_ms = 300_000
        player.show()
        qapp.processEvents()

        # Focus play_btn (NOT _video_widget!) and send Right hold (>=280ms v1.4.0 threshold) + auto-repeat + release
        player.play_btn.setFocus()
        qapp.processEvents()
        QApplication.sendEvent(player.play_btn, QKeyEvent(QEvent.KeyPress, Qt.Key_Right, Qt.NoModifier, "", False))
        time.sleep(0.30)
        qapp.processEvents()
        QApplication.sendEvent(player.play_btn, QKeyEvent(QEvent.KeyPress, Qt.Key_Right, Qt.NoModifier, "", True))
        assert player._temp_boost_active is True
        assert fake_mp.rate >= 2.5

        QApplication.sendEvent(player.play_btn, QKeyEvent(QEvent.KeyRelease, Qt.Key_Right, Qt.NoModifier, "", False))
        assert player._temp_boost_active is False
        assert fake_mp.rate == pytest.approx(1.0)
    finally:
        player.shutdown()


def test_watchlist_checker_callable_stop_and_accurate_diff(qapp, tmp_path, monkeypatch):
    import cozone.gui.studio.page_cinema as pc

    host = _FakeHost(tmp_path)
    page = CinemaHubPage(host)
    try:
        it = CinemaItem(
            key="wl_k1",
            title="追更测试剧",
            source_id="s1",
            source_name="S1",
            remarks="更新至12集",
        )
        page._store.toggle_watchlist(it)

        # Same episode count (12) -> must NOT mark update
        rt12 = PlayRoute(
            name="线1",
            source_id="s1",
            source_name="S1",
            episodes=tuple(PlayEpisode(name=f"第{i}集", url=f"https://cdn.example.com/{i}.m3u8", index=i) for i in range(12)),
        )
        monkeypatch.setattr(pc, "match_playable_routes", lambda *_a, **_kw: [rt12])
        page._check_watchlist_updates()
        assert _wait_until(qapp, lambda: not page._active_workers, timeout_s=3.0)
        assert page._store.count_updates() == 0

        # Increased episode count (14) -> MUST mark update
        rt14 = PlayRoute(
            name="线1",
            source_id="s1",
            source_name="S1",
            episodes=tuple(PlayEpisode(name=f"第{i}集", url=f"https://cdn.example.com/{i}.m3u8", index=i) for i in range(14)),
        )
        monkeypatch.setattr(pc, "match_playable_routes", lambda *_a, **_kw: [rt14])
        page._check_watchlist_updates()
        assert _wait_until(qapp, lambda: not page._active_workers, timeout_s=3.0)
        assert page._store.count_updates() == 1

        # Callable stop() check helper works for both callables and threading.Event
        assert page._is_worker_stopped(lambda: True) is True
        assert page._is_worker_stopped(lambda: False) is False
        ev = threading.Event()
        assert page._is_worker_stopped(ev) is False
        ev.set()
        assert page._is_worker_stopped(ev) is True
    finally:
        page.shutdown()


def test_theme_changed_weakref_guards_no_runtime_error(qapp, tmp_path):
    host = _FakeHost(tmp_path)
    panel = CinemaSourcesPanel(host)
    cache = _PosterCache()
    banner = _CinemaHeroBanner(cache, lambda _u: None, lambda: set())
    panel.deleteLater()
    banner.deleteLater()
    qapp.processEvents()
    # Emitting theme_changed after destruction must NEVER raise RuntimeError
    studio_theme.theme_changed.emit("dark")
    qapp.processEvents()


# ==============================================================================
# B.1 1-Click DLNA / UPnP Smart-TV Casting (UI Flow + Auto-Push on Episode Switch)
# ==============================================================================
def test_dlna_casting_flow_banner_and_episode_switch_autopush(qapp, tmp_path, monkeypatch):
    tv1 = dlna_cast.DlnaDevice(
        friendly_name="客厅大电视",
        location="http://192.168.1.88:49152/desc.xml",
        control_url="http://192.168.1.88:49152/upnp/control/AVTransport1",
        udn="uuid:living-room-tv-001",
        manufacturer="Sony",
        model_name="BRAVIA",
        host="192.168.1.88",
    )
    cast_calls: list[tuple[str, str, str]] = []
    stop_calls: list[str] = []

    monkeypatch.setattr(dlna_cast, "discover_dlna_devices", lambda timeout=2.0, **_kw: [tv1])
    monkeypatch.setattr(
        dlna_cast,
        "cast_media_url",
        lambda dev, u, title="", **_kw: (
            cast_calls.append((dev.friendly_name, u, title)),
            {"ok": True, "device": dev.friendly_name, "media_url": u, "title": title},
        )[1],
    )
    monkeypatch.setattr(
        dlna_cast,
        "stop_cast",
        lambda dev, **_kw: (stop_calls.append(dev.friendly_name), {"ok": True})[1],
    )

    host = _FakeHost(tmp_path)
    page = CinemaHubPage(host)
    try:
        fake_mp = _FakeMediaPlayer(page.player)
        page.player._mp = fake_mp
        ep1 = PlayEpisode(name="第1集", url="https://cdn.example.com/drama/ep1.m3u8", index=0)
        ep2 = PlayEpisode(name="第2集", url="https://cdn.example.com/drama/ep2.m3u8", index=1)
        rt = PlayRoute(name="蓝光1线", source_id="s1", source_name="S1", episodes=(ep1, ep2))
        item = CinemaItem(key="k_dlna", title="星际漫游", source_id="s1", source_name="S1", routes=(rt,))

        page._current_section = "cinema_watch"
        page._cur_item = item
        page._start_episode(0, 0)
        assert page.player._cur_raw_url == ep1.url
        assert fake_mp.playing is True

        # Verify menus contain DLNA entries (patch cinema_player.QMenu with subclass for PySide6)
        import cozone.gui.studio.cinema_player as cp_ui

        captured_menus: list[list[str]] = []

        class _CaptureMenu(QMenu):
            def exec(self, *_a, **_kw):
                captured_menus.append([a.text() for a in self.actions()])
                return None

        monkeypatch.setattr(cp_ui, "QMenu", _CaptureMenu)
        page.player._open_player_settings_menu()
        assert captured_menus
        assert "DLNA 电视投屏…" in captured_menus[-1]
        assert "停止电视投屏" in captured_menus[-1]

        page.player._open_video_context_menu(page.player.rect().center())
        assert len(captured_menus) >= 2
        assert "DLNA 电视投屏…" in captured_menus[-1]
        assert "停止电视投屏" in captured_menus[-1]

        # Verify DLNA picker dialog discovers device, selects it, and casts
        def _auto_pick_dialog(dlg: QDialog):
            lw = dlg.findChild(QListWidget)
            assert _wait_until(qapp, lambda: lw is not None and lw.count() == 1, timeout_s=3.0)
            cast_btn = next(b for b in dlg.findChildren(QPushButton) if "投屏到此设备" in b.text())
            cast_btn.click()
            return QDialog.DialogCode.Accepted

        monkeypatch.setattr(QDialog, "exec", _auto_pick_dialog)
        page.player.open_dlna_cast_dialog()
        assert _wait_until(qapp, lambda: page.player.is_dlna_casting(), timeout_s=3.0)
        assert cast_calls[-1] == ("客厅大电视", ep1.url, "星际漫游 · 第1集")
        assert fake_mp.paused is True
        assert not page.player._dlna_banner.isHidden()
        assert "正在投屏至 客厅大电视 · 点击切回本机播放" == page.player._dlna_banner.text()
        assert page.player._dlna_last_udn == tv1.udn

        # Switching episode in CinemaHubPage automatically pushes ep2 to TV!
        page._start_episode(0, 1)
        assert _wait_until(qapp, lambda: len(cast_calls) >= 2, timeout_s=3.0)
        assert cast_calls[-1] == ("客厅大电视", ep2.url, "星际漫游 · 第2集")

        # Clicking on-stage banner stops TV cast & resumes local playback!
        page.player._dlna_banner.click()
        assert _wait_until(qapp, lambda: bool(stop_calls), timeout_s=3.0)
        assert stop_calls == ["客厅大电视"]
        assert page.player.is_dlna_casting() is False
        assert page.player._dlna_banner.isHidden()
        assert fake_mp.playing is True

        # Reject private/file URLs for DLNA cast
        assert page.player.cast_to_dlna_device(tv1, raw_url="http://192.168.1.2/local.mp4") is False
        assert page.player.cast_to_dlna_device(tv1, raw_url="file:///C:/movie.mp4") is False
    finally:
        page.shutdown()


# ==============================================================================
# B.2 Theater Pro Toolkit (SleepTimer, FrameTransform, AbLoop, FrameStepper, Bookmarks)
# ==============================================================================
def test_theater_pro_toolkit_sleep_ab_bookmarks_step_transform(qapp, tmp_path):
    from PySide6.QtMultimedia import QMediaPlayer

    host = _FakeHost(tmp_path)
    page = CinemaHubPage(host)
    try:
        player = page.player
        fake_mp = _FakeMediaPlayer(player)
        player._mp = fake_mp
        ep1 = PlayEpisode(name="第1集", url="https://cdn.example.com/pro/ep1.m3u8", index=0)
        ep2 = PlayEpisode(name="第2集", url="https://cdn.example.com/pro/ep2.m3u8", index=1)
        rt = PlayRoute(name="超清线", source_id="s1", source_name="S1", episodes=(ep1, ep2))
        item = CinemaItem(key="k_pro", title="剧场测试", source_id="s1", source_name="S1", routes=(rt,))

        page._current_section = "cinema_watch"
        page._cur_item = item
        page._start_episode(0, 0)
        player._on_dur(300_000)

        # 1. SleepTimer: minutes & "end" suppresses page_cinema auto-next binge advance
        assert player.set_sleep_timer(15) == "timer"
        assert player.set_sleep_timer(0) == "off"
        assert player.set_sleep_timer("end") == "end"
        player.show_next_episode_banner("第2集")
        assert player._next_banner.isHidden()

        fake_mp.play()
        player._on_media_status(QMediaPlayer.MediaStatus.EndOfMedia)
        qapp.processEvents()
        # Still on ep 0 (auto-next suppressed!) and paused!
        assert page._cur_ep_idx == 0
        assert fake_mp.paused is True
        assert player._sleep_timer.mode == "off"

        # 2. A-B Loop
        fake_mp.pos = 10_000
        assert player.set_ab_point_a() == "a"
        fake_mp.pos = 20_000
        assert player.set_ab_point_b() == "ab"
        player._on_pos(20_500)
        assert fake_mp.pos == 10_000
        player.clear_ab_loop()
        assert player._ab_loop.state == "none"

        # 3. FrameStepper (, / . hotkeys & API)
        fake_mp.pos = 15_000
        assert player.step_frame(1) == 15_040
        assert fake_mp.paused is True
        assert player.step_frame(-1) == 15_000

        page.set_section("cinema_watch")
        page.show()
        qapp.processEvents()
        player.setFocus()
        QTest.keyClick(player, Qt.Key_Period)
        assert fake_mp.pos == 15_040
        QTest.keyClick(player, Qt.Key_Comma)
        assert fake_mp.pos == 15_000

        # 4. BookmarkList + _ClickJumpSlider neutral platinum ticks (v1.4.0 unified B=bookmark, M=mute)
        fake_mp.pos = 45_000
        assert player.add_bookmark() is True
        assert player.add_bookmark() is False  # merged within 1s
        fake_mp.pos = 120_000
        QTest.keyClick(player, Qt.Key_B)
        marks = player.list_bookmarks()
        assert marks == [45_000, 120_000]
        assert player.seek_slider.bookmark_positions() == [45_000, 120_000]
        # Verify slider paints bookmark ticks cleanly
        pix = player.seek_slider.grab()
        assert not pix.isNull()

        # 5. FrameTransform (0 / 90 / 180 / 270 / mirror)
        assert player.set_video_rotation(90) == 90
        assert player._frame_transform.rotation == 90
        assert player.set_video_rotation(270) == 270
        assert player.toggle_video_mirror() is True
        assert player._frame_transform.mirrored is True
        player.reset_video_transform()
        assert player._frame_transform.rotation == 0
        assert player._frame_transform.mirrored is False

        # 6. Idempotent shutdown
        player.shutdown()
        player.shutdown()
    finally:
        page.shutdown()


def test_zero_banned_cyan_or_legacy_patterns_in_modified_gui_files():
    banned = re.compile(r"#22d3ee|#67e8f9|#06b6d4|#102429|rgba\(\s*34\s*,\s*211\s*,\s*238|CinemaStreamProxy|\.is_logged_in\(")
    gui_dir = Path(__file__).resolve().parents[1] / "cozone" / "gui" / "studio"
    for name in (
        "cinema_player.py",
        "page_cinema.py",
        "page_live.py",
        "pip_window.py",
        "cinema_sources_dialog.py",
        "cinema_poster_wall.py",
    ):
        text = (gui_dir / name).read_text(encoding="utf-8")
        assert not banned.search(text), f"Forbidden pattern found in {name}"
