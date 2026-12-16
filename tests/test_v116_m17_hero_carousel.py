"""v1.1.6 M17 tests: QQ Music-style 3D peek cover hero banner carousel."""
from __future__ import annotations

import ast
from pathlib import Path
import re

import pytest
from PySide6.QtCore import QCoreApplication, QEasingCurve, QEvent, QPoint, QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QCursor, QEnterEvent, QFont, QImage, QLinearGradient, QPainter, QPixmap, QRadialGradient
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFrame, QLabel, QPushButton, QVBoxLayout, QWidget

from cozone.gui.studio.music_hero_carousel import (
    AUTO_ROTATE_INTERVAL_MS,
    PEEK_HEIGHT_RATIO,
    HeroBannerItem,
    MusicHeroCarousel,
    compute_ambient_palette,
    extract_average_color,
)
from cozone.gui.studio.theme import (
    STUDIO_THEMES,
    resolved_tokens,
    studio_theme,
    wcag_contrast_ratio,
)
from tests import qt_helpers

REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO_ROOT / "cozone" / "gui" / "studio" / "music_hero_carousel.py"
HEX_LITERAL_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def _flush(qapp: QApplication, ticks: int = 4) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    for _ in range(ticks):
        qapp.processEvents()


def _make_cover_pixmap(
    c1: tuple[int, int, int],
    c2: tuple[int, int, int],
    c3: tuple[int, int, int],
    *,
    label: str = "",
    size: int = 320,
) -> QPixmap:
    """Synthesize a crisp album cover QPixmap with rich layered art for testing & screenshots."""
    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, True)

    grad = QLinearGradient(0, 0, size, size)
    grad.setColorAt(0.0, QColor(*c1))
    grad.setColorAt(0.55, QColor(*c2))
    grad.setColorAt(1.0, QColor(*c3))
    p.fillRect(0, 0, size, size, grad)

    rg = QRadialGradient(QPointF(size * 0.72, size * 0.28), size * 0.56)
    glow = QColor(min(255, c1[0] + 65), min(255, c1[1] + 65), min(255, c1[2] + 65), 140)
    glow_end = QColor(glow.red(), glow.green(), glow.blue(), 0)
    rg.setColorAt(0.0, glow)
    rg.setColorAt(1.0, glow_end)
    p.setPen(Qt.NoPen)
    p.setBrush(rg)
    p.drawRect(0, 0, size, size)

    # Geometric vinyl / soundwave artwork motif
    p.setPen(Qt.NoPen)
    p.setBrush(QColor(255, 255, 255, 28))
    p.drawEllipse(QPointF(size * 0.5, size * 0.46), size * 0.29, size * 0.29)
    p.setBrush(QColor(0, 0, 0, 48))
    p.drawEllipse(QPointF(size * 0.5, size * 0.46), size * 0.14, size * 0.14)
    p.setBrush(QColor(255, 255, 255, 210))
    p.drawEllipse(QPointF(size * 0.5, size * 0.46), size * 0.04, size * 0.04)

    if label:
        f = QFont()
        f.setPointSizeF(size * 0.055)
        f.setWeight(QFont.Weight.Bold)
        p.setFont(f)
        p.setPen(QColor(255, 255, 255, 232))
        p.drawText(QRectF(18, size - 54, size - 36, 36), Qt.AlignLeft | Qt.AlignVCenter, label)
    p.end()
    return pm


