"""COZONE Studio v1.3.0 S10: Standalone Cinema Player prefetch, multi-track resilience & multi-DPI bounds.

Strictly 100% offline: all HTTP manifests/segments run on loopback 127.0.0.1 and all state lives under tmp_path.
"""
from __future__ import annotations

import ast
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import sys
import threading
import time
from types import SimpleNamespace
from urllib.request import urlopen

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPointF, QRect, QSize, Qt, Signal
from PySide6.QtGui import QColor, QImage, QLinearGradient, QMouseEvent, QPainter, QPixmap
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtWidgets import QApplication, QLabel, QPushButton

from cozone.core.cinema_models import CinemaItem, PlayEpisode, PlayRoute
from cozone.core.cinema_subtitles import SubtitleCue, SubtitleTrack
from cozone.core.settings import Settings
from cozone.gui.studio.theme import STUDIO_THEMES, build_studio_palette, mono_font, studio_theme

_REPO_ROOT = Path(__file__).resolve().parents[1]
_HEX_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")
_TS_PACKET = bytes([0x47, 0x40, 0x00, 0x10]) + bytes(184)
_TS_SEGMENT = _TS_PACKET * 8


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush_qt(app: QApplication, rounds: int = 4) -> None:
    for _ in range(rounds):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        app.processEvents()


def _wait_until(app: QApplication, predicate, timeout_s: float = 3.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not predicate() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)
    assert predicate()


def _wcag_contrast(fg_hex: str, bg_hex: str) -> float:
    def _lin(ch: int) -> float:
        c = ch / 255.0
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    def _rel_lum(col: QColor) -> float:
        return 0.2126 * _lin(col.red()) + 0.7152 * _lin(col.green()) + 0.0722 * _lin(col.blue())

    l1 = _rel_lum(QColor(fg_hex))
    l2 = _rel_lum(QColor(bg_hex))
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from cozone.core import db_credentials, settings
    from cozone.gui.studio.media_focus import reset_media_focus_for_tests

    app_root = tmp_path / "app"
    appdata = tmp_path / "appdata"
    localappdata = tmp_path / "localappdata"
    home = tmp_path / "home"
    temp = tmp_path / "temp"
    for folder in (app_root, appdata, localappdata, home, temp):
        folder.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.setenv("LOCALAPPDATA", str(localappdata))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TEMP", str(temp))
    monkeypatch.setenv("TMP", str(temp))
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_SKIP_ONBOARDING", "1")
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")

    monkeypatch.setattr(settings, "app_dir", lambda: app_root)
    monkeypatch.setattr(db_credentials, "default_credentials_path", lambda: app_root / "db-module" / "c.bin")
    for mod_name in (
        "cozone.gui.studio.cinema_player",
        "cozone.gui.studio.cinema_player_window",
    ):
        mod = sys.modules.get(mod_name)
        if mod is not None and hasattr(mod, "app_dir"):
            monkeypatch.setattr(mod, "app_dir", lambda: app_root)

    reset_media_focus_for_tests()
    try:
        yield app_root
    finally:
        reset_media_focus_for_tests()


@contextmanager
def _loopback_hls_server(routes_map: dict[str, tuple[int, str, bytes]]):
    hits: list[str] = []
    hits_lock = threading.Lock()

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            with hits_lock:
                hits.append(path)
            entry = routes_map.get(path)
            if entry is None:
                self.send_response(404)
                self.end_headers()
                return
            status, ctype, body = entry
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _fmt: str, *_args) -> None:
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    th.start()
    try:
        yield SimpleNamespace(port=port, hits=hits, hits_lock=hits_lock)
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)


def _fetch_bytes(url: str, timeout: float = 2.0) -> tuple[int, bytes]:
    with urlopen(url, timeout=timeout) as resp:
        return int(resp.status), resp.read()


class _FakeScreen:
    def __init__(self, rect: QRect, dpr: float = 1.0) -> None:
        self._rect = QRect(rect)
        self._dpr = float(dpr)

    def availableGeometry(self) -> QRect:  # noqa: N802
        return QRect(self._rect)

    def geometry(self) -> QRect:
        return QRect(self._rect)

    def devicePixelRatio(self) -> float:  # noqa: N802
        return self._dpr


class _FakeTrackMeta:
    class Key:
        Language = "Language"
        Title = "Title"
        AudioCodec = "AudioCodec"
        Description = "Description"

    def __init__(self, values: dict[str, object] | None = None, *, broken: bool = False) -> None:
        self._values = dict(values or {})
        self._broken = broken

    def stringValue(self, key: str) -> str:  # noqa: N802
        if self._broken:
            raise RuntimeError("corrupt track metadata")
        val = self._values.get(key)
        return str(val) if val is not None else ""

    def value(self, key: str):
        if self._broken:
            raise RuntimeError("corrupt track metadata")
        return self._values.get(key)


