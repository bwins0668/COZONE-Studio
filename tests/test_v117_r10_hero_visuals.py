"""v1.1.7 R10 tests: QQ-Music grade hero carousel visuals, zero duplicate-text covers & 4-theme glass."""
from __future__ import annotations

import ast
from pathlib import Path
import re

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtGui import QColor, QImage, QLinearGradient, QPainter, QPixmap
from PySide6.QtWidgets import QApplication, QFrame, QHBoxLayout, QVBoxLayout, QWidget

from cozone.gui.studio.music_hero_carousel import (
    HeroBannerItem,
    MusicHeroCarousel,
    _seed_digest,
    compute_ambient_palette,
    extract_average_color,
    render_textfree_hero_artwork,
)
from cozone.gui.studio.theme import (
    ACCENT_LABELS,
    DARK_THEMES,
    STUDIO_THEMES,
    relative_luminance,
    studio_theme,
    wcag_contrast_ratio,
)
from tests import qt_helpers

REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO_ROOT / "cozone" / "gui" / "studio" / "music_hero_carousel.py"
HEX_LITERAL_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")
FORBIDDEN_MODEL_RE = re.compile(r"HD\s*490|490\s*PRO|TA-22|xDuoo", re.IGNORECASE)


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def _flush(qapp: QApplication, ticks: int = 4) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    for _ in range(ticks):
        qapp.processEvents()


def _motif_seed_ids() -> dict[int, str]:
    found: dict[int, str] = {}
    for idx in range(120):
        bid = f"hero_motif_probe_{idx}"
        motif = _seed_digest(bid)[0] % 3
        if motif not in found:
            found[motif] = bid
        if len(found) == 3:
            break
    assert len(found) == 3
    return found


def _image_bytes(img: QImage) -> bytes:
    rgba = img.convertToFormat(QImage.Format_RGBA8888)
    raw = rgba.constBits()
    return bytes(raw[: rgba.sizeInBytes()])


