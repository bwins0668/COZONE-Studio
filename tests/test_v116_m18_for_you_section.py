"""v1.1.6 M18 GUI tests: '猜你喜欢' Personalized Smart Shelf (MusicForYouSection)."""
from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path
import re
from typing import Any

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics, QImage, QLinearGradient, QPainter, QPixmap
from PySide6.QtWidgets import QApplication, QLabel, QPushButton, QWidget

from cozone.gui.studio import music_for_you_section as MFY
from cozone.gui.studio.music_for_you_section import MusicForYouSection, TASTE_FILTER_MODES
from cozone.gui.studio.music_home_view import MusicDynamicHomeView
from cozone.gui.studio.theme import (
    STUDIO_THEMES,
    resolved_tokens,
    studio_theme,
    wcag_contrast_ratio,
)
from tests import qt_helpers

REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO_ROOT / "cozone" / "gui" / "studio" / "music_for_you_section.py"
HEX_LITERAL_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")


@pytest.fixture(scope="module")
def app(request) -> QApplication:
    qapp = qt_helpers.qapp(request)
    studio_theme.bootstrap(qapp, "obsidian")
    return qapp


def _make_cover_pixmap(seed: int, size: int = 128) -> QPixmap:
    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, True)
    h1 = (seed * 47 + 20) % 360
    h2 = (h1 + 58) % 360
    grad = QLinearGradient(0, 0, size, size)
    grad.setColorAt(0.0, QColor.fromHsv(h1, 145, 195))
    grad.setColorAt(1.0, QColor.fromHsv(h2, 165, 110))
    p.fillRect(0, 0, size, size, grad)
    p.setPen(Qt.NoPen)
    p.setBrush(QColor(255, 255, 255, 45))
    p.drawEllipse(int(size * 0.2), int(size * 0.2), int(size * 0.6), int(size * 0.6))
    p.end()
    return pm


def _sample_dict_items(count: int = 12) -> list[dict[str, Any]]:
    catalog = [
        ("t01", "Hotel California (Live 1994)", "Eagles", "Master", "宽声场 Hi-Res 臻选", True),
        ("t02", "渡口 (24bit 母带版)", "蔡琴", "DSD", "发烧低频动态试音", False),
        ("t03", "夜曲", "周杰伦", "Hi-Res", "常听歌手精选", True),
        ("t04", "Clair de Lune", "Claude Debussy", "Hi-Res", "古典器乐高动态", False),
        ("t05", "Blue in Green", "Miles Davis", "FLAC", "跨曲风探索 · 爵士蓝调", False),
        ("t06", "富士山下", "陈奕迅", "FLAC", "粤语经典无损", False),
        ("t07", "Instant Crush", "Daft Punk", "Hi-Res", "延续常听电子氛围", True),
        ("t08", "First Love", "宇多田光", "Master", "24bit 母带推荐", False),
        ("t09", "Time (Inception OST)", "Hans Zimmer", "Hi-Res", "开放式声场大编制", False),
        ("t10", "Autumn Leaves", "Bill Evans", "FLAC", "深夜爵士钢琴精选", False),
        ("t11", "晴天", "周杰伦", "320k", "华语经典怀旧", False),
        ("t12", "Nuvole Bianche", "Ludovico Einaudi", "Hi-Res", "舒缓独奏钢琴", False),
    ]
    out: list[dict[str, Any]] = []
    for i in range(count):
        base = catalog[i % len(catalog)]
        tid = base[0] if i < len(catalog) else f"t{i + 1:02d}"
        title = base[1] if i < len(catalog) else f"{base[1]} #{i + 1}"
        payload = {"id": tid, "title": title, "artist": base[2], "idx": i}
        out.append(
            {
                "track_id": tid,
                "title": title,
                "artist": base[2],
                "quality_badge": base[3],
                "reason_tag": base[4],
                "cover_url": f"https://example.invalid/cover/{tid}.jpg",
                "is_favorite": base[5],
                "payload": payload,
            }
        )
    return out


def _make_section(
    app: QApplication,
    *,
    width: int = 1220,
    height: int = 620,
    theme: str = "obsidian",
    items: list[Any] | None = None,
) -> MusicForYouSection:
    studio_theme.apply(theme, app=app)
    sec = MusicForYouSection()
    sec.set_date_badge(16, 12)
    if items is not None:
        sec.set_recommendations(items)
    sec.resize(width, height)
    sec.show()
    app.processEvents()
    return sec


def _cleanup_section(app: QApplication, sec: MusicForYouSection) -> None:
    sec.shutdown()
    sec.close()
    sec.deleteLater()
    qt_helpers.flush_deferred_deletes()
    app.processEvents()


def _parse_qss_color_pairs(qss: str) -> list[tuple[str, str, str]]:
    """Extract (selector, color, background) tuples from QSS rules that declare both."""
    pairs: list[tuple[str, str, str]] = []
    for m in re.finditer(r"([^{}]+)\{([^{}]+)\}", qss):
        selector = m.group(1).strip()
        body = m.group(2)
        c_m = re.search(r"(?<![A-Za-z-])color\s*:\s*([^;]+);", body)
        bg_m = re.search(r"background(?:-color)?\s*:\s*([^;]+);", body)
        if c_m and bg_m:
            fg = c_m.group(1).strip()
            bg = bg_m.group(1).strip()
            if bg.lower() not in ("transparent", "none") and fg.lower() not in ("transparent", "none"):
                pairs.append((selector, fg, bg))
    return pairs


