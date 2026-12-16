"""COZONE v1.1.6 M23 verification suite: HiFi Detail Ribbon, Vinyl Cover & Bilingual Synced Lyrics.

Covers:
1. ``merge_bilingual_lrc`` (exact ``[mm:ss.xxx]`` ms timestamps, tolerance alignment & closest-pair
   assignment, missing/empty/placeholder translations, malformed timestamps, NetEase ``tlyric`` /
   QQ base64 ``trans``, and backward-compatible ``list[LrcLine]`` + ``fetch_lyrics_for_track``).
2. ``HiFiSpecRibbon`` live audiophile telemetry pills, click -> ``open_hifi_console_requested()``,
   ``AlbumDetailView`` forwarding, and 4-theme WCAG ``>= 4.5:1`` contrast.
3. ``HiFiCoverVinylWidget`` Vinyl <-> HD Square Cover toggle, smooth spinning when playing, and
   strict **0 active timers** when paused, hidden, in square mode, or under ``reduced`` motion.
4. Full 4-theme (``obsidian``, ``midnight``, ``alabaster``, ``paper``) WCAG ``>= 4.5:1`` contrast
   across header, track table, and bilingual lyric rows + zero ``#hex`` QSS + tooltip ``<= 20`` chars.
5. Offscreen real-widget screenshot captures for ``obsidian`` and ``alabaster`` themes.
"""
from __future__ import annotations

import ast
import base64
import os
from pathlib import Path
import re
import time

import pytest
from PySide6.QtCore import QPoint, QPointF, QRect, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QLinearGradient, QPainter, QPixmap, QRadialGradient
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from cozone.core import music_lyrics as lrc_mod
from cozone.core.audio_quality import AudioQuality
from cozone.core.hires_site_template import HiResAlbumDetail, HiResNetdiskMirror, HiResTrack
from cozone.core.music_library_store import LrcLine
from cozone.core.music_lyrics import clear_lyrics_cache, fetch_lyrics_for_track, merge_bilingual_lrc
from cozone.gui.studio import music_detail_view as MDV
from cozone.gui.studio.music_detail_view import (
    AlbumDetailView,
    HiFiBilingualLyricsPanel,
    HiFiCoverVinylWidget,
    HiFiSpecRibbon,
    _safe_paint_console_hover,
)
from cozone.gui.studio.theme import (
    STUDIO_THEMES,
    relative_luminance,
    studio_theme,
    wcag_contrast_ratio,
)
from tests import qt_helpers
from tests.test_v091_copy_guard import BRAND, HYPE, tooltip_violations

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def app(request) -> QApplication:
    qapp = qt_helpers.qapp(request)
    studio_theme.apply("obsidian", app=qapp, motion_feel="fluid")
    return qapp


def _pump_ms(app: QApplication, ms: int = 90) -> None:
    deadline = time.monotonic() + (ms / 1000.0)
    while time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)


def _sample_album_detail() -> HiResAlbumDetail:
    return HiResAlbumDetail(
        site_id="cnhires",
        item_id="11623",
        source_url="https://www.cnhires.com/album/11623.html",
        title="Random Access Memories (24bit / 96kHz 母带版)",
        artist="Daft Punk",
        release_info="2013 · Columbia Hi-Res Edition",
        spec_badge="FLAC 24bit/96kHz",
        quality=AudioQuality(codec="FLAC", bit_depth=24, sample_rate=96000, bitrate=2864000),
        tracks=(
            HiResTrack(index=1, title="Give Life Back to Music", duration_sec=274, spec="FLAC 24bit/96kHz"),
            HiResTrack(index=2, title="Instant Crush (feat. Julian Casablancas)", duration_sec=337, spec="FLAC 24bit/96kHz"),
            HiResTrack(index=3, title="Giorgio by Moroder", duration_sec=544, spec="FLAC 24bit/96kHz"),
            HiResTrack(index=4, title="Get Lucky (feat. Pharrell Williams)", duration_sec=369, spec="FLAC 24bit/96kHz"),
            HiResTrack(index=5, title="Touch (feat. Paul Williams)", duration_sec=498, spec="FLAC 24bit/96kHz"),
        ),
        mirrors=(
            HiResNetdiskMirror(
                platform="quark",
                platform_label="夸克网盘",
                url="https://pan.quark.cn/s/m23hifi96k",
                access_code="hifi",
                unzip_password="cnhires.com",
            ),
            HiResNetdiskMirror(
                platform="baidu",
                platform_label="百度网盘",
                url="https://pan.baidu.com/s/1m23hifi96kdemo",
                access_code="2496",
            ),
        ),
        audition_url="https://cdn.example.org/audition/m23.mp3",
        description="原盘 24bit / 96kHz 模拟母带转录，保留完整动态范围（DR13）。",
    )