class _FakeMediaPlayerS10(QObject):
    """Deterministic QMediaPlayer double supporting multi-track, decode retry & seek tracking."""

    positionChanged = Signal(int)
    durationChanged = Signal(int)
    playbackStateChanged = Signal(object)
    mediaStatusChanged = Signal(object)
    errorOccurred = Signal(object, str)
    bufferProgressChanged = Signal(float)
    metaDataChanged = Signal()
    tracksChanged = Signal()

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.pos = 0
        self.dur = 600_000
        self.rate = 1.0
        self._state = QMediaPlayer.PlaybackState.StoppedState
        self.sources: list[str] = []
        self.seeks: list[int] = []
        self._audio_tracks: list[object] = []
        self._sub_tracks: list[object] = []
        self._active_audio: int = 0
        self._active_sub: int = -1
        self.fail_audio_indices: set[int] = set()
        self.drop_audio_indices: set[int] = set()
        self.fail_sub_indices: set[int] = set()

    def playbackState(self):  # noqa: N802
        return self._state

    def position(self) -> int:
        return self.pos

    def duration(self) -> int:
        return self.dur

    def setPosition(self, ms: int) -> None:  # noqa: N802
        self.pos = max(0, int(ms))
        self.seeks.append(self.pos)

    def setPlaybackRate(self, rate: float) -> None:  # noqa: N802
        self.rate = float(rate)

    def play(self) -> None:
        self._state = QMediaPlayer.PlaybackState.PlayingState
        self.playbackStateChanged.emit(self._state)

    def pause(self) -> None:
        self._state = QMediaPlayer.PlaybackState.PausedState
        self.playbackStateChanged.emit(self._state)

    def stop(self) -> None:
        self.pos = 0
        self._state = QMediaPlayer.PlaybackState.StoppedState
        self.playbackStateChanged.emit(self._state)

    def setSource(self, qurl) -> None:  # noqa: N802
        self.pos = 0
        u = qurl.toString()
        if u:
            self.sources.append(u)

    def hasVideo(self) -> bool:  # noqa: N802
        return True

    def videoSink(self):  # noqa: N802
        return None

    def audioTracks(self) -> list[object]:  # noqa: N802
        return list(self._audio_tracks)

    def subtitleTracks(self) -> list[object]:  # noqa: N802
        return list(self._sub_tracks)

    def activeAudioTrack(self) -> int:  # noqa: N802
        return self._active_audio

    def activeSubtitleTrack(self) -> int:  # noqa: N802
        return self._active_sub

    def setActiveAudioTrack(self, idx: int) -> None:  # noqa: N802
        if idx in self.fail_audio_indices:
            raise RuntimeError(f"audio track {idx} decoder error")
        if idx in self.drop_audio_indices:
            self._active_audio = -1
            return
        self._active_audio = int(idx)

    def setActiveSubtitleTrack(self, idx: int) -> None:  # noqa: N802
        if idx in self.fail_sub_indices:
            raise RuntimeError(f"subtitle track {idx} render error")
        self._active_sub = int(idx)


def _make_item(
    urls: tuple[str, ...],
    *,
    key: str = "s10-v130|2026",
    title: str = "星海航道",
    backup_urls: tuple[str, ...] | None = None,
) -> CinemaItem:
    eps1 = tuple(PlayEpisode(f"第{i:02d}集", u, i - 1) for i, u in enumerate(urls, 1))
    routes = [PlayRoute("主线", "src_main", "主源", eps1, quality="1080P", latency_ms=120)]
    if backup_urls is not None:
        eps2 = tuple(PlayEpisode(f"第{i:02d}集", u, i - 1) for i, u in enumerate(backup_urls, 1))
        routes.append(PlayRoute("备线", "src_bak", "备源", eps2, quality="1080P", latency_ms=95))
    return CinemaItem(
        key=key,
        title=title,
        source_id="src_main",
        source_name="主源",
        vod_id="13010",
        year="2026",
        category="科幻",
        remarks=f"{len(urls)}集全 · 1080P",
        routes=tuple(routes),
    )


def _send_slider_hover(slider, x: float, y: float = 11.0) -> None:
    pt = QPointF(float(x), float(y))
    gpos = QPointF(slider.mapToGlobal(pt.toPoint()))
    ev = QMouseEvent(QEvent.MouseMove, pt, gpos, Qt.NoButton, Qt.NoButton, Qt.NoModifier)
    QApplication.sendEvent(slider, ev)