def _sample_six_banners() -> tuple[list[HeroBannerItem], dict[str, QPixmap]]:
    specs = [
        (
            "b1",
            "周杰伦 · 午夜原声母带精选",
            "24bit / 96kHz 无损重制收录 18 首经典夜色曲目，还原录音室现场层次与人声质感。",
            "Hi-Res 24bit/96kHz",
            (28, 72, 138),
            (62, 42, 118),
            (18, 28, 58),
            "MIDNIGHT",
        ),
        (
            "b2",
            "坂本龙一 · 琥珀钢琴独奏辑",
            "东京弦乐厅现场实录，温暖木质琴箱泛音与细腻踏板空气感完整保留。",
            "Master 原盘",
            (168, 102, 34),
            (122, 62, 24),
            (54, 30, 18),
            "SOLO PIANO",
        ),
        (
            "b3",
            "独立爵士 · 霓虹雨夜蓝调",
            "萨克斯风、低音提琴与爵士鼓三件套模拟磁带直刻，呈现深夜酒馆松弛律动。",
            "FLAC 无损",
            (152, 38, 72),
            (92, 24, 62),
            (36, 16, 42),
            "BLUE NOTE",
        ),
        (
            "b4",
            "北欧民谣 · 松林雾气声景",
            "原声木吉他与大提琴轻缓交织，适合专注阅读与午后静谧聆听。",
            "Hi-Res 24bit",
            (26, 112, 86),
            (20, 76, 68),
            (14, 40, 42),
            "NORDIC FOLK",
        ),
        (
            "b5",
            "合成器浪潮 · 城市天际线",
            "模拟合成器低频脉冲与立体声宽场混音，夜跑与驾驶专属节奏歌单。",
            "SQ 无损",
            (46, 98, 152),
            (88, 52, 146),
            (24, 24, 52),
            "SYNTHWAVE",
        ),
        (
            "b6",
            "古典交响 · 维也纳黄金季",
            "高动态范围交响乐团全编制实况录音，展现弦乐群与铜管乐组磅礴空间感。",
            "DSD64",
            (126, 92, 46),
            (78, 58, 38),
            (34, 26, 22),
            "SYMPHONY",
        ),
    ]
    items: list[HeroBannerItem] = []
    pixmaps: dict[str, QPixmap] = {}
    for bid, title, subtitle, badge, c1, c2, c3, art_lbl in specs:
        items.append(
            HeroBannerItem(
                banner_id=bid,
                title=title,
                subtitle=subtitle,
                badge_text=badge,
                payload={"id": bid, "title": title},
            )
        )
        pixmaps[bid] = _make_cover_pixmap(c1, c2, c3, label=art_lbl)
    return items, pixmaps


def _build_carousel(
    qapp: QApplication,
    *,
    theme: str = "obsidian",
    width: int = 1080,
    reduced_motion: bool = False,
    show: bool = True,
) -> MusicHeroCarousel:
    studio_theme.apply(theme, app=qapp, accent="cobalt", reduced_motion=reduced_motion)
    QCursor.setPos(0, 0)
    carousel = MusicHeroCarousel()
    items, pixmaps = _sample_six_banners()
    carousel.set_banners(items)
    for bid, pm in pixmaps.items():
        carousel.set_banner_pixmap(bid, pm)
    carousel.setGeometry(420, 320, width, 260)
    if show:
        carousel.show()
    _flush(qapp)
    return carousel


# ---------------------------------------------------------------------------
# 1. Six-banner rotation, wrapping & signals
# ---------------------------------------------------------------------------
def test_six_banner_rotation_and_wraparound(app):
    carousel = _build_carousel(app, reduced_motion=True)
    try:
        assert carousel.current_index() == 0
        seen: list[int] = []
        carousel.current_changed.connect(seen.append)

        for expected in (1, 2, 3, 4, 5, 0):
            carousel.go_next()
            assert carousel.current_index() == expected

        assert seen == [1, 2, 3, 4, 5, 0]

        carousel.go_prev()
        assert carousel.current_index() == 5
        assert seen[-1] == 5
    finally:
        carousel.shutdown()
        carousel.close()
        carousel.deleteLater()
        _flush(app)


def test_prev_next_button_clicks_navigate(app):
    carousel = _build_carousel(app, reduced_motion=True)
    try:
        QTest.mouseClick(carousel._next_btn, Qt.LeftButton)
        _flush(app)
        assert carousel.current_index() == 1

        QTest.mouseClick(carousel._prev_btn, Qt.LeftButton)
        _flush(app)
        assert carousel.current_index() == 0

        QTest.mouseClick(carousel._prev_btn, Qt.LeftButton)
        _flush(app)
        assert carousel.current_index() == 5
    finally:
        carousel.shutdown()
        carousel.close()
        carousel.deleteLater()
        _flush(app)


def test_pill_dot_navigation_and_elongation(app):
    carousel = _build_carousel(app, reduced_motion=True)
    try:
        assert len(carousel._dot_buttons) == 6
        assert carousel._dot_buttons[0].width() > carousel._dot_buttons[1].width()

        QTest.mouseClick(carousel._dot_buttons[3], Qt.LeftButton)
        _flush(app)
        assert carousel.current_index() == 3
        assert carousel._dot_buttons[3].is_active is True
        assert carousel._dot_buttons[0].is_active is False
        assert carousel._dot_buttons[3].width() > carousel._dot_buttons[0].width()
    finally:
        carousel.shutdown()
        carousel.close()
        carousel.deleteLater()
        _flush(app)