def _sample_cover_pixmap(side: int = 360) -> QPixmap:
    """Create a deterministic high-craft album cover QPixmap completely offline."""
    pix = QPixmap(side, side)
    pix.fill(QColor(18, 22, 34))
    p = QPainter(pix)
    p.setRenderHint(QPainter.Antialiasing, True)
    bg = QLinearGradient(0, 0, side, side)
    bg.setColorAt(0.0, QColor(28, 36, 56))
    bg.setColorAt(0.5, QColor(86, 54, 92))
    bg.setColorAt(1.0, QColor(214, 154, 78))
    p.fillRect(0, 0, side, side, bg)

    glow = QRadialGradient(QPointF(side * 0.5, side * 0.48), side * 0.44)
    glow.setColorAt(0.0, QColor(255, 232, 185, 210))
    glow.setColorAt(0.55, QColor(220, 146, 86, 95))
    glow.setColorAt(1.0, QColor(20, 24, 38, 0))
    p.fillRect(0, 0, side, side, glow)

    p.setPen(QColor(250, 246, 238, 230))
    f = QFont("Segoe UI", 18, QFont.Bold)
    p.setFont(f)
    p.drawText(QRectF(20, side * 0.62, side - 40, 36), Qt.AlignCenter, "HI-RES MASTER")
    f2 = QFont("Consolas", 11, QFont.Bold)
    p.setFont(f2)
    p.setPen(QColor(245, 236, 214, 210))
    p.drawText(QRectF(20, side * 0.74, side - 40, 26), Qt.AlignCenter, "24BIT · 96KHZ · DR13")
    p.end()
    return pix


def _rect_in(child: QWidget, ancestor: QWidget) -> QRect:
    tl = child.mapTo(ancestor, QPoint(0, 0))
    return QRect(tl, child.size())


def _assert_controls_unclipped_and_non_overlapping(
    container: QWidget,
    controls: list[QWidget],
    *,
    label: str,
) -> None:
    c_rect = container.rect()
    visible = [w for w in controls if w is not None and w.isVisible()]
    assert visible, f"No visible controls found in {label}"
    rects: list[tuple[str, QRect]] = []
    for idx, w in enumerate(visible):
        r = _rect_in(w, container)
        name = w.objectName() or type(w).__name__ + f"[{idx}]"
        assert r.width() > 0 and r.height() > 0, f"{label}:{name} collapsed: {r}"
        assert r.left() >= c_rect.left() - 2, f"{label}:{name} clipped left: {r} vs {c_rect}"
        assert r.right() <= c_rect.right() + 2, f"{label}:{name} clipped right: {r} vs {c_rect}"
        assert r.top() >= c_rect.top() - 2, f"{label}:{name} clipped top: {r} vs {c_rect}"
        assert r.bottom() <= c_rect.bottom() + 2, f"{label}:{name} clipped bottom: {r} vs {c_rect}"
        rects.append((name, r))
    for i in range(len(rects)):
        for j in range(i + 1, len(rects)):
            n1, r1 = rects[i]
            n2, r2 = rects[j]
            inter = r1.intersected(r2)
            assert inter.isEmpty() or inter.width() <= 2 or inter.height() <= 2, (
                f"{label} overlap between {n1} ({r1}) and {n2} ({r2}): {inter}"
            )


# ============================================================================
# 1. merge_bilingual_lrc: Exact ms, Tolerance, Missing & Malformed Timestamps
# ============================================================================


def test_merge_bilingual_lrc_exact_millisecond_timestamps() -> None:
    """Millisecond-precise [mm:ss.xxx], centisecond, decisecond, whole-sec, colon & multi-tag parsing."""
    orig = (
        "[00:05.123] Look at the stars &amp; sky\n"
        "[00:10.5] <00:10.50>Look <00:10.90>how they shine\n"
        "[00:15:045] Colon millisecond line\n"
        "[00:20] Whole second line\n"
        "[00:25.25][01:02.005] Repeated chorus\n"
    )
    trans = (
        "[00:05.123] 仰望星空与苍穹\n"
        "[00:10.500] 看它们为你闪耀\n"
        "[00:15.045] 冒号毫秒行\n"
        "[00:20.000] 整秒歌词行\n"
        "[00:25.250][01:02.005] 重复副歌\n"
    )
    merged = merge_bilingual_lrc(orig, trans)
    assert isinstance(merged, list)
    assert merged == [
        {"time_ms": 5123, "text": "Look at the stars & sky", "translation": "仰望星空与苍穹"},
        {"time_ms": 10500, "text": "Look how they shine", "translation": "看它们为你闪耀"},
        {"time_ms": 15045, "text": "Colon millisecond line", "translation": "冒号毫秒行"},
        {"time_ms": 20000, "text": "Whole second line", "translation": "整秒歌词行"},
        {"time_ms": 25250, "text": "Repeated chorus", "translation": "重复副歌"},
        {"time_ms": 62005, "text": "Repeated chorus", "translation": "重复副歌"},
    ]


