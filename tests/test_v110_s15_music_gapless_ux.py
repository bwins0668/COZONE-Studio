"""COZONE Studio v1.1.0 S15: Music end-of-track pre-buffer, lyric click/drag seek & HD artwork fallback tests."""
from __future__ import annotations

import errno
import json
import os
from pathlib import Path
import threading
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from PySide6.QtCore import QBuffer, QIODevice, QPoint, QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QImage, QLinearGradient, QPainter, QPen, QPixmap
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from cozone.core import music_artwork as MA
from cozone.core import settings as S
from cozone.core.audio_quality import AudioQuality
from cozone.core.free_music_hub import FreeMusicTrack, FreePlaylistCard, ResolvedStream
from cozone.core.hires_site_template import HiResAlbumDetail, HiResNetdiskMirror, HiResTrack
from cozone.core.music_library_store import LrcLine
from cozone.core.settings import Settings
from cozone.gui.studio import music_detail_view as MDV
from cozone.gui.studio import page_music as PM
from cozone.gui.studio.motion import ShimmerSkeleton
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme
from cozone.gui.studio.window import StudioWindow
from tests import qt_helpers


@pytest.fixture(scope="module")
def app(request) -> QApplication:
    qapp = qt_helpers.qapp(request)
    studio_theme.apply("obsidian", app=qapp)
    return qapp


def _pump_until(app: QApplication, pred, *, timeout_s: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        app.processEvents()
        if pred():
            return
        time.sleep(0.008)
    app.processEvents()
    if not pred():
        raise TimeoutError("Timed out waiting for Qt async condition")


def _pump_ms(app: QApplication, ms: int = 80) -> None:
    deadline = time.monotonic() + (ms / 1000.0)
    while time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.008)


def _make_png_bytes(w: int = 128, h: int = 128, color: str = "#4b6cb7") -> bytes:
    img = QImage(w, h, QImage.Format.Format_ARGB32)
    img.fill(QColor(color))
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    assert img.save(buf, "PNG")
    return bytes(buf.data())


def _make_album_art_png_bytes(side: int = 360) -> bytes:
    img = QImage(side, side, QImage.Format.Format_ARGB32)
    img.fill(Qt.GlobalColor.transparent)
    p = QPainter(img)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    grad = QLinearGradient(0, 0, side, side)
    grad.setColorAt(0.0, QColor(34, 48, 68))
    grad.setColorAt(0.55, QColor(58, 80, 107))
    grad.setColorAt(1.0, QColor(24, 32, 46))
    p.fillRect(0, 0, side, side, grad)
    c = QPointF(side * 0.5, side * 0.5)
    r = side * 0.34
    p.setPen(QPen(QColor(244, 244, 246, 56), 1.6))
    p.setBrush(QColor(15, 19, 26, 220))
    p.drawEllipse(c, r, r)
    p.setBrush(Qt.BrushStyle.NoBrush)
    for ratio in (0.78, 0.58, 0.40):
        p.setPen(QPen(QColor(228, 228, 231, 44), 1.1))
        p.drawEllipse(c, r * ratio, r * ratio)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor(228, 228, 231, 215))
    p.drawEllipse(c, r * 0.17, r * 0.17)
    p.setBrush(QColor(20, 26, 36))
    p.drawEllipse(c, r * 0.055, r * 0.055)
    p.end()
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    assert img.save(buf, "PNG")
    return bytes(buf.data())


def _rel_luminance(col: QColor) -> float:
    def _lin(ch: float) -> float:
        return ch / 12.92 if ch <= 0.03928 else ((ch + 0.055) / 1.055) ** 2.4

    return 0.2126 * _lin(col.redF()) + 0.7152 * _lin(col.greenF()) + 0.0722 * _lin(col.blueF())


def _contrast_ratio(fg: QColor | str, bg: QColor | str) -> float:
    c_fg = fg if isinstance(fg, QColor) else QColor(str(fg))
    c_bg = bg if isinstance(bg, QColor) else QColor(str(bg))
    if c_fg.alpha() < 255:
        a = c_fg.alphaF()
        c_fg = QColor.fromRgbF(
            c_fg.redF() * a + c_bg.redF() * (1.0 - a),
            c_fg.greenF() * a + c_bg.greenF() * (1.0 - a),
            c_fg.blueF() * a + c_bg.blueF() * (1.0 - a),
        )
    l1, l2 = sorted([_rel_luminance(c_fg), _rel_luminance(c_bg)], reverse=True)
    return (l1 + 0.05) / (l2 + 0.05)


