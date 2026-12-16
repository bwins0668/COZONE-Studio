"""COZONE v1.1.6 M25: End-to-End MusicHubPage Integration Test Suite & Screenshot Verification.

All tests run strictly offline under isolated temporary directories and real Qt offscreen widgets.
HEARING SAFETY: Never emits audible audio to real hardware devices (uses silent/mocked backends).
"""
from __future__ import annotations

import ast
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QRect, QUrl
from PySide6.QtGui import QColor, QFont, QImage, QPixmap
from PySide6.QtWidgets import QApplication, QWidget

from cozone.core import music_lossless_router as MLR
from cozone.core import settings as S
from cozone.core.audio_authenticity import AuthenticityReport, StreamTechnicalSpec
from cozone.core.free_music_hub import (
    HIFI_QUALITY_TIERS,
    FreeMusicTrack,
    FreePlaylistCard,
    ResolvedStream,
)
from cozone.core.hifi_audio_pipeline import HiFiPlaybackController
from cozone.core.hifi_wasapi_engine import HiFiAudioEndpoint
from cozone.core.music_playback import HIFI_PREFS_FILENAME, load_hifi_audio_prefs
from cozone.gui.studio import page_music as PM
from cozone.gui.studio.hifi_console_view import HiFiConsoleDialog, HiFiConsoleDrawer
from cozone.gui.studio.music_for_you_section import MusicForYouSection
from cozone.gui.studio.music_genre_matrix import MusicGenreMatrixWidget
from cozone.gui.studio.music_hero_carousel import MusicHeroCarousel
from cozone.gui.studio.music_hifi_bar_widget import HiFiStatusBarPill
from cozone.gui.studio.music_home_view import MusicDynamicHomeView
from cozone.gui.studio.music_shelf_cards import MusicShelfCardDelegate, compute_card_metrics
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme
from tests import qt_helpers

REPO_ROOT = Path(__file__).resolve().parents[1]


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
        time.sleep(0.01)
    app.processEvents()
    if not pred():
        raise TimeoutError("Timed out waiting for Qt async condition")


def _rel_luminance(col: QColor) -> float:
    def _lin(ch: float) -> float:
        return ch / 12.92 if ch <= 0.03928 else ((ch + 0.055) / 1.055) ** 2.4

    return (
        0.2126 * _lin(col.redF())
        + 0.7152 * _lin(col.greenF())
        + 0.7220 * 0.0
        + 0.0722 * _lin(col.blueF())
    )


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


def _rect_in(widget: QWidget, ancestor: QWidget) -> QRect:
    tl = widget.mapTo(ancestor, widget.rect().topLeft())
    return QRect(tl, widget.size())


def _make_colored_pixmap(w: int, h: int, color: str) -> QPixmap:
    img = QImage(w, h, QImage.Format.Format_ARGB32)
    img.fill(QColor(color))
    return QPixmap.fromImage(img)


def _pixmap_sha(pix: QPixmap) -> str:
    img = pix.toImage().convertToFormat(QImage.Format.Format_RGBA8888)
    ptr = img.constBits()
    raw = bytes(ptr[: img.sizeInBytes()])
    return hashlib.sha256(raw).hexdigest()


def _make_page(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    theme: str = "obsidian",
    intercept_playback: bool = True,
    preseed_session: dict | None = None,
):
    studio_theme.apply(theme, app=app)
    app_root = tmp_path / "appdata"
    app_root.mkdir(parents=True, exist_ok=True)
    out_dir = tmp_path / "downloads"
    out_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(S, "app_dir", lambda: app_root)
    monkeypatch.setattr(PM, "app_dir", lambda: app_root)
    if preseed_session is not None:
        (app_root / "music_last_session.json").write_text(
            json.dumps(preseed_session, ensure_ascii=False),
            encoding="utf-8",
        )

    toasts: list[str] = []
    started_urls: list[str] = []

    host = SimpleNamespace(
        s=SimpleNamespace(out_dir=str(out_dir), proxy_for=lambda *_a: ""),
        admit_text=lambda text, **_kw: (len([ln for ln in str(text or "").splitlines() if ln.strip()]), 0, []),
        toast_requested=SimpleNamespace(emit=lambda msg: toasts.append(str(msg))),
        open_accounts=lambda *_a, **_kw: None,
    )
    page = PM.MusicHubPage(host)
    page._prefetch_track_covers = lambda *_a, **_kw: None
    page._prefetch_covers = lambda *_a, **_kw: None
    page._fetch_online_lyrics_if_needed = lambda *_a, **_kw: None

    if intercept_playback:
        orig_start = page._start_media_source

        def _silent_start(qurl, *, resume_ms: int = 0, autoplay: bool = True, source_key: str = "", force_hifi: bool = False):
            url_s = qurl.toString() if hasattr(qurl, "toString") else str(qurl)
            started_urls.append(url_s)
            page._active_media_source_key = source_key or url_s
            page._user_paused_or_stopped = not bool(autoplay)
            page._stopped_naturally = False
            page._track_play_started_at = time.monotonic() if autoplay else 0.0
            page._track_max_played_ms = max(0, int(resume_ms or 0))
            page._track_completion_recorded = False
            page._set_playing_ui(bool(autoplay))
            page._sync_hifi_pill_from_state()

        page._orig_start_media_source = orig_start
        page._start_media_source = _silent_start

    page.resize(1280, 820)
    page.show()
    app.processEvents()
    return page, app_root, toasts, started_urls


def _cleanup_page(page: PM.MusicHubPage) -> None:
    if not getattr(page, "_shut", False):
        page.shutdown()
    page.close()
    page.deleteLater()
    qt_helpers.flush_deferred_deletes()