# ==============================================================================
# 1. Background Next-Episode Prefetch (<=45s to End or Outro) & <500ms Switch
# ==============================================================================
def test_next_episode_background_prefetch_end_and_outro_threshold_under_500ms(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.gui.studio.cinema_player_window import CinemaPlayerWindow

    def _m3u8(ep_tag: str) -> bytes:
        return (
            "#EXTM3U\n"
            "#EXT-X-VERSION:3\n"
            "#EXT-X-TARGETDURATION:4\n"
            "#EXT-X-MEDIA-SEQUENCE:0\n"
            "#EXTINF:4.0,\n"
            f"/{ep_tag}_seg0.ts\n"
            "#EXTINF:4.0,\n"
            f"/{ep_tag}_seg1.ts\n"
            "#EXT-X-ENDLIST\n"
        ).encode("utf-8")

    routes_map = {
        "/ep1.m3u8": (200, "application/vnd.apple.mpegurl", _m3u8("ep1")),
        "/ep1_seg0.ts": (200, "video/mp2t", _TS_SEGMENT),
        "/ep1_seg1.ts": (200, "video/mp2t", _TS_SEGMENT),
        "/ep2.m3u8": (200, "application/vnd.apple.mpegurl", _m3u8("ep2")),
        "/ep2_seg0.ts": (200, "video/mp2t", _TS_SEGMENT),
        "/ep2_seg1.ts": (200, "video/mp2t", _TS_SEGMENT),
        "/ep3.m3u8": (200, "application/vnd.apple.mpegurl", _m3u8("ep3")),
        "/ep3_seg0.ts": (200, "video/mp2t", _TS_SEGMENT),
        "/ep3_seg1.ts": (200, "video/mp2t", _TS_SEGMENT),
    }

    with _loopback_hls_server(routes_map) as srv:
        base = f"http://127.0.0.1:{srv.port}"
        item = _make_item((f"{base}/ep1.m3u8", f"{base}/ep2.m3u8", f"{base}/ep3.m3u8"))

        host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "out")))
        win = CinemaPlayerWindow(host, base_dir=tmp_path / "state")
        player = win.player
        mp = _FakeMediaPlayerS10(player)
        player._mp = mp
        monkeypatch.setattr(player, "_refresh_media_info", lambda: None)

        try:
            assert player.play_episode(item, item.routes[0], item.routes[0].episodes[0]) is True
            player._on_dur(600_000)

            # 100s remaining (< 85% and > 60s): MUST NOT trigger prefetch yet
            mp.pos = 500_000
            player._on_pos(500_000)
            qapp.processEvents()
            assert player.prewarmed_next_info()["proxy_url"] == ""
            with srv.hits_lock:
                assert "/ep2.m3u8" not in srv.hits

            # 45s remaining (<= 45s): triggers low-priority background prefetch for Ep2!
            mp.pos = 555_000
            player._on_pos(555_000)
            _wait_until(qapp, lambda: bool(player.prewarmed_next_info()["proxy_url"]), timeout_s=3.0)
            _wait_until(
                qapp,
                lambda: ("/ep2.m3u8" in srv.hits and "/ep2_seg0.ts" in srv.hits),
                timeout_s=3.0,
            )

            prewarmed_ep2_url = str(player.prewarmed_next_info()["proxy_url"])
            assert prewarmed_ep2_url.startswith("http://127.0.0.1:")
            _wait_until(qapp, lambda: "已预热" in player._next_banner_lbl.text(), timeout_s=2.0)

            # Auto-advancing to Ep2 reuses prewarmed session (0 register_stream calls) and starts in < 500ms!
            reg_calls = 0
            orig_reg = player._proxy.register_stream

            def _spy_reg(*a, **kw):
                nonlocal reg_calls
                reg_calls += 1
                return orig_reg(*a, **kw)

            monkeypatch.setattr(player._proxy, "register_stream", _spy_reg)
            t0 = time.monotonic()
            player._on_media_status(QMediaPlayer.MediaStatus.EndOfMedia)
            assert player._cur_episode.name == "第02集"
            assert player._cur_proxy_url == prewarmed_ep2_url
            assert reg_calls == 0

            st_pl, body_pl = _fetch_bytes(player._cur_proxy_url)
            assert st_pl == 200
            seg_lines = [ln.strip() for ln in body_pl.decode("utf-8").splitlines() if ln.strip().startswith("http://127.0.0.1:")]
            assert seg_lines
            st_seg, body_seg = _fetch_bytes(seg_lines[0])
            elapsed_ms = (time.monotonic() - t0) * 1000.0
            assert st_seg == 200 and body_seg.startswith(b"\x47")
            assert elapsed_ms < 500.0, f"Prewarmed next episode took {elapsed_ms:.1f}ms (>= 500ms)"
            assert player.proxy_stats()["seg_hits"] >= 1

            # Part B: Outro-skip threshold (outro = 90s -> effective end = 510s -> prefetch at 465s!)
            monkeypatch.setattr(player._proxy, "register_stream", orig_reg)
            player.set_series_skip_prefs(0, 90, announce=False)
            player._on_dur(600_000)

            mp.pos = 420_000  # 90s before 510s outro threshold (< 85% and > 60s) -> not yet
            player._on_pos(420_000)
            qapp.processEvents()
            assert player.prewarmed_next_info()["proxy_url"] == ""
            with srv.hits_lock:
                assert "/ep3.m3u8" not in srv.hits

            mp.pos = 465_000  # 45s before 510s outro threshold -> triggers prefetch for Ep3!
            player._on_pos(465_000)
            _wait_until(qapp, lambda: bool(player.prewarmed_next_info()["proxy_url"]), timeout_s=3.0)
            _wait_until(qapp, lambda: "/ep3.m3u8" in srv.hits, timeout_s=3.0)
            prewarmed_ep3_url = str(player.prewarmed_next_info()["proxy_url"])

            t1 = time.monotonic()
            mp.pos = 510_000  # Hits outro threshold -> auto-advances immediately reusing Ep3 prewarm!
            player._on_pos(510_000)
            elapsed_outro_ms = (time.monotonic() - t1) * 1000.0
            assert player._cur_episode.name == "第03集"
            assert player._cur_proxy_url == prewarmed_ep3_url
            assert elapsed_outro_ms < 500.0
        finally:
            win.shutdown()
            _flush_qt(qapp)


