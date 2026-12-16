"""COZONE v1.16 M21: Zero-clip high-DPI shelf card delegate, metrics, and responsive grid/strip tests."""
from __future__ import annotations

import ast
import os
from pathlib import Path
import re

import pytest
from PySide6.QtCore import QPoint, QPointF, QRect, QRectF, QSize, QStringListModel, Qt
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QFontMetricsF,
    QImage,
    QLinearGradient,
    QPainter,
    QPixmap,
    QRadialGradient,
    QStandardItem,
    QStandardItemModel,
)
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QListView,
    QStyle,
    QStyleOptionViewItem,
    QVBoxLayout,
    QWidget,
)

from cozone.core.free_music_hub import FreePlaylistCard
from cozone.gui.studio import music_shelf_cards as MSC
from cozone.gui.studio.theme import (
    STUDIO_THEMES,
    studio_font,
    studio_theme,
    wcag_contrast_ratio,
)
from tests import qt_helpers
from tests.test_v091_copy_guard import BRAND, HYPE, tooltip_violations

REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO_ROOT / "cozone" / "gui" / "studio" / "music_shelf_cards.py"

TRICKY_TITLES: tuple[str, ...] = (
    "QQ音乐热歌榜 · Hi-Res 母带",
    "日本 Oricon/J-Pop 榜",
    "高分影视原声 OST",
)


@pytest.fixture(scope="module")
def app(request) -> QApplication:
    qapp = qt_helpers.qapp(request)
    studio_theme.apply("obsidian", app=qapp)
    return qapp


def _make_font(pt: float, *, bold: bool = False) -> QFont:
    f = studio_font(100)
    f.setPointSizeF(float(pt))
    f.setWeight(QFont.Weight.DemiBold if bold else QFont.Weight.Normal)
    return f


def _alpha_composite(fg: QColor, bg: QColor) -> QColor:
    a = fg.alpha() / 255.0
    return QColor(
        int(round(fg.red() * a + bg.red() * (1.0 - a))),
        int(round(fg.green() * a + bg.green() * (1.0 - a))),
        int(round(fg.blue() * a + bg.blue() * (1.0 - a))),
        255,
    )


def _make_art_pixmap(
    size: int,
    c0: QColor,
    c1: QColor,
    accent: QColor,
    *,
    width: int | None = None,
    height: int | None = None,
) -> QPixmap:
    w = int(width or size)
    h = int(height or size)
    pix = QPixmap(w, h)
    pix.fill(c0)
    p = QPainter(pix)
    p.setRenderHint(QPainter.Antialiasing, True)
    g = QLinearGradient(0.0, 0.0, float(w), float(h))
    g.setColorAt(0.0, c0)
    g.setColorAt(1.0, c1)
    p.fillRect(0, 0, w, h, g)
    rg = QRadialGradient(QPointF(w * 0.65, h * 0.35), max(w, h) * 0.6)
    a0 = QColor(accent)
    a0.setAlpha(180)
    a1 = QColor(accent)
    a1.setAlpha(0)
    rg.setColorAt(0.0, a0)
    rg.setColorAt(1.0, a1)
    p.setPen(Qt.NoPen)
    p.setBrush(rg)
    p.drawEllipse(QPointF(w * 0.62, h * 0.38), min(w, h) * 0.42, min(w, h) * 0.42)
    # Subtle geometric vinyl ring accent
    ring = QColor(255, 255, 255, 55)
    p.setBrush(Qt.NoBrush)
    p.setPen(ring)
    p.drawEllipse(QPointF(w * 0.5, h * 0.52), min(w, h) * 0.28, min(w, h) * 0.28)
    p.drawEllipse(QPointF(w * 0.5, h * 0.52), min(w, h) * 0.14, min(w, h) * 0.14)
    p.end()
    return pix