def test_m18_renders_9_recommendations_in_3x3_desktop_grid(app: QApplication) -> None:
    """Desktop width renders 9 recommendation tiles in a 3x3 grid with cover, pills & heart states."""
    items = _sample_dict_items(12)
    sec = _make_section(app, width=1240, height=640, items=items)
    try:
        assert sec.title_lbl.text() == "猜你喜欢"
        assert sec.grid_columns() == 3
        visible = sec.visible_tiles()
        assert len(visible) == 9
        assert sec.visible_track_ids() == [it["track_id"] for it in items[:9]]
        assert sec.queued_replacement_count() == 3
        assert not sec.empty_lbl.isVisible()

        # Verify 3x3 layout coordinates (3 rows, 3 columns, monotonically ordered)
        coords = []
        for idx, tile in enumerate(visible):
            pos = tile.mapTo(sec, QPoint(0, 0))
            coords.append((idx // 3, idx % 3, pos.x(), pos.y(), tile.width(), tile.height()))
            assert tile.title_lbl.full_text() == items[idx]["title"]
            assert tile.artist_lbl.full_text() == items[idx]["artist"]
            assert tile.quality_pill.text() == items[idx]["quality_badge"]
            assert tile.reason_pill.full_text() == items[idx]["reason_tag"]
            assert tile.heart_btn.isChecked() is bool(items[idx]["is_favorite"])

        # Row 0 tiles share the same y and strictly increase in x
        assert coords[0][3] == coords[1][3] == coords[2][3]
        assert coords[0][2] < coords[1][2] < coords[2][2]
        # Column 0 tiles strictly increase in y across rows 0..2
        assert coords[0][3] < coords[3][3] < coords[6][3]
    finally:
        _cleanup_section(app, sec)


def test_m18_accepts_recommended_track_item_objects_and_deduplicates(app: QApplication) -> None:
    """set_recommendations cleanly accepts RecommendedTrackItem-shaped objects with nested .candidate."""

    @dataclass
    class _FakeCandidate:
        track_id: str
        title: str
        artist: str
        cover_url: str = ""
        quality_hint: str = "24bit/96kHz"

    @dataclass
    class _FakeRecItem:
        candidate: _FakeCandidate
        score: float
        genre_id: str
        genre_label: str
        reason_tag: str
        quality_badge: str

    rec_items = [
        _FakeRecItem(
            candidate=_FakeCandidate("cand_1", "Take Five", "Dave Brubeck"),
            score=0.95,
            genre_id="jazz_blues",
            genre_label="爵士蓝调",
            reason_tag="跨曲风探索 · 爵士",
            quality_badge="Hi-Res",
        ),
        # Duplicate track_id should be ignored cleanly
        _FakeRecItem(
            candidate=_FakeCandidate("cand_1", "Take Five Duplicate", "Dave Brubeck"),
            score=0.80,
            genre_id="jazz_blues",
            genre_label="爵士蓝调",
            reason_tag="重复项",
            quality_badge="FLAC",
        ),
        _FakeRecItem(
            candidate=_FakeCandidate("cand_2", "月半小夜曲", "李克勤", quality_hint="DSD64"),
            score=0.91,
            genre_id="cantopop",
            genre_label="粤语经典",
            reason_tag="24bit 母带推荐",
            quality_badge="",
        ),
    ]

    sec = _make_section(app, width=1220, height=620, items=rec_items)
    played: list[Any] = []
    sec.track_play_requested.connect(played.append)
    try:
        assert sec.visible_track_ids() == ["cand_1", "cand_2"]
        tiles = sec.visible_tiles()
        assert tiles[0].title_lbl.full_text() == "Take Five"
        assert tiles[0].quality_pill.text() == "Hi-Res"
        assert tiles[1].quality_pill.text() == "DSD64"
        tiles[0].play_btn.click()
        assert played == [rec_items[0]]
    finally:
        _cleanup_section(app, sec)


def test_m18_narrow_940x620_reflows_to_2_columns_and_restores_3_columns(app: QApplication) -> None:
    """Narrow 940x620 viewport reflows cleanly to 2x3 track grid + horizontal anchors, and restores 3x3."""
    items = _sample_dict_items(12)
    sec = _make_section(app, width=940, height=620, items=items)
    try:
        assert sec.grid_columns() == 2
        narrow_tiles = sec.visible_tiles()
        assert len(narrow_tiles) == 6

        # 2 columns x 3 rows check
        p0 = narrow_tiles[0].mapTo(sec, QPoint(0, 0))
        p1 = narrow_tiles[1].mapTo(sec, QPoint(0, 0))
        p2 = narrow_tiles[2].mapTo(sec, QPoint(0, 0))
        assert p0.y() == p1.y()
        assert p0.x() < p1.x()
        assert p2.y() > p0.y()

        # Anchor cards arranged horizontally across the top row in narrow mode
        r_pos = sec.radar_card.mapTo(sec, QPoint(0, 0))
        d_pos = sec.daily_mix_card.mapTo(sec, QPoint(0, 0))
        b_pos = sec.audiophile_card.mapTo(sec, QPoint(0, 0))
        assert r_pos.x() < d_pos.x() < b_pos.x()

        # Zero overlapping tile rectangles
        rects = [t.geometry() for t in narrow_tiles]
        for i in range(len(rects)):
            for j in range(i + 1, len(rects)):
                assert not rects[i].intersects(rects[j]), f"Tiles {i} and {j} overlap in narrow mode"

        # Expand back to desktop width -> restores full 3x3 (9 tiles)
        sec.resize(1240, 640)
        app.processEvents()
        assert sec.grid_columns() == 3
        assert len(sec.visible_tiles()) == 9
    finally:
        _cleanup_section(app, sec)


def test_m18_anchor_card_signals_emitted_from_buttons_and_cards(app: QApplication) -> None:
    """Personal Radar FM, Daily 30, and reference stage bench cards emit primary and compatibility signals."""
    sec = _make_section(app, width=1220, height=620, items=_sample_dict_items(9))
    radar_hits: list[bool] = []
    daily_hits: list[bool] = []
    bench_hits: list[bool] = []
    ref_hits: list[bool] = []
    compat_hits: list[bool] = []
    sec.start_personal_fm_requested.connect(lambda: radar_hits.append(True))
    sec.open_daily_mix_requested.connect(lambda: daily_hits.append(True))
    sec.open_audiophile_bench_requested.connect(lambda: bench_hits.append(True))
    sec.reference_bench_requested.connect(lambda: ref_hits.append(True))
    sec.hd490_bench_requested.connect(lambda: compat_hits.append(True))
    try:
        sec.radar_play_btn.click()
        sec.daily_open_btn.click()
        sec.bench_open_btn.click()
        assert len(radar_hits) == 1
        assert len(daily_hits) == 1
        assert len(bench_hits) == 1
        assert len(ref_hits) == 1
        assert len(compat_hits) == 1

        # Direct card activation signals also trigger cleanly
        sec.radar_card.activated.emit()
        sec.daily_mix_card.activated.emit()
        sec.audiophile_card.activated.emit()
        assert len(radar_hits) == 2
        assert len(daily_hits) == 2
        assert len(bench_hits) == 2
        assert len(ref_hits) == 2
        assert len(compat_hits) == 2
    finally:
        _cleanup_section(app, sec)


def test_m18_track_play_and_favorite_signals_and_state_persistence(app: QApplication) -> None:
    """Clicking Play, cover thumb, and Heart emits payloads and preserves favorite state across reflow."""
    items = _sample_dict_items(9)
    sec = _make_section(app, width=1220, height=620, items=items)
    played: list[Any] = []
    favs: list[Any] = []
    sec.track_play_requested.connect(played.append)
    sec.track_favorite_toggled.connect(favs.append)
    try:
        tiles = sec.visible_tiles()
        tiles[1].play_btn.click()
        tiles[2].cover.clicked.emit()
        assert played == [items[1]["payload"], items[2]["payload"]]

        # Toggle favorite on tile 1 (initially False -> True)
        assert not tiles[1].heart_btn.isChecked()
        tiles[1].heart_btn.click()
        assert tiles[1].heart_btn.isChecked()
        assert favs == [items[1]["payload"]]

        # Reflow to narrow and back -> toggled favorite state persists
        sec.resize(900, 620)
        app.processEvents()
        assert sec.visible_tiles()[1].heart_btn.isChecked()
        sec.resize(1240, 640)
        app.processEvents()
        assert sec.visible_tiles()[1].heart_btn.isChecked()

        # External sync helper updates heart cleanly without re-emitting
        sec.set_track_favorite("t02", False)
        assert not sec.visible_tiles()[1].heart_btn.isChecked()
        assert len(favs) == 1
    finally:
        _cleanup_section(app, sec)


def test_m18_dislike_emits_signal_and_instantly_swaps_next_queued_track(app: QApplication) -> None:
    """Clicking '×' Dislike emits track_disliked and smoothly swaps the next queued track in place."""
    items = _sample_dict_items(12)
    sec = _make_section(app, width=1220, height=620, items=items)
    disliked: list[Any] = []
    sec.track_disliked.connect(disliked.append)
    try:
        before_ids = sec.visible_track_ids()
        assert before_ids[2] == "t03"
        assert sec.queued_replacement_count() == 3

        # Dislike slot 2 ('t03') -> 't10' swaps into exact slot 2
        sec.visible_tiles()[2].dislike_btn.click()
        app.processEvents()
        assert disliked == [items[2]["payload"]]
        after_ids = sec.visible_track_ids()
        assert len(after_ids) == 9
        assert after_ids[2] == "t10"
        assert "t03" not in after_ids
        assert after_ids[0:2] == before_ids[0:2]
        assert after_ids[3:] == before_ids[3:]
        assert sec.queued_replacement_count() == 2

        # Dislike 3 more tracks -> drains reserve ('t11', 't12') then shrinks cleanly to 8 tiles
        sec.visible_tiles()[0].dislike_btn.click()
        sec.visible_tiles()[1].dislike_btn.click()
        sec.visible_tiles()[4].dislike_btn.click()
        app.processEvents()
        assert len(disliked) == 4
        assert sec.queued_replacement_count() == 0
        assert len(sec.visible_tiles()) == 8
        assert "t11" in sec.visible_track_ids()
        assert "t12" in sec.visible_track_ids()
    finally:
        _cleanup_section(app, sec)


def test_m18_dislike_down_to_empty_shows_clean_empty_state(app: QApplication) -> None:
    """Disliking the last remaining track transitions cleanly to the empty state banner."""
    items = _sample_dict_items(2)
    sec = _make_section(app, width=1220, height=620, items=items)
    try:
        assert len(sec.visible_tiles()) == 2
        sec.visible_tiles()[0].dislike_btn.click()
        app.processEvents()
        assert len(sec.visible_tiles()) == 1
        sec.visible_tiles()[0].dislike_btn.click()
        app.processEvents()
        assert len(sec.visible_tiles()) == 0
        assert sec.empty_lbl.isVisible()
    finally:
        _cleanup_section(app, sec)


def test_m18_refresh_and_taste_mode_chips_emit_expected_signals(app: QApplication) -> None:
    """'换一批' and quick taste filter chips emit refresh and taste_mode_changed cleanly."""
    sec = _make_section(app, width=1220, height=620, items=_sample_dict_items(9))
    refreshes: list[bool] = []
    modes: list[str] = []
    sec.refresh_recommendations_requested.connect(lambda: refreshes.append(True))
    sec.taste_mode_changed.connect(modes.append)
    try:
        sec.refresh_btn.click()
        assert len(refreshes) == 1

        assert len(TASTE_FILTER_MODES) == 4
        assert sec.active_taste_mode() == "balanced"
        for mode_key, _label, _tip in TASTE_FILTER_MODES[1:]:
            sec._taste_buttons[mode_key].click()
        # Re-clicking the already active chip does not emit duplicate event
        sec._taste_buttons[TASTE_FILTER_MODES[-1][0]].click()
        assert modes == ["audiophile", "ambient", "nostalgia"]

        # Programmatic alias normalization
        sec.set_taste_mode("smart", emit=True)
        assert sec.active_taste_mode() == "balanced"
        assert modes[-1] == "balanced"
    finally:
        _cleanup_section(app, sec)


def test_m18_track_pixmap_binding_and_cache_across_reflow(app: QApplication) -> None:
    """set_track_pixmap updates visible covers and caches artwork for queued/reflowed tiles."""
    items = _sample_dict_items(11)
    sec = _make_section(app, width=1220, height=620, items=items)
    try:
        pm1 = _make_cover_pixmap(1)
        pm10 = _make_cover_pixmap(10)
        sec.set_track_pixmap("t01", pm1)
        sec.set_track_pixmap("t10", pm10)

        assert sec.visible_tiles()[0].cover.has_pixmap() is True
        assert sec.visible_tiles()[1].cover.has_pixmap() is False

        # Dislike slot 1 -> 't10' enters slot 1 with its pre-cached pixmap already attached
        sec.visible_tiles()[1].dislike_btn.click()
        app.processEvents()
        assert sec.visible_tiles()[1].track_id() == "t10"
        assert sec.visible_tiles()[1].cover.has_pixmap() is True

        # Reflow preserves pixmap on slot 0 and slot 1
        sec.resize(900, 620)
        app.processEvents()
        assert sec.visible_tiles()[0].cover.has_pixmap() is True
        assert sec.visible_tiles()[1].cover.has_pixmap() is True
    finally:
        _cleanup_section(app, sec)

    # Binding pixmap and favorite BEFORE show() also applies immediately
    pre = MusicForYouSection()
    try:
        pre.set_recommendations(items[:3])
        pre.set_track_pixmap("t02", _make_cover_pixmap(2))
        pre.set_track_favorite("t02", True)
        pre.resize(1240, 520)
        pre.show()
        app.processEvents()
        assert pre.visible_tiles()[1].cover.has_pixmap() is True
        assert pre.visible_tiles()[1].heart_btn.isChecked() is True
    finally:
        _cleanup_section(app, pre)


def test_m18_taste_summary_date_badge_and_radar_playing_timer_discipline(app: QApplication) -> None:
    """set_taste_summary, set_date_badge, and set_radar_playing respect hidden/reduced-motion timer rules."""
    sec = _make_section(app, width=1220, height=620, items=_sample_dict_items(9))
    try:
        sec.set_taste_summary("近期偏爱 24bit 爵士与宽声场现场")
        assert sec.subtitle_lbl.text() == "近期偏爱 24bit 爵士与宽声场现场"
        sec.set_taste_summary("")
        assert sec.subtitle_lbl.text() == MFY._DEFAULT_TASTE_SUMMARY

        sec.set_date_badge(28, 8)
        assert sec.daily_date_pill.text() == "28 日精选"

        # Idle -> zero active timers
        assert sec.radar_emblem.has_active_timer() is False
        assert sec.radar_status_pill.text() == "雷达待机"

        # Playing under reduced motion -> visual state updates, zero active timers
        studio_theme.apply("obsidian", app=app, reduced_motion=True)
        sec.set_radar_playing(True)
        app.processEvents()
        assert sec.radar_status_pill.text() == "正在播送"
        assert sec.radar_play_btn.text() == "雷达播送中"
        assert sec.radar_emblem.has_active_timer() is False

        # Hiding widget stops any timer unconditionally
        sec.hide()
        app.processEvents()
        assert sec.radar_emblem.has_active_timer() is False

        sec.set_radar_playing(False)
        assert sec.radar_status_pill.text() == "雷达待机"
        assert sec.radar_play_btn.text() == "立即播放雷达"
    finally:
        studio_theme.apply("obsidian", app=app, reduced_motion=False)
        _cleanup_section(app, sec)


@pytest.mark.parametrize("theme_name", STUDIO_THEMES)
def test_m18_four_theme_wcag_contrast_exceeds_4_5(app: QApplication, theme_name: str) -> None:
    """All 4 Studio themes achieve >= 4.5:1 WCAG 2.1 text contrast across section, anchors, pills & buttons."""
    items = _sample_dict_items(9)
    sec = _make_section(app, width=1220, height=620, theme=theme_name, items=items)
    try:
        sec.apply_theme(theme_name)
        app.processEvents()

        # Check section QSS rules, radar button (idle & playing), and tile QSS rules (all quality tiers)
        qss_blobs: list[tuple[str, str]] = [
            ("section", sec.styleSheet()),
            ("radar_idle", sec.radar_play_btn.styleSheet()),
        ]
        sec.set_radar_playing(True)
        qss_blobs.append(("radar_playing", sec.radar_play_btn.styleSheet()))
        sec.set_radar_playing(False)

        for idx, tile in enumerate(sec.visible_tiles()):
            qss_blobs.append((f"tile_{idx}", tile.styleSheet()))
            qss_blobs.append((f"tile_{idx}_quality", tile.quality_pill.styleSheet()))
            qss_blobs.append((f"tile_{idx}_reason", tile.reason_pill.styleSheet()))
            qss_blobs.append((f"tile_{idx}_heart", tile.heart_btn.styleSheet()))

        checked_pairs = 0
        for origin, qss in qss_blobs:
            for sel, fg, bg in _parse_qss_color_pairs(qss):
                ratio = wcag_contrast_ratio(fg, bg)
                checked_pairs += 1
                assert ratio >= 4.5, (
                    f"Theme {theme_name!r} {origin} ({sel}) contrast {ratio:.2f} < 4.5: fg={fg}, bg={bg}"
                )
        assert checked_pairs >= 30

        # Also verify transparent labels against their host card/surface background
        t = resolved_tokens(theme_name, studio_theme.accent_key)
        for label_sel, bg_tok in (
            ("QLabel#forYouSectionTitle", "surface"),
            ("QLabel#forYouSectionSubtitle", "surface"),
            ("QLabel#forYouAnchorTitle", "card"),
            ("QLabel#forYouAnchorSub", "card"),
        ):
            m = re.search(rf"{re.escape(label_sel)}\s*\{{[^}}]*color\s*:\s*([^;]+);", sec.styleSheet())
            assert m is not None, f"Missing rule for {label_sel}"
            ratio = wcag_contrast_ratio(m.group(1).strip(), t[bg_tok])
            assert ratio >= 4.5, f"{theme_name} {label_sel} on {bg_tok}: {ratio:.2f} < 4.5"
    finally:
        studio_theme.apply("obsidian", app=app)
        _cleanup_section(app, sec)


def test_m18_zero_hex_color_literals_in_qss_and_source() -> None:
    """Source code contains zero hardcoded #hex literals inside setStyleSheet or anywhere in module."""
    src = MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(src)

    # Check every string literal inside setStyleSheet(...) calls
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "setStyleSheet":
            for sub in ast.walk(node):
                if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                    assert not HEX_LITERAL_RE.search(sub.value), (
                        f"Hardcoded #hex in setStyleSheet at line {sub.lineno}: {sub.value!r}"
                    )

    # Even stricter: zero #hex color literals anywhere in the module
    assert not HEX_LITERAL_RE.search(src), f"Found unexpected #hex literal in {MODULE_PATH.name}"


def test_m18_all_tooltips_within_20_non_whitespace_chars(app: QApplication) -> None:
    """All static and runtime setToolTip strings are strictly <= 20 non-whitespace characters."""
    src = MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(src)
    static_tips = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "setToolTip":
            static_tips += 1
            for sub in ast.walk(node):
                if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                    compact = re.sub(r"\s+", "", sub.value)
                    assert len(compact) <= 20, f"Static tooltip > 20 chars at line {sub.lineno}: {sub.value!r}"
    assert static_tips >= 7

    sec = _make_section(app, width=1220, height=620, items=_sample_dict_items(9))
    try:
        runtime_tips = 0
        for w in [sec, *sec.findChildren(QWidget)]:
            tip = w.toolTip()
            if tip:
                runtime_tips += 1
                compact = re.sub(r"\s+", "", tip)
                assert len(compact) <= 20, f"Runtime tooltip > 20 chars on {w.objectName()}: {tip!r}"
        assert runtime_tips >= 12
    finally:
        _cleanup_section(app, sec)


@pytest.mark.parametrize(
    ("font_pt", "win_w", "win_h"),
    [
        (9.5, 1240, 680),
        (14.25, 1280, 780),  # 150% DPI font scale on desktop
        (9.5, 940, 620),     # Narrow desktop
        (14.25, 940, 740),   # 150% DPI font scale on narrow layout
    ],
)
def test_m18_zero_vertical_text_clipping_across_dpi_and_widths(
    app: QApplication,
    font_pt: float,
    win_w: int,
    win_h: int,
) -> None:
    """Every visible label, pill, and button has sufficient vertical height for its font at 100% and 150% DPI."""
    sec = _make_section(app, width=win_w, height=win_h, items=_sample_dict_items(9))
    try:
        f = QFont(sec.font())
        f.setPointSizeF(font_pt)
        sec.setFont(f)
        sec.apply_theme("obsidian")
        sec.resize(win_w, win_h)
        app.processEvents()

        # Check all visible labels with text
        checked_labels = 0
        for lbl in sec.findChildren(QLabel):
            if not lbl.isVisible() or not lbl.text().strip():
                continue
            fm = QFontMetrics(lbl.font())
            assert lbl.height() >= fm.height(), (
                f"Label {lbl.objectName()!r} ({lbl.text()!r}) clipped vertically at {font_pt}pt: "
                f"h={lbl.height()} < font_h={fm.height()}"
            )
            checked_labels += 1
        assert checked_labels >= 24

        # Check all visible text buttons (chips, refresh, radar play)
        checked_btns = 0
        for btn in sec.findChildren(QPushButton):
            if not btn.isVisible() or not btn.text().strip():
                continue
            fm = QFontMetrics(btn.font())
            assert btn.height() >= fm.height() + 4, (
                f"Button {btn.objectName()!r} ({btn.text()!r}) clipped vertically at {font_pt}pt: "
                f"h={btn.height()} < font_h+4={fm.height() + 4}"
            )
            checked_btns += 1
        assert checked_btns >= 6
    finally:
        _cleanup_section(app, sec)


def test_m18_dual_theme_offscreen_render_visual_sanity(app: QApplication, tmp_path: Path) -> None:
    """Offscreen renders in obsidian (dark) and alabaster (light) produce distinct, crisp, non-blank PNGs."""
    items = _sample_dict_items(12)
    luma_by_theme: dict[str, float] = {}
    for th in ("obsidian", "alabaster"):
        sec = _make_section(app, width=1240, height=580, theme=th, items=items)
        try:
            for idx, it in enumerate(items[:9]):
                sec.set_track_pixmap(it["track_id"], _make_cover_pixmap(idx + 1))
            if th == "obsidian":
                sec.set_radar_playing(True)
            app.processEvents()
            out_png = tmp_path / f"foryou_{th}.png"
            pm = sec.grab()
            assert not pm.isNull()
            assert pm.save(str(out_png), "PNG")
            img = QImage(str(out_png))
            assert img.width() >= 1200 and img.height() >= 480

            # Sample average luminance across a grid of pixels
            samples = []
            for gx in range(8, img.width(), 40):
                for gy in range(8, img.height(), 40):
                    c = img.pixelColor(gx, gy)
                    samples.append(0.2126 * c.red() + 0.7152 * c.green() + 0.0722 * c.blue())
            luma_by_theme[th] = sum(samples) / max(1, len(samples))
        finally:
            _cleanup_section(app, sec)

    studio_theme.apply("obsidian", app=app)
    assert luma_by_theme["obsidian"] < 65.0
    assert luma_by_theme["alabaster"] > 195.0


def test_m18_zero_hardware_brand_copy_and_reference_stage_labels(app: QApplication) -> None:
    """Reference bench card displays generic Hi-Res stage copy with zero hardware model names."""
    forbidden = ("hd 490", "490 pro", "ta-22", "xduoo")

    # 1. AST string-literal guard on music_for_you_section.py
    src = MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            low = node.value.lower()
            for term in forbidden:
                assert term not in low, f"Forbidden hardware string {term!r} found at line {node.lineno}: {node.value!r}"

    # 2. Runtime visible text, tooltips, and accessible names
    sec = _make_section(app, width=1260, height=830, items=_sample_dict_items(9))
    try:
        assert sec.bench_tag_pill.text() == "24bit 声场"
        assert sec.bench_title_lbl.full_text() == "高解析声场试音"
        assert sec.bench_sub_lbl.full_text() == "空间结像 · 高动态无损参考"

        for playing in (False, True):
            sec.set_radar_playing(playing)
            app.processEvents()
            for w in [sec, *sec.findChildren(QWidget)]:
                texts = [w.toolTip(), w.accessibleName()]
                if isinstance(w, (QLabel, QPushButton)):
                    texts.append(w.text())
                if hasattr(w, "full_text") and callable(w.full_text):
                    texts.append(str(w.full_text()))
                for txt in texts:
                    low = str(txt or "").lower()
                    for term in forbidden:
                        assert term not in low, (
                            f"Forbidden hardware label {term!r} on {w.objectName()!r}: {txt!r}"
                        )
    finally:
        _cleanup_section(app, sec)


def _assert_zero_card_and_tile_clipping(sec: MusicForYouSection, *, context: str) -> None:
    sec_h = sec.height()
    anch_h = sec._anchors_host.height()
    grid_h = sec._grid_host.height()

    for name, card in (
        ("radar_card", sec.radar_card),
        ("daily_mix_card", sec.daily_mix_card),
        ("audiophile_card", sec.audiophile_card),
    ):
        assert card.isVisible(), f"{context}: {name} not visible"
        assert card.geometry().bottom() <= sec_h, (
            f"{context}: {name} geometry().bottom()={card.geometry().bottom()} > sec_h={sec_h}"
        )
        assert card.geometry().bottom() < anch_h, (
            f"{context}: {name} geometry().bottom()={card.geometry().bottom()} >= anchors_h={anch_h}"
        )
        mapped_bot = card.mapTo(sec, QPoint(0, card.height())).y()
        assert mapped_bot <= sec_h, f"{context}: {name} bottom in section={mapped_bot} > sec_h={sec_h}"
        assert card.height() >= card.minimumSizeHint().height(), (
            f"{context}: {name} height={card.height()} < minimumSizeHint={card.minimumSizeHint().height()}"
        )
        for child in card.findChildren(QWidget):
            if isinstance(child, (QLabel, QPushButton)) and child.isVisible():
                c_bot = child.mapTo(card, QPoint(0, child.height())).y()
                assert c_bot <= card.height(), (
                    f"{context}: {name}.{child.objectName()} clipped ({c_bot} > {card.height()})"
                )

    for idx, tile in enumerate(sec.visible_tiles()):
        assert tile.geometry().bottom() <= sec_h, (
            f"{context}: tile[{idx}] geometry().bottom()={tile.geometry().bottom()} > sec_h={sec_h}"
        )
        assert tile.geometry().bottom() < grid_h, (
            f"{context}: tile[{idx}] geometry().bottom()={tile.geometry().bottom()} >= grid_h={grid_h}"
        )
        mapped_bot = tile.mapTo(sec, QPoint(0, tile.height())).y()
        assert mapped_bot <= sec_h, f"{context}: tile[{idx}] bottom in section={mapped_bot} > sec_h={sec_h}"
        assert tile.height() >= tile.minimumSizeHint().height(), (
            f"{context}: tile[{idx}] height={tile.height()} < minimumSizeHint={tile.minimumSizeHint().height()}"
        )
        for child in tile.findChildren(QWidget):
            if isinstance(child, (QLabel, QPushButton)) and child.isVisible():
                c_bot = child.mapTo(tile, QPoint(0, child.height())).y()
                assert c_bot <= tile.height(), (
                    f"{context}: tile[{idx}].{child.objectName()} clipped ({c_bot} > {tile.height()})"
                )


@pytest.mark.parametrize(
    ("win_w", "win_h"),
    [(940, 620), (1100, 700), (1260, 830), (1440, 900)],
)
@pytest.mark.parametrize("font_pt", [9.5, 11.875, 14.25, 19.0])
def test_m18_zero_left_column_and_grid_clipping_across_viewports_and_dpi(
    app: QApplication,
    win_w: int,
    win_h: int,
    font_pt: float,
) -> None:
    """All 3 anchor cards and all visible track tiles fit with zero clipping across 940-1440 and 100-200% DPI."""
    items = _sample_dict_items(12)

    # 1. Standalone section
    sec = _make_section(app, width=win_w, height=win_h, items=items)
    try:
        f = QFont(sec.font())
        f.setPointSizeF(font_pt)
        sec.setFont(f)
        sec.apply_theme("obsidian")
        sec.resize(win_w, win_h)
        for _ in range(3):
            app.processEvents()
        _assert_zero_card_and_tile_clipping(sec, context=f"standalone {win_w}x{win_h} @{font_pt}pt")
    finally:
        _cleanup_section(app, sec)

    # 2. Mounted inside MusicDynamicHomeView scroll container
    hv = MusicDynamicHomeView()
    sec2 = MusicForYouSection(hv)
    try:
        sec2.set_date_badge(16, 12)
        sec2.set_recommendations(items)
        f = QFont(sec2.font())
        f.setPointSizeF(font_pt)
        hv.setFont(f)
        sec2.setFont(f)
        sec2.apply_theme("obsidian")
        hv.set_for_you_widget(sec2)
        hv.resize(win_w, win_h)
        hv.show()
        for _ in range(4):
            app.processEvents()
        _assert_zero_card_and_tile_clipping(sec2, context=f"home_view {win_w}x{win_h} @{font_pt}pt")
    finally:
        sec2.shutdown()
        hv.shutdown()
        hv.close()
        hv.deleteLater()
        qt_helpers.flush_deferred_deletes()
        app.processEvents()


def test_m18_dynamic_resize_and_partial_rows_preserve_zero_clipping(app: QApplication) -> None:
    """Resizing 1260x830 <-> 940x620 inside MusicDynamicHomeView and partial/empty rows never clip left anchors."""
    items = _sample_dict_items(12)
    hv = MusicDynamicHomeView()
    sec = MusicForYouSection(hv)
    try:
        sec.set_date_badge(16, 12)
        hv.set_for_you_widget(sec)
        hv.resize(1260, 830)
        hv.show()
        for _ in range(4):
            app.processEvents()

        # Empty recommendations: left column still has all 3 anchor cards unclipped
        _assert_zero_card_and_tile_clipping(sec, context="home_view empty 1260x830")

        # Partial (3 items -> 1 row) then full (12 items -> 3x3)
        sec.set_recommendations(items[:3])
        for _ in range(3):
            app.processEvents()
        _assert_zero_card_and_tile_clipping(sec, context="home_view 3-items 1260x830")

        sec.set_recommendations(items)
        for _ in range(3):
            app.processEvents()
        _assert_zero_card_and_tile_clipping(sec, context="home_view 9-items 1260x830")

        # Dynamic transition desktop -> narrow 940x620 -> desktop 1260x830
        hv.resize(940, 620)
        for _ in range(4):
            app.processEvents()
        assert sec.grid_columns() == 2
        _assert_zero_card_and_tile_clipping(sec, context="home_view resized 1260->940")

        hv.resize(1260, 830)
        for _ in range(4):
            app.processEvents()
        assert sec.grid_columns() == 3
        _assert_zero_card_and_tile_clipping(sec, context="home_view resized 940->1260")
    finally:
        sec.shutdown()
        hv.shutdown()
        hv.close()
        hv.deleteLater()
        qt_helpers.flush_deferred_deletes()
        app.processEvents()


def test_m18_live_cover_hydration_set_track_cover_pixmap_and_vinyl_placeholder(app: QApplication) -> None:
    """set_track_cover_pixmap hydrates tile artwork smoothly and replaces minimalist vinyl placeholder."""
    # Verify _TrackCoverThumb paints minimalist vinyl emblem without drawText single-char boxes
    src = MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(src)
    thumb_cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "_TrackCoverThumb"
    )
    for sub in ast.walk(thumb_cls):
        if isinstance(sub, ast.Attribute) and sub.attr == "drawText":
            raise AssertionError("_TrackCoverThumb must use minimalist vinyl placeholder, not drawText monograms")

    items = _sample_dict_items(11)
    sec = _make_section(app, width=1260, height=830, items=items)
    try:
        tile0 = sec.visible_tiles()[0]
        assert tile0.cover.has_pixmap() is False
        before_img = tile0.cover.grab().toImage()

        # Minimalist vinyl placeholder should render multi-tone graphic pixels (not a flat solid box)
        unique_colors = {
            before_img.pixel(x, y)
            for x in range(4, before_img.width() - 4, 4)
            for y in range(4, before_img.height() - 4, 4)
        }
        assert len(unique_colors) >= 6

        # Hydrate live HD cover via locked contract set_track_cover_pixmap(track_id, pixmap)
        sec.set_track_cover_pixmap("t01", _make_cover_pixmap(1))
        sec.set_track_cover_pixmap("t10", _make_cover_pixmap(10))
        app.processEvents()
        assert tile0.cover.has_pixmap() is True
        after_img = tile0.cover.grab().toImage()
        assert after_img != before_img

        # Dislike tile 1 -> reserve track 't10' swaps in with pre-hydrated HD cover intact
        sec.visible_tiles()[1].dislike_btn.click()
        app.processEvents()
        assert sec.visible_tiles()[1].track_id() == "t10"
        assert sec.visible_tiles()[1].cover.has_pixmap() is True

        # Passing None or null QPixmap gracefully reverts to minimalist vinyl placeholder
        sec.set_track_cover_pixmap("t01", QPixmap())
        app.processEvents()
        assert tile0.cover.has_pixmap() is False
    finally:
        _cleanup_section(app, sec)


@pytest.mark.parametrize("theme_name", STUDIO_THEMES)
def test_m18_four_theme_offscreen_render_all_studio_themes(
    app: QApplication,
    theme_name: str,
    tmp_path: Path,
) -> None:
    """All 4 Studio themes render crisp non-blank offscreen frames with vinyl placeholders + hydrated covers."""
    items = _sample_dict_items(12)
    sec = _make_section(app, width=1260, height=580, theme=theme_name, items=items)
    try:
        sec.apply_theme(theme_name)
        for idx, it in enumerate(items[:5]):
            sec.set_track_cover_pixmap(it["track_id"], _make_cover_pixmap(idx + 1))
        app.processEvents()
        _assert_zero_card_and_tile_clipping(sec, context=f"theme {theme_name}")

        out_png = tmp_path / f"foryou_4theme_{theme_name}.png"
        pm = sec.grab()
        assert not pm.isNull()
        assert pm.save(str(out_png), "PNG")
        img = QImage(str(out_png))
        assert img.width() >= 1200 and img.height() >= 400

        samples = [
            0.2126 * img.pixelColor(gx, gy).red()
            + 0.7152 * img.pixelColor(gx, gy).green()
            + 0.0722 * img.pixelColor(gx, gy).blue()
            for gx in range(8, img.width(), 40)
            for gy in range(8, img.height(), 40)
        ]
        avg_luma = sum(samples) / max(1, len(samples))
        if theme_name in ("obsidian", "midnight"):
            assert avg_luma < 80.0, f"{theme_name} unexpectedly bright: {avg_luma:.1f}"
        else:
            assert avg_luma > 185.0, f"{theme_name} unexpectedly dark: {avg_luma:.1f}"
    finally:
        studio_theme.apply("obsidian", app=app)
        _cleanup_section(app, sec)