# ==============================================================================
# 2. Generation-Token Cancellation & Zero Session Leaks on Seek / Switch / Close
# ==============================================================================
def test_next_episode_prefetch_generation_cancellation_on_seek_switch_and_close(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.gui.studio.cinema_player_window import CinemaPlayerWindow

    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "out")))
    win = CinemaPlayerWindow(host, base_dir=tmp_path / "state")
    player = win.player
    mp = _FakeMediaPlayerS10(player)
    player._mp = mp

    cancelled: list[str] = []
    seq = [0]

    def _fake_reg(url: str, **_kw) -> str:
        seq[0] += 1
        return f"http://127.0.0.1:49996/stream/r{seq[0]}/index.m3u8?src={url}"

    def _fake_prewarm(url: str, **_kw) -> str:
        seq[0] += 1
        return f"http://127.0.0.1:49996/stream/pw{seq[0]}/index.m3u8?src={url}"

    monkeypatch.setattr(player._proxy, "register_stream", _fake_reg)
    monkeypatch.setattr(player._proxy, "prewarm_next_stream", _fake_prewarm)
    monkeypatch.setattr(player._proxy, "pin_stream", lambda *_a, **_kw: None)
    monkeypatch.setattr(player._proxy, "unpin_stream", lambda *_a, **_kw: None)
    monkeypatch.setattr(player._proxy, "cancel_stream", lambda u="": cancelled.append(str(u)))
    monkeypatch.setattr(player, "_refresh_media_info", lambda: None)

    item = _make_item(
        (
            "https://cdn.example.invalid/s10/ep1.m3u8",
            "https://cdn.example.invalid/s10/ep2.m3u8",
            "https://cdn.example.invalid/s10/ep3.m3u8",
        )
    )

    try:
        win.show()
        assert player.play_episode(item, item.routes[0], item.routes[0].episodes[0]) is True
        player._on_dur(600_000)

        # A. Manual seek backward outside 45s window cancels prewarmed session & bumps generation token
        mp.pos = 560_000
        player._on_pos(560_000)
        _wait_until(qapp, lambda: bool(player.prewarmed_next_info()["proxy_url"]))
        pw1 = str(player.prewarmed_next_info()["proxy_url"])
        gen_before = player.prefetch_generation

        player._jump_to_ms(120_000)
        qapp.processEvents()
        assert player.prefetch_generation > gen_before
        assert pw1 in cancelled
        assert player.prewarmed_next_info()["proxy_url"] == ""
        assert player._prewarm_next_emitted is False
        assert player._next_banner.isHidden() is True

        # B. Switching manually to a DIFFERENT episode (Ep3) cancels stale prewarmed Ep2 session!
        cancelled.clear()
        mp.pos = 565_000
        player._on_pos(565_000)
        _wait_until(qapp, lambda: bool(player.prewarmed_next_info()["proxy_url"]))
        pw2 = str(player.prewarmed_next_info()["proxy_url"])

        assert player.play_episode(item, item.routes[0], item.routes[0].episodes[2]) is True
        assert pw2 in cancelled
        assert player.prewarmed_next_info()["proxy_url"] == ""

        # C. Mid-flight generation cancellation: worker finishes AFTER cancel/close -> stale session aborted immediately!
        entered = threading.Event()
        release_gate = threading.Event()
        stale_urls: list[str] = []

        def _gated_prewarm(url: str, **_kw) -> str:
            entered.set()
            release_gate.wait(timeout=3.0)
            seq[0] += 1
            u = f"http://127.0.0.1:49996/stream/stale{seq[0]}/index.m3u8?src={url}"
            stale_urls.append(u)
            return u

        monkeypatch.setattr(player._proxy, "prewarm_next_stream", _gated_prewarm)
        assert player.play_episode(item, item.routes[0], item.routes[0].episodes[0]) is True
        player._on_dur(600_000)
        cancelled.clear()

        mp.pos = 565_000
        player._on_pos(565_000)
        assert entered.wait(timeout=2.0), "Background prefetch worker did not start"

        # Close CinemaPlayerWindow while background prefetch is still in flight!
        gen_mid = player.prefetch_generation
        win.close()
        qapp.processEvents()
        assert player.prefetch_generation > gen_mid

        # Now let the stale background worker complete -> MUST NOT populate cache & MUST cancel its proxy URL!
        release_gate.set()
        _wait_until(qapp, lambda: bool(stale_urls) and stale_urls[0] in cancelled, timeout_s=2.0)
        assert player.prewarmed_next_info()["proxy_url"] == ""
    finally:
        win.shutdown()
        _flush_qt(qapp)