def _sample_five_cards() -> list[FreePlaylistCard]:
    return [
        FreePlaylistCard(
            card_id="qq_hot_hires",
            source="qq",
            title="QQ音乐热歌榜 · Hi-Res 母带",
            subtitle="每日更新 · 24bit/96kHz 无损精选",
            category="hot",
            badge="官方热榜",
        ),
        FreePlaylistCard(
            card_id="jp_oricon_jpop",
            source="wy",
            title="日本 Oricon/J-Pop 榜",
            subtitle="周榜实时同步 · 东京流行与摇滚",
            category="chart",
            badge="Hi-Res 母带",
        ),
        FreePlaylistCard(
            card_id="ost_cinema_hi",
            source="cnhifi",
            title="高分影视原声 OST",
            subtitle="管弦乐现场配乐 · 高动态母带",
            category="ost",
            badge="免登录即播",
        ),
        FreePlaylistCard(
            card_id="classic_jazz_lp",
            source="kw",
            title="深夜爵士与人声试音 · Analog Tape",
            subtitle="人声近场监听 · 温暖木贝斯质感",
            category="jazz",
            badge="发烧试音",
        ),
        FreePlaylistCard(
            card_id="chamber_dsd_24",
            source="cnhires",
            title="欧洲室内乐与钢琴独奏 · 24bit/192kHz",
            subtitle="高解析古典录音 · 原盘直出",
            category="classical",
            badge="24bit 母带",
        ),
    ]