def test_merge_bilingual_lrc_tolerance_alignment_and_closest_pair() -> None:
    """Default 350ms boundary, custom tolerance_ms, and closest-pair matching without stealing."""
    orig = (
        "[00:10.000] Boundary match\n"
        "[00:20.000] Boundary miss\n"
        "[00:30.000] Early line\n"
        "[00:30.300] Closer line\n"
    )
    trans = (
        "[00:10.350] 边界命中\n"   # diff = 350ms <= 350 -> match
        "[00:20.351] 边界超出\n"   # diff = 351ms > 350  -> miss
        "[00:30.260] 更近译文\n"   # 40ms from 30.300 vs 260ms from 30.000 -> must bind to 30.300!
    )
    merged = merge_bilingual_lrc(orig, trans)
    assert merged == [
        {"time_ms": 10000, "text": "Boundary match", "translation": "边界命中"},
        {"time_ms": 20000, "text": "Boundary miss", "translation": ""},
        {"time_ms": 30000, "text": "Early line", "translation": ""},
        {"time_ms": 30300, "text": "Closer line", "translation": "更近译文"},
    ]

    # Tighter tolerance_ms=100 drops the 350ms drift while keeping the 40ms drift
    tight = merge_bilingual_lrc(orig, trans, tolerance_ms=100)
    assert tight[0]["translation"] == ""
    assert tight[3]["translation"] == "更近译文"

    # tolerance_ms=0 requires exact millisecond timestamp match
    exact_only = merge_bilingual_lrc(orig, trans, tolerance_ms=0)
    assert all(item["translation"] == "" for item in exact_only)


def test_merge_bilingual_lrc_missing_empty_and_placeholder_translations() -> None:
    """Missing translations, empty strings, '//' placeholders, and duplicate identical lines."""
    orig = (
        "[00:01.000] First line\n"
        "[00:04.000] Instrumental bridge\n"
        "[00:08.000] Same English Line\n"
        "[00:12.000] Final line\n"
    )
    trans = (
        "[00:01.000] 第一行\n"
        "[00:04.000] //\n"
        "[00:08.000] same english line\n"
    )
    merged = merge_bilingual_lrc(orig, trans)
    assert merged == [
        {"time_ms": 1000, "text": "First line", "translation": "第一行"},
        {"time_ms": 4000, "text": "Instrumental bridge", "translation": ""},
        {"time_ms": 8000, "text": "Same English Line", "translation": ""},
        {"time_ms": 12000, "text": "Final line", "translation": ""},
    ]

    # Completely empty translation string
    mono = merge_bilingual_lrc(orig, "")
    assert len(mono) == 4
    assert all(row["translation"] == "" for row in mono)

    # Empty original string returns []
    assert merge_bilingual_lrc("", trans) == []


def test_merge_bilingual_lrc_malformed_timestamps_gracefully_skipped() -> None:
    """Malformed timestamps (secs>=60, negative, alpha, unclosed, headers) never crash or leak."""
    orig = (
        "[ti:Song Title]\n"
        "[ar:Artist Name]\n"
        "[offset:+200]\n"
        "[00:60.000] Invalid sixty seconds\n"
        "[01:99.999] Invalid ninety-nine seconds\n"
        "[-00:10.000] Negative timestamp\n"
        "[ab:cd.ef] Non-numeric tag\n"
        "[00:12.34x] Broken fractional digits\n"
        "[00:14.000 unclosed bracket\n"
        "[00:18.000]\n"
        "Plain line without brackets\n"
        "[00:22.456] Valid lyric line\n"
    )
    trans = (
        "[00:99.000] 无效译文\n"
        "[bad:tag] 错乱译文\n"
        "[00:22.600] 合法译文行\n"
    )
    merged = merge_bilingual_lrc(orig, trans)
    assert merged == [
        {"time_ms": 22456, "text": "Valid lyric line", "translation": "合法译文行"},
    ]
    assert merge_bilingual_lrc("not valid lrc at all", "also garbage") == []


def test_merge_bilingual_lrc_base64_qq_trans_and_netease_tlyric() -> None:
    """QQ Music base64 lyric/trans payloads and NetEase lrc/tlyric align accurately."""
    qq_orig_raw = "[00:08.250] Fly me to the moon\n[00:14.750] Let me play among the stars"
    qq_trans_raw = "[00:08.310] 带我飞向月球\n[00:14.900] 让我漫步星海"
    qq_orig_b64 = base64.b64encode(qq_orig_raw.encode("utf-8")).decode("ascii")
    qq_trans_b64 = base64.b64encode(qq_trans_raw.encode("utf-8")).decode("ascii")

    merged = merge_bilingual_lrc(qq_orig_b64, qq_trans_b64)
    assert merged == [
        {"time_ms": 8250, "text": "Fly me to the moon", "translation": "带我飞向月球"},
        {"time_ms": 14750, "text": "Let me play among the stars", "translation": "让我漫步星海"},
    ]