# ==============================================================================
# 3. Hardened Embedded Audio & Subtitle Track Selection + Rollback Resilience
# ==============================================================================
def test_embedded_audio_and_subtitle_track_resilience_and_rollback(
    qapp: QApplication,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from cozone.gui.studio.cinema_player import CinemaPlayerWidget

    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "out")))
    player = CinemaPlayerWidget(host)
    statuses: list[str] = []
    player.status_message.connect(statuses.append)
    mp = _FakeMediaPlayerS10(player)
    mp._audio_tracks = [
        _FakeTrackMeta({"Title": "国语", "Language": "Chinese", "AudioCodec": "AAC"}),
        _FakeTrackMeta({"Title": "英语原声", "Language": "English", "AudioCodec": "EAC3"}),
        _FakeTrackMeta(broken=True),  # Corrupt metadata must not crash enumeration!
    ]
    mp._sub_tracks = [
        _FakeTrackMeta({"Title": "简体中文", "Language": "Chinese"}),
        {"title": "English CC", "language": "English"},
    ]
    mp._active_audio = 0
    mp._active_sub = -1
    player._mp = mp
    mp.tracksChanged.connect(player._on_tracks_changed)

    try:
        # 1. Safe enumeration handles QMediaMetaData, dict, and corrupt metadata objects cleanly
        a_tracks = player.embedded_audio_tracks()
        s_tracks = player.embedded_subtitle_tracks()
        assert len(a_tracks) == 3
        assert "国语" in str(a_tracks[0]["label"]) and "AAC" in str(a_tracks[0]["label"])
        assert a_tracks[2]["label"] == "音轨 3"
        assert len(s_tracks) == 2
        assert "English CC" in str(s_tracks[1]["label"])

        # 2. Valid switches update active indices & remembered preferred language
        assert player.select_audio_track(1) is True
        assert mp.activeAudioTrack() == 1
        assert player.track_selection_state()["preferred_audio_lang"] == "English"

        # 3. Out-of-bounds indices rejected safely without mutating active track
        assert player.select_audio_track(99) is False
        assert mp.activeAudioTrack() == 1
        assert any("E_AUDIO_TRACK_SELECT" in m for m in statuses)

        assert player.select_subtitle_track(12) is False
        assert mp.activeSubtitleTrack() == -1
        assert any("E_SUBTITLE_TRACK_SELECT" in m for m in statuses)

        # 4. Backend exception rolls back cleanly to previous valid track
        mp.fail_audio_indices.add(2)
        assert player.select_audio_track(2) is False
        assert mp.activeAudioTrack() == 1  # Rolled back safely!

        # 5. Silent backend audio drop (-1) triggers automatic rollback to previous valid track
        mp.drop_audio_indices.add(2)
        mp.fail_audio_indices.clear()
        assert player.select_audio_track(2) is False
        assert mp.activeAudioTrack() == 1
        assert "恢复" in player._last_osd_text

        # 6. External vs embedded subtitle conflict prevention
        ext_track = SubtitleTrack([SubtitleCue(0, 5000, "外挂台词")], source_name="ext.srt")
        player.set_subtitle_track(ext_track, "ext.srt")
        assert player._sub_track is ext_track

        assert player.select_subtitle_track(0) is True
        assert mp.activeSubtitleTrack() == 0
        assert player._sub_track is None  # External overlay cleared to prevent double captions!

        player.set_subtitle_track(ext_track, "ext.srt")
        assert mp.activeSubtitleTrack() == -1  # Embedded track disabled when external subtitle mounted!

        # 7. tracksChanged re-validates invalid index & applies preferred language safely
        player._sub_track = None
        player._preferred_audio_lang = "English"
        player._preferred_sub_lang = "Japanese"
        mp._active_audio = -1
        mp._active_sub = 99
        mp.tracksChanged.emit()
        assert mp.activeAudioTrack() == 1  # Auto-restored preferred English track
        assert mp.activeSubtitleTrack() == -1  # Invalid 99 reset cleanly when preferred Japanese absent
        assert player._preferred_sub_lang == "Japanese"  # Preferred language preserved on automatic reset

        player._preferred_sub_lang = "Chinese"
        mp.tracksChanged.emit()
        assert mp.activeSubtitleTrack() == 0  # Preferred Chinese track applied when available
    finally:
        player.shutdown()
        _flush_qt(qapp)


# ==============================================================================
# 4. Automatic Software-Decode Retry Guard for Exotic Codecs (Bounded)
# ==============================================================================
def test_software_decode_retry_guard_exotic_codecs_and_bounded_fallback(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.core import live_ffmpeg_bridge
    from cozone.gui.studio.cinema_player import CinemaPlayerWidget, is_hw_decode_failure

    # Unit matrix for hardware/exotic codec fault detector
    assert is_hw_decode_failure(QMediaPlayer.Error.FormatError, "d3d11va hardware decoder failed for hevc main10") is True
    assert is_hw_decode_failure(QMediaPlayer.Error.ResourceError, "DXVA2 hwdevice initialization failed") is True
    assert is_hw_decode_failure(QMediaPlayer.Error.FormatError, "Unsupported AV1 10-bit pixel format") is True
    assert is_hw_decode_failure(QMediaPlayer.Error.FormatError, "decoder error", codec_hint="VP9") is True
    assert is_hw_decode_failure(object(), "codec error") is False
    assert is_hw_decode_failure(object(), "upstream reset") is False
    assert is_hw_decode_failure(object(), "stream dead") is False

    monkeypatch.setattr(live_ffmpeg_bridge, "resolve_ffmpeg_exe", lambda: "")
    monkeypatch.setenv("QT_FFMPEG_DECODING_HW_DEVICE_TYPES", "d3d11va")

    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "out")))
    player = CinemaPlayerWidget(host)
    mp = _FakeMediaPlayerS10(player)
    player._mp = mp
    seq = [0]
    monkeypatch.setattr(
        player._proxy,
        "register_stream",
        lambda u, **_kw: (seq.__setitem__(0, seq[0] + 1), f"http://127.0.0.1:49997/stream/sw{seq[0]}/index.m3u8")[1],
    )
    monkeypatch.setattr(player._proxy, "pin_stream", lambda *_a, **_kw: None)
    monkeypatch.setattr(player._proxy, "unpin_stream", lambda *_a, **_kw: None)
    monkeypatch.setattr(player._proxy, "cancel_stream", lambda *_a, **_kw: None)
    monkeypatch.setattr(player, "_refresh_media_info", lambda: None)

    sw_events: list[tuple[str, int]] = []
    player.software_decode_fallback_triggered.connect(lambda r, pos: sw_events.append((r, pos)))

    item = _make_item(
        ("https://cdn.example.invalid/av1/ep1.m3u8", "https://cdn.example.invalid/av1/ep2.m3u8"),
        backup_urls=("https://bak.example.invalid/av1/ep1.m3u8", "https://bak.example.invalid/av1/ep2.m3u8"),
    )

    try:
        assert player.play_episode(item, item.routes[0], item.routes[0].episodes[0]) is True
        player._on_dur(1_800_000)
        mp.pos = 142_500
        player._on_pos(142_500)

        # First exotic-codec HW decode error -> switches to software decode ONCE at exact 142,500ms!
        player._on_error(QMediaPlayer.Error.FormatError, "d3d11va hardware decoder failed for AV1 10-bit")
        assert player.is_software_decode_active() is True
        assert player.software_decode_state()["retry_count"] == 1
        # v1.6.0 F05: QT_FFMPEG_DECODING_HW_DEVICE_TYPES is restored immediately in try/finally after SW rebuild
        assert os.environ.get("QT_FFMPEG_DECODING_HW_DEVICE_TYPES") == "d3d11va"
        assert len(sw_events) == 1 and sw_events[0][1] == 142_500
        assert player._cur_route == item.routes[0]  # Same route retried in SW decode first!
        assert player.state_badge.text() == "软解兼容"

        # When reloaded stream buffers, exact 142,500ms position is restored!
        mp.seeks.clear()
        mp.dur = 1_800_000
        player._on_media_status(QMediaPlayer.MediaStatus.BufferedMedia)
        assert 142_500 in mp.seeks
        assert mp.position() == 142_500

        # Second HW/exotic decode error on SAME episode -> bounded guard prevents loop & fails over to backup route!
        player._on_error(QMediaPlayer.Error.FormatError, "d3d11va hardware decoder failed for AV1 10-bit")
        assert player.software_decode_state()["retry_count"] == 1  # Strictly bounded!
        assert player._cur_route == item.routes[1]  # Fell through cleanly to backup route!

        # Switching to a fresh episode resets per-episode software-decode retry guard
        assert player.play_episode(item, item.routes[0], item.routes[0].episodes[1]) is True
        assert player.is_software_decode_active() is False
        assert player.software_decode_state()["retried"] is False
    finally:
        player.shutdown()
        _flush_qt(qapp)

    # Shutdown restores original QT_FFMPEG_DECODING_HW_DEVICE_TYPES env value!
    assert os.environ.get("QT_FFMPEG_DECODING_HW_DEVICE_TYPES") == "d3d11va"