def _region_has_contrast_pixels(img: QImage, rect: QRect, bg_color: QColor, min_diff: int = 18) -> bool:
    clamped = rect.intersected(img.rect())
    if clamped.isEmpty():
        return False
    br, bg, bb = bg_color.red(), bg_color.green(), bg_color.blue()
    step_x = max(1, clamped.width() // 24)
    step_y = max(1, clamped.height() // 16)
    for y in range(clamped.top(), clamped.bottom() + 1, step_y):
        for x in range(clamped.left(), clamped.right() + 1, step_x):
            px = img.pixelColor(x, y)
            if abs(px.red() - br) + abs(px.green() - bg) + abs(px.blue() - bb) >= min_diff:
                return True
    return False


# ---------------------------------------------------------------------------
# 1. Pure font-metric geometry invariants across 10pt / 12pt / 15pt / 20pt DPI
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("pt", [10.0, 12.0, 15.0, 20.0])
def test_compute_card_metrics_zero_clip_invariants_across_dpi_fonts(app: QApplication, pt: float) -> None:
    tf = _make_font(pt, bold=True)
    sf = _make_font(max(8.5, pt * 0.86), bold=False)
    bf = _make_font(max(7.6, pt * 0.78), bold=True)

    m = MSC.compute_card_metrics(186, title_font=tf, sub_font=sf, badge_font=bf)
    fm_t = QFontMetrics(tf)
    fm_s = QFontMetrics(sf)
    fm_b = QFontMetrics(bf)

    assert m.cover_rect.width() == 186
    assert m.cover_rect.height() == 186
    assert m.card_w > m.cover_rect.width()
    assert m.badge_height >= max(24, fm_b.height() + 10)
    assert m.badge_pad_x == 10
    assert m.title_rect.height() >= 2 * fm_t.lineSpacing() + 6
    assert m.title_rect.height() >= 2 * fm_t.lineSpacing() + 4
    assert m.subtitle_rect.height() >= fm_s.lineSpacing() + 4
    assert m.subtitle_rect.bottom() <= m.card_h - 8
    assert m.subtitle_rect.y() + m.subtitle_rect.height() <= m.card_h - 8
    assert m.cover_rect.bottom() < m.title_rect.top()
    assert m.title_rect.bottom() < m.subtitle_rect.top()
    assert m.row_gap == 20
    assert m.col_gap == 16


def test_compute_card_metrics_monotonic_height_scaling(app: QApplication) -> None:
    heights = []
    title_heights = []
    badge_heights = []
    for pt in (10.0, 12.0, 15.0, 20.0):
        m = MSC.compute_card_metrics(186, title_font=_make_font(pt, bold=True))
        heights.append(m.card_h)
        title_heights.append(m.title_rect.height())
        badge_heights.append(m.badge_height)

    assert heights[0] < heights[1] < heights[2] < heights[3]
    assert title_heights[0] < title_heights[1] < title_heights[2] < title_heights[3]
    assert badge_heights[0] <= badge_heights[1] <= badge_heights[2] <= badge_heights[3]
    assert badge_heights[-1] > 24


def test_tricky_descender_and_cjk_titles_fit_within_two_lines(app: QApplication) -> None:
    for pt in (10.0, 12.0, 15.0, 20.0):
        tf = _make_font(pt, bold=True)
        m = MSC.compute_card_metrics(186, title_font=tf)
        fm = QFontMetrics(tf)
        fm_f = QFontMetricsF(tf)
        for text in TRICKY_TITLES:
            l1, l2 = MSC.layout_two_line_text(text, tf, float(m.title_rect.width()))
            assert l1, f"Empty line 1 for {text!r} at {pt}pt"
            assert "…" not in l1 and "..." not in l1, f"Line 1 prematurely elided: {l1!r}"
            assert fm_f.horizontalAdvance(l1) <= m.title_rect.width() + 2.0
            if l2:
                assert fm_f.horizontalAdvance(l2) <= m.title_rect.width() + 2.0
            total_text_h = (2 if l2 else 1) * fm.lineSpacing() + fm.descent()
            assert total_text_h <= m.title_rect.height(), (
                f"Text height {total_text_h} exceeds title_rect {m.title_rect.height()} at {pt}pt"
            )


def test_layout_two_line_text_elides_only_line_two_on_overflow(app: QApplication) -> None:
    tf = _make_font(12.0, bold=True)
    long_title = "QQ音乐热歌榜 · Hi-Res 母带无损精选合集 日本 Oricon/J-Pop 榜 高分影视原声 OST 典藏版"
    l1, l2 = MSC.layout_two_line_text(long_title, tf, 186.0)
    assert l1 and l2
    assert "…" not in l1
    assert l2.endswith("…") or l2.endswith("...")
    assert QFontMetricsF(tf).horizontalAdvance(l2) <= 188.0


# ---------------------------------------------------------------------------
# 2. Four-theme WCAG >= 4.5:1 contrast & delegate painting
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("theme_name", STUDIO_THEMES)
def test_card_surface_palette_wcag_contrast_all_four_themes(app: QApplication, theme_name: str) -> None:
    studio_theme.apply(theme_name, app=app)
    black_cover = QColor(0, 0, 0)
    white_cover = QColor(255, 255, 255)
    for hovered in (False, True):
        pal = MSC.card_surface_palette(theme_name, hovered=hovered, play_hovered=hovered)
        assert wcag_contrast_ratio(pal["title_fg"], pal["card_bg"]) >= 4.5
        assert wcag_contrast_ratio(pal["sub_fg"], pal["card_bg"]) >= 4.5
        assert wcag_contrast_ratio(pal["play_fg"], pal["play_bg"]) >= 4.5

        for cover_bg in (black_cover, white_cover):
            eff_badge_bg = _alpha_composite(pal["badge_bg"], cover_bg)
            eff_tag_bg = _alpha_composite(pal["tag_bg"], cover_bg)
            assert wcag_contrast_ratio(pal["badge_fg"], eff_badge_bg) >= 4.5
            assert wcag_contrast_ratio(pal["tag_fg"], eff_tag_bg) >= 4.5


@pytest.mark.parametrize("theme_name", STUDIO_THEMES)
def test_delegate_paints_cleanly_across_all_four_themes(app: QApplication, theme_name: str) -> None:
    studio_theme.apply(theme_name, app=app)
    delegate = MSC.MusicShelfCardDelegate(cover_side=186)
    card = _sample_five_cards()[0]
    m = delegate.metrics_for_font(app.font())

    for hovered, cover_color in ((False, QColor(250, 250, 250)), (True, QColor(12, 12, 18))):
        pix = QPixmap(186, 186)
        pix.fill(cover_color)
        delegate.set_card_pixmap(card.card_id, pix)

        img = QImage(m.card_w, m.card_h, QImage.Format_ARGB32)
        img.fill(QColor(studio_theme.token("bg")))
        painter = QPainter(img)
        delegate.paint_card(
            painter,
            QRect(0, 0, m.card_w, m.card_h),
            card,
            font=app.font(),
            hovered=hovered,
            play_hovered=hovered,
        )
        painter.end()

        pal = MSC.card_surface_palette(theme_name, hovered=hovered)
        assert _region_has_contrast_pixels(img, m.title_rect, pal["card_bg"])
        assert _region_has_contrast_pixels(img, m.subtitle_rect, pal["card_bg"])
        if hovered:
            play_r = delegate.play_hit_rect(QRect(0, 0, m.card_w, m.card_h), font=app.font()).toRect()
            assert _region_has_contrast_pixels(img, play_r, cover_color)


def test_delegate_high_dpi_15pt_and_20pt_bottom_breathing_margin_unblemished(app: QApplication) -> None:
    studio_theme.apply("obsidian", app=app)
    for pt in (15.0, 20.0):
        tf = _make_font(pt, bold=True)
        sf = _make_font(pt * 0.86, bold=False)
        bf = _make_font(pt * 0.78, bold=True)
        delegate = MSC.MusicShelfCardDelegate(
            cover_side=186,
            title_font=tf,
            sub_font=sf,
            badge_font=bf,
        )
        m = delegate.metrics_for_font(tf)
        card = {
            "card_id": f"dpi_{pt}",
            "title": "QQ音乐热歌榜 · Hi-Res 母带",
            "subtitle": "gjpqy 每日更新 · 24bit/96kHz 无损",
            "badge": "官方热榜",
            "tag": "Hi-Res",
        }
        img = QImage(m.card_w, m.card_h, QImage.Format_ARGB32)
        bg = QColor(studio_theme.token("bg"))
        img.fill(bg)
        p = QPainter(img)
        delegate.paint_card(p, QRect(0, 0, m.card_w, m.card_h), card, font=tf, hovered=False)
        p.end()

        pal = MSC.card_surface_palette("obsidian", hovered=False)
        card_bg = pal["card_bg"]
        # Bottom interior strip (3px above card border up to 8px above card bottom) must stay free of text bleed.
        safe_strip = QRect(m.subtitle_rect.left(), m.card_h - 8, m.subtitle_rect.width(), 5)
        assert not _region_has_contrast_pixels(img, safe_strip, card_bg, min_diff=35), (
            f"Subtitle pixels bled into bottom breathing margin at {pt}pt"
        )


def test_delegate_compatible_with_qlistview_roles_and_standalone_dicts(app: QApplication) -> None:
    studio_theme.apply("obsidian", app=app)
    delegate = MSC.MusicShelfCardDelegate(cover_side=160)

    # 1. QStandardItemModel with standalone dict in Qt.UserRole
    std_model = QStandardItemModel()
    it = QStandardItem()
    it.setData(
        {
            "card_id": "dict_1",
            "title": "日本 Oricon/J-Pop 榜",
            "subtitle": "独立字典卡片",
            "badge": "官方榜",
            "source": "wy",
        },
        Qt.UserRole,
    )
    std_model.appendRow(it)

    # 2. MusicCardListModel with FreePlaylistCard in Qt.UserRole + 1
    card_model = MSC.MusicCardListModel()
    card_model.set_cards([_sample_five_cards()[2]])

    # 3. Plain QStringListModel (Qt.DisplayRole only)
    str_model = QStringListModel(["高分影视原声 OST"])

    for model in (std_model, card_model, str_model):
        idx = model.index(0, 0)
        opt = QStyleOptionViewItem()
        opt.font = app.font()
        sz = delegate.sizeHint(opt, idx)
        opt.rect = QRect(0, 0, sz.width(), sz.height())
        opt.state = QStyle.State_Enabled
        img = QImage(sz.width(), sz.height(), QImage.Format_ARGB32)
        img.fill(QColor(studio_theme.token("bg")))
        p = QPainter(img)
        delegate.paint(p, opt, idx)
        p.end()
        assert _region_has_contrast_pixels(img, QRect(0, 0, sz.width(), sz.height()), QColor(studio_theme.token("bg")))


def test_delegate_play_hit_rect_inside_cover_and_disjoint_from_badge(app: QApplication) -> None:
    for pt in (10.0, 12.0, 15.0, 20.0):
        tf = _make_font(pt, bold=True)
        delegate = MSC.MusicShelfCardDelegate(cover_side=186, title_font=tf)
        m = delegate.metrics_for_font(tf)
        opt_rect = QRect(24, 36, m.card_w, m.card_h)
        play_r = delegate.play_hit_rect(opt_rect, font=tf)
        cover_r = QRectF(m.cover_rect).translated(24.0, 36.0)
        badge_r = QRectF(cover_r.left() + 8.0, cover_r.top() + 8.0, 110.0, float(m.badge_height))

        assert cover_r.contains(play_r), f"play_hit_rect escaped cover at {pt}pt"
        assert play_r.width() >= 36.0 and play_r.height() >= 36.0
        assert not play_r.intersects(badge_r), f"play_hit_rect overlaps badge at {pt}pt"


def test_delegate_non_square_pixmap_center_crops_without_error(app: QApplication) -> None:
    studio_theme.apply("alabaster", app=app)
    delegate = MSC.MusicShelfCardDelegate(cover_side=186)
    wide_pix = _make_art_pixmap(186, QColor(24, 36, 58), QColor(120, 80, 160), QColor(240, 210, 140), width=320, height=180)
    card = {"card_id": "wide_1", "title": "高分影视原声 OST", "subtitle": "16:9 封面居中裁切", "badge": "OST", "tag": "FLAC"}
    delegate.set_card_pixmap("wide_1", wide_pix)
    m = delegate.metrics_for_font(app.font())
    img = QImage(m.card_w, m.card_h, QImage.Format_ARGB32)
    img.fill(QColor(studio_theme.token("bg")))
    p = QPainter(img)
    delegate.paint_card(p, QRect(0, 0, m.card_w, m.card_h), card, font=app.font())
    p.end()
    assert _region_has_contrast_pixels(img, m.cover_rect, QColor(studio_theme.token("card")))


# ---------------------------------------------------------------------------
# 3. MusicCardGridSection: grid spacing, strip mode, click/hover-play, theme
# ---------------------------------------------------------------------------
def test_card_grid_section_grid_row_col_gaps_and_auto_height(app: QApplication) -> None:
    studio_theme.apply("obsidian", app=app)
    section = MSC.MusicCardGridSection(
        "官方榜单",
        "每日同步无损歌单",
        layout_mode="grid",
        cover_side=186,
    )
    try:
        cards = _sample_five_cards()
        section.set_cards(cards)
        m = section.current_metrics()

        # Width fitting 3 columns -> 2 rows
        w_3col = 3 * (m.card_w + m.col_gap) + 16
        section.resize(w_3col, 900)
        section.show()
        app.processEvents()

        r0 = section.view.visualRect(section.model.index(0, 0))
        r1 = section.view.visualRect(section.model.index(1, 0))
        r3 = section.view.visualRect(section.model.index(3, 0))
        assert r0.width() == m.card_w and r0.height() == m.card_h
        assert r1.left() - (r0.left() + r0.width()) == MSC.COL_GAP == 16
        assert r3.top() - (r0.top() + r0.height()) == MSC.ROW_GAP == 20
        two_row_h = section.view.height()
        assert two_row_h >= r3.top() + r3.height()

        # Widen to 5 columns -> 1 row -> auto-height shrinks cleanly
        w_5col = 5 * (m.card_w + m.col_gap) + 16
        section.resize(w_5col, 600)
        app.processEvents()
        r4 = section.view.visualRect(section.model.index(4, 0))
        assert r4.top() == r0.top()
        assert section.view.height() < two_row_h
        assert section.header_widget.height() <= 72, (
            f"Section header stretched vertically: {section.header_widget.height()}px"
        )
    finally:
        section.close()
        section.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_card_grid_section_horizontal_strip_single_row_and_scroll(app: QApplication) -> None:
    studio_theme.apply("obsidian", app=app)
    section = MSC.MusicCardGridSection(
        "横向推荐条",
        layout_mode="strip",
        cover_side=186,
    )
    try:
        cards = _sample_five_cards() + [
            FreePlaylistCard("extra_6", "qq", "民谣吉他精选", "木吉他原声", "folk", badge="编辑推荐")
        ]
        section.set_cards(cards)
        section.resize(640, 420)
        section.show()
        app.processEvents()

        assert not section.strip_prev_btn.isHidden()
        assert not section.strip_next_btn.isHidden()
        ys = [section.view.visualRect(section.model.index(i, 0)).top() for i in range(len(cards))]
        assert len(set(ys)) == 1, f"Strip cards wrapped onto multiple rows: {ys}"

        sb = section.view.horizontalScrollBar()
        assert sb.maximum() > 0
        before = sb.value()
        section.strip_next_btn.click()
        app.processEvents()
        assert sb.value() > before
    finally:
        section.close()
        section.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_card_grid_section_click_and_hover_play_signals(app: QApplication) -> None:
    studio_theme.apply("obsidian", app=app)
    section = MSC.MusicCardGridSection("测试交互", layout_mode="grid", cover_side=186)
    clicked: list[object] = []
    played: list[object] = []
    section.card_clicked.connect(clicked.append)
    section.card_play_clicked.connect(played.append)
    try:
        cards = _sample_five_cards()
        section.set_cards(cards)
        section.resize(1160, 460)
        section.show()
        app.processEvents()

        vp = section.view.viewport()
        r0 = section.view.visualRect(section.model.index(0, 0))
        r1 = section.view.visualRect(section.model.index(1, 0))

        # 1. Click card 0 body (upper-center of cover, away from play button) -> card_clicked only
        body_pt = QPoint(r0.left() + r0.width() // 2, r0.top() + 50)
        QTest.mouseMove(vp, body_pt)
        app.processEvents()
        assert section.delegate._hovered_row == 0
        assert not section.delegate._play_hovered
        QTest.mouseClick(vp, Qt.LeftButton, Qt.NoModifier, body_pt)
        app.processEvents()
        assert len(clicked) == 1 and getattr(clicked[0], "card_id", "") == cards[0].card_id
        assert len(played) == 0

        # 2. Hover & click inside card 1 floating Play circle -> card_play_clicked only
        play_r1 = section.delegate.play_hit_rect(r1, font=section.view.font())
        play_pt = QPoint(int(round(play_r1.center().x())), int(round(play_r1.center().y())))
        QTest.mouseMove(vp, play_pt)
        app.processEvents()
        assert section.delegate._hovered_row == 1
        assert section.delegate._play_hovered
        QTest.mouseClick(vp, Qt.LeftButton, Qt.NoModifier, play_pt)
        app.processEvents()
        assert len(played) == 1 and getattr(played[0], "card_id", "") == cards[1].card_id
        assert len(clicked) == 1
    finally:
        section.close()
        section.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_card_grid_section_header_filters_view_all_and_pixmap_update(app: QApplication) -> None:
    studio_theme.apply("alabaster", app=app)
    section = MSC.MusicCardGridSection(
        "精选推荐",
        "母带高解析度歌单",
        show_view_all=True,
        filters=[("all", "全部"), ("hires", "Hi-Res"), ("ost", "原声")],
        layout_mode="grid",
    )
    view_all_hits: list[bool] = []
    filter_hits: list[str] = []
    section.view_all_clicked.connect(lambda: view_all_hits.append(True))
    section.filter_changed.connect(filter_hits.append)
    try:
        cards = _sample_five_cards()
        section.set_cards(cards)
        pix = _make_art_pixmap(186, QColor(30, 42, 68), QColor(14, 18, 28), QColor(232, 184, 96))
        assert section.set_card_pixmap(cards[0].card_id, pix) is True
        assert section.set_card_pixmap("missing_card_id", pix) is False

        section.view_all_btn.click()
        assert view_all_hits == [True]

        assert section.filter_bar is not None
        section.filter_bar.set_current("hires", emit=True)
        assert filter_hits == ["hires"]
    finally:
        section.close()
        section.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_card_grid_section_four_theme_live_refresh(app: QApplication) -> None:
    section = MSC.MusicCardGridSection("四主题切换验证", "实时响应主题", show_view_all=True)
    try:
        section.set_cards(_sample_five_cards()[:3])
        section.resize(740, 420)
        section.show()
        for theme_name in STUDIO_THEMES:
            studio_theme.apply(theme_name, app=app)
            app.processEvents()
            qss_title = section.title_label.styleSheet()
            qss_sub = section.subtitle_label.styleSheet()
            m_t = re.search(r"color:\s*(#[0-9a-fA-F]{6})", qss_title)
            m_s = re.search(r"color:\s*(#[0-9a-fA-F]{6})", qss_sub)
            assert m_t and m_s
            bg = studio_theme.token("bg")
            assert wcag_contrast_ratio(m_t.group(1), bg) >= 4.5
            assert wcag_contrast_ratio(m_s.group(1), bg) >= 4.5
    finally:
        studio_theme.apply("obsidian", app=app)
        section.close()
        section.deleteLater()
        qt_helpers.flush_deferred_deletes()


# ---------------------------------------------------------------------------
# 4. Repository hygiene: ZERO #hex QSS, tooltips <= 20 chars, copy guard
# ---------------------------------------------------------------------------
def test_music_shelf_cards_zero_hex_qss_tooltip_and_copy_guards() -> None:
    src = MODULE_PATH.read_text(encoding="utf-8")
    hex_re = re.compile(r"#[0-9a-fA-F]{3,8}\b")
    hex_hits = [
        f"line {idx}: {line.strip()}"
        for idx, line in enumerate(src.splitlines(), 1)
        if hex_re.search(line) and not line.lstrip().startswith("#")
    ]
    assert not hex_hits, "Hardcoded #hex color literals found:\n" + "\n".join(hex_hits)

    tree = ast.parse(src)
    assert not tooltip_violations("studio/music_shelf_cards.py", tree)

    docs = {
        stmt.value
        for node in ast.walk(tree)
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        and node.body
        and isinstance(stmt := node.body[0], ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and isinstance(stmt.value.value, str)
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node not in docs:
            assert not HYPE.search(node.value), f"Banned hype word at line {node.lineno}: {node.value!r}"
            assert not BRAND.search(node.value), f"Forbidden brand literal at line {node.lineno}: {node.value!r}"


# ---------------------------------------------------------------------------
# 5. Visual proof screenshot rendering (obsidian + alabaster, 5 zero-clip cards)
# ---------------------------------------------------------------------------
def test_render_five_card_zero_clip_screenshots_obsidian_and_alabaster(app: QApplication, tmp_path: Path) -> None:
    cards = _sample_five_cards()
    cover_specs = [
        (QColor(18, 22, 34), QColor(42, 34, 66), QColor(232, 166, 94)),
        (QColor(242, 240, 236), QColor(218, 214, 206), QColor(210, 72, 86)),
        (QColor(16, 26, 32), QColor(36, 56, 66), QColor(118, 198, 212)),
        (QColor(44, 26, 20), QColor(20, 14, 14), QColor(228, 152, 74)),
        (QColor(22, 24, 30), QColor(54, 58, 70), QColor(198, 204, 216)),
    ]

    extra_dirs = [
        Path(p.strip())
        for p in os.environ.get("COZONE_M21_SCREENSHOT_DIRS", "").split(";")
        if p.strip()
    ]
    out_dirs = [tmp_path, *extra_dirs]

    luminances: dict[str, float] = {}
    for theme_name in ("obsidian", "alabaster"):
        studio_theme.apply(theme_name, app=app)
        host = QFrame()
        host.setObjectName("m21ShowcaseHost")
        bg_tok = studio_theme.token("bg")
        host.setStyleSheet(f"QFrame#m21ShowcaseHost {{ background: {bg_tok}; border: none; }}")
        lay = QVBoxLayout(host)
        lay.setContentsMargins(20, 18, 20, 20)
        lay.setSpacing(12)

        section = MSC.MusicCardGridSection(
            "精选榜单与母带歌单",
            "高分屏零裁切卡片 · 悬停直播",
            show_view_all=True,
            filters=[("all", "全部"), ("hot", "热歌榜"), ("hires", "Hi-Res")],
            layout_mode="grid",
            cover_side=186,
            parent=host,
        )
        section.set_cards(cards)
        for card, (c0, c1, acc) in zip(cards, cover_specs):
            section.set_card_pixmap(card.card_id, _make_art_pixmap(372, c0, c1, acc))
        lay.addWidget(section)

        try:
            m = section.current_metrics()
            # Wide enough for all 5 cards in a crisp single row
            target_w = 5 * (m.card_w + m.col_gap) + 56
            host.resize(target_w, m.card_h + 100)
            host.show()
            app.processEvents()
            host.resize(target_w, host.sizeHint().height())
            app.processEvents()
            assert section.header_widget.height() <= 72, (
                f"Showcase header stretched vertically: {section.header_widget.height()}px"
            )

            # Hover card #1 (on bright cover) to demonstrate floating Play circle & contrast scrim
            r1 = section.view.visualRect(section.model.index(1, 0))
            play_r1 = section.delegate.play_hit_rect(r1, font=section.view.font())
            section.delegate.set_hover_state(1, play_r1.center(), play_hovered=True)
            section.view.viewport().update()
            app.processEvents()

            # Also verify card #4 is completely inside the viewport with zero right/bottom clipping
            r4 = section.view.visualRect(section.model.index(4, 0))
            assert r4.right() <= section.view.viewport().width()
            assert r4.bottom() <= section.view.viewport().height()

            shot = host.grab()
            assert not shot.isNull() and shot.width() >= target_w - 4 and shot.height() >= m.card_h + 80
            img = shot.toImage()
            corner = img.pixelColor(6, 6)
            luminances[theme_name] = (0.2126 * corner.red() + 0.7152 * corner.green() + 0.0722 * corner.blue()) / 255.0

            fname = f"M21_cards_{theme_name}.png"
            for out_dir in out_dirs:
                out_dir.mkdir(parents=True, exist_ok=True)
                saved = shot.save(str(out_dir / fname), "PNG")
                assert saved and (out_dir / fname).stat().st_size > 4096
        finally:
            host.close()
            host.deleteLater()
            qt_helpers.flush_deferred_deletes()

    studio_theme.apply("obsidian", app=app)
    assert luminances["obsidian"] < 0.15
    assert luminances["alabaster"] > 0.85