def _distinct_rgb_count(img: QImage, *, step: int = 3) -> int:
    rgba = img.convertToFormat(QImage.Format_RGBA8888)
    seen: set[tuple[int, int, int]] = set()
    for y in range(0, rgba.height(), step):
        for x in range(0, rgba.width(), step):
            c = rgba.pixelColor(x, y)
            seen.add((c.red() // 4, c.green() // 4, c.blue() // 4))
    return len(seen)


def _make_solid_pixmap(rgb: tuple[int, int, int], size: int = 240) -> QPixmap:
    pm = QPixmap(size, size)
    pm.fill(QColor(*rgb))
    return pm


def _make_framed_cover_pixmap(
    bg_rgb: tuple[int, int, int],
    subject_rgb: tuple[int, int, int],
    size: int = 240,
) -> QPixmap:
    """Create a realistic cover with dark outer framing and a vivid central album subject."""
    pm = QPixmap(size, size)
    pm.fill(QColor(*bg_rgb))
    p = QPainter(pm)
    margin = int(size * 0.22)
    p.fillRect(margin, margin, size - 2 * margin, size - 2 * margin, QColor(*subject_rgb))
    p.end()
    return pm


def _make_quad_mosaic_pixmap(
    quadrants: list[tuple[tuple[int, int, int], tuple[int, int, int]]],
    size: int = 320,
) -> QPixmap:
    pm = QPixmap(size, size)
    pm.fill(Qt.black)
    half = (size - 2) // 2
    p = QPainter(pm)
    for idx, (c1, c2) in enumerate(quadrants[:4]):
        x = (idx % 2) * (half + 2)
        y = (idx // 2) * (half + 2)
        grad = QLinearGradient(x, y, x + half, y + half)
        grad.setColorAt(0.0, QColor(*c1))
        grad.setColorAt(1.0, QColor(*c2))
        p.fillRect(x, y, half, half, grad)
    p.end()
    return pm


# ---------------------------------------------------------------------------
# 1. Zero duplicate-text fallback cover rendering (AST + runtime pixel proofs)
# ---------------------------------------------------------------------------
def test_cover_painting_functions_never_invoke_draw_text():
    source = MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source)
    cover_scopes = {
        "_paint_textfree_acoustic_cover",
        "render_textfree_hero_artwork",
        "_draw_cover_art",
        "_HeroCoverSleeve",
    }
    found_scopes: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name in cover_scopes:
            found_scopes.add(node.name)
            for sub in ast.walk(node):
                if isinstance(sub, ast.Attribute) and sub.attr in {"drawText", "drawStaticText"}:
                    pytest.fail(f"Forbidden text rendering {sub.attr!r} inside {node.name}")
                if isinstance(sub, ast.Name) and sub.id in {"QStaticText", "QTextDocument"}:
                    pytest.fail(f"Forbidden text helper {sub.id!r} inside {node.name}")
    assert found_scopes == cover_scopes


def test_fallback_cover_is_strictly_text_free_and_title_invariant(app):
    """Changing banner title & subtitle must NOT change a single pixel inside the fallback cover."""
    studio_theme.apply("obsidian", app=app, accent="cobalt", reduced_motion=True)
    carousel = MusicHeroCarousel()
    try:
        carousel.setGeometry(200, 180, 940, 260)
        carousel.show()

        for motif_id, seed_id in _motif_seed_ids().items():
            b_long = HeroBannerItem(
                banner_id=seed_id,
                title="私人 HiFi 雷达 FM · 二十四位母带无损电台",
                subtitle="基于本地听歌口味与无损偏好的持续电台，绝不在封面内重复渲染这段文案",
                badge_text="HiFi 雷达 · 无损优先",
            )
            b_alt = HeroBannerItem(
                banner_id=seed_id,
                title="",
                subtitle="",
                badge_text="",
            )
            carousel.set_banners([b_long])
            _flush(app)
            assert carousel.has_banner_pixmap(seed_id) is False
            assert carousel._center_card.cover_widget.has_real_pixmap() is False
            img_long = carousel._center_card.cover_widget.grab().toImage()

            carousel.set_banners([b_alt])
            _flush(app)
            img_alt = carousel._center_card.cover_widget.grab().toImage()

            assert _image_bytes(img_long) == _image_bytes(img_alt), (
                f"Motif {motif_id} cover pixels changed when title/subtitle changed (text leaked into cover!)"
            )
            # Verify rich multi-tonal painterly artwork was actually rendered (not an empty solid box)
            assert _distinct_rgb_count(img_long) >= 30, f"Motif {motif_id} fallback art looks flat/blank"
    finally:
        carousel.shutdown()
        carousel.close()
        carousel.deleteLater()
        _flush(app)


def test_distinct_banners_render_distinct_textfree_artwork_and_clear_reverts(app):
    studio_theme.apply("midnight", app=app, accent="cobalt", reduced_motion=True)
    seeds = _motif_seed_ids()
    carousel = MusicHeroCarousel()
    try:
        items = [
            HeroBannerItem(seeds[0], "专题甲", "无损电台推荐", "Hi-Res"),
            HeroBannerItem(seeds[1], "专题乙", "参考校验音轨", "24bit/192kHz"),
            HeroBannerItem(seeds[2], "专题丙", "臻品母带直达", "DSD64"),
        ]
        carousel.set_banners(items)
        carousel.setGeometry(200, 180, 940, 260)
        carousel.show()
        _flush(app)

        captures: list[bytes] = []
        for idx in range(3):
            carousel.go_to(idx)
            _flush(app)
            captures.append(_image_bytes(carousel._center_card.cover_widget.grab().toImage()))
        assert len(set(captures)) == 3, "Three distinct banners must produce distinct acoustic artwork"

        # Attaching a real cover pixmap replaces fallback art; clearing reverts cleanly back
        carousel.go_to(0)
        _flush(app)
        fallback_bytes = captures[0]
        live_pm = _make_solid_pixmap((215, 64, 96))
        carousel.set_banner_pixmap(seeds[0], live_pm)
        _flush(app)
        assert carousel.has_banner_pixmap(seeds[0]) is True
        assert carousel._center_card.cover_widget.has_real_pixmap() is True
        live_bytes = _image_bytes(carousel._center_card.cover_widget.grab().toImage())
        assert live_bytes != fallback_bytes

        carousel.clear_banner_pixmap(seeds[0])
        _flush(app)
        assert carousel.has_banner_pixmap(seeds[0]) is False
        assert carousel._center_card.cover_widget.has_real_pixmap() is False
        reverted_bytes = _image_bytes(carousel._center_card.cover_widget.grab().toImage())
        assert reverted_bytes == fallback_bytes
    finally:
        carousel.shutdown()
        carousel.close()
        carousel.deleteLater()
        _flush(app)


@pytest.mark.parametrize("theme_name", STUDIO_THEMES)
def test_render_textfree_hero_artwork_helper_across_all_4_themes(app, theme_name: str):
    studio_theme.apply(theme_name, app=app, accent="cobalt", reduced_motion=True)
    for seed_id in _motif_seed_ids().values():
        pm = render_textfree_hero_artwork(240, seed_key=seed_id, theme_key=theme_name)
        assert not pm.isNull()
        assert pm.width() == 240 and pm.height() == 240
        assert _distinct_rgb_count(pm.toImage()) >= 25


# ---------------------------------------------------------------------------
# 2. Cover-adaptive dominant accent extraction & WCAG >= 4.5:1 across 4 themes
# ---------------------------------------------------------------------------
def test_dominant_extraction_handles_dark_bordered_covers_and_quad_mosaics(app):
    # Dark studio border + vivid crimson album center -> keeps crimson hue (not dark gray)
    framed = _make_framed_cover_pixmap((12, 14, 18), (218, 42, 84))
    dom_framed = extract_average_color(framed)
    assert dom_framed.red() >= 180
    assert dom_framed.red() - dom_framed.green() >= 100

    # 2x2 complementary mosaic -> extracts a crisp chromatic dominant accent instead of neutral gray
    mosaic = _make_quad_mosaic_pixmap([
        ((24, 92, 206), (18, 56, 142)),
        ((212, 132, 34), (156, 86, 22)),
        ((28, 152, 118), (18, 92, 74)),
        ((188, 44, 96), (118, 26, 62)),
    ])
    dom_mosaic = extract_average_color(mosaic)
    chroma = (max(dom_mosaic.red(), dom_mosaic.green(), dom_mosaic.blue()) - min(dom_mosaic.red(), dom_mosaic.green(), dom_mosaic.blue()))
    assert chroma >= 60, f"Quad mosaic extraction washed out to near-gray: {dom_mosaic.getRgb()}"


def test_set_banner_pixmap_adapts_ambient_backdrop_to_real_cover_art(app):
    studio_theme.apply("obsidian", app=app, accent="cobalt", reduced_motion=True)
    carousel = MusicHeroCarousel()
    try:
        carousel.set_banners([HeroBannerItem("live_1", "原盘精选", "实时自适应背景色调测试", "FLAC")])
        carousel.set_banner_pixmap("live_1", _make_solid_pixmap((216, 46, 78)))
        pal_red = carousel.ambient_palette_for(0)

        carousel.set_banner_pixmap("live_1", _make_solid_pixmap((34, 138, 218)))
        pal_blue = carousel.ambient_palette_for(0)

        assert pal_red["stop_left"].red() > pal_red["stop_left"].blue()
        assert pal_blue["stop_left"].blue() > pal_blue["stop_left"].red()
        assert pal_red["tint"] != pal_blue["tint"]
    finally:
        carousel.shutdown()
        carousel.close()
        carousel.deleteLater()
        _flush(app)


@pytest.mark.parametrize("theme_name", STUDIO_THEMES)
def test_four_theme_wcag_contrast_on_title_subtitle_badge_and_ctas(app, theme_name: str):
    is_dark = theme_name in DARK_THEMES
    extreme_covers = [
        QColor(255, 255, 255),
        QColor(0, 0, 0),
        QColor(255, 238, 0),
        QColor(0, 232, 255),
        QColor(245, 24, 112),
        QColor(34, 92, 198),
        QColor(196, 118, 34),
        QColor(124, 124, 124),
    ]
    for accent_key in ACCENT_LABELS:
        for raw_col in extreme_covers:
            pal = compute_ambient_palette(raw_col, theme_key=theme_name, accent_key=accent_key)
            # Dark themes maintain dark rich glass; light themes maintain bright frosted tint
            lum = relative_luminance(pal["stop_left"])
            if is_dark:
                assert lum < 0.14, f"Dark theme {theme_name} stop_left too bright ({lum:.3f})"
            else:
                assert lum > 0.62, f"Light theme {theme_name} stop_left too dark ({lum:.3f})"

            bgs = (pal["stop_left"], pal["stop_mid"], pal["stop_right"], pal["worst_glow_bg"])
            for bg in bgs:
                assert wcag_contrast_ratio(pal["title_fg"], bg) >= 4.5
                assert wcag_contrast_ratio(pal["subtitle_fg"], bg) >= 4.5
                assert wcag_contrast_ratio(pal["counter_fg"], bg) >= 4.5

            assert wcag_contrast_ratio(pal["badge_fg"], pal["badge_bg"]) >= 4.5

            for btn_bg in (pal["cta_primary_bg"], pal["cta_primary_hover"], pal["cta_primary_pressed"]):
                assert wcag_contrast_ratio(pal["cta_primary_fg"], btn_bg) >= 4.5
            for btn_bg in (pal["cta_secondary_bg"], pal["cta_secondary_hover"], pal["cta_secondary_pressed"]):
                assert wcag_contrast_ratio(pal["cta_secondary_fg"], btn_bg) >= 4.5


# ---------------------------------------------------------------------------
# 3. Four-theme live switching (both fallback & real mosaic modes)
# ---------------------------------------------------------------------------
def test_four_theme_live_switching_fallback_and_mosaic(app):
    seeds = _motif_seed_ids()
    mosaic = _make_quad_mosaic_pixmap([
        ((28, 88, 184), (16, 46, 108)),
        ((202, 126, 36), (124, 64, 18)),
        ((32, 138, 112), (16, 76, 62)),
        ((172, 46, 86), (92, 24, 52)),
    ])
    carousel = MusicHeroCarousel()
    try:
        carousel.set_banners([
            HeroBannerItem(seeds[0], "私人 HiFi 雷达 FM", "基于本地听歌偏好的无损电台", "HiFi 雷达"),
            HeroBannerItem("live_mosaic", "华语无损精选聚合", "多源聚合热门金曲与无损歌单", "FLAC 无损"),
            HeroBannerItem(seeds[2], "古典交响声场参考", "高动态大编制交响乐实况录音", "24bit / 96kHz"),
        ])
        carousel.set_banner_pixmap("live_mosaic", mosaic)
        carousel.setGeometry(200, 180, 940, 260)
        carousel.show()
        _flush(app)

        theme_lums: dict[str, float] = {}
        for theme_name in STUDIO_THEMES:
            studio_theme.apply(theme_name, app=app, accent="cobalt", reduced_motion=True)
            carousel.apply_theme(theme_name)
            for slide_idx in (0, 1):
                carousel.go_to(slide_idx)
                _flush(app)
                pal = carousel.ambient_palette_for(slide_idx)
                assert wcag_contrast_ratio(pal["title_fg"], pal["stop_left"]) >= 4.5
                assert wcag_contrast_ratio(pal["subtitle_fg"], pal["stop_mid"]) >= 4.5
                assert wcag_contrast_ratio(pal["badge_fg"], pal["badge_bg"]) >= 4.5
                assert wcag_contrast_ratio(pal["cta_primary_fg"], pal["cta_primary_bg"]) >= 4.5
                assert wcag_contrast_ratio(pal["cta_secondary_fg"], pal["cta_secondary_bg"]) >= 4.5
                grabbed = carousel.grab().toImage()
                assert not grabbed.isNull() and grabbed.width() > 0
            theme_lums[theme_name] = relative_luminance(carousel.ambient_palette_for(0)["stop_left"])

        assert theme_lums["obsidian"] < 0.14
        assert theme_lums["midnight"] < 0.14
        assert theme_lums["alabaster"] > 0.62
        assert theme_lums["paper"] > 0.62
    finally:
        carousel.shutdown()
        carousel.close()
        carousel.deleteLater()
        _flush(app)


# ---------------------------------------------------------------------------
# 4. 940x620 narrow window geometry (standalone & inside 940x620 shell w/ sidebar)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("sidebar_w", [0, 200])
def test_narrow_940x620_geometry_zero_clipping(app, sidebar_w: int):
    studio_theme.apply("obsidian", app=app, accent="cobalt", reduced_motion=True)
    shell = QWidget()
    root = QHBoxLayout(shell)
    root.setContentsMargins(0, 0, 0, 0)
    root.setSpacing(0)

    if sidebar_w > 0:
        rail = QFrame(shell)
        rail.setFixedWidth(sidebar_w)
        root.addWidget(rail)

    content = QWidget(shell)
    clay = QVBoxLayout(content)
    clay.setContentsMargins(12, 12, 12, 12)
    clay.setSpacing(10)

    carousel = MusicHeroCarousel(content)
    seeds = _motif_seed_ids()
    carousel.set_banners([
        HeroBannerItem(
            seeds[0],
            "私人 HiFi 雷达 FM · 高解析声场试音精选专题",
            "基于本地听歌口味与无损偏好的持续电台，越听越懂你的声场喜好与层次纵深",
            "24bit / 192kHz · 声场参考",
            cta_play_text="立即无损播放",
            cta_open_text="声学控制台",
        ),
        HeroBannerItem(seeds[1], "华语热歌与经典金曲", "多源聚合热门榜单与无损歌单", "热歌榜 · FLAC"),
        HeroBannerItem(seeds[2], "古典交响与室内乐", "高动态大编制交响与弦乐独奏", "古典 · Hi-Res"),
    ])
    clay.addWidget(carousel)
    clay.addStretch(1)
    root.addWidget(content, 1)

    try:
        shell.setGeometry(120, 80, 940, 620)
        shell.show()
        _flush(app)

        stage_rect = carousel._stage.rect()
        center = carousel._center_card
        assert center.isVisible()
        assert stage_rect.contains(center.geometry())
        assert carousel._left_peek.isVisible()
        assert carousel._right_peek.isVisible()

        card_bounds = center.rect()
        for child in (
            center.cover_widget,
            center.badge_label,
            center.index_label,
            center.title_label,
            center.subtitle_label,
            center.play_btn,
            center.open_btn,
        ):
            assert child.isVisible(), f"{child.objectName()} not visible at 940x620 (sidebar={sidebar_w})"
            g = child.geometry()
            assert g.width() > 0 and g.height() > 0
            assert g.left() >= card_bounds.left()
            assert g.top() >= card_bounds.top()
            assert g.right() <= card_bounds.right() + 1, (
                f"Right clip on {child.objectName()} at 940x620 (sidebar={sidebar_w}): {g} vs {card_bounds}"
            )
            assert g.bottom() <= card_bounds.bottom() + 1, (
                f"Bottom clip on {child.objectName()} at 940x620 (sidebar={sidebar_w}): {g} vs {card_bounds}"
            )

        assert not center.play_btn.geometry().intersects(center.open_btn.geometry())
        assert not center.cover_widget.geometry().intersects(center.title_label.geometry())
        assert stage_rect.contains(carousel._prev_btn.geometry())
        assert stage_rect.contains(carousel._next_btn.geometry())
        assert carousel._prev_btn.geometry().right() < center.geometry().left()
        assert carousel._next_btn.geometry().left() > center.geometry().right()
    finally:
        carousel.shutdown()
        shell.close()
        shell.deleteLater()
        _flush(app)


# ---------------------------------------------------------------------------
# 5. Zero model strings, zero #hex literals, and tooltip <= 20 chars
# ---------------------------------------------------------------------------
def test_zero_model_strings_zero_hex_and_short_tooltips(app):
    source = MODULE_PATH.read_text(encoding="utf-8")
    assert not FORBIDDEN_MODEL_RE.search(source), "Forbidden headphone/DAC model string found in music_hero_carousel.py"
    assert not HEX_LITERAL_RE.search(source), "Forbidden #hex color literal found in music_hero_carousel.py"

    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "setStyleSheet":
            segment = ast.get_source_segment(source, node) or ""
            assert not HEX_LITERAL_RE.search(segment), f"Hardcoded #hex in setStyleSheet: {segment}"

    studio_theme.apply("obsidian", app=app, accent="cobalt", reduced_motion=True)
    carousel = MusicHeroCarousel()
    try:
        carousel.set_banners([
            HeroBannerItem("t1", "专题一", "副标题一", "Hi-Res"),
            HeroBannerItem("t2", "专题二", "副标题二", "FLAC"),
        ])
        _flush(app)
        for widget in [carousel, *carousel.findChildren(QWidget)]:
            tip = str(widget.toolTip() or "").strip()
            if tip:
                assert len(re.sub(r"\s+", "", tip)) <= 20, f"Tooltip exceeds 20 chars: {tip!r}"
    finally:
        carousel.shutdown()
        carousel.close()
        carousel.deleteLater()
        _flush(app)