# ============================================================================
# 1. Dynamic Home View, Hero Carousel, Zero-Clip Shelf Cards & Editorial Covers
# ============================================================================


def test_m25_01_dynamic_home_mounts_all_five_layers_and_preserves_legacy_attrs(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page, _root, _toasts, _urls = _make_page(app, tmp_path, monkeypatch)
    try:
        assert isinstance(page.dynamic_home_view, MusicDynamicHomeView)
        assert isinstance(page._hero_carousel, MusicHeroCarousel)
        assert isinstance(page._for_you_section, MusicForYouSection)
        assert isinstance(page._genre_matrix, MusicGenreMatrixWidget)
        assert isinstance(page.album_delegate, MusicShelfCardDelegate)
        assert isinstance(page.hifi_pill, HiFiStatusBarPill)

        # Layer mounting verification
        assert page.dynamic_home_view.hero_widget is page._hero_carousel
        assert page.dynamic_home_view.for_you_widget is page._for_you_section
        assert page.dynamic_home_view.genre_widget is page._genre_matrix
        assert page.dynamic_home_view.charts_widget is not None
        assert len(page.dynamic_home_view.hifi_section.showcase_cards) >= 3

        # Legacy attribute contracts preserved
        assert page._discover_view is page.album_grid
        assert page._discover_model is page.album_model
        assert page._charts_section is page.dynamic_home_view._charts_section
        assert page.discover_grid_stack.currentWidget() is page.album_grid
        assert page.album_model.rowCount() >= 4
        assert len(page._for_you_section.visible_track_ids()) >= 6
        assert len(page._genre_matrix.genre_ids()) == 24
    finally:
        _cleanup_page(page)


def test_m25_02_hero_carousel_six_banners_navigation_and_actions(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page, _root, _toasts, started_urls = _make_page(app, tmp_path, monkeypatch)
    monkeypatch.setattr(
        page._hub,
        "resolve_stream",
        lambda tr, _q, *, stop=None: ResolvedStream(
            f"https://example.invalid/{tr.rid}.flac", "lossless", "无损 FLAC", "FLAC", "qq", "QQ音乐"
        ),
    )
    try:
        carousel = page._hero_carousel
        assert len(carousel._banners) == 6
        assert carousel.current_index() == 0
        # Every banner has a crisp pre-generated editorial pixmap
        for b in carousel._banners:
            pm = carousel._pixmaps.get(b.banner_id)
            assert pm is not None and not pm.isNull()

        carousel.go_next()
        assert carousel.current_index() == 1
        carousel.go_prev()
        assert carousel.current_index() == 0

        # Slide 0 Play -> starts Personal Radar FM
        carousel.banner_play_requested.emit(carousel._banners[0])
        app.processEvents()
        assert page._active_radio_mode == "personal_radar_fm"
        assert len(page._queue) >= 3

        # Slide 1 Open -> opens HiFi Console Dialog
        carousel.banner_open_requested.emit(carousel._banners[1])
        app.processEvents()
        assert page.hifi_console is not None and page._hifi_console_dialog.isVisible()
        page._hifi_console_dialog.close()

        # Slide 2 Open -> navigates to CNHiFi section
        carousel.banner_open_requested.emit(carousel._banners[2])
        app.processEvents()
        assert page._current_section == "music_cnhifi"
    finally:
        _cleanup_page(page)


def test_m25_03_shelf_cards_zero_clip_dpi_metrics_and_editorial_mosaic_covers(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page, _root, _toasts, _urls = _make_page(app, tmp_path, monkeypatch)
    try:
        # 1. Zero-clip metrics across 100%, 125%, 150%, 200% DPI font sizes
        for pt in (9.5, 12.0, 14.5, 19.0):
            f = QFont(page.album_grid.font())
            f.setPointSizeF(pt)
            m = compute_card_metrics(176, title_font=f)
            assert m.badge_height >= 24
            assert m.title_rect.height() >= 2 * m.title_line_spacing + 6
            assert m.subtitle_rect.height() >= m.sub_line_spacing + 4
            assert m.subtitle_rect.bottom() <= m.card_h - 8

        # 2. Stale/empty card covers yield 100% unique non-duplicate editorial covers
        cards = [
            FreePlaylistCard(
                card_id=f"chart_{i}",
                source="qq",
                title=f"巅峰热歌榜 {i}",
                subtitle=f"精选曲目 {i}",
                category="hot",
                cover_url="https://y.gtimg.cn/music/photo_new/T003R300x300M000001.jpg" if i % 2 == 0 else "",
                badge="官方榜",
            )
            for i in range(6)
        ]
        hashes = set()
        for c in cards:
            pm = page._resolve_shelf_card_pixmap(c, dpr=1.0)
            assert pm is not None and not pm.isNull()
            assert pm.width() >= 180 and pm.height() >= 180
            hashes.add(_pixmap_sha(pm))
        assert len(hashes) == len(cards), "Every chart card must render a unique editorial cover"

        # 3. Quad cover mosaic composes cleanly when 4 distinct track covers exist
        page._active_card_id = "chart_mosaic"
        tracks = []
        for idx, col in enumerate(("#2a4d69", "#4b86b4", "#adcbe3", "#e7eff6")):
            u = f"https://img.example.invalid/tr_{idx}.png"
            page._cover_cache.put(u, _make_colored_pixmap(120, 120, col))
            tracks.append(FreeMusicTrack(f"qq:m{idx}", "qq", f"m{idx}", f"曲目{idx}", "歌手", cover_url=u))
        page._tracklist_tracks = tracks
        page._maybe_compose_active_card_mosaic()
        assert "chart_mosaic" in page._card_mosaic_pixmaps
        mosaic = page._card_mosaic_pixmaps["chart_mosaic"]
        assert not mosaic.isNull() and mosaic.width() == 360 and mosaic.height() == 360
        resolved_mosaic = page._resolve_shelf_card_pixmap(
            FreePlaylistCard("chart_mosaic", "qq", "拼图歌单", "测试", "hot"), dpr=1.0
        )
        assert resolved_mosaic is mosaic
    finally:
        _cleanup_page(page)


# ============================================================================
# 2. 5-Tier Quality Combo, HiFi Status Pill, HiFi Console, Engine & Telemetry
# ============================================================================


def test_m25_04_five_tier_quality_combo_selection_and_persistence(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page, app_root, _toasts, _urls = _make_page(app, tmp_path, monkeypatch)
    page2 = None
    try:
        assert page.quality_combo.count() == len(HIFI_QUALITY_TIERS) == 5
        codes = [page.quality_combo.itemData(i) for i in range(page.quality_combo.count())]
        assert codes == ["standard", "exhigh", "lossless", "hires", "dsd_master"]

        # Select dsd_master via combo
        dsd_idx = page.quality_combo.findData("dsd_master")
        assert dsd_idx == 4
        page.quality_combo.setCurrentIndex(dsd_idx)
        app.processEvents()
        assert page.preferred_quality() == "dsd_master"
        assert page._library_store.get_preferred_quality() in ("hires", "dsd_master")
        saved_prefs = load_hifi_audio_prefs(app_root / HIFI_PREFS_FILENAME)
        assert saved_prefs.preferred_quality in ("hires", "dsd_master")

        # Legacy aliases normalize cleanly
        page.set_preferred_quality("sq")
        assert page.preferred_quality() == "lossless"
        page.set_preferred_quality("master")
        assert page.preferred_quality() == "dsd_master"

        # Restart fresh MusicHubPage -> dsd_master persists
        _cleanup_page(page)
        page2, _r2, _t2, _u2 = _make_page(app, tmp_path, monkeypatch)
        assert page2.preferred_quality() == "dsd_master"
        assert page2.quality_combo.currentData() == "dsd_master"
    finally:
        if page2 is not None:
            _cleanup_page(page2)
        elif not page._shut:
            _cleanup_page(page)


def test_m25_05_hifi_status_pill_and_console_open_preset_switch_and_persistence(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_endpoints = [
        HiFiAudioEndpoint(
            device_id="{0.0.0.00000000}.{usb-dac-01}",
            display_name="2- xDuoo USB Audio",
            is_default=True,
            is_usb_dac=True,
            supports_exclusive=True,
            native_sample_rates=(44100, 48000, 96000, 192000, 384000),
            max_bit_depth=32,
        ),
        HiFiAudioEndpoint(
            device_id="{0.0.0.00000000}.{sys-out-02}",
            display_name="System Speakers",
            is_default=False,
            is_usb_dac=False,
            supports_exclusive=True,
            native_sample_rates=(44100, 48000),
            max_bit_depth=24,
        ),
    ]
    probe_calls: list[bool] = []

    def _fake_enum(*, probe_exclusive_rates: bool = True, **_kw):
        probe_calls.append(bool(probe_exclusive_rates))
        return list(fake_endpoints)

    monkeypatch.setattr(PM, "enumerate_hifi_endpoints", _fake_enum)
    page, app_root, _toasts, _urls = _make_page(app, tmp_path, monkeypatch)
    page2 = None
    try:
        # Click bottom-bar HiFiStatusBarPill -> opens HiFiConsoleDialog fast
        t0 = time.monotonic()
        page.hifi_pill.click()
        app.processEvents()
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        assert elapsed_ms < 1500.0
        assert isinstance(page._hifi_console_dialog, HiFiConsoleDialog)
        assert isinstance(page.hifi_console, HiFiConsoleDrawer)
        assert page._hifi_console_dialog.isVisible()
        assert False in probe_calls  # Startup/open uses non-blocking probe_exclusive_rates=False

        # Switch preset to HD 490 PRO Producing Ref & enable Crossfeed
        drawer = page.hifi_console
        drawer.preset_buttons["hd490_producing_ref"].click()
        drawer.crossfeed_switch.setChecked(True)
        app.processEvents()

        assert page._hifi_prefs.dsp_preset_id == "hd490_producing_ref"
        assert page._hifi_prefs.crossfeed_enabled is True
        assert "DSP" in page.hifi_pill.text()

        # Verify persisted to disk inside isolated sandbox
        prefs_disk = load_hifi_audio_prefs(app_root / HIFI_PREFS_FILENAME)
        assert prefs_disk.dsp_preset_id == "hd490_producing_ref"
        assert prefs_disk.crossfeed_enabled is True

        # Switch to Bit-Perfect Bypass
        drawer.preset_buttons["bit_perfect_bypass"].click()
        app.processEvents()
        assert page._hifi_prefs.dsp_preset_id == "bit_perfect_bypass"
        assert page._hifi_prefs.crossfeed_enabled is False

        # Re-select TA-22 tube synergy and verify restart persistence
        drawer.preset_buttons["hd490_ta22_tube_synergy"].click()
        app.processEvents()
        _cleanup_page(page)

        page2, _r2, _t2, _u2 = _make_page(app, tmp_path, monkeypatch)
        assert page2._hifi_prefs.dsp_preset_id == "hd490_ta22_tube_synergy"
        dlg2 = page2.open_hifi_console()
        app.processEvents()
        assert dlg2.current_config()["preset_id"] == "hd490_ta22_tube_synergy"
    finally:
        if page2 is not None:
            _cleanup_page(page2)
        elif not page._shut:
            _cleanup_page(page)


def test_m25_06_hifi_engine_routing_and_automatic_fallback_to_qmediaplayer(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page, _root, _toasts, _urls = _make_page(app, tmp_path, monkeypatch, intercept_playback=False)
    try:
        # Prepare a dummy local WAV file
        wav_path = tmp_path / "silent_24_96.wav"
        wav_path.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x02\x00\x00\x77\x01\x00\x00\xca\x08\x00\x06\x00\x18\x00data\x00\x00\x00\x00")

        # Inject a mocked silent HiFiPlaybackController (never touches hardware)
        played_sources: list[str] = []
        fail_hifi = {"flag": False}

        class _FakeSink:
            device_label = "Silent Test DAC"
            def open(self, **_kw):
                return True
            def write_pcm_frames(self, _data):
                return 0
            def set_volume(self, _v):
                pass
            def pause(self):
                pass
            def resume(self):
                pass
            def flush(self):
                pass
            def stop(self):
                pass
            def close(self):
                pass

        ctrl = HiFiPlaybackController(page, sink_factory=lambda *_a, **_kw: _FakeSink())
        def _fake_play_source(src):
            if fail_hifi["flag"]:
                return False
            played_sources.append(src.source_uri)
            return True
        monkeypatch.setattr(ctrl, "play_source", _fake_play_source)
        page._hifi_controller = ctrl

        # Inject fake QMediaPlayer fallback observer (silent)
        qt_sources: list[str] = []

        class _FakeQtPlayer:
            def setSource(self, u):
                qt_sources.append(u.toString())
            def duration(self):
                return 10000
            def setPosition(self, _p):
                pass
            def play(self):
                pass
            def pause(self):
                pass
            def stop(self):
                pass

        # 1. HiFi engine path succeeds
        tr = PM._MusicQueueTrack(
            track_id="local:hifi1",
            title="HiFi 校验音轨",
            artist="参考",
            local_path=str(wav_path),
            source="local",
            sample_rate=96000,
            bit_depth=24,
            codec="WAV",
            spec_badge="24bit / 96kHz WAV",
        )
        page._queue = [tr]
        page._queue_index = 0
        page._start_media_source(QUrl.fromLocalFile(str(wav_path)), autoplay=True, force_hifi=True)
        assert played_sources == [str(wav_path)]
        assert page._hifi_active is True

        # 2. When exclusive HiFi engine returns False (device busy), seamlessly falls back to QMediaPlayer
        fail_hifi["flag"] = True
        fake_qt = _FakeQtPlayer()
        page._player = fake_qt
        monkeypatch.setattr(page, "_ensure_player", lambda: True)
        # Allow HiFi check even with fake _player for this fallback test
        monkeypatch.setattr(page, "_should_use_hifi_engine", lambda *_a, **_kw: True)
        page._start_media_source(QUrl.fromLocalFile(str(wav_path)), autoplay=True, force_hifi=True)
        assert page._hifi_active is False
        assert len(qt_sources) == 1
        assert "silent_24_96.wav" in qt_sources[0]
    finally:
        _cleanup_page(page)


def test_m25_07_stream_header_probe_displays_real_telemetry_never_fake_lossless(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Mock remote stream probe returning REAL lossy MP3 320k spec even if resolved badge claimed lossless
    def _fake_remote_probe(url: str, **_kw) -> StreamTechnicalSpec:
        return StreamTechnicalSpec(
            codec="MP3",
            container="MP3",
            sample_rate=44100,
            bit_depth=16,
            channels=2,
            bitrate_kbps=320,
            lossless=False,
            is_hires=False,
            is_dsd=False,
            verified_header=True,
            badge_text="MP3 320k",
        )

    monkeypatch.setattr(PM, "probe_remote_stream_header", _fake_remote_probe)
    page, _root, _toasts, _urls = _make_page(app, tmp_path, monkeypatch)
    try:
        tr = PM._MusicQueueTrack(
            track_id="qq:lossy_disguise",
            title="被误标的曲目",
            artist="测试歌手",
            url="https://example.invalid/stream.mp3",
            source="qq",
            spec_badge="无损 FLAC",
            codec="FLAC",
        )
        page._queue = [tr]
        page._queue_index = 0
        page._update_now_playing_metadata(tr)
        page._start_stream_header_probe(tr, QUrl(tr.url))
        _pump_until(app, lambda: tr.verified_header and tr.codec == "MP3", timeout_s=3.0)

        # Must display REAL MP3 320k telemetry and NEVER fake-label as FLAC/Hi-Res!
        assert tr.spec_badge == "MP3 320k"
        assert "MP3 320k" in page.stage_telemetry_lbl.text()
        assert "MP3 320k" in page.bar_sub_lbl.text()
        assert "FLAC" not in page.stage_telemetry_lbl.text()

        # Now verify a real 24bit/96kHz WAV file via local header inspection
        from cozone.core.music_hires_open_sources import ensure_hd490_reference_bench_tracks

        refs = ensure_hd490_reference_bench_tracks(tmp_path / "bench")
        tr_hr = PM._MusicQueueTrack(
            track_id=refs[0].track_id,
            title=refs[0].title,
            artist="参考",
            local_path=str(refs[0].path),
            source="local",
            spec_badge="WAV",
            codec="WAV",
        )
        page._queue = [tr_hr]
        page._queue_index = 0
        page._resolve_seq += 1
        page._update_now_playing_metadata(tr_hr)
        page._start_stream_header_probe(tr_hr, QUrl.fromLocalFile(str(refs[0].path)))
        _pump_until(app, lambda: tr_hr.verified_header and tr_hr.sample_rate == 96000, timeout_s=3.0)
        assert tr_hr.bit_depth == 24
        assert "96k" in page.hifi_pill.text() and "24b" in page.hifi_pill.text()
    finally:
        _cleanup_page(page)


def test_m25_08_console_verify_lossless_authenticity_button_updates_report(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_report = AuthenticityReport(
        verdict="TRUE_HIRES_MASTER",
        verdict_zh="真 Hi-Res 母带",
        confidence=0.96,
        sample_rate=96000,
        bit_depth=24,
        cutoff_khz=44.6,
        band_db={"20k-24k": -42.0, "24k-40k": -54.0},
        integrated_lufs=-14.2,
        true_peak_dbtp=-0.8,
        dynamic_range_lra=11.4,
        replaygain_track_db=-3.8,
        summary_zh="高频有效延伸至 44.6kHz，确认为真 Hi-Res 母带。",
    )
    monkeypatch.setattr(PM, "verify_lossless_authenticity", lambda *_a, **_kw: fake_report)
    monkeypatch.setattr(PM, "enumerate_hifi_endpoints", lambda **_kw: [])
    page, _root, toasts, _urls = _make_page(app, tmp_path, monkeypatch)
    try:
        tr = PM._MusicQueueTrack(
            track_id="local:master_check",
            title="母带验真曲目",
            artist="交响乐团",
            local_path=str(tmp_path / "fake.flac"),
            source="local",
            sample_rate=96000,
            bit_depth=24,
        )
        page._queue = [tr]
        page._queue_index = 0
        dlg = page.open_hifi_console()
        app.processEvents()

        dlg.console.verify_btn.click()
        _pump_until(app, lambda: dlg.console.verdict_badge.text() == "真 Hi-Res 母带", timeout_s=3.0)
        assert "40kHz+" in dlg.console.cutoff_badge.text()
        assert "-14.2" in dlg.console.lufs_badge.text()
        assert "11.4" in dlg.console.dr_badge.text()
        assert any("真 Hi-Res 母带" in t for t in toasts)
    finally:
        _cleanup_page(page)


# ============================================================================
# 3. For You, Smart Radio, 24-Genre Matrix, Taste Profile & CNHiFi Bridge
# ============================================================================


def test_m25_09_for_you_personal_fm_daily_mix_and_hd490_reference_bench(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page, _root, toasts, _urls = _make_page(app, tmp_path, monkeypatch)
    monkeypatch.setattr(
        page._hub,
        "resolve_stream",
        lambda tr, _q, *, stop=None: ResolvedStream(
            f"https://example.invalid/{tr.rid}.flac", "hires", "Hi-Res 母带", "FLAC", "qq", "QQ音乐"
        ),
    )
    try:
        # 1. Start Personal Radar FM
        page._for_you_section.start_personal_fm_requested.emit()
        app.processEvents()
        assert page._active_radio_mode == "personal_radar_fm"
        assert len(page._queue) >= 3
        assert page._for_you_section.radar_emblem.is_playing() is True

        # 2. Open Daily Mix 30
        page._for_you_section.open_daily_mix_requested.emit()
        app.processEvents()
        assert page.discover_stack.currentIndex() == 1
        assert "每日私享 30 首" in page.tracklist_title_lbl.text()
        assert len(page._tracklist_tracks) >= 15

        # 3. Open 24bit Acoustic Reference Bench -> ensures real 24-bit WAV reference tracks
        page._for_you_section.open_audiophile_bench_requested.emit()
        app.processEvents()
        assert len(page._queue) >= 4
        assert all(Path(t.local_path).is_file() for t in page._queue)
        assert all(t.bit_depth == 24 for t in page._queue)
        assert any(t.sample_rate == 192000 for t in page._queue)
        assert page._current_section == "music_player"
        assert any("24bit" in t and "参考校验" in t for t in toasts)
        assert all("HD 490" not in t and "TA-22" not in t for t in toasts)
    finally:
        _cleanup_page(page)


def test_m25_10_genre_matrix_filter_clear_and_genre_lossless_radio(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page, _root, toasts, _urls = _make_page(app, tmp_path, monkeypatch)
    monkeypatch.setattr(
        page._hub,
        "resolve_stream",
        lambda tr, _q, *, stop=None: ResolvedStream(
            f"https://example.invalid/{tr.rid}.flac", "lossless", "无损 FLAC", "FLAC", "qq", "QQ音乐"
        ),
    )
    try:
        # 1. Select classical genre -> updates filter banner and card list
        page._genre_matrix.genre_selected.emit("classical")
        app.processEvents()
        assert page._active_genre == "classical"
        assert page.dynamic_home_view.active_genre_label == "古典交响"
        assert page.album_model.rowCount() >= 1

        # 2. Clear genre filter via Layer 5 pill button
        page.dynamic_home_view.clear_genre_filter_requested.emit()
        app.processEvents()
        assert page._active_genre == ""
        assert page.dynamic_home_view.active_genre_label == ""

        # 3. Start genre lossless radio for jazz_blues
        page._genre_matrix.genre_radio_requested.emit("jazz_blues")
        app.processEvents()
        assert page._active_radio_mode == "genre_radio:jazz_blues"
        assert len(page._queue) >= 3
        assert any("爵士" in t for t in toasts)
    finally:
        _cleanup_page(page)


def test_m25_11_taste_profile_cold_start_bootstrap_dislike_swap_and_refresh(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    preseed = {
        "schema": 1,
        "active_index": 0,
        "play_mode": "loop",
        "queue": [
            {
                "track_id": "qq:seed1",
                "title": "月光奏鸣曲",
                "artist": "坂本龙一",
                "album": "12",
                "source": "qq",
            }
        ],
    }
    page, _root, _toasts, _urls = _make_page(app, tmp_path, monkeypatch, preseed_session=preseed)
    try:
        snap = page._taste_store.compute_taste_snapshot()
        assert snap.event_count >= 1
        assert "口味画像" in page._for_you_section.subtitle_lbl.text()

        # Dislike first visible track -> recorded in TasteProfileStore and swapped out
        visible_before = page._for_you_section.visible_track_ids()
        assert len(visible_before) >= 6
        first_tile = page._for_you_section.visible_tiles()[0]
        disliked_id = first_tile.track_id()
        first_tile.dislike_btn.click()
        app.processEvents()

        snap_after = page._taste_store.compute_taste_snapshot()
        assert disliked_id in snap_after.disliked_tracks
        assert disliked_id not in page._for_you_section.visible_track_ids()

        # Refresh recommendations rotates seed and repopulates shelf
        seed_before = page._rec_refresh_seed
        page._for_you_section.refresh_btn.click()
        app.processEvents()
        assert page._rec_refresh_seed == seed_before + 1
        assert len(page._for_you_section.visible_track_ids()) >= 6
    finally:
        _cleanup_page(page)


def test_m25_12_taste_behavioral_tracking_completion_fast_skip_favorite_and_search(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page, _root, _toasts, _urls = _make_page(app, tmp_path, monkeypatch)
    try:
        tr1 = PM._MusicQueueTrack(
            track_id="qq:beh1",
            title="夜曲",
            artist="周杰伦",
            source="qq",
            duration_s=240,
            genre_id="cpop",
            url="https://example.invalid/1.flac",
        )
        tr2 = PM._MusicQueueTrack(
            track_id="qq:beh2",
            title="月光",
            artist="德彪西",
            source="qq",
            duration_s=300,
            genre_id="classical",
            url="https://example.invalid/2.flac",
        )
        page._queue = [tr1, tr2]
        page._queue_index = 0
        page._update_now_playing_metadata(tr1)
        count0 = page._taste_store.compute_taste_snapshot().event_count

        # 1. Favorite current track
        page._on_toggle_favorite_current()
        count1 = page._taste_store.compute_taste_snapshot().event_count
        assert count1 > count0

        # 2. Fast-skip (< 20s) via next_track()
        page._track_play_started_at = time.monotonic() - 4.0
        page._track_max_played_ms = 4000
        page._track_completion_recorded = False
        page.next_track()
        count2 = page._taste_store.compute_taste_snapshot().event_count
        assert count2 > count1

        # 3. Play completion (>= 80% position)
        page._track_completion_recorded = False
        page._on_position_changed(250_000)
        count3 = page._taste_store.compute_taste_snapshot().event_count
        assert count3 > count2

        # 4. Search query recorded into taste profile
        monkeypatch.setattr(page, "_bounded_multi_provider_search", lambda *_a, **_kw: [])
        page._run_discover_search("坂本龙一 钢琴")
        count4 = page._taste_store.compute_taste_snapshot().event_count
        assert count4 > count3
    finally:
        _cleanup_page(page)


def test_m25_13_cnhifi_play_in_hifi_engine_handoff_and_dedup(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page, _root, _toasts, started_urls = _make_page(app, tmp_path, monkeypatch)
    try:
        # 1. Direct play_in_hifi_engine_requested handoff with DSD64 master
        hifi_payload = {
            "url": "https://example.invalid/sacd_master.dsf",
            "title": "莫扎特小提琴协奏曲 (DSD64)",
            "artist": "穆特",
            "album": "SACD 母带原盘",
            "spec_badge": "DSD64",
            "codec": "DSD",
            "sample_rate": 2822400,
            "bit_depth": 1,
            "is_dsd": True,
            "start_ms": 0,
            "end_ms": 0,
            "duration_s": 312,
        }
        page.cnhifi_page.play_in_hifi_engine_requested.emit(hifi_payload)
        app.processEvents()

        assert len(page._queue) == 1
        assert page.current_track_summary()[0] == "莫扎特小提琴协奏曲 (DSD64)"
        assert page._queue[0].is_dsd is True
        assert "DoP" in page.hifi_pill.text() and "DSD64" in page.hifi_pill.text()
        assert started_urls[-1] == "https://example.invalid/sacd_master.dsf"

        # 2. Dual-signal emission (play_stream_requested + play_in_hifi_engine_requested) must NOT duplicate queue row
        dual_payload = {
            "url": "https://example.invalid/dual_24_192.flac",
            "title": "坂本龙一 · 12",
            "artist": "坂本龙一",
            "album": "12",
            "spec_badge": "FLAC 24bit/192kHz",
            "codec": "FLAC",
            "sample_rate": 192000,
            "bit_depth": 24,
            "is_dsd": False,
            "duration_s": 240,
        }
        q_before = len(page._queue)
        page.cnhifi_page.play_stream_requested.emit(dual_payload)
        page.cnhifi_page.play_in_hifi_engine_requested.emit(dual_payload)
        app.processEvents()
        assert len(page._queue) == q_before + 1
        assert page._active_track().sample_rate == 192000
        assert page._active_track().bit_depth == 24
    finally:
        _cleanup_page(page)


def test_m25_14_cnhifi_direct_bridge_not_auto_registered_in_free_music_hub(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    MLR.unregister_extra_lossless_resolver("cnhifi_direct_master")
    page, _root, _toasts, _urls = _make_page(app, tmp_path, monkeypatch)
    try:
        names = list(MLR.list_extra_lossless_resolvers())
        assert "cnhifi_direct_master" not in names
        assert page._cnhifi_bridge is not None
        assert len(page._cnhifi_bridge.featured_master_showcase(limit=3)) >= 3
    finally:
        _cleanup_page(page)


# ============================================================================
# 4. Four-Theme WCAG, 940x620 Narrow Fit, Privacy/Copy Guards, Clean Shutdown & Screenshots
# ============================================================================


def test_m25_15_four_theme_live_switch_wcag_and_narrow_940x620_fit(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(PM, "enumerate_hifi_endpoints", lambda **_kw: [])
    page, _root, _toasts, _urls = _make_page(app, tmp_path, monkeypatch)
    try:
        dlg = page.open_hifi_console()
        theme_lums: dict[str, float] = {}
        for th in STUDIO_THEMES:
            studio_theme.apply(th, app=app)
            app.processEvents()

            bg = studio_theme.token("bg")
            card = studio_theme.token("card")
            text = studio_theme.token("text")
            muted = studio_theme.token("muted")
            assert _contrast_ratio(text, bg) >= 4.5
            assert _contrast_ratio(muted, card) >= 4.5

            pill_cols = page.hifi_pill.resolved_colors()
            assert _contrast_ratio(pill_cols["fg"], pill_cols["bg"]) >= 4.5

            console_pal = dlg.console.resolved_theme_palette()
            assert _contrast_ratio(console_pal["card_text"], console_pal["card_bg"]) >= 4.5
            assert _contrast_ratio(console_pal["accent_fg"], console_pal["accent_bg"]) >= 4.5

            img = page.grab().toImage()
            assert not img.isNull()
            theme_lums[th] = _rel_luminance(img.pixelColor(6, 6))

        assert theme_lums["obsidian"] < 0.15 and theme_lums["midnight"] < 0.15
        assert theme_lums["alabaster"] > 0.72 and theme_lums["paper"] > 0.68
        dlg.close()

        # Narrow 940x620 fit (and 740px inner StudioWindow width) with hifi_pill + quality_combo zero overlap/clip
        for w_px, h_px in ((940, 620), (740, 620)):
            page.resize(w_px, h_px)
            app.processEvents()
            b_rect = page.bottom_bar.rect()
            ctrls = [
                page.bar_cover_lbl,
                page.fav_btn,
                page.mode_btn,
                page.prev_btn,
                page.play_btn,
                page.next_btn,
                page.bar_lyric_box,
                page.quality_combo,
                page.hifi_pill,
                page.bar_dl_btn,
                page.stage_btn,
                page.vol_slider,
            ]
            vis_rects = []
            for w in ctrls:
                if not w.isVisible():
                    continue
                r = _rect_in(w, page.bottom_bar)
                assert r.left() >= b_rect.left() - 2, f"{w.objectName()} clipped left at {w_px}x{h_px}: {r}"
                assert r.right() <= b_rect.right() + 2, f"{w.objectName()} clipped right at {w_px}x{h_px}: {r}"
                assert r.top() >= b_rect.top() - 2 and r.bottom() <= b_rect.bottom() + 2
                vis_rects.append((w.objectName() or w.__class__.__name__, r))
            for i in range(len(vis_rects)):
                for j in range(i + 1, len(vis_rects)):
                    inter = vis_rects[i][1].intersected(vis_rects[j][1])
                    assert inter.isEmpty() or inter.width() <= 2 or inter.height() <= 2, (
                        f"Bottom bar overlap at {w_px}x{h_px}: {vis_rects[i][0]} vs {vis_rects[j][0]}"
                    )
    finally:
        studio_theme.apply("obsidian", app=app)
        _cleanup_page(page)


def test_m25_16_privacy_no_device_name_in_logs_and_guard_contracts(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # 1. Static guard audit on cozone/gui/studio/page_music.py
    src = (REPO_ROOT / "cozone/gui/studio/page_music.py").read_text(encoding="utf-8")
    hex_re = re.compile(r"#[0-9a-fA-F]{3,8}\b")
    hex_hits = [
        f"L{idx}: {line.strip()}"
        for idx, line in enumerate(src.splitlines(), 1)
        if hex_re.search(line) and not line.lstrip().startswith("#")
    ]
    assert not hex_hits, f"Hardcoded #hex colors in page_music.py: {hex_hits}"
    assert "Ctrl+F" not in src, "Forbidden literal 'Ctrl+F' in page_music.py"
    for forbidden_brand in ("HD 490", "490 PRO", "TA-22", "xDuoo"):
        assert forbidden_brand.lower() not in src.lower(), (
            f"Forbidden hardware brand string {forbidden_brand!r} in page_music.py"
        )

    tree = ast.parse(src)
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "setToolTip"
            and node.args
            and isinstance(node.args[-1], ast.Constant)
            and isinstance(node.args[-1].value, str)
        ):
            compact = re.sub(r"\s+", "", node.args[-1].value)
            assert len(compact) <= 20, f"L{node.lineno} tooltip > 20 chars: {node.args[-1].value!r}"

    # 2. Runtime privacy guard: sensitive DAC/headset names must NEVER enter logs
    sensitive_ep = HiFiAudioEndpoint(
        device_id="{0.0.0.00000000}.{private-usb-dac}",
        display_name="2- xDuoo USB Audio TA-22 Personal",
        is_default=True,
        is_usb_dac=True,
        supports_exclusive=True,
        native_sample_rates=(44100, 96000, 192000),
        max_bit_depth=32,
    )
    monkeypatch.setattr(PM, "enumerate_hifi_endpoints", lambda **_kw: [sensitive_ep])
    with caplog.at_level(logging.DEBUG):
        page, _root, _toasts, _urls = _make_page(app, tmp_path, monkeypatch)
        try:
            dlg = page.open_hifi_console()
            app.processEvents()
            dlg.console.preset_buttons["hd490_ta22_tube_synergy"].click()
            app.processEvents()
        finally:
            _cleanup_page(page)

    joined_logs = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "xduoo" not in joined_logs.lower()
    assert "ta-22 personal" not in joined_logs.lower()


def test_m25_17_clean_shutdown_closes_timers_workers_console_and_sqlite(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(PM, "enumerate_hifi_endpoints", lambda **_kw: [])
    page, app_root, _toasts, _urls = _make_page(app, tmp_path, monkeypatch)
    dlg = page.open_hifi_console()
    page._for_you_section.set_radar_playing(True)
    app.processEvents()

    page.shutdown()
    app.processEvents()

    assert page._shut is True
    assert page._hero_carousel.is_auto_rotating() is False
    assert page._for_you_section.radar_emblem.has_active_timer() is False
    assert page._smart_radio.is_shutdown is True
    assert page._hifi_console_dialog is None
    assert not dlg.isVisible()

    # Post-shutdown theme switch must never raise RuntimeError
    page.close()
    page.deleteLater()
    qt_helpers.flush_deferred_deletes()
    studio_theme.apply("alabaster", app=app)
    studio_theme.apply("obsidian", app=app)

    # SQLite DB file is unlocked and cleanly removable on Windows
    db_file = app_root / "music_library.db"
    if db_file.exists():
        db_file.unlink()
        assert not db_file.exists()


def test_m25_18_render_offscreen_screenshots_obsidian_alabaster_and_hifi_console(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_ep = HiFiAudioEndpoint(
        device_id="{0.0.0.00000000}.{demo-dac}",
        display_name="2- xDuoo USB Audio",
        is_default=True,
        is_usb_dac=True,
        supports_exclusive=True,
        native_sample_rates=(44100, 48000, 96000, 192000, 384000),
        max_bit_depth=32,
    )
    monkeypatch.setattr(PM, "enumerate_hifi_endpoints", lambda **_kw: [fake_ep])
    page, _root, _toasts, _urls = _make_page(app, tmp_path, monkeypatch, theme="obsidian")
    try:
        # Seed active Hi-Res track so bottom bar & HiFi pill look rich and realistic
        tr = PM._MusicQueueTrack(
            track_id="qq:demo_hires",
            title="Merry Christmas Mr. Lawrence (24bit/96kHz)",
            artist="坂本龙一",
            album="12",
            source="qq",
            source_label="QQ音乐",
            spec_badge="24bit / 96kHz FLAC",
            codec="FLAC",
            bit_depth=24,
            sample_rate=96000,
            duration_s=286,
            verified_header=True,
        )
        page._queue = [tr]
        page._queue_index = 0
        page._update_now_playing_metadata(tr)
        page._sync_hifi_pill_from_state()
        page.resize(1280, 820)
        app.processEvents()

        out_dirs = [tmp_path / "screens"]
        extra_dir = os.environ.get("COZONE_VERIFY_SCREENS_DIR", "").strip()
        if extra_dir:
            out_dirs.append(Path(extra_dir))
        for d in out_dirs:
            d.mkdir(parents=True, exist_ok=True)

        def _save_both(widget: QWidget, fname: str) -> QImage:
            app.processEvents()
            pix = widget.grab()
            assert not pix.isNull(), f"Null pixmap for {fname}"
            for out_dir in out_dirs:
                p = out_dir / fname
                assert pix.save(str(p)), f"Failed to save {p}"
                assert p.is_file() and p.stat().st_size > 8_000, f"Screenshot too small: {p}"
            return pix.toImage()

        # 1. Full MusicHubPage @ 1280x820 — Obsidian
        studio_theme.apply("obsidian", app=app)
        page.resize(1280, 820)
        img_obs = _save_both(page, "M25_music_hub_obsidian.png")
        assert img_obs.width() == 1280 and img_obs.height() == 820
        assert _rel_luminance(img_obs.pixelColor(8, 8)) < 0.15

        # 2. Full MusicHubPage @ 1280x820 — Alabaster
        studio_theme.apply("alabaster", app=app)
        page.resize(1280, 820)
        img_ala = _save_both(page, "M25_music_hub_alabaster.png")
        assert img_ala.width() == 1280 and img_ala.height() == 820
        assert _rel_luminance(img_ala.pixelColor(8, 8)) > 0.72

        # 2b. Scrolled lower layers (Genre Matrix + HiFi Showcase + Charts Grid) — Obsidian
        studio_theme.apply("obsidian", app=app)
        sb = page.dynamic_home_view.scroll_area.verticalScrollBar()
        if sb is not None:
            sb.setValue(int(sb.maximum() * 0.55))
        _save_both(page, "M25_music_hub_lower_obsidian.png")
        if sb is not None:
            sb.setValue(0)

        # 3. HiFi Console Dialog open — Obsidian
        studio_theme.apply("obsidian", app=app)
        dlg = page.open_hifi_console()
        dlg.resize(960, 680)
        dlg.set_authenticity_report(
            AuthenticityReport(
                verdict="TRUE_HIRES_MASTER",
                verdict_zh="真 Hi-Res 母带",
                confidence=0.97,
                sample_rate=96000,
                bit_depth=24,
                cutoff_khz=44.2,
                band_db={},
                integrated_lufs=-14.0,
                true_peak_dbtp=-0.6,
                dynamic_range_lra=12.1,
                replaygain_track_db=-4.0,
                summary_zh="高频有效延伸至 44.2kHz，确认为真 Hi-Res 母带。",
            )
        )
        img_con_obs = _save_both(dlg, "M25_hifi_console_obsidian.png")
        assert img_con_obs.width() >= 900

        # 4. HiFi Console Dialog open — Alabaster
        studio_theme.apply("alabaster", app=app)
        img_con_ala = _save_both(dlg, "M25_hifi_console_alabaster.png")
        assert img_con_ala.width() >= 900
        dlg.close()
    finally:
        studio_theme.apply("obsidian", app=app)
        _cleanup_page(page)