class _FakeMediaPlayer:
    def __init__(self, duration_ms: int = 200_000) -> None:
        self._duration_ms = duration_ms
        self._pos_ms = 0
        self.seeks: list[int] = []
        self.sources: list[str] = []
        self.playing: bool = False

    def duration(self) -> int:
        return self._duration_ms

    def position(self) -> int:
        return self._pos_ms

    def setPosition(self, pos_ms: int) -> None:  # noqa: N802
        self._pos_ms = int(pos_ms)
        self.seeks.append(int(pos_ms))

    def setSource(self, qurl) -> None:  # noqa: N802
        s = qurl.toString() if hasattr(qurl, "toString") else str(qurl)
        self.sources.append(s)

    def play(self) -> None:
        self.playing = True

    def pause(self) -> None:
        self.playing = False

    def stop(self) -> None:
        self.playing = False


def _make_isolated_music_page(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    disable_cover_workers: bool = True,
):
    studio_theme.apply("obsidian", app=app)
    app_root = tmp_path / "appdata"
    app_root.mkdir(parents=True, exist_ok=True)
    out_dir = tmp_path / "downloads"
    out_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(S, "app_dir", lambda: app_root)
    monkeypatch.setattr(PM, "app_dir", lambda: app_root)

    toasts: list[str] = []
    started_sources: list[str] = []
    host = SimpleNamespace(
        s=SimpleNamespace(out_dir=str(out_dir), proxy_for=lambda *_a: ""),
        admit_text=lambda text, **_kw: (len([ln for ln in str(text or "").splitlines() if ln.strip()]), 0, []),
        toast_requested=SimpleNamespace(emit=lambda msg: toasts.append(str(msg))),
        open_accounts=lambda *_a, **_kw: None,
    )
    page = PM.MusicHubPage(host)
    if disable_cover_workers:
        page._prefetch_track_covers = lambda *_a, **_kw: None
        page._prefetch_covers = lambda *_a, **_kw: None

    fake_player = _FakeMediaPlayer(200_000)
    page._player = fake_player
    page._ensure_player = lambda: True

    def _fake_start_media_source(qurl, *, resume_ms: int = 0, autoplay: bool = True, source_key: str = "") -> None:
        url_s = qurl.toString() if hasattr(qurl, "toString") else str(qurl)
        started_sources.append(url_s)
        fake_player.setSource(qurl)
        fake_player._pos_ms = max(0, int(resume_ms or 0))
        fake_player.playing = bool(autoplay)
        page._active_media_source_key = source_key or url_s
        page._user_paused_or_stopped = not bool(autoplay)
        page._stopped_naturally = False
        page._set_playing_ui(bool(autoplay))

    page._start_media_source = _fake_start_media_source
    page.resize(1180, 760)
    page.show()
    app.processEvents()
    return page, fake_player, started_sources, toasts, app_root


# ============================================================================
# 1. Next-Track Silent Pre-Resolve & Pre-Buffer (<8s / >=85% & <=12s)
# ============================================================================