# ==============================================================================
# 5. Multi-DPI (100%/125%/150%/200%) & Monitor Unplug Bounds Clamping
# ==============================================================================
def test_multi_dpi_and_monitor_unplug_geometry_clamping_window_and_player_tools(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    from cozone.gui.studio.cinema_player_window import (
        MIN_SIZE,
        WINDOW_STATE_FILE,
        CinemaPlayerWindow,
        clamp_to_available_screen,
    )
    from cozone.gui.studio.player_tools import (
        SUPPORTED_DPI_SCALES,
        PlayerToolsPanel,
        clamp_rect_to_available_screens,
        sanitize_window_geometry_payload,
    )

    assert SUPPORTED_DPI_SCALES == (1.0, 1.25, 1.5, 2.0)

    # 1. Payload sanitizer rejects NaN/corrupt payloads cleanly and parses valid dpr/rect
    assert sanitize_window_geometry_payload("not-a-dict") == (None, None, None)
    assert sanitize_window_geometry_payload({"x": "nan", "y": 10, "width": -5, "height": 400}) == (None, None, None)
    parsed_rect, parsed_dpr, parsed_ontop = sanitize_window_geometry_payload(
        {"x": 600, "y": 260, "width": 1260, "height": 830, "dpr": 1.0, "on_top": True}
    )
    assert parsed_rect == QRect(600, 260, 1260, 830)
    assert parsed_dpr == 1.0
    assert parsed_ontop is True

    # 2. All 4 DPI scales (100%, 125%, 150%, 200% + compact 200%) clamp strictly inside availableGeometry
    dpi_screens = (
        ("100%", _FakeScreen(QRect(0, 0, 1920, 1040), dpr=1.0)),
        ("125%", _FakeScreen(QRect(0, 0, 1536, 832), dpr=1.25)),
        ("150%", _FakeScreen(QRect(0, 0, 1280, 693), dpr=1.5)),
        ("200%", _FakeScreen(QRect(0, 0, 960, 520), dpr=2.0)),
        ("200%-compact", _FakeScreen(QRect(0, 0, 683, 364), dpr=2.0)),
    )
    saved_100 = QRect(600, 260, 1260, 830)
    for label, scr in dpi_screens:
        avail = scr.availableGeometry()
        out_pt = clamp_rect_to_available_screens(
            saved_100, screens=[scr], primary_screen=scr, min_size=MIN_SIZE, saved_dpr=1.0
        )
        out_win = clamp_to_available_screen(
            saved_100, screens=[scr], primary_screen=scr, min_size=MIN_SIZE, saved_dpr=1.0
        )
        assert out_pt == out_win
        assert avail.contains(out_pt), f"{label}: {out_pt} escaped {avail}"

    # 3. Monitor unplug: secondary right (x=2400) & secondary left (x=-1600) -> snapped to primary
    prim_125 = _FakeScreen(QRect(0, 0, 1536, 832), dpr=1.25)
    sec_right = _FakeScreen(QRect(1920, 0, 1920, 1040), dpr=1.0)
    sec_left = _FakeScreen(QRect(-1920, 0, 1920, 1040), dpr=1.0)

    on_right = clamp_to_available_screen(
        QRect(2100, 120, 1180, 720), screens=[prim_125, sec_right], primary_screen=prim_125
    )
    assert sec_right.availableGeometry().contains(on_right)

    after_unplug_right = clamp_to_available_screen(
        on_right, screens=[prim_125], primary_screen=prim_125, saved_dpr=1.0
    )
    assert prim_125.availableGeometry().contains(after_unplug_right)

    after_unplug_left = clamp_to_available_screen(
        QRect(-1600, 180, 1260, 830), screens=[prim_125], primary_screen=prim_125, saved_dpr=1.0
    )
    assert prim_125.availableGeometry().contains(after_unplug_left)

    # 4. Persisted JSON from 100% secondary monitor restored cleanly on CinemaPlayerWindow + live DPI/screen signal clamping
    state_dir = tmp_path / "dpi_state"
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / WINDOW_STATE_FILE).write_text(
        json.dumps({"x": 3200, "y": 1400, "width": 1600, "height": 980, "on_top": False, "dpr": 1.0}),
        encoding="utf-8",
    )

    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "out")))
    win = CinemaPlayerWindow(host, base_dir=state_dir)
    panel = PlayerToolsPanel()
    try:
        assert win._screen_signals_bound is True
        avail_real = qapp.primaryScreen().availableGeometry()
        assert avail_real.contains(win.geometry())

        # Transition across 125% -> 150% -> 200% compact -> back to 100% restores MIN_SIZE cleanly
        for _label, scr in dpi_screens[1:] + (dpi_screens[0],):
            clamped = win.clamp_to_available_screen(screens=[scr], primary_screen=scr, saved_dpr=1.0)
            assert scr.availableGeometry().contains(clamped)
            assert scr.availableGeometry().contains(win.geometry())
        assert win.minimumSize() == MIN_SIZE

        # Standalone PlayerToolsPanel also clamps safely on monitor unplug / 200% DPI
        panel.resize(700, 44)
        panel.move(2800, 1200)
        p_clamped = panel.clamp_to_available_screen(screens=[dpi_screens[3][1]], primary_screen=dpi_screens[3][1])
        assert dpi_screens[3][1].availableGeometry().contains(p_clamped)
    finally:
        panel.shutdown()
        panel.deleteLater()
        win.shutdown()
        assert win._screen_signals_bound is False
        _flush_qt(qapp)