def test_merge_bilingual_lrc_backward_compatible_lrcline_sequence_and_fetch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sequence-of-LrcLine mode and fetch_lyrics_for_track preserve 100% backward compatibility."""
    legacy = merge_bilingual_lrc(
        [LrcLine(1000, "Hello"), LrcLine(5000, "World")],
        [LrcLine(1080, "你好"), LrcLine(5100, "世界")],
        tolerance_ms=150,
    )
    assert legacy == [
        LrcLine(1000, "Hello\n你好"),
        LrcLine(5000, "World\n世界"),
    ]

    clear_lyrics_cache()

    def _fake_json(url: str, **_kw):
        if "music.163.com" in url:
            return {
                "lrc": {"lyric": "[00:12.00]Stay with me\n[00:18.50]Midnight breeze"},
                "tlyric": {"lyric": "[00:12.05]留在我身边\n[00:18.55]午夜微风"},
            }
        return []

    monkeypatch.setattr(lrc_mod, "_fetch_json_safe", _fake_json)
    monkeypatch.setattr(lrc_mod, "_lookup_qq_songmid", lambda *_a, **_kw: "")
    try:
        fetched = fetch_lyrics_for_track("Stay With Me", "Miki", source="wy", rid="186016", timeout=2.0)
        assert len(fetched) == 2
        assert fetched[0] == LrcLine(12000, "Stay with me\n留在我身边")
        assert fetched[1] == LrcLine(18500, "Midnight breeze\n午夜微风")
    finally:
        clear_lyrics_cache()


# ============================================================================
# 2. HiFiSpecRibbon: Telemetry Updates, Click Signal & 4-Theme Contrast
# ============================================================================


def test_hifi_spec_ribbon_default_and_telemetry_updates(app: QApplication) -> None:
    """HiFiSpecRibbon renders live audiophile pills and formats numeric/string telemetry cleanly."""
    ribbon = HiFiSpecRibbon()
    try:
        default_pills = ribbon.pills()
        assert "Bit-Perfect" in default_pills
        assert "WASAPI 独占" in default_pills
        assert "24bit / 96kHz" in default_pills
        assert "2864 kbps" in default_pills
        assert "DR13" in default_pills
        assert "无损直出" in default_pills
        assert all(
            not re.search(r"HD\s*490|490\s*PRO|HD490|TA-22|xDuoo", p)
            for p in default_pills
        )

        ribbon.set_telemetry(
            bit_perfect=False,
            output_mode="ASIO 直通",
            bit_depth=24,
            sample_rate=192000,
            bitrate=5644000,
            dynamic_range=14,
            device="平衡解码输出",
        )
        updated = ribbon.pills()
        assert "Bit-Perfect" not in updated
        assert updated == ["ASIO 直通", "24bit / 192kHz", "5644 kbps", "DR14", "平衡解码输出"]

        # DSD telemetry formatting
        ribbon.set_telemetry(bit_perfect=True, codec="DSD128", sample_rate=5644800, bitrate=5644, dynamic_range="DR15")
        dsd_pills = ribbon.pills()
        assert "Bit-Perfect" in dsd_pills
        assert "DSD128 / 5.64MHz" in dsd_pills
        assert "DR15" in dsd_pills

        # Populate directly from HiResAlbumDetail
        sample = _sample_album_detail()
        tel = MDV._quality_telemetry_fields(sample)
        assert tel["source"] == "CNHiFi 母带库"
        assert "cnhires.com" not in tel["source"].lower()
        ribbon.set_from_detail(sample)
        det_pills = ribbon.pills()
        assert "24bit / 96kHz" in det_pills
        assert "2864 kbps" in det_pills
    finally:
        ribbon.shutdown()
        ribbon.close()
        ribbon.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_hifi_spec_ribbon_click_emits_open_hifi_console_requested(app: QApplication) -> None:
    """Clicking any signal pill in HiFiSpecRibbon emits open_hifi_console_requested() and forwards via AlbumDetailView."""
    dv = AlbumDetailView()
    dv.resize(980, 680)
    dv.set_detail(_sample_album_detail())
    dv.show()
    app.processEvents()
    try:
        ribbon_hits: list[bool] = []
        detail_hits: list[bool] = []
        dv.hifi_ribbon.open_hifi_console_requested.connect(lambda: ribbon_hits.append(True))
        dv.open_hifi_console_requested.connect(lambda: detail_hits.append(True))

        buttons = dv.hifi_ribbon.pill_buttons()
        assert len(buttons) >= 4
        buttons[0].click()
        buttons[-1].click()
        app.processEvents()

        assert len(ribbon_hits) == 2
        assert len(detail_hits) == 2
        assert dv._telemetry_labels["source"].text() == "CNHiFi 母带库"
        assert "CNHiFi 母带库" in dv.breadcrumb_lbl.text()
        assert all(
            not re.search(r"HD\s*490|490\s*PRO|HD490|TA-22|xDuoo", b.text())
            for b in buttons
        )
    finally:
        dv.shutdown()
        dv.close()
        dv.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_hifi_spec_ribbon_four_theme_wcag_contrast(app: QApplication) -> None:
    """HiFiSpecRibbon pill foregrounds meet WCAG >= 4.5:1 across all 4 Studio themes."""
    ribbon = HiFiSpecRibbon()
    ribbon.resize(620, 48)
    ribbon.show()
    try:
        for th in STUDIO_THEMES:
            studio_theme.apply(th, app=app)
            app.processEvents()
            colors = ribbon.effective_colors()
            assert wcag_contrast_ratio(colors["pill_fg"], colors["pill_bg"]) >= 4.5, th
            assert wcag_contrast_ratio(colors["pill_fg"], colors["hover_bg"]) >= 4.5, th
            assert wcag_contrast_ratio(colors["accent_pill_fg"], colors["accent_pill_bg"]) >= 4.5, th
            assert wcag_contrast_ratio(colors["accent_pill_fg"], colors["hover_bg"]) >= 4.5, th
    finally:
        studio_theme.apply("obsidian", app=app)
        ribbon.shutdown()
        ribbon.close()
        ribbon.deleteLater()
        qt_helpers.flush_deferred_deletes()


# ============================================================================
# 3. HiFiCoverVinylWidget: Toggle & Strict Zero-Timer Guarantees
# ============================================================================


def test_hifi_cover_vinyl_widget_toggle_vinyl_and_hd_square(app: QApplication) -> None:
    """HiFiCoverVinylWidget toggles cleanly between vinyl and HD square cover and emits mode_changed."""
    w = HiFiCoverVinylWidget(mode="vinyl", size=220)
    w.set_artwork(_sample_cover_pixmap(), title="Random Access Memories", artist="Daft Punk", badge="FLAC 24bit/96kHz")
    w.show()
    app.processEvents()
    try:
        modes: list[str] = []
        w.mode_changed.connect(modes.append)

        assert w.mode() == "vinyl"
        vinyl_pix = w.grab()
        assert not vinyl_pix.isNull()

        w.mode_toggle_btn.click()
        app.processEvents()
        assert w.mode() == "square"
        assert modes == ["square"]
        square_pix = w.grab()
        assert not square_pix.isNull()

        assert w.toggle_mode() == "vinyl"
        assert modes == ["square", "vinyl"]
    finally:
        w.shutdown()
        w.close()
        w.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_hifi_cover_vinyl_widget_zero_timers_when_paused_and_square(app: QApplication) -> None:
    """Zero active timers when paused or in HD square mode; spins smoothly only when playing in vinyl mode."""
    studio_theme.apply("obsidian", app=app, motion_feel="fluid")
    w = HiFiCoverVinylWidget(mode="vinyl", size=220)
    w.show()
    app.processEvents()
    try:
        # Initially paused -> strictly 0 timers
        assert w.is_playing() is False
        assert w.is_spinning() is False
        assert w.active_timer_count() == 0
        assert len(w.findChildren(QTimer)) == 0

        # Start playing in visible vinyl mode -> timer runs and angle advances
        angle0 = w.angle_deg()
        w.set_playing(True)
        assert w.is_spinning() is True
        assert w.active_timer_count() == 1
        _pump_ms(app, 110)
        assert w.angle_deg() != angle0

        # Switch to HD square mode while playing -> strictly 0 timers
        w.set_mode("square")
        app.processEvents()
        assert w.is_spinning() is False
        assert w.active_timer_count() == 0
        assert len(w.findChildren(QTimer)) == 0

        # Switch back to vinyl while playing -> resumes; then pause -> strictly 0 timers
        w.set_mode("vinyl")
        assert w.is_spinning() is True
        assert w.active_timer_count() == 1
        w.set_playing(False)
        app.processEvents()
        assert w.is_spinning() is False
        assert w.active_timer_count() == 0
        assert len(w.findChildren(QTimer)) == 0
    finally:
        w.shutdown()
        w.close()
        w.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_hifi_cover_vinyl_widget_zero_timers_when_hidden(app: QApplication) -> None:
    """Hiding or closing HiFiCoverVinylWidget immediately stops & removes all rotation timers."""
    studio_theme.apply("obsidian", app=app, motion_feel="fluid")
    w = HiFiCoverVinylWidget(mode="vinyl", size=220)
    try:
        # Playing BEFORE ever shown (hidden) -> strictly 0 timers
        w.set_playing(True)
        assert w.isVisible() is False
        assert w.is_spinning() is False
        assert w.active_timer_count() == 0
        assert len(w.findChildren(QTimer)) == 0

        # Showing starts spin; hiding stops & clears timers immediately
        w.show()
        app.processEvents()
        assert w.is_spinning() is True
        assert w.active_timer_count() == 1

        w.hide()
        app.processEvents()
        assert w.is_spinning() is False
        assert w.active_timer_count() == 0
        assert len(w.findChildren(QTimer)) == 0

        # Re-showing resumes; shutdown clears timers permanently
        w.show()
        app.processEvents()
        assert w.is_spinning() is True
        w.shutdown()
        assert w.is_spinning() is False
        assert w.active_timer_count() == 0
    finally:
        w.shutdown()
        w.close()
        w.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_hifi_cover_vinyl_widget_zero_timers_under_reduced_motion(app: QApplication) -> None:
    """Reduced motion via theme motion_feel, widget override, or app property enforces strictly 0 timers."""
    studio_theme.apply("obsidian", app=app, motion_feel="fluid")
    app.setProperty("cozone.reduceMotion", False)
    w = HiFiCoverVinylWidget(mode="vinyl", size=220)
    w.show()
    w.set_playing(True)
    app.processEvents()
    try:
        assert w.is_spinning() is True
        assert w.active_timer_count() == 1

        # 1) studio_theme motion_feel='reduced' stops timer automatically (even on same-theme fast path)
        studio_theme.apply("obsidian", app=app, motion_feel="reduced")
        _pump_ms(app, 60)
        assert w.is_reduced_motion() is True
        assert w.is_spinning() is False
        assert w.active_timer_count() == 0
        assert len(w.findChildren(QTimer)) == 0

        # Starting playback while reduced motion is already active must create 0 timers
        w.set_playing(False)
        w.set_playing(True)
        assert w.is_spinning() is False
        assert w.active_timer_count() == 0
        assert len(w.findChildren(QTimer)) == 0

        # Restore fluid (switch theme or refresh_motion_state) -> resumes
        studio_theme.apply("alabaster", app=app, motion_feel="fluid")
        app.processEvents()
        assert w.is_spinning() is True

        # Cross-theme switch directly to reduced stops synchronously via theme_changed (0ms)
        studio_theme.apply("obsidian", app=app, motion_feel="reduced")
        app.processEvents()
        assert w.is_spinning() is False
        assert w.active_timer_count() == 0

        studio_theme.apply("obsidian", app=app, motion_feel="fluid")
        w.refresh_motion_state()
        assert w.is_spinning() is True

        # 2) Explicit widget reduced-motion override -> 0 timers
        w.set_reduced_motion(True)
        assert w.is_spinning() is False
        assert w.active_timer_count() == 0
        w.set_reduced_motion(False)
        assert w.is_spinning() is True

        # 3) Application cozone.reduceMotion property -> 0 timers
        app.setProperty("cozone.reduceMotion", True)
        w.refresh_motion_state()
        assert w.is_spinning() is False
        assert w.active_timer_count() == 0
    finally:
        app.setProperty("cozone.reduceMotion", False)
        studio_theme.apply("obsidian", app=app, motion_feel="fluid")
        w.shutdown()
        w.close()
        w.deleteLater()
        qt_helpers.flush_deferred_deletes()


# ============================================================================
# 4. Bilingual Lyrics Panel, 4-Theme Contrast >= 4.5:1, Static Guards & Layout
# ============================================================================


def test_bilingual_lyrics_panel_alignment_seek_and_active_time(app: QApplication) -> None:
    """AlbumDetailView bilingual synced lyrics align, highlight active timestamp, and emit seek clicks."""
    dv = AlbumDetailView()
    dv.resize(980, 760)
    dv.set_detail(_sample_album_detail())
    dv.show()
    app.processEvents()
    try:
        orig_lrc = (
            "[00:12.340] Like the legend of the phoenix\n"
            "[00:16.820] All ends with beginnings\n"
            "[00:21.500] What keeps the planet spinning\n"
        )
        trans_lrc = (
            "[00:12.420] 犹如凤凰涅槃的传说\n"
            "[00:16.950] 万物终点皆为起点\n"
            "[00:21.620] 推动星球旋转的力量\n"
        )
        merged = dv.set_bilingual_lyrics(orig_lrc, trans_lrc)
        assert len(merged) == 3
        assert dv.lyrics_panel.isVisible() is True

        rows = dv.lyrics_panel.lyric_rows()
        assert len(rows) == 3
        assert rows[1].orig_lbl.text() == "All ends with beginnings"
        assert rows[1].trans_lbl is not None and rows[1].trans_lbl.text() == "万物终点皆为起点"

        # Active timestamp binary search highlights row 1
        active_idx = dv.set_active_lyric_time(18_200)
        assert active_idx == 1
        assert rows[1].is_active is True
        assert rows[0].is_active is False and rows[2].is_active is False

        # Clicking row 2 emits lyric_seek_requested(21500)
        seeks: list[int] = []
        dv.lyric_seek_requested.connect(seeks.append)
        QTest.mouseClick(rows[2], Qt.LeftButton)
        app.processEvents()
        assert seeks == [21500]
    finally:
        dv.shutdown()
        dv.close()
        dv.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_four_theme_contrast_header_tracks_and_lyric_rows(app: QApplication) -> None:
    """Header, HiFi ribbon, track table, and active/inactive lyric rows keep >= 4.5:1 across all 4 themes."""
    dv = AlbumDetailView()
    dv.resize(1020, 780)
    dv.set_netdisk_auth_map({"quark": True, "baidu": False})
    dv.set_detail(_sample_album_detail())
    dv.set_bilingual_lyrics(
        "[00:10.000] We've come too far\n[00:15.250] To give up who we are\n",
        "[00:10.120] 我们已走了太远\n[00:15.300] 怎能放弃原本的自己\n",
    )
    dv.set_active_lyric_time(15_500)
    dv.set_status("加载提示测试", tone="err")
    dv.show()
    app.processEvents()
    try:
        for th in STUDIO_THEMES:
            studio_theme.apply(th, app=app)
            app.processEvents()

            card_bg = studio_theme.token("card")
            card2_bg = studio_theme.token("card2")
            input_bg = studio_theme.token("input")
            sel_bg = studio_theme.token("sel")
            hover_bg = studio_theme.token("hover")
            text_c = studio_theme.token("text")
            muted_c = studio_theme.token("muted")

            # Header labels & telemetry
            assert wcag_contrast_ratio(text_c, card_bg) >= 4.5, th
            assert wcag_contrast_ratio(muted_c, card_bg) >= 4.5, th
            assert wcag_contrast_ratio(text_c, input_bg) >= 4.5, th
            assert wcag_contrast_ratio(muted_c, input_bg) >= 4.5, th

            # HiFi Spec Ribbon pills (accent & standard, resting & hover)
            rc = dv.hifi_ribbon.effective_colors()
            assert wcag_contrast_ratio(rc["pill_fg"], rc["pill_bg"]) >= 4.5, th
            assert wcag_contrast_ratio(rc["pill_fg"], rc["hover_bg"]) >= 4.5, th
            assert wcag_contrast_ratio(rc["accent_pill_fg"], rc["accent_pill_bg"]) >= 4.5, th
            assert wcag_contrast_ratio(rc["accent_pill_fg"], rc["hover_bg"]) >= 4.5, th

            # Spec badge palette (DSD / Hi-Res / Standard)
            for spec in ("DSD128", "FLAC 24bit/96kHz", "WAV 16bit/44.1kHz"):
                fg_c, bg_c = MDV._badge_palette(spec)
                assert wcag_contrast_ratio(fg_c, bg_c) >= 4.5, (th, spec)

            # Track table rows
            assert dv._track_rows
            assert wcag_contrast_ratio(text_c, hover_bg) >= 4.5, th
            assert wcag_contrast_ratio(muted_c, hover_bg) >= 4.5, th
            assert wcag_contrast_ratio(text_c, card2_bg) >= 4.5, th

            # Bilingual lyric rows (both resting card_bg and active sel_bg)
            lrc_rows = dv.lyrics_panel.lyric_rows()
            assert len(lrc_rows) == 2
            for row in lrc_rows:
                ec = row.effective_colors()
                bg_use = sel_bg if row.is_active else card_bg
                assert wcag_contrast_ratio(ec["orig_fg"], bg_use) >= 4.5, (th, row.is_active)
                assert wcag_contrast_ratio(ec["trans_fg"], bg_use) >= 4.5, (th, row.is_active)
                assert wcag_contrast_ratio(ec["time_fg"], bg_use) >= 4.5, (th, row.is_active)
    finally:
        studio_theme.apply("obsidian", app=app)
        dv.shutdown()
        dv.close()
        dv.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_zero_hex_in_qss_and_source_and_tooltip_length_limit() -> None:
    """Zero #hex color literals in music_detail_view.py, all setToolTip <= 20 chars, zero banned copy."""
    path = REPO_ROOT / "cozone" / "gui" / "studio" / "music_detail_view.py"
    src = path.read_text(encoding="utf-8")
    hex_re = re.compile(r"#[0-9a-fA-F]{3,8}\b")

    non_comment_hex = [
        f"line {idx}: {line.strip()}"
        for idx, line in enumerate(src.splitlines(), 1)
        if hex_re.search(line) and not line.lstrip().startswith("#")
    ]
    assert not non_comment_hex, "Hardcoded #hex literals found:\n" + "\n".join(non_comment_hex)

    tree = ast.parse(src)

    # Check every setStyleSheet argument string for #hex as well
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "setStyleSheet"
        ):
            for sub in ast.walk(node):
                if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                    assert not hex_re.search(sub.value), f"Hex in QSS at line {sub.lineno}: {sub.value!r}"

    # Check tooltips <= 20 non-whitespace chars via official copy guard detector
    tip_issues = tooltip_violations("studio/music_detail_view.py", tree)
    assert not tip_issues, f"Tooltip > 20 chars violations: {tip_issues}"

    # Check zero banned marketing buzzwords & brand literals outside docstrings
    docs = {
        stmt.value
        for node in ast.walk(tree)
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        and node.body
        and isinstance(stmt := node.body[0], ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and isinstance(stmt.value.value, str)
    }
    forbidden_model = re.compile(r"HD\s*490|490\s*PRO|HD490|TA-22|xDuoo|cnhires\.com", re.IGNORECASE)
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node not in docs:
            assert not HYPE.search(node.value), f"Banned hype word at line {node.lineno}: {node.value!r}"
            assert not BRAND.search(node.value), f"Banned brand word at line {node.lineno}: {node.value!r}"
            assert not forbidden_model.search(node.value), (
                f"Banned model/legacy domain string at line {node.lineno}: {node.value!r}"
            )

    # Verify backward-compatible helper remains callable
    assert callable(_safe_paint_console_hover)


def test_album_detail_view_narrow_layout_zero_overlap_with_hifi_ribbon(app: QApplication) -> None:
    """AlbumDetailView with HiFiSpecRibbon & Vinyl cover keeps zero clipping/overlap at 940x620 & 680x540."""
    dv = AlbumDetailView()
    dv.set_netdisk_auth_map({"quark": True, "baidu": False})
    dv.set_detail(_sample_album_detail())
    try:
        for sz_w, sz_h in ((940, 620), (680, 540)):
            dv.resize(sz_w, sz_h)
            dv.show()
            app.processEvents()
            hero_card = dv.cover_frame.parentWidget()
            assert hero_card is not None
            _assert_controls_unclipped_and_non_overlapping(
                hero_card,
                [
                    dv.cover_frame,
                    dv.site_badge,
                    dv.spec_badge_widget,
                    dv.mirror_count_badge,
                    dv.telemetry_frame,
                    dv.hifi_ribbon,
                    dv.play_highest_btn,
                    dv.download_auto_btn,
                    dv.audition_btn,
                ],
                label=f"m23_detail_hero@{sz_w}x{sz_h}",
            )
    finally:
        dv.shutdown()
        dv.close()
        dv.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_capture_m23_detail_screenshots_obsidian_and_alabaster(
    app: QApplication,
    tmp_path: Path,
) -> None:
    """Render and verify real offscreen screenshots of HiFi detail ribbon, vinyl cover & bilingual lyrics."""
    studio_theme.apply("obsidian", app=app, motion_feel="fluid")
    dv = AlbumDetailView()
    dv.resize(1140, 1080)
    dv.set_netdisk_auth_map({"quark": True, "baidu": False})
    dv.set_detail(_sample_album_detail(), cover_pixmap=_sample_cover_pixmap())
    dv.set_hifi_telemetry(
        bit_perfect=True,
        output_mode="WASAPI 独占",
        bit_depth=24,
        sample_rate=96000,
        bitrate=2864000,
        dynamic_range=13,
        device="无损直出",
    )
    dv.set_bilingual_lyrics(
        (
            "[00:12.340] Like the legend of the phoenix, all ends with beginnings\n"
            "[00:18.650] What keeps the planet spinning, the force from the beginning\n"
            "[00:25.120] We've come too far to give up who we are\n"
            "[00:31.480] So let's raise the bar and our cups to the stars\n"
        ),
        (
            "[00:12.400] 犹如凤凰涅槃的传说，万物终点皆为新的起点\n"
            "[00:18.720] 推动星球旋转的脉动，源自最初的律动之力\n"
            "[00:25.210] 我们已走了如此之远，怎能放弃原本的自己\n"
            "[00:31.560] 让我们举杯敬向星空，将热爱推向更高处\n"
        ),
    )
    dv.set_active_lyric_time(19_000)
    dv.cover_frame.set_mode("vinyl")
    dv.show()
    app.processEvents()

    out_dirs: list[Path] = []
    for env_key in ("M23_SCREENS_DIR", "M23_BRAIN_DIR"):
        raw = os.environ.get(env_key, "").strip()
        if raw:
            p = Path(raw)
            p.mkdir(parents=True, exist_ok=True)
            out_dirs.append(p)
    if not out_dirs:
        out_dirs.append(tmp_path)

    lums: dict[str, float] = {}
    try:
        for th in ("obsidian", "alabaster"):
            studio_theme.apply(th, app=app)
            app.processEvents()
            pix = dv.grab()
            assert not pix.isNull()
            img = pix.toImage()
            lums[th] = relative_luminance(img.pixelColor(6, 6))
            fname = f"M23_detail_{th}.png"
            for out_dir in out_dirs:
                target = out_dir / fname
                assert pix.save(str(target)), f"Failed to save {target}"
                assert target.is_file() and target.stat().st_size > 4096

        assert lums["obsidian"] < 0.15, f"obsidian screenshot not dark: {lums['obsidian']}"
        assert lums["alabaster"] > 0.75, f"alabaster screenshot not light: {lums['alabaster']}"
    finally:
        studio_theme.apply("obsidian", app=app)
        dv.shutdown()
        dv.close()
        dv.deleteLater()
        qt_helpers.flush_deferred_deletes()