def test_s15_next_track_prebuffer_final_8s_hits_cache_under_150ms_zero_duplicate_requests(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Entering final 8s (or >=85% & <=12s) pre-warms next track; natural switch hits cache <150ms with 0 extra calls."""
    MA.clear_cover_cache()
    page, fake_player, started_sources, _toasts, _app_root = _make_isolated_music_page(
        app, tmp_path, monkeypatch, disable_cover_workers=False
    )

    resolve_counts: dict[str, int] = {}
    lyrics_counts: dict[str, int] = {}
    cover_counts: dict[str, int] = {}
    png_b = _make_png_bytes(96, 96, "#3b5998")

    def _fake_resolve_stream(track: FreeMusicTrack, quality: str, *, stop=None):
        _ = stop
        resolve_counts[track.rid] = resolve_counts.get(track.rid, 0) + 1
        return ResolvedStream(
            url=f"https://cdn.example.test/audio/{track.rid}_{quality}.flac",
            actual_quality=quality,
            badge_text="无损 FLAC",
            codec="FLAC",
            source=track.source,
            source_label="QQ音乐",
        )

    def _fake_fetch_lyrics(title: str, artist: str, *, source: str = "", rid: str = "", timeout: float = 4.0, proxy=None):
        _ = (artist, source, timeout, proxy)
        key = rid or title
        lyrics_counts[key] = lyrics_counts.get(key, 0) + 1
        return [
            LrcLine(time_ms=1000, text=f"{title} 第一句同步歌词"),
            LrcLine(time_ms=6500, text=f"{title} 第二句同步歌词"),
        ]

    def _fake_resolve_cover(title: str, artist: str = "", album: str = "", *, source: str = "", rid: str = "", **_kw):
        _ = (title, artist, album, source)
        return f"https://is1-ssl.mzstatic.com/image/thumb/Music/{rid or 'x'}/600x600bb.jpg"

    def _fake_fetch_cover(url: str, **_kw) -> bytes:
        cover_counts[url] = cover_counts.get(url, 0) + 1
        return png_b

    monkeypatch.setattr(page._hub, "resolve_stream", _fake_resolve_stream)
    monkeypatch.setattr(PM, "fetch_lyrics_for_track", _fake_fetch_lyrics)
    monkeypatch.setattr(MA, "resolve_track_cover_url", _fake_resolve_cover)
    monkeypatch.setattr(MA, "fetch_cover_bytes", _fake_fetch_cover)

    try:
        tracks = [
            FreeMusicTrack("qq:101", "qq", "101", "夜曲", "周杰伦", album="十一月的萧邦", duration_s=200),
            FreeMusicTrack("qq:102", "qq", "102", "发如雪", "周杰伦", album="十一月的萧邦", duration_s=240),
            FreeMusicTrack("qq:103", "qq", "103", "枫", "周杰伦", album="十一月的萧邦", duration_s=235),
        ]
        page.set_section("music_player")
        page._play_free_track_list(tracks, start_index=0)
        _pump_until(
            app,
            lambda: len(started_sources) == 1
            and page._stream_worker is None
            and page._lyrics_worker is None
            and len(page._cover_workers) == 0,
        )

        assert page.current_track_summary()[0] == "夜曲"
        assert resolve_counts == {"101": 1}
        assert lyrics_counts == {"101": 1}
        assert len(page._prefetched_tracks) == 0

        # Mid-song position (remaining 150s > 8s, progress 25% < 85%) -> MUST NOT prefetch yet
        page._on_position_changed(50_000)
        _pump_ms(app, 60)
        assert len(page._prefetched_tracks) == 0
        assert "102" not in resolve_counts

        # Enter final 8 seconds (194.5s / 200s -> remaining 5.5s <= 8s) -> triggers background pre-warm of track 102
        page._on_position_changed(194_500)
        _pump_until(app, lambda: len(page._prefetched_tracks) == 1 and page._prefetch_worker is None)

        # Active UI MUST still show track 101 without cross-talk while 101 finishes playing
        assert page.current_track_summary()[0] == "夜曲"
        assert page.stage_title_lbl.text() == "夜曲"
        assert resolve_counts.get("102") == 1
        assert lyrics_counts.get("102") == 1
        expected_cov_102 = "https://is1-ssl.mzstatic.com/image/thumb/Music/102/600x600bb.jpg"
        assert cover_counts.get(expected_cov_102) == 1

        # Further position ticks in the final 5s must NOT trigger duplicate prefetch calls
        page._on_position_changed(196_000)
        page._on_position_changed(198_500)
        _pump_ms(app, 50)
        assert resolve_counts.get("102") == 1
        assert lyrics_counts.get("102") == 1
        assert cover_counts.get(expected_cov_102) == 1

        # Natural track transition into track 102 -> direct cache hit < 150ms, ZERO duplicate network requests!
        t0 = time.perf_counter()
        page.next_track()
        switch_ms = (time.perf_counter() - t0) * 1000.0
        _pump_ms(app, 60)

        assert switch_ms < 150.0, f"Expected pre-buffered track switch < 150ms, got {switch_ms:.2f}ms"
        assert page.current_track_summary()[0] == "发如雪"
        assert started_sources[-1] == "https://cdn.example.test/audio/102_lossless.flac"
        assert [ln.text for ln in page._lrc_lines] == ["发如雪 第一句同步歌词", "发如雪 第二句同步歌词"]
        assert page._cover_cache.has_mem(expected_cov_102)
        assert resolve_counts.get("102") == 1
        assert lyrics_counts.get("102") == 1
        assert cover_counts.get(expected_cov_102) == 1

        # Also test >= 85% progress with remaining <= 12s trigger (e.g. 90s / 100s -> 90% & 10s left) in sequential mode
        fake_player._duration_ms = 100_000
        page._play_mode = "order"
        page._on_position_changed(90_000)
        _pump_until(app, lambda: len(page._prefetched_tracks) == 1 and page._prefetch_worker is None)
        assert resolve_counts.get("103") == 1
        assert lyrics_counts.get("103") == 1

        t1 = time.perf_counter()
        page.next_track()
        switch2_ms = (time.perf_counter() - t1) * 1000.0
        _pump_ms(app, 60)
        assert switch2_ms < 150.0
        assert page.current_track_summary()[0] == "枫"
        assert started_sources[-1] == "https://cdn.example.test/audio/103_lossless.flac"
        assert resolve_counts.get("103") == 1
        assert lyrics_counts.get("103") == 1
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_s15_manual_switch_to_other_song_never_reuses_or_crosstalks_old_prefetch(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Manual switch to another track invalidates both cached and in-flight prefetches without cross-talk."""
    page, fake_player, started_sources, _toasts, _app_root = _make_isolated_music_page(app, tmp_path, monkeypatch)

    resolve_calls: list[str] = []
    inflight_gate = threading.Event()
    inflight_started = threading.Event()
    slow_rid = {"target": ""}

    def _resolve(track: FreeMusicTrack, quality: str, *, stop=None):
        _ = stop
        resolve_calls.append(f"{track.rid}:{quality}")
        if track.rid == slow_rid["target"]:
            inflight_started.set()
            inflight_gate.wait(3.0)
        return ResolvedStream(
            url=f"https://cdn.example.test/stream/{track.rid}_{quality}.flac",
            actual_quality=quality,
            badge_text="无损 FLAC",
            codec="FLAC",
            source="qq",
            source_label="QQ音乐",
        )

    def _lyrics(title: str, *_a, **_kw):
        return [LrcLine(time_ms=1000, text=f"{title}-歌词")]

    monkeypatch.setattr(page._hub, "resolve_stream", _resolve)
    monkeypatch.setattr(PM, "fetch_lyrics_for_track", _lyrics)

    try:
        tracks = [
            FreeMusicTrack("qq:201", "qq", "201", "曲目一", "歌手A", duration_s=200),
            FreeMusicTrack("qq:202", "qq", "202", "曲目二", "歌手B", duration_s=200),
            FreeMusicTrack("qq:203", "qq", "203", "曲目三", "歌手C", duration_s=200),
            FreeMusicTrack("qq:204", "qq", "204", "曲目四", "歌手D", duration_s=200),
        ]
        fake_player._duration_ms = 200_000
        page._play_free_track_list(tracks, start_index=0)
        _pump_until(app, lambda: started_sources == ["https://cdn.example.test/stream/201_lossless.flac"])

        # 1) Completed prefetch for 202 exists, user manually jumps to 203 instead!
        page._on_position_changed(195_000)
        _pump_until(app, lambda: len(page._prefetched_tracks) == 1 and page._prefetch_worker is None)
        assert "202:lossless" in resolve_calls

        page._play_queue_index(2)  # Manual jump to 203
        _pump_until(
            app,
            lambda: started_sources[-1] == "https://cdn.example.test/stream/203_lossless.flac"
            and page._lyrics_worker is None,
        )
        assert page.current_track_summary()[0] == "曲目三"
        assert [ln.text for ln in page._lrc_lines] == ["曲目三-歌词"]
        # Old prefetch cache from track 201's generation MUST be purged
        assert len(page._prefetched_tracks) == 0

        # 2) In-flight prefetch for unplayed 204 (from 203 -> 204) cancelled when user manually clicks 202
        slow_rid["target"] = "204"
        page._on_position_changed(195_500)
        assert inflight_started.wait(2.5)

        slow_rid["target"] = ""
        page._play_queue_index(1)  # Manual jump to 202 while 201 prefetch is in-flight
        inflight_gate.set()
        _pump_until(
            app,
            lambda: started_sources[-1] == "https://cdn.example.test/stream/202_lossless.flac"
            and page._prefetch_worker is None
            and page._lyrics_worker is None,
        )
        _pump_ms(app, 80)

        assert page.current_track_summary()[0] == "曲目二"
        assert started_sources[-1] == "https://cdn.example.test/stream/202_lossless.flac"
        assert [ln.text for ln in page._lrc_lines] == ["曲目二-歌词"]
        assert len(page._prefetched_tracks) == 0
    finally:
        inflight_gate.set()
        page.shutdown()
        page.close()
        page.deleteLater()
        qt_helpers.flush_deferred_deletes()


# ============================================================================
# 2. Click-to-Seek & Drag-to-Seek Synced Lyrics
# ============================================================================


def test_s15_lyrics_click_and_drag_seek_exact_milliseconds_and_highlight(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Clicking or dragging across timestamped lyric rows seeks to exact ms (including offset/CUE) and highlights."""
    page, fake_player, _sources, _toasts, _app_root = _make_isolated_music_page(app, tmp_path, monkeypatch)
    seek_signals: list[int] = []
    page.lyric_seeked.connect(seek_signals.append)

    try:
        page.set_section("music_player")
        lrc_lines = [
            LrcLine(time_ms=1_250, text="前奏落叶缓缓飘落\nAutumn leaves drift down"),
            LrcLine(time_ms=14_680, text="风吹过街角的旧唱片店\nWind passes the corner record shop"),
            LrcLine(time_ms=32_940, text="副歌第一句高潮点亮夜空\nChorus lights up the night sky"),
            LrcLine(time_ms=58_400, text="尾奏余音绕梁\nOutro resonance"),
        ]
        tr = PM._MusicQueueTrack(
            track_id="qq:301",
            title="七里香",
            artist="周杰伦",
            album="七里香",
            source="qq",
            duration_s=200,
            lrc_lines=lrc_lines,
            lyrics_resolved=True,
        )
        page._queue = [tr]
        page._queue_index = 0
        page._set_playing_ui(True)
        page._update_now_playing_metadata(tr)
        app.processEvents()

        # 1) Real Qt mouse click on row 2 in lrc_list viewport -> exact 32,940 ms seek & highlight
        rect2 = page.lrc_list.visualItemRect(page.lrc_list.item(2))
        assert not rect2.isEmpty()
        fake_player.seeks.clear()
        seek_signals.clear()
        QTest.mouseClick(page.lrc_list.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, rect2.center())
        app.processEvents()

        assert fake_player.seeks[-1] == 32_940
        assert seek_signals[-1] == 32_940
        assert page.lrc_list.currentRow() == 2
        assert page._active_lrc_idx == 2
        assert "副歌第一句" in page.bar_lyric_lbl.text()
        assert page.stage_pos_lbl.text() == "0:32"

        # 2) Vertical mouse drag from row 0 -> row 3 -> release on row 3 seeks to 58,400 ms!
        rect0 = page.lrc_list.visualItemRect(page.lrc_list.item(0))
        rect3 = page.lrc_list.visualItemRect(page.lrc_list.item(3))
        fake_player.seeks.clear()
        vp = page.lrc_list.viewport()
        QTest.mousePress(vp, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, rect0.center())
        QTest.mouseMove(vp, rect2.center())
        app.processEvents()
        QTest.mouseMove(vp, rect3.center())
        app.processEvents()
        QTest.mouseRelease(vp, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, rect3.center())
        app.processEvents()

        assert fake_player.seeks[-1] == 58_400
        assert page.lrc_list.currentRow() == 3
        assert page._active_lrc_idx == 3
        assert "尾奏余音绕梁" in page.bar_lyric_lbl.text()

        # 3) With +0.5s lyric offset AND CUE chapter start_ms=10_000 -> exact cue_base + time_ms + offset_ms
        tr.cue_start_ms = 10_000
        tr.cue_end_ms = 210_000
        page._shift_lyrics_offset(500)
        fake_player.seeks.clear()
        page._on_lyric_item_clicked(page.lrc_list.item(1))
        assert fake_player.seeks[-1] == 10_000 + 14_680 + 500

        # 4) Non-timed placeholder item click must NOT seek
        page._set_lyrics_lines([])
        fake_player.seeks.clear()
        page._on_lyric_item_clicked(page.lrc_list.item(0))
        assert fake_player.seeks == []
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        qt_helpers.flush_deferred_deletes()


# ============================================================================
# 3. High-Res Album Cover Multi-Source Fallback (404/403 -> iTunes 600x600bb / Deezer)
# ============================================================================


def test_s15_music_artwork_404_fallback_itunes_600x600bb_deezer_and_atomic_cache(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When original cover returns 404/403, music_artwork falls back to iTunes 600x600bb / Deezer and caches atomically."""
    app_root = tmp_path / "art_appdata"
    app_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(S, "app_dir", lambda: app_root)
    MA.clear_cover_cache()

    hd_itunes_png = _make_png_bytes(600, 600, "#2b5876")
    hd_deezer_png = _make_png_bytes(500, 500, "#4e4376")
    request_log: list[str] = []

    def _fake_pinned_request(url: str, *, method: str = "GET", **_kw) -> tuple[int, bytes, str]:
        _ = method
        request_log.append(url)
        sp = urlsplit(url)
        host = (sp.hostname or "").lower()
        if host == "broken.cdn.example":
            return 404, b"Not Found", url
        if host == "forbidden.cdn.example":
            return 403, b"<html>403 Forbidden</html>", url
        if host == "itunes.apple.com":
            qs = parse_qs(sp.query)
            term = (qs.get("term") or [""])[0]
            if "DeezerOnlySong" in term:
                return 200, json.dumps({"resultCount": 0, "results": []}).encode("utf-8"), url
            payload = {
                "resultCount": 1,
                "results": [
                    {
                        "trackName": "七里香",
                        "artistName": "周杰伦",
                        "collectionName": "七里香",
                        "artworkUrl100": "https://is1-ssl.mzstatic.com/image/thumb/Music126/v4/ab/cd/ef/100x100bb.jpg",
                    }
                ],
            }
            return 200, json.dumps(payload).encode("utf-8"), url
        if host == "is1-ssl.mzstatic.com" and "/600x600bb.jpg" in sp.path:
            return 200, hd_itunes_png, url
        if host == "api.deezer.com":
            payload = {
                "data": [
                    {
                        "title": "DeezerOnlySong",
                        "artist": {"name": "Daft Punk"},
                        "album": {
                            "title": "Discovery",
                            "cover_xl": "https://e-cdns-images.dzcdn.net/images/cover/123456/1000x1000-000000-80-0-0.jpg",
                        },
                    }
                ]
            }
            return 200, json.dumps(payload).encode("utf-8"), url
        if host == "e-cdns-images.dzcdn.net":
            return 200, hd_deezer_png, url
        return 404, b"", url

    monkeypatch.setattr(MA, "_pinned_request", _fake_pinned_request)

    # 1) Spy on os.fsync + os.replace to prove atomic same-directory temp file caching
    real_fsync = os.fsync
    real_replace = os.replace
    fsync_calls: list[int] = []
    replace_pairs: list[tuple[Path, Path]] = []

    monkeypatch.setattr(os, "fsync", lambda fd: (fsync_calls.append(fd), real_fsync(fd))[1])
    monkeypatch.setattr(
        os,
        "replace",
        lambda src, dst: (replace_pairs.append((Path(src), Path(dst))), real_replace(src, dst))[1],
    )

    dead_url = "https://broken.cdn.example/cover_404.jpg"
    raw_bytes, resolved_url = MA.fetch_track_cover_bytes(
        dead_url,
        title="七里香",
        artist="周杰伦",
        album="七里香",
        source="kw",
    )
    assert raw_bytes == hd_itunes_png
    assert MA.is_valid_image_bytes(raw_bytes)
    assert resolved_url == "https://is1-ssl.mzstatic.com/image/thumb/Music126/v4/ab/cd/ef/600x600bb.jpg"
    assert len(fsync_calls) >= 1
    assert replace_pairs and all(src.parent == dst.parent for src, dst in replace_pairs)
    assert list((app_root / "cover_cache").rglob("*.tmp")) == []

    # 2) Clear RAM cache -> second fetch hits atomic disk cache with ZERO network requests!
    MA.clear_cover_cache()
    request_log.clear()
    cached_bytes = MA.fetch_cover_bytes(resolved_url)
    assert cached_bytes == hd_itunes_png
    assert request_log == []

    # 3) 403 original cover + iTunes miss -> falls back cleanly to keyless Deezer HTTPS cover_xl!
    raw_dz, url_dz = MA.fetch_track_cover_bytes(
        "https://forbidden.cdn.example/403.jpg",
        title="DeezerOnlySong",
        artist="Daft Punk",
        album="Discovery",
    )
    assert raw_dz == hd_deezer_png
    assert url_dz.startswith("https://e-cdns-images.dzcdn.net/") and "1000x1000" in url_dz

    # 4) Simulated ENOSPC during atomic cache write leaves zero orphan .tmp files and preserves foreign .tmp
    cache_dir = app_root / "cover_cache"
    foreign_tmp = cache_dir / "keep_foreign.tmp"
    foreign_tmp.write_bytes(b"FOREIGN_TMP")
    monkeypatch.setattr(os, "fsync", lambda _fd: (_ for _ in ()).throw(OSError(errno.ENOSPC, "No space left")))
    MA._disk_cover_write("enospc_probe_hash_0123456789abcdef", hd_itunes_png)
    assert [p.name for p in cache_dir.glob("*.tmp")] == ["keep_foreign.tmp"]
    monkeypatch.setattr(os, "fsync", real_fsync)

    # 5) End-to-end MusicHubPage tracklist upgrades a 404 track cover via fallback automatically
    page, _fp, _src, _toasts, _ar = _make_isolated_music_page(
        app, tmp_path / "ui_sub", monkeypatch, disable_cover_workers=False
    )
    monkeypatch.setattr(S, "app_dir", lambda: app_root)
    try:
        tr_404 = FreeMusicTrack(
            "kw:909",
            "kw",
            "909",
            "DeezerOnlySong",
            "Daft Punk",
            album="Discovery",
            cover_url="https://forbidden.cdn.example/403_ui.jpg",
        )
        page._populate_free_tracklist([tr_404], title="高清封面回退核验", subtitle="1 首")
        _pump_until(
            app,
            lambda: len(page._cover_workers) == 0
            and "dzcdn.net" in page._tracklist_tracks[0].cover_url,
        )
        assert page._cover_cache.has_mem(page._tracklist_tracks[0].cover_url)
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        qt_helpers.flush_deferred_deletes()


# ============================================================================
# 4. Two-Wave Search/Skeleton Transition, 0 Orphan Popups, 4-Theme WCAG >= 4.5:1 & Screenshots
# ============================================================================


def test_s15_two_wave_skeleton_zero_orphan_popups_four_theme_wcag_and_screenshots(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify two-wave progressive search, clean skeleton hide (0 orphan popups), 4-theme >=4.5:1, and S15 PNGs."""
    monkeypatch.setenv("OG_INTENT_PROBE", "0")
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_SKIP_ONBOARDING", "1")

    app_root = tmp_path / "studio_s15_appdata"
    app_root.mkdir(parents=True, exist_ok=True)
    out_dir = tmp_path / "studio_s15_dl"
    out_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(S, "app_dir", lambda: app_root)
    monkeypatch.setattr(PM, "app_dir", lambda: app_root)

    settings = Settings()
    settings.out_dir = str(out_dir)
    settings.theme = "obsidian"
    settings.check_updates = False
    settings.auto_update_kernel = False
    settings.watch_clipboard = False
    settings.minimize_to_tray = False
    settings.restore_tasks = False

    baseline_top = {id(w) for w in app.topLevelWidgets()}
    win = StudioWindow(settings)
    if win.page_cinema is not None and hasattr(win.page_cinema, "_init_load_timer"):
        win.page_cinema._init_load_timer.stop()
    win.host.set_paused(True)

    dv = MDV.AlbumDetailView()
    try:
        win.resize(1260, 820)
        win.show()
        win.switch_workspace("music", target_page="music_discover")
        app.processEvents()

        page = win.page_music
        assert page is not None
        page._prefetch_track_covers = lambda *_a, **_kw: None
        page._prefetch_covers = lambda *_a, **_kw: None

        # 1) AlbumDetailView loading=True mounts ShimmerSkeletons, then hides & cleans them with 0 orphan popups
        sample_detail = HiResAlbumDetail(
            site_id="cnhires",
            item_id="11015",
            source_url="https://www.cnhires.com/album/11015.html",
            title="久石让 · 天空之城交响组曲 (24bit/96kHz)",
            artist="久石让",
            release_info="Studio Orchestra Master",
            spec_badge="FLAC 24bit/96kHz",
            quality=AudioQuality(codec="FLAC", bit_depth=24, sample_rate=96000, bitrate=3050000),
            tracks=tuple(
                HiResTrack(index=i + 1, title=f"乐章 {i + 1:02d} — 交响诗篇", duration_sec=210 + i * 7, spec="FLAC 24bit/96kHz")
                for i in range(30)
            ),
            mirrors=(
                HiResNetdiskMirror(platform="quark", platform_label="夸克网盘", url="https://pan.quark.cn/s/example15", access_code="s15k"),
            ),
        )
        loading_stub = SimpleNamespace(
            site_id="cnhires",
            item_id="11015",
            title="久石让 · 天空之城交响组曲",
            artist="久石让",
            spec_badge="FLAC 24bit/96kHz",
            tracks=(),
            mirrors=(),
            audition_url="",
            description="",
        )
        dv.resize(980, 660)
        dv.show()
        dv.set_detail(loading_stub, loading=True)
        app.processEvents()
        assert dv.findChild(ShimmerSkeleton, "albumDetailTracksSkeleton") is not None
        assert dv.findChild(ShimmerSkeleton, "albumDetailMirrorsSkeleton") is not None

        dv.set_detail(sample_detail, loading=False)
        # First wave renders 24 rows synchronously, second wave completes all 30 incrementally
        assert len(dv._track_rows) == 24
        _pump_until(app, lambda: len(dv._track_rows) == 30)
        qt_helpers.flush_deferred_deletes()
        assert dv.findChild(ShimmerSkeleton, "albumDetailTracksSkeleton") is None

        # 2) Two-wave search batch -> final completion preserves scroll/selection & hides tracklist_skeleton
        wave2_gate = threading.Event()
        wave1_tracks = [
            FreeMusicTrack("qq:1", "qq", "1", "晴天", "周杰伦", album="叶惠美", duration_s=269, source_label="QQ音乐"),
            FreeMusicTrack("qq:2", "qq", "2", "七里香", "周杰伦", album="七里香", duration_s=299, source_label="QQ音乐"),
        ]
        wave2_tracks = wave1_tracks + [
            FreeMusicTrack("wy:3", "wy", "3", "夜曲", "周杰伦", album="十一月的萧邦", duration_s=226, source_label="网易云"),
            FreeMusicTrack("kw:4", "kw", "4", "稻香", "周杰伦", album="魔杰座", duration_s=223, source_label="酷我"),
        ]

        def _two_wave_search(kw, *, on_batch=None, **_kw):
            _ = kw
            if callable(on_batch):
                on_batch(wave1_tracks)
            wave2_gate.wait(2.0)
            return wave2_tracks

        monkeypatch.setattr(page, "_bounded_multi_provider_search", _two_wave_search)
        page.search_input.setText("周杰伦")
        page._run_discover_search("周杰伦")
        _pump_until(app, lambda: page.track_table.rowCount() == 2)
        assert page.tracklist_stack.currentIndex() == 0
        assert not page.tracklist_skeleton.isVisible()
        page.track_table.selectRow(1)

        wave2_gate.set()
        _pump_until(app, lambda: page.track_table.rowCount() == 4 and page._search_worker is None)
        assert page.track_table.currentRow() == 1

        # 3) Populate rich Now Playing stage with HD cover + synced lyrics for 4-theme WCAG audit & screenshots
        cover_bytes = _make_album_art_png_bytes(360)
        cover_url = "https://is1-ssl.mzstatic.com/image/thumb/Music/s15/600x600bb.jpg"
        page._cover_cache.put_bytes(cover_url, cover_bytes, dpr=1.0)
        for idx, tr in enumerate(wave2_tracks):
            wave2_tracks[idx] = FreeMusicTrack(
                tr.track_id,
                tr.source,
                tr.rid,
                tr.title,
                tr.artist,
                album=tr.album,
                duration_s=tr.duration_s,
                cover_url=cover_url,
                source_label=tr.source_label,
                quality_hint="FLAC",
            )
        page._populate_free_tracklist(wave2_tracks, title="热门无损精选", subtitle="聚合推荐 · 4 首")

        sample_lrc = [
            LrcLine(time_ms=1_500, text="故事的小黄花 从出生那年就飘着\nLittle yellow flowers of the story drift since birth"),
            LrcLine(time_ms=8_200, text="童年的荡秋千 随记忆一直晃到现在\nChildhood swing sways all the way into memory"),
            LrcLine(time_ms=16_400, text="吹着前奏望着天空 我想起花瓣试着掉落\nWatching the sky as the intro plays"),
            LrcLine(time_ms=24_900, text="为你翘课的那一天 花落的那一天\nThe day petals fell across the classroom"),
        ]
        q_items = [page._free_track_to_queue_item(t) for t in wave2_tracks]
        q_items[0].url = "https://cdn.example.test/qiantian.flac"
        q_items[0].spec_badge = "无损 FLAC"
        q_items[0].lrc_lines = sample_lrc
        q_items[0].lyrics_resolved = True
        page._queue = q_items
        page._queue_index = 0
        page._rebuild_queue_list()
        page._update_now_playing_metadata(q_items[0])
        page._set_playing_ui(True)
        page.seek_to_lyric_row(1)
        app.processEvents()

        # Verify 0 orphan top-level popup widgets
        qt_helpers.flush_deferred_deletes()
        allowed_top = baseline_top | {id(win), id(dv)}
        orphan_popups = [
            w for w in app.topLevelWidgets()
            if id(w) not in allowed_top and isinstance(w, QWidget) and w.isVisible()
        ]
        assert orphan_popups == [], f"Unexpected visible orphan top-level widgets: {orphan_popups}"

        # 4) Four-theme WCAG >= 4.5:1 contrast verification
        for th in STUDIO_THEMES:
            studio_theme.apply(th, app=app)
            app.processEvents()

            text_c = studio_theme.token("text")
            muted_c = studio_theme.token("muted")
            card_c = studio_theme.token("card")
            card2_c = studio_theme.token("card2")
            sel_c = studio_theme.token("sel")
            page_bg = studio_theme.token("bg")
            pri_bg, pri_fg, _ph, _pp = PM._primary_btn_colors()

            assert _contrast_ratio(text_c, card_c) >= 4.5
            assert _contrast_ratio(muted_c, card_c) >= 4.5
            assert _contrast_ratio(text_c, sel_c) >= 4.5
            assert _contrast_ratio(text_c, card2_c) >= 4.5
            assert _contrast_ratio(pri_fg, pri_bg) >= 4.5
            assert _contrast_ratio(page.track_table.item(0, 1).foreground().color(), page_bg) >= 4.5
            assert _contrast_ratio(page.track_table.item(0, 2).foreground().color(), page_bg) >= 4.5

        # 5) Export S15_music_obsidian.png & S15_music_alabaster.png when screens dir is configured or present
        screens_env = os.environ.get("S15_SCREENS_DIR", "").strip()
        default_verify_root = Path("D:/cozone-build/verify-110")
        screens_dir = (
            Path(screens_env)
            if screens_env
            else (default_verify_root / "screens" if default_verify_root.is_dir() else None)
        )
        if screens_dir is not None:
            screens_dir.mkdir(parents=True, exist_ok=True)
            win.switch_page("music_player")
            for th, fname in (("obsidian", "S15_music_obsidian.png"), ("alabaster", "S15_music_alabaster.png")):
                studio_theme.apply(th, app=app)
                app.processEvents()
                out_png = screens_dir / fname
                pix = win.grab()
                assert not pix.isNull()
                assert pix.save(str(out_png))
                assert out_png.is_file() and out_png.stat().st_size > 10_000
    finally:
        wave2_gate.set() if "wave2_gate" in locals() else None
        studio_theme.apply("obsidian", app=app)
        dv.shutdown()
        dv.close()
        dv.deleteLater()
        win.shutdown()
        win.close()
        win.deleteLater()
        qt_helpers.flush_deferred_deletes()