# ==============================================================================
# 6. Zero Hardcoded Hex, WCAG >= 4.5:1, Tooltip <= 20 Chars & 1260x830 Screenshots
# ==============================================================================
def test_zero_hardcoded_hex_wcag_contrast_tooltip_limits_and_1260x830_screenshots(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.gui.studio.cinema_player_window import CinemaPlayerWindow
    from cozone.gui.studio.player_tools import player_tools_theme_tokens

    studio_dir = _REPO_ROOT / "cozone" / "gui" / "studio"
    for fname in ("cinema_player.py", "cinema_player_window.py", "player_tools.py"):
        src = (studio_dir / fname).read_text(encoding="utf-8")
        assert not _HEX_RE.search(src), f"Hardcoded hex literal found in {fname}: {_HEX_RE.findall(src)}"

        # AST check: every literal setToolTip(...) call has <= 20 visible chars
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "setToolTip"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                visible = re.sub(r"\s+", "", node.args[0].value)
                assert len(visible) <= 20, f"{fname}:{node.lineno} tooltip > 20 chars: {node.args[0].value!r}"

    prev_theme = studio_theme.preference or studio_theme.name
    shot_dir = Path(os.environ.get("C10_SHOTS") or (tmp_path / "screens"))
    shot_dir.mkdir(parents=True, exist_ok=True)

    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "out")))
    win = CinemaPlayerWindow(host, base_dir=tmp_path / "shot_state")
    player = win.player
    mp = _FakeMediaPlayerS10(player)
    mp._audio_tracks = [
        _FakeTrackMeta({"Title": "国语", "Language": "Chinese", "AudioCodec": "AAC"}),
        _FakeTrackMeta({"Title": "英语原声", "Language": "English", "AudioCodec": "EAC3"}),
    ]
    mp._sub_tracks = [_FakeTrackMeta({"Title": "简体中文", "Language": "Chinese"})]
    player._mp = mp
    monkeypatch.setattr(
        player._proxy,
        "register_stream",
        lambda u, **_kw: f"http://127.0.0.1:49998/stream/shot1/index.m3u8?src={u}",
    )
    monkeypatch.setattr(
        player._proxy,
        "prewarm_next_stream",
        lambda u, **_kw: f"http://127.0.0.1:49998/stream/shot2/index.m3u8?src={u}",
    )
    monkeypatch.setattr(player._proxy, "pin_stream", lambda *_a, **_kw: None)
    monkeypatch.setattr(player._proxy, "unpin_stream", lambda *_a, **_kw: None)
    monkeypatch.setattr(player._proxy, "cancel_stream", lambda *_a, **_kw: None)
    monkeypatch.setattr(player, "_refresh_media_info", lambda: None)

    tools_panel = player.create_tools_panel(win)
    win._left_lay.addWidget(tools_panel)
    ep_hint = QLabel("路线：主线 · 1080P  |  音轨 2 · 字幕 1", win._watch_side)
    ep_hint.setProperty("role", "muted")
    ep_hint.setTextFormat(Qt.PlainText)
    win._watch_side.body_layout().addWidget(ep_hint)
    track_hint = QLabel("音轨：国语 (AAC) / 英语原声 (EAC3)\n字幕：简体中文（已校对）\n解码：自动软解保护就绪", win._watch_side)
    track_hint.setProperty("role", "subtle")
    track_hint.setTextFormat(Qt.PlainText)
    track_hint.setWordWrap(True)
    win._watch_side.body_layout().addWidget(track_hint)
    for ep_i in range(1, 5):
        ep_b = QPushButton(f"第{ep_i:02d}集" + (" · 播放中" if ep_i == 1 else (" · 已预热" if ep_i == 2 else "")), win._watch_side)
        ep_b.setProperty("tier", "primary" if ep_i == 1 else "ghost")
        ep_b.setFixedHeight(32)
        win._watch_side.body_layout().addWidget(ep_b)
    win._watch_side.body_layout().addStretch(1)

    try:
        item = _make_item(
            (
                "https://cdn.example.invalid/shot/ep1.m3u8",
                "https://cdn.example.invalid/shot/ep2.m3u8",
                "https://cdn.example.invalid/shot/ep3.m3u8",
                "https://cdn.example.invalid/shot/ep4.m3u8",
            )
        )
        win.resize(1260, 830)
        win.show()
        assert player.play_episode(item, item.routes[0], item.routes[0].episodes[0]) is True
        win.set_title("星海航道 · 第01集")
        win.set_drawer_open(True)
        tools_panel.set_series_key(item.key)
        player.set_series_skip_prefs(30, 90, announce=False)
        player._on_dur(2_700_000)
        mp.pos = 2_570_000  # 40s before 90s outro threshold (2,610s) -> triggers Ep2 prefetch!
        player._on_pos(2_570_000)
        _wait_until(qapp, lambda: bool(player.prewarmed_next_info()["proxy_url"]))
        player._on_prefetch_ready_ui(
            item.routes[0].episodes[1].url,
            str(player.prewarmed_next_info()["proxy_url"]),
        )
        player.seek_slider.set_buffer_progress(0.98)
        player._ab_loop.mark(1_200_000)
        player._ab_loop.mark(1_500_000)
        player.add_bookmark(1_800_000)
        tools_panel.refresh_state()

        for th_name in STUDIO_THEMES:
            studio_theme.apply(th_name, app=qapp)
            qapp.setPalette(build_studio_palette(th_name, accent_key=studio_theme.accent_key))
            win.apply_theme()
            player.apply_theme()
            tools_panel.apply_theme()
            win.resize(1260, 830)
            qapp.processEvents()

            # WCAG >= 4.5:1 verification in both obsidian and alabaster
            t = studio_theme.token
            assert _wcag_contrast(t("text"), t("bg")) >= 4.5, th_name
            assert _wcag_contrast(t("muted"), t("bg")) >= 4.5, th_name
            assert _wcag_contrast(t("text"), t("surface")) >= 4.5, th_name
            assert _wcag_contrast(t("muted"), t("surface")) >= 4.5, th_name
            assert _wcag_contrast(t("text"), t("card2")) >= 4.5, th_name
            assert _wcag_contrast(t("muted"), t("card2")) >= 4.5, th_name
            assert _wcag_contrast(t("accent"), t("accent_bg")) >= 4.5, th_name
            toks = player_tools_theme_tokens()
            assert _wcag_contrast(toks["text"], toks["surface"]) >= 4.5, th_name
            assert _wcag_contrast(toks["badge_fg"], toks["badge_bg"]) >= 4.5, th_name

            # Paint crisp theme-tokenized stage frame for offscreen capture
            st_sz = player._stage_stack.size()
            canvas = QImage(max(320, st_sz.width()), max(180, st_sz.height()), QImage.Format_ARGB32)
            p = QPainter(canvas)
            p.setRenderHint(QPainter.Antialiasing, True)
            grad = QLinearGradient(0, 0, canvas.width(), canvas.height())
            grad.setColorAt(0.0, QColor(t("bg")))
            grad.setColorAt(0.55, QColor(t("card2")))
            grad.setColorAt(1.0, QColor(t("surface")))
            p.fillRect(canvas.rect(), grad)
            p.setPen(QColor(t("text")))
            p.setFont(mono_font(16.0, bold=True))
            p.drawText(canvas.rect().adjusted(0, -24, 0, -24), Qt.AlignCenter, "星海航道 · 第01集  [1080P · 主线]")
            p.setPen(QColor(t("muted")))
            p.setFont(mono_font(10.5, bold=False))
            p.drawText(
                canvas.rect().adjusted(0, 22, 0, 22),
                Qt.AlignCenter,
                "42:50 / 45:00  ·  下一集后台预热已就绪  ·  多音轨/软解保护",
            )
            p.end()
            player._placeholder.setPixmap(QPixmap.fromImage(canvas))
            player._stage_stack.setCurrentWidget(player._placeholder)

            _send_slider_hover(player.seek_slider, int(player.seek_slider.width() * 0.92))
            qapp.processEvents()

            assert player._scrub_bubble.isVisible() is True
            assert not player._scrub_bubble.geometry().intersects(player._next_banner.geometry())
            assert not player._scrub_bubble.geometry().intersects(player.seek_handle_rect())
            assert win.width() == 1260 and win.height() == 830
            out_fp = shot_dir / f"C10_{th_name}.png"
            pix = win.grab()
            assert pix.width() == 1260 and pix.height() == 830
            assert pix.save(str(out_fp), "PNG")
            assert out_fp.is_file() and out_fp.stat().st_size > 16_384
    finally:
        tools_panel.shutdown()
        win.shutdown()
        studio_theme.apply(prev_theme, app=qapp)
        _flush_qt(qapp)