def test_peek_cards_ratio_and_click_navigation(app):
    carousel = _build_carousel(app, width=1080, reduced_motion=True)
    try:
        assert carousel._left_peek.isVisible()
        assert carousel._right_peek.isVisible()

        center_h = carousel._center_card.height()
        left_h = carousel._left_peek.height()
        right_h = carousel._right_peek.height()
        assert abs((left_h / center_h) - PEEK_HEIGHT_RATIO) <= 0.02
        assert abs((right_h / center_h) - PEEK_HEIGHT_RATIO) <= 0.02

        # Clicking right peek advances to banner 1; clicking left peek returns to 0
        QTest.mouseClick(carousel._right_peek, Qt.LeftButton)
        _flush(app)
        assert carousel.current_index() == 1

        QTest.mouseClick(carousel._left_peek, Qt.LeftButton)
        _flush(app)
        assert carousel.current_index() == 0
    finally:
        carousel.shutdown()
        carousel.close()
        carousel.deleteLater()
        _flush(app)


def test_cta_buttons_emit_active_banner_payloads(app):
    carousel = _build_carousel(app, reduced_motion=True)
    try:
        played: list[object] = []
        opened: list[object] = []
        carousel.banner_play_requested.connect(played.append)
        carousel.banner_open_requested.connect(opened.append)

        carousel.go_to(2)
        QTest.mouseClick(carousel._center_card.play_btn, Qt.LeftButton)
        QTest.mouseClick(carousel._center_card.open_btn, Qt.LeftButton)
        _flush(app)

        assert len(played) == 1 and isinstance(played[0], HeroBannerItem)
        assert played[0].banner_id == "b3"
        assert played[0].payload == {"id": "b3", "title": played[0].title}
        assert len(opened) == 1 and isinstance(opened[0], HeroBannerItem)
        assert opened[0].banner_id == "b3"
    finally:
        carousel.shutdown()
        carousel.close()
        carousel.deleteLater()
        _flush(app)


# ---------------------------------------------------------------------------
# 2. Auto-rotation 5500ms, hover pause, hideEvent zero-CPU stop & shutdown
# ---------------------------------------------------------------------------
def test_auto_rotate_interval_and_tick_advances(app):
    carousel = _build_carousel(app, reduced_motion=True)
    try:
        assert carousel._rotate_timer.interval() == AUTO_ROTATE_INTERVAL_MS == 5500
        assert carousel.is_auto_rotating() is True

        carousel._on_auto_rotate_tick()
        assert carousel.current_index() == 1
    finally:
        carousel.shutdown()
        carousel.close()
        carousel.deleteLater()
        _flush(app)


def test_hover_pauses_and_leave_resumes_rotation(app):
    carousel = _build_carousel(app, reduced_motion=True)
    try:
        assert carousel.is_auto_rotating() is True

        enter_ev = QEnterEvent(QPointF(100, 100), QPointF(100, 100), QPointF(100, 100))
        QApplication.sendEvent(carousel, enter_ev)
        _flush(app)
        assert carousel.is_auto_rotating() is False

        # Tick while hovered must not advance
        carousel._on_auto_rotate_tick()
        assert carousel.current_index() == 0

        QApplication.sendEvent(carousel, QEvent(QEvent.Leave))
        _flush(app)
        assert carousel.is_auto_rotating() is True
    finally:
        carousel.shutdown()
        carousel.close()
        carousel.deleteLater()
        _flush(app)


def test_hide_event_stops_rotation_timer_and_animation(app):
    carousel = _build_carousel(app, reduced_motion=False)
    try:
        assert carousel.is_auto_rotating() is True
        carousel.go_next()
        assert carousel.is_animating() is True

        carousel.hide()
        _flush(app)
        assert carousel.is_auto_rotating() is False
        assert carousel.is_animating() is False
        assert carousel._transition_progress == pytest.approx(1.0)

        # Showing again restarts auto-rotation cleanly
        carousel.show()
        _flush(app)
        assert carousel.is_auto_rotating() is True
    finally:
        carousel.shutdown()
        carousel.close()
        carousel.deleteLater()
        _flush(app)


def test_shutdown_permanently_stops_timers_and_is_idempotent(app):
    carousel = _build_carousel(app, reduced_motion=False)
    try:
        carousel.go_next()
        carousel.shutdown()
        assert carousel.is_auto_rotating() is False
        assert carousel.is_animating() is False
        # Calling shutdown twice does not raise
        carousel.shutdown()
        # Reshowing after shutdown must NOT revive background timer
        carousel._sync_rotate_timer()
        assert carousel.is_auto_rotating() is False
    finally:
        carousel.close()
        carousel.deleteLater()
        _flush(app)


# ---------------------------------------------------------------------------
# 3. Smooth QVariantAnimation OutCubic vs Reduced Motion instant jump
# ---------------------------------------------------------------------------
def test_smooth_transition_uses_outcubic_qvariant_animation(app):
    carousel = _build_carousel(app, reduced_motion=False)
    try:
        carousel.go_next()
        assert carousel.current_index() == 1
        assert carousel._slide_anim is not None
        assert carousel.is_animating() is True
        assert carousel._slide_anim.easingCurve().type() == QEasingCurve.OutCubic
        assert carousel._slide_anim.duration() > 0
    finally:
        carousel.shutdown()
        carousel.close()
        carousel.deleteLater()
        _flush(app)


def test_reduced_motion_jumps_instantly_without_animation(app):
    carousel = _build_carousel(app, reduced_motion=True)
    try:
        carousel.go_next()
        assert carousel.current_index() == 1
        assert carousel.is_animating() is False
        assert carousel._slide_anim is None
        assert carousel._transition_progress == pytest.approx(1.0)

        # Also test motion_feel='reduced' dynamically
        studio_theme.apply("obsidian", app=app, motion_feel="reduced")
        carousel.go_to(4)
        assert carousel.current_index() == 4
        assert carousel.is_animating() is False
        assert carousel._transition_progress == pytest.approx(1.0)
    finally:
        studio_theme.apply("obsidian", app=app, reduced_motion=False, motion_feel="fluid")
        carousel.shutdown()
        carousel.close()
        carousel.deleteLater()
        _flush(app)


# ---------------------------------------------------------------------------
# 4. Ambient color extraction & WCAG 2.1 >= 4.5:1 contrast across all 4 themes
# ---------------------------------------------------------------------------
def test_extract_average_color_from_qimage_and_qpixmap(app):
    img = QImage(32, 32, QImage.Format_RGBA8888)
    img.fill(QColor(220, 40, 80))
    c_img = extract_average_color(img)
    assert c_img.red() > 200 and c_img.green() < 60 and c_img.blue() < 100

    pm = QPixmap.fromImage(img)
    c_pm = extract_average_color(pm)
    assert abs(c_pm.red() - c_img.red()) <= 2

    # Null image falls back cleanly to accent_hint
    c_hint = extract_average_color(None, fallback_hint="rgb(30, 120, 210)")
    assert c_hint.isValid()


@pytest.mark.parametrize("theme_name", STUDIO_THEMES)
def test_ambient_backdrop_preserves_wcag_contrast_across_all_4_themes_and_extreme_covers(app, theme_name: str):
    studio_theme.apply(theme_name, app=app, accent="cobalt", reduced_motion=True)
    extreme_covers = [
        QColor(255, 255, 255),  # pure white cover
        QColor(0, 0, 0),        # pure black cover
        QColor(255, 255, 0),    # neon yellow cover
        QColor(0, 255, 255),    # neon cyan cover
        QColor(255, 0, 128),    # hot magenta cover
        QColor(128, 128, 128),  # mid-gray cover
        QColor(34, 88, 168),    # deep blue cover
        QColor(186, 112, 38),   # warm amber cover
    ]
    for raw in extreme_covers:
        img = QImage(24, 24, QImage.Format_RGBA8888)
        img.fill(raw)
        avg = extract_average_color(img)
        pal = compute_ambient_palette(avg, theme_key=theme_name, accent_key="cobalt")
        bgs = (pal["stop_left"], pal["stop_mid"], pal["stop_right"], pal["worst_glow_bg"])
        for bg in bgs:
            assert wcag_contrast_ratio(pal["title_fg"], bg) >= 4.5, (
                f"title contrast failed for {theme_name} with cover {raw.name()}"
            )
            assert wcag_contrast_ratio(pal["subtitle_fg"], bg) >= 4.5, (
                f"subtitle contrast failed for {theme_name} with cover {raw.name()}"
            )
            assert wcag_contrast_ratio(pal["counter_fg"], bg) >= 4.5, (
                f"counter contrast failed for {theme_name} with cover {raw.name()}"
            )
        assert wcag_contrast_ratio(pal["badge_fg"], pal["badge_bg"]) >= 4.5, (
            f"badge contrast failed for {theme_name} with cover {raw.name()}"
        )


def test_apply_theme_switches_all_four_themes_cleanly(app):
    carousel = _build_carousel(app, theme="obsidian", reduced_motion=True)
    try:
        for th in STUDIO_THEMES:
            studio_theme.apply(th, app=app, accent="cobalt", reduced_motion=True)
            carousel.apply_theme(th)
            _flush(app)
            pal = carousel.ambient_palette_for(carousel.current_index())
            assert wcag_contrast_ratio(pal["title_fg"], pal["stop_left"]) >= 4.5
            assert wcag_contrast_ratio(pal["subtitle_fg"], pal["stop_mid"]) >= 4.5
            assert wcag_contrast_ratio(pal["badge_fg"], pal["badge_bg"]) >= 4.5
    finally:
        carousel.shutdown()
        carousel.close()
        carousel.deleteLater()
        _flush(app)


# ---------------------------------------------------------------------------
# 5. Narrow 840px responsiveness & zero clipping
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("width", [840, 940, 1200, 1440])
def test_responsive_widths_zero_clipping(app, width: int):
    carousel = _build_carousel(app, width=width, reduced_motion=True)
    try:
        stage_rect = carousel._stage.rect()
        center = carousel._center_card
        assert center.isVisible()
        assert stage_rect.contains(center.geometry())
        assert carousel._left_peek.isVisible()
        assert carousel._right_peek.isVisible()

        # Verify CTA buttons, cover artwork, title, and badge stay strictly within center card bounds
        card_bounds = center.rect()
        for child in (
            center.cover_widget,
            center.badge_label,
            center.title_label,
            center.subtitle_label,
            center.play_btn,
            center.open_btn,
        ):
            assert child.isVisible()
            g = child.geometry()
            assert g.width() > 0 and g.height() > 0
            assert g.left() >= card_bounds.left()
            assert g.top() >= card_bounds.top()
            assert g.right() <= card_bounds.right() + 1, f"Right clip on {child.objectName()} at {width}px"
            assert g.bottom() <= card_bounds.bottom() + 1, f"Bottom clip on {child.objectName()} at {width}px"

        # Primary and secondary CTAs must not overlap each other
        assert not center.play_btn.geometry().intersects(center.open_btn.geometry())
        # Floating prev/next arrows must remain inside stage and never overlap center cover art
        assert stage_rect.contains(carousel._prev_btn.geometry())
        assert stage_rect.contains(carousel._next_btn.geometry())
        assert carousel._prev_btn.geometry().right() < center.geometry().left()
        assert carousel._next_btn.geometry().left() > center.geometry().right()
    finally:
        carousel.shutdown()
        carousel.close()
        carousel.deleteLater()
        _flush(app)


# ---------------------------------------------------------------------------
# 6. Static & runtime guards: zero #hex in QSS, tooltip <= 20 chars, empty/single states
# ---------------------------------------------------------------------------
def test_source_has_zero_hex_literals_in_qss_and_module():
    source = MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "setStyleSheet":
            segment = ast.get_source_segment(source, node) or ""
            assert not HEX_LITERAL_RE.search(segment), f"Hardcoded #hex found in setStyleSheet: {segment}"
    assert not HEX_LITERAL_RE.search(source), "Hardcoded #hex color literal found in music_hero_carousel.py"


def test_all_tooltips_are_at_most_20_non_whitespace_chars(app):
    carousel = _build_carousel(app, reduced_motion=True)
    try:
        widgets = [carousel, *carousel.findChildren(QWidget)]
        tips_found = 0
        for w in widgets:
            tip = str(w.toolTip() or "").strip()
            if tip:
                tips_found += 1
                compact = re.sub(r"\s+", "", tip)
                assert len(compact) <= 20, f"Tooltip too long ({len(compact)}): {tip!r}"
        assert tips_found >= 6
    finally:
        carousel.shutdown()
        carousel.close()
        carousel.deleteLater()
        _flush(app)


def test_empty_and_single_banner_edge_cases_and_keyboard_navigation(app):
    carousel = _build_carousel(app, reduced_motion=True)
    try:
        # Keyboard Left/Right navigation
        QTest.keyClick(carousel, Qt.Key_Right)
        assert carousel.current_index() == 1
        QTest.keyClick(carousel, Qt.Key_Left)
        assert carousel.current_index() == 0

        # Single banner hides peek cards, arrows, and dots, and does not rotate
        carousel.set_banners([HeroBannerItem("solo", "单曲精选", "仅展示一张主视觉横幅", "Hi-Res")])
        _flush(app)
        assert carousel.current_index() == 0
        assert not carousel._left_peek.isVisible()
        assert not carousel._right_peek.isVisible()
        assert not carousel._prev_btn.isVisible()
        assert not carousel._next_btn.isVisible()
        assert carousel.is_auto_rotating() is False

        # Empty banners state disables CTAs cleanly
        carousel.set_banners([])
        _flush(app)
        assert carousel.current_index() == -1
        assert not carousel._center_card.play_btn.isEnabled()
        assert not carousel._center_card.open_btn.isEnabled()
        assert carousel.is_auto_rotating() is False
    finally:
        carousel.shutdown()
        carousel.close()
        carousel.deleteLater()
        _flush(app)
