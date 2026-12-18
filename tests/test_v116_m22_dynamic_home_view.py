"""v116 M22 GUI verification: 5-layer scrollable MusicDynamicHomeView, hydration, HiFi zone, 4 themes & zero overflow."""
from __future__ import annotations

import ast
import os
from pathlib import Path
import re
import time

import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPoint, QPointF, QRect, Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics, QImage, QKeyEvent, QMouseEvent, QPixmap
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from cozone.core.free_music_hub import FreePlaylistCard
from cozone.gui.studio import motion as M
from cozone.gui.studio.motion import ShimmerSkeleton
from cozone.gui.studio.music_genre_matrix import MusicGenreMatrixWidget
from cozone.gui.studio.music_home_view import (
    HOME_SECTION_SPACING,
    HiFiShowcaseItem,
    MusicDynamicHomeView,
)
from cozone.gui.studio.music_shelf_cards import MusicCardGridSection, card_surface_palette
from cozone.gui.studio.theme import (
    STUDIO_THEMES,
    ensure_wcag_contrast,
    resolved_tokens,
    studio_theme,
    wcag_contrast_ratio,
)
from tests import qt_helpers

REPO_ROOT = Path(__file__).resolve().parents[1]
HOME_VIEW_PATH = REPO_ROOT / "cozone" / "gui" / "studio" / "music_home_view.py"
GENRE_MATRIX_PATH = REPO_ROOT / "cozone" / "gui" / "studio" / "music_genre_matrix.py"
SHELF_CARDS_PATH = REPO_ROOT / "cozone" / "gui" / "studio" / "music_shelf_cards.py"
HEX_LITERAL_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")
BANNED_MODEL_BRANDING_RE = re.compile(
    "|".join(
        (
            "HD" + r"\s*490",
            "490" + r"\s*PRO",
            "TA-" + "22",
            "x" + "Duoo",
        )
    ),
    re.IGNORECASE,
)


@pytest.fixture(scope="module")
def app(request) -> QApplication:
    qapp = qt_helpers.qapp(request)
    studio_theme.apply("obsidian", app=qapp)
    return qapp


@pytest.fixture(autouse=True)
def _restore_theme_after_test(app: QApplication):
    prev_pref = studio_theme.preference
    prev_accent = studio_theme.accent_key
    prev_density = studio_theme.density
    prev_scale = studio_theme.scale_pct
    prev_reduced = studio_theme.reduced_motion
    prev_feel = studio_theme.motion_feel
    prev_font = QFont(app.font())
    try:
        yield
    finally:
        M.set_force_motion_for_tests(False)
        app.setFont(prev_font)
        studio_theme.apply(
            prev_pref,
            app=app,
            accent=prev_accent,
            density=prev_density,
            scale=prev_scale,
            reduced_motion=prev_reduced,
            motion_feel=prev_feel,
        )
        _flush(app)


def _flush(qapp: QApplication, ticks: int = 4) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    for _ in range(ticks):
        qapp.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


class _TopLevelPopupInterceptor(QObject):
    """Catch any unexpected top-level QWidget promotion during slot swaps."""

    def __init__(self, allowed_ids: set[int]) -> None:
        super().__init__()
        self._allowed = allowed_ids
        self.unexpected: list[tuple[str, str, str]] = []

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802
        if event.type() in (QEvent.Type.Show, QEvent.Type.ShowToParent, QEvent.Type.WindowActivate):
            if isinstance(watched, QWidget) and shiboken6.isValid(watched):
                if watched.isWindow() and id(watched) not in self._allowed:
                    self.unexpected.append((event.type().name, type(watched).__name__, watched.objectName()))
        return False


class _ThemedPreviewBand(QFrame):
    """Lightweight themed preview band representing sibling Wave 1 slot widgets."""

    def __init__(
        self,
        title: str,
        subtitle: str,
        chips: tuple[str, ...],
        *,
        min_height: int = 128,
        object_name: str = "previewBand",
    ) -> None:
        super().__init__()
        self.setObjectName(object_name)
        self.setMinimumHeight(min_height)
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.applied_themes: list[str] = []

        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 14, 18, 14)
        lay.setSpacing(8)

        self._title = QLabel(title, self)
        self._title.setObjectName(f"{object_name}_title")
        tf = QFont(self.font())
        tf.setPointSizeF(12.5)
        tf.setWeight(QFont.Weight.Bold)
        self._title.setFont(tf)
        lay.addWidget(self._title)

        self._sub = QLabel(subtitle, self)
        self._sub.setObjectName(f"{object_name}_sub")
        self._sub.setWordWrap(True)
        lay.addWidget(self._sub)

        chip_row = QHBoxLayout()
        chip_row.setContentsMargins(0, 2, 0, 0)
        chip_row.setSpacing(8)
        self._chip_labels: list[QLabel] = []
        for idx, text in enumerate(chips):
            lbl = QLabel(text, self)
            lbl.setObjectName(f"{object_name}_chip_{idx}")
            chip_row.addWidget(lbl)
            self._chip_labels.append(lbl)
        chip_row.addStretch(1)
        lay.addLayout(chip_row)
        lay.addStretch(1)
        self.apply_theme(studio_theme.name)

    def apply_theme(self, theme_key: str | None = None) -> None:
        name = str(theme_key or studio_theme.name)
        self.applied_themes.append(name)
        t = resolved_tokens(name, studio_theme.accent_key if name == studio_theme.name else "cobalt")
        fg = ensure_wcag_contrast(t["text"], t["card"], min_ratio=4.5)
        sub_fg = ensure_wcag_contrast(t["muted"], t["card"], min_ratio=4.5)
        chip_fg = ensure_wcag_contrast(t["accent"], t["accent_bg"], min_ratio=4.5)
        self.setStyleSheet(
            f"QFrame#{self.objectName()} {{ background: {t['card']}; border: 1px solid {t['border']}; border-radius: 14px; }}"
            f"QLabel#{self.objectName()}_title {{ color: {fg}; background: transparent; border: none; }}"
            f"QLabel#{self.objectName()}_sub {{ color: {sub_fg}; background: transparent; border: none; }}"
        )
        for lbl in self._chip_labels:
            lbl.setStyleSheet(
                f"background: {t['accent_bg']}; color: {chip_fg}; "
                f"border: 1px solid {t['border_strong']}; border-radius: 10px; padding: 3px 10px;"
            )


def _extract_block_colors(qss: str, selector: str) -> tuple[str | None, str | None]:
    """Extract (color, background) from the exact QSS rule block matching ``selector``."""
    pat = re.compile(rf"{re.escape(selector)}\s*\{{([^}}]*)\}}", re.DOTALL)
    m = pat.search(qss or "")
    assert m is not None, f"Missing QSS block for {selector!r}"
    block = m.group(1)
    fg_m = re.search(r"(?<![-\w])color\s*:\s*([^;\n]+)", block)
    bg_m = re.search(r"(?<![-\w])background(?:-color)?\s*:\s*([^;\n]+)", block)
    return (
        fg_m.group(1).strip() if fg_m else None,
        bg_m.group(1).strip() if bg_m else None,
    )


def _mount_five_preview_layers(view: MusicDynamicHomeView) -> tuple[QWidget, QWidget, QWidget, QWidget]:
    hero = _ThemedPreviewBand(
        "编辑推荐 · Hi-Res 母带焦点轮播",
        "3D 封面舞台 · 24bit/192kHz 古典交响与热门专辑每周更新",
        ("Hi-Res 24bit", "立即无损播放", "查看专题"),
        min_height=188,
        object_name="m22HeroPreview",
    )
    for_you = _ThemedPreviewBand(
        "猜你喜欢 · 私人 HiFi 雷达与每日 30 首",
        "基于近期收听记录与无损偏好的专属推荐歌架",
        ("私人 HiFi 雷达 FM", "每日私享 30 首", "高解析声场试音"),
        min_height=168,
        object_name="m22ForYouPreview",
    )
    genre = _ThemedPreviewBand(
        "6 大谱系 · 24 全曲风探索矩阵",
        "流行与地区 · 发烧与器乐 · 摇滚与律动 · 国风与银幕",
        ("古典交响", "爵士与蓝调", "发烧人声", "华语流行", "影视原声", "ACG 动漫"),
        min_height=142,
        object_name="m22GenrePreview",
    )
    charts = _ThemedPreviewBand(
        "多源巅峰热榜 · 无损歌单卡片网格",
        "QQ 音乐热歌榜 · 飙升榜 · 欧美新歌榜 · 经典粤语精选 · 24bit 母带合集",
        ("热歌榜 Top 100", "无损精选", "母带合集", "高动态试音"),
        min_height=196,
        object_name="m22ChartsPreview",
    )
    view.set_hero_widget(hero)
    view.set_for_you_widget(for_you)
    view.set_genre_widget(genre)
    view.set_charts_widget(charts)
    return hero, for_you, genre, charts


def _simulate_card_click(card: QWidget) -> None:
    pos = QPointF(card.rect().center())
    gpos = QPointF(card.mapToGlobal(card.rect().center()))
    press = QMouseEvent(
        QEvent.Type.MouseButtonPress,
        pos,
        gpos,
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    release = QMouseEvent(
        QEvent.Type.MouseButtonRelease,
        pos,
        gpos,
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
    )
    QCoreApplication.sendEvent(card, press)
    QCoreApplication.sendEvent(card, release)


# ---------------------------------------------------------------------------
# 1. Five-layer slot mounting, ordering, replacement & zero orphan popups
# ---------------------------------------------------------------------------
def test_m22_five_layer_slot_mounting_ordering_and_safe_replacement(app: QApplication) -> None:
    view = MusicDynamicHomeView()
    interceptor = _TopLevelPopupInterceptor({id(view)})
    app.installEventFilter(interceptor)
    try:
        view.resize(1200, 820)
        view.show()
        _flush(app)

        assert view.section_spacing() == HOME_SECTION_SPACING == 22

        hero, for_you, genre, charts = _mount_five_preview_layers(view)
        _flush(app)

        assert view.hero_widget is hero
        assert view.for_you_widget is for_you
        assert view.genre_widget is genre
        assert view.charts_widget is charts

        # Verify strict top-to-bottom 5-layer vertical ordering inside the scrollable content
        y_hero = hero.mapTo(view._scroll_content, QPoint(0, 0)).y()
        y_for_you = for_you.mapTo(view._scroll_content, QPoint(0, 0)).y()
        y_genre = genre.mapTo(view._scroll_content, QPoint(0, 0)).y()
        y_hifi = view.hifi_section.mapTo(view._scroll_content, QPoint(0, 0)).y()
        y_charts = charts.mapTo(view._scroll_content, QPoint(0, 0)).y()
        assert y_hero < y_for_you < y_genre < y_hifi < y_charts

        # Layer 1-5 mount at full content width
        expected_w = view._layers_host.width()
        assert expected_w > 900
        assert abs(hero.width() - expected_w) <= 2
        assert abs(for_you.width() - expected_w) <= 2
        assert abs(genre.width() - expected_w) <= 2
        assert abs(view.hifi_section.width() - expected_w) <= 2
        assert abs(charts.width() - expected_w) <= 2

        # Custom Layer 4 showcase widget mounts cleanly and None restores built-in cards
        custom_hifi = _ThemedPreviewBand("自定义母带模块", "试听内容", ("DSD128",), min_height=110, object_name="m22CustomHiFi")
        view.set_hifi_showcase_widget(custom_hifi)
        _flush(app)
        assert view.hifi_showcase_widget is custom_hifi
        assert custom_hifi.isVisible()
        assert not view.hifi_section._cards_host.isVisible()

        view.set_hifi_showcase_widget(None)
        _flush(app)
        assert view.hifi_showcase_widget is None
        assert not custom_hifi.isVisible()
        assert view.hifi_section._cards_host.isVisible()

        # Replacing Hero widget detaches old widget cleanly with zero orphan top-level popups
        hero2 = _ThemedPreviewBand("替换轮播舞台", "新封面", ("Hi-Res",), min_height=160, object_name="m22Hero2")
        view.set_hero_widget(hero2)
        _flush(app)
        assert view.hero_widget is hero2
        assert hero.parentWidget() is None
        assert not hero.isVisible()
        assert interceptor.unexpected == []
    finally:
        app.removeEventFilter(interceptor)
        view.shutdown()
        view.close()
        view.deleteLater()
        _flush(app)


# ---------------------------------------------------------------------------
# 2. Empty optional slots collapse cleanly while Layer 4 & Layer 5 stay visible
# ---------------------------------------------------------------------------
def test_m22_empty_slots_collapse_gracefully(app: QApplication) -> None:
    view = MusicDynamicHomeView()
    try:
        view.resize(1100, 720)
        view.show()
        _flush(app)

        assert view.hero_widget is None
        assert view.for_you_widget is None
        assert view.genre_widget is None
        assert view.charts_widget is None
        assert not view._hero_slot.isVisible()
        assert not view._for_you_slot.isVisible()
        assert not view._genre_slot.isVisible()
        assert not view._charts_slot.isVisible()
        assert view.hifi_section.isVisible()
        assert view.charts_header.isVisible()
        assert len(view.hifi_section.showcase_cards) == 3
    finally:
        view.shutdown()
        view.close()
        view.deleteLater()
        _flush(app)


# ---------------------------------------------------------------------------
# 3. Progressive non-blocking hydration skeleton toggle & zero idle CPU
# ---------------------------------------------------------------------------
def test_m22_loading_skeleton_toggle_and_zero_idle_animation(app: QApplication) -> None:
    view = MusicDynamicHomeView()
    try:
        M.set_force_motion_for_tests(True)
        _mount_five_preview_layers(view)
        view.resize(1180, 760)
        view.show()
        _flush(app)

        assert not view.is_loading()
        assert not view.skeleton_band.isVisible()
        assert all(isinstance(sk, ShimmerSkeleton) for sk in view.skeleton_band.skeletons)
        assert len(view.skeleton_band.skeletons) >= 2

        t0 = time.perf_counter()
        view.set_loading(True)
        _flush(app)
        assert view.is_loading()
        assert view.skeleton_band.isVisible()
        assert not view._layers_host.isVisible()

        view.set_loading(False)
        _flush(app)
        elapsed = time.perf_counter() - t0
        assert elapsed < 1.2, f"Hydration toggle took too long: {elapsed:.3f}s"
        assert not view.is_loading()
        assert not view.skeleton_band.isVisible()
        assert view._layers_host.isVisible()
        assert all(not sk.is_animating() for sk in view.skeleton_band.skeletons)
    finally:
        M.set_force_motion_for_tests(False)
        view.shutdown()
        view.close()
        view.deleteLater()
        _flush(app)


# ---------------------------------------------------------------------------
# 4. Layer 4 HiFi console, CNHiFi library signals & live status summary
# ---------------------------------------------------------------------------
def test_m22_hifi_action_buttons_and_status_summary(app: QApplication) -> None:
    view = MusicDynamicHomeView()
    try:
        hifi_hits: list[int] = []
        cnhifi_hits: list[int] = []
        view.open_hifi_console_requested.connect(lambda: hifi_hits.append(1))
        view.open_cnhifi_requested.connect(lambda: cnhifi_hits.append(1))

        view.resize(1120, 720)
        view.show()
        _flush(app)

        assert view.hifi_section.hifi_console_btn.text() == "打开 HiFi 声学控制台"
        assert view.hifi_section.cnhifi_btn.text() == "进入 CNHiFi 母带库"

        view.hifi_section.hifi_console_btn.click()
        view.hifi_section.cnhifi_btn.click()
        _flush(app)
        assert len(hifi_hits) == 1
        assert len(cnhifi_hits) == 1

        custom_status = "WASAPI 独占 · 24bit/96kHz · 开放式监听声学配置已激活"
        view.set_hifi_status_summary(custom_status)
        assert view.hifi_section.status_summary_label.text() == custom_status

        view.set_hifi_status_summary("")
        assert "WASAPI" in view.hifi_section.status_summary_label.text()
    finally:
        view.shutdown()
        view.close()
        view.deleteLater()
        _flush(app)


# ---------------------------------------------------------------------------
# 5. Layer 4 showcase cards update (dict / dataclass / FreePlaylistCard) & click
# ---------------------------------------------------------------------------
def test_m22_hifi_showcase_cards_update_and_click_signals(app: QApplication) -> None:
    view = MusicDynamicHomeView()
    try:
        clicked_payloads: list[object] = []
        view.showcase_card_clicked.connect(clicked_payloads.append)

        cover = QPixmap(64, 64)
        cover.fill(QColor(42, 78, 128))
        playlist_card = FreePlaylistCard(
            card_id="cnhifi_1",
            source="cnhifi",
            title="维也纳新年音乐会母带",
            subtitle="24bit / 192kHz 交响现场",
            category="hires",
            badge="24bit/192kHz",
        )
        dict_card = {
            "card_id": "dict_dsd",
            "title": "蔡琴经典人声 SACD 试音",
            "subtitle": "DSD64 近场人声参考",
            "badge": "DSD64",
            "spec_text": "SACD · DR13",
            "cover_pixmap": cover,
        }
        item_card = HiFiShowcaseItem(
            card_id="item_jazz",
            title="蓝调酒馆原声母带",
            subtitle="低频与萨克斯动态回放",
            badge="FLAC 无损",
            spec_text="96kHz",
            payload={"kind": "jazz_master", "id": 42},
        )

        view.set_hifi_showcase_cards([playlist_card, dict_card, item_card])
        view.resize(1160, 740)
        view.show()
        _flush(app)

        cards = view.hifi_section.showcase_cards
        assert len(cards) == 3

        # Mouse click on card 0 emits FreePlaylistCard
        _simulate_card_click(cards[0])
        # Mouse click on card 1 emits dict_card
        _simulate_card_click(cards[1])
        # Keyboard Enter on card 2 emits custom payload dict
        key_ev = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier)
        QCoreApplication.sendEvent(cards[2], key_ev)
        _flush(app)

        assert clicked_payloads == [playlist_card, dict_card, {"kind": "jazz_master", "id": 42}]
    finally:
        view.shutdown()
        view.close()
        view.deleteLater()
        _flush(app)


# ---------------------------------------------------------------------------
# 6. Layer 5 inline genre-filter result header, radio CTA & reset chip
# ---------------------------------------------------------------------------
def test_m22_active_genre_banner_and_clear_filter_signal(app: QApplication) -> None:
    view = MusicDynamicHomeView()
    try:
        cleared: list[int] = []
        radios: list[str] = []
        view.clear_genre_filter_requested.connect(lambda: cleared.append(1))
        view.genre_radio_requested.connect(radios.append)

        view.resize(1120, 720)
        view.show()
        _flush(app)

        assert view.active_genre_label == ""
        assert view.active_genre_playlist_count is None
        assert not view.charts_header.genre_filter_bar.isVisible()
        assert "巅峰榜单" in view.charts_header.charts_title_label.text()
        assert "榜单与甄选歌单" in view.charts_header.charts_title_label.text()

        view.set_active_genre_banner("K-Pop 韩流", playlist_count=6, genre_id="kpop")
        _flush(app)
        assert view.active_genre_label == "K-Pop 韩流"
        assert view.active_genre_id == "kpop"
        assert view.active_genre_playlist_count == 6
        assert view.charts_header.genre_filter_bar.isVisible()
        assert view.charts_header.active_genre_pill.text() == "当前曲风：K-Pop 韩流 · 6 个精选歌单"
        assert "K-Pop 韩流" in view.charts_header.charts_title_label.text()
        assert view.charts_header.genre_radio_btn.text() == "开启曲风无损电台"
        assert view.charts_header.clear_filter_btn.text() == "显示全部"

        view.charts_header.genre_radio_btn.click()
        view.charts_header.clear_filter_btn.click()
        _flush(app)
        assert radios == ["kpop"]
        assert len(cleared) == 1

        view.set_genre_playlist_count(8)
        _flush(app)
        assert view.active_genre_playlist_count == 8
        assert view.charts_header.active_genre_pill.text() == "当前曲风：K-Pop 韩流 · 8 个精选歌单"

        view.set_charts_title("全球飙升榜 · 无损歌单", "实时同步多平台无损榜单")
        view.set_active_genre_banner("")
        _flush(app)
        assert view.active_genre_label == ""
        assert view.active_genre_id == ""
        assert view.active_genre_playlist_count is None
        assert not view.charts_header.genre_filter_bar.isVisible()
        assert view.charts_header.charts_title_label.text() == "全球飙升榜 · 无损歌单"
        assert view.charts_header.charts_subtitle_label.text() == "实时同步多平台无损榜单"
    finally:
        view.shutdown()
        view.close()
        view.deleteLater()
        _flush(app)


# ---------------------------------------------------------------------------
# 7. Responsive resize 940x620 .. 1440x900 with ZERO horizontal overflow
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("size", [(940, 620), (1080, 720), (1280, 820), (1440, 900)])
def test_m22_responsive_resize_zero_horizontal_overflow(app: QApplication, size: tuple[int, int]) -> None:
    view = MusicDynamicHomeView()
    try:
        _mount_five_preview_layers(view)
        view.set_hifi_showcase_cards(
            [
                {
                    "card_id": "long_1",
                    "title": "贝多芬第九交响曲 24bit/192kHz 维也纳爱乐乐团母带珍藏超长标题测试",
                    "subtitle": "大编制声场宽度与定音鼓瞬态动态综合检验超长副标题",
                    "badge": "24bit / 192kHz",
                    "spec_text": "FLAC · DR14",
                },
                {
                    "card_id": "long_2",
                    "title": "开放式大耳声场定位与近场女声齿音控制试音精选母带合集",
                    "subtitle": "SACD DSD64 无损音轨母带参考",
                    "badge": "DSD64",
                    "spec_text": "SACD · 无损",
                },
                {
                    "card_id": "long_3",
                    "title": "经典爵士与蓝调小酒馆原声模拟开盘带母带复刻专辑",
                    "subtitle": "低频弹性与金属镲片空气感延展参考",
                    "badge": "24bit / 96kHz",
                    "spec_text": "PCM · 母带",
                },
            ]
        )
        view.set_active_genre_banner("发烧人声与器乐", playlist_count=6)
        view.resize(*size)
        view.show()
        _flush(app)

        assert view.scroll_area.horizontalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        vp_w = view.scroll_area.viewport().width()
        assert vp_w > 0
        assert view._scroll_content.width() <= vp_w, (
            f"Horizontal overflow at {size}: content={view._scroll_content.width()} > viewport={vp_w}"
        )

        # Every interactive control stays strictly within viewport width
        for w in (
            view.hifi_section.hifi_console_btn,
            view.hifi_section.cnhifi_btn,
            view.charts_header.genre_filter_bar,
            view.charts_header.active_genre_pill,
            view.charts_header.genre_radio_btn,
            view.charts_header.clear_filter_btn,
            *view.hifi_section.showcase_cards,
        ):
            tl = w.mapTo(view.scroll_area.viewport(), QPoint(0, 0))
            assert tl.x() >= 0, f"{w.objectName()} clipped on left at {size}: x={tl.x()}"
            assert tl.x() + w.width() <= vp_w + 1, (
                f"{w.objectName()} overflowed right edge at {size}: right={tl.x() + w.width()} > vp_w={vp_w}"
            )

        # Inline filter bar controls must never overlap each other
        bar = view.charts_header.genre_filter_bar
        r_pill = QRect(view.charts_header.active_genre_pill.mapTo(bar, QPoint(0, 0)), view.charts_header.active_genre_pill.size())
        r_radio = QRect(view.charts_header.genre_radio_btn.mapTo(bar, QPoint(0, 0)), view.charts_header.genre_radio_btn.size())
        r_clear = QRect(view.charts_header.clear_filter_btn.mapTo(bar, QPoint(0, 0)), view.charts_header.clear_filter_btn.size())
        assert r_pill.intersected(r_radio).isEmpty(), f"Pill/radio overlap at {size}: {r_pill} vs {r_radio}"
        assert r_pill.intersected(r_clear).isEmpty(), f"Pill/clear overlap at {size}: {r_pill} vs {r_clear}"
        assert r_radio.intersected(r_clear).isEmpty(), f"Radio/clear overlap at {size}: {r_radio} vs {r_clear}"
    finally:
        view.shutdown()
        view.close()
        view.deleteLater()
        _flush(app)


# ---------------------------------------------------------------------------
# 8. Vertical scrolling & scroll_to_top()
# ---------------------------------------------------------------------------
def test_m22_scroll_to_top_resets_vertical_position(app: QApplication) -> None:
    view = MusicDynamicHomeView()
    try:
        _mount_five_preview_layers(view)
        view.resize(960, 620)
        view.show()
        _flush(app)

        sb = view.scroll_area.verticalScrollBar()
        assert sb.maximum() > 100, f"Expected scrollable 5-layer home at 960x620, max={sb.maximum()}"
        sb.setValue(sb.maximum())
        _flush(app)
        assert sb.value() > 0

        view.scroll_to_top()
        _flush(app)
        assert sb.value() == 0
    finally:
        view.shutdown()
        view.close()
        view.deleteLater()
        _flush(app)


# ---------------------------------------------------------------------------
# 9. Four-theme WCAG 2.1 contrast >= 4.5:1 across all text & button surfaces
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("theme_name", STUDIO_THEMES)
def test_m22_four_theme_wcag_contrast_gte_4_5(app: QApplication, theme_name: str) -> None:
    view = MusicDynamicHomeView()
    try:
        studio_theme.apply(theme_name, app=app)
        view.set_active_genre_banner("古典交响")
        view.resize(1180, 760)
        view.show()
        _flush(app)

        root_fg, root_bg = _extract_block_colors(view.styleSheet(), "QWidget#musicDynamicHomeView")
        assert root_fg and root_bg
        assert wcag_contrast_ratio(root_fg, root_bg) >= 4.5

        hifi_qss = view.hifi_section.styleSheet()
        _, sec_bg = _extract_block_colors(hifi_qss, "QFrame#musicHomeHiFiSection")
        title_fg, _ = _extract_block_colors(hifi_qss, "QLabel#musicHomeHiFiTitle")
        summary_fg, _ = _extract_block_colors(hifi_qss, "QLabel#musicHomeHiFiSummary")
        ey_fg, ey_bg = _extract_block_colors(hifi_qss, "QLabel#musicHomeHiFiEyebrow")
        pri_fg, pri_bg = _extract_block_colors(hifi_qss, "QPushButton#musicHomeOpenHiFiBtn")
        sec_btn_fg, sec_btn_bg = _extract_block_colors(hifi_qss, "QPushButton#musicHomeOpenCnHifiBtn")
        assert sec_bg and title_fg and summary_fg and ey_fg and ey_bg
        assert pri_fg and pri_bg and sec_btn_fg and sec_btn_bg

        assert wcag_contrast_ratio(title_fg, sec_bg) >= 4.5
        assert wcag_contrast_ratio(summary_fg, sec_bg) >= 4.5
        assert wcag_contrast_ratio(ey_fg, ey_bg) >= 4.5
        assert wcag_contrast_ratio(pri_fg, pri_bg) >= 4.5
        assert wcag_contrast_ratio(sec_btn_fg, sec_btn_bg) >= 4.5

        card_qss = view.hifi_section.showcase_cards[0].styleSheet()
        _, card_bg = _extract_block_colors(card_qss, "QFrame#musicHomeHiFiCard")
        c_title_fg, _ = _extract_block_colors(card_qss, "QLabel#musicHomeHiFiCardTitle")
        c_sub_fg, _ = _extract_block_colors(card_qss, "QLabel#musicHomeHiFiCardSub")
        c_badge_fg, c_badge_bg = _extract_block_colors(card_qss, "QLabel#musicHomeHiFiBadge")
        c_spec_fg, c_spec_bg = _extract_block_colors(card_qss, "QLabel#musicHomeHiFiSpec")
        assert card_bg and c_title_fg and c_sub_fg and c_badge_fg and c_badge_bg and c_spec_fg and c_spec_bg
        assert wcag_contrast_ratio(c_title_fg, card_bg) >= 4.5
        assert wcag_contrast_ratio(c_sub_fg, card_bg) >= 4.5
        assert wcag_contrast_ratio(c_badge_fg, c_badge_bg) >= 4.5
        assert wcag_contrast_ratio(c_spec_fg, c_spec_bg) >= 4.5

        charts_qss = view.charts_header.styleSheet()
        _, bar_bg = _extract_block_colors(charts_qss, "QFrame#musicHomeGenreFilterBar")
        ch_title_fg, _ = _extract_block_colors(charts_qss, "QLabel#musicHomeChartsTitle")
        ch_sub_fg, _ = _extract_block_colors(charts_qss, "QLabel#musicHomeChartsSubtitle")
        pill_fg, pill_bg = _extract_block_colors(charts_qss, "QLabel#musicHomeActiveGenrePill")
        radio_fg, radio_bg = _extract_block_colors(charts_qss, "QPushButton#musicHomeGenreRadioBtn")
        clr_fg, clr_bg = _extract_block_colors(charts_qss, "QPushButton#musicHomeClearFilterBtn")
        assert bar_bg and ch_title_fg and ch_sub_fg and pill_fg and pill_bg
        assert radio_fg and radio_bg and clr_fg and clr_bg
        assert wcag_contrast_ratio(ch_title_fg, root_bg) >= 4.5
        assert wcag_contrast_ratio(ch_sub_fg, root_bg) >= 4.5
        assert wcag_contrast_ratio(pill_fg, pill_bg) >= 4.5
        assert wcag_contrast_ratio(radio_fg, radio_bg) >= 4.5
        assert wcag_contrast_ratio(clr_fg, clr_bg) >= 4.5

        skel_qss = view.skeleton_band.styleSheet()
        ld_fg, ld_bg = _extract_block_colors(skel_qss, "QLabel#musicHomeLoadingLabel")
        assert ld_fg and ld_bg
        assert wcag_contrast_ratio(ld_fg, ld_bg) >= 4.5
    finally:
        view.shutdown()
        view.close()
        view.deleteLater()
        _flush(app)


# ---------------------------------------------------------------------------
# 10. Static AST guard: ZERO #hex color literals anywhere in music_home_view.py
# ---------------------------------------------------------------------------
def test_m22_zero_hex_color_literals_in_source() -> None:
    src = HOME_VIEW_PATH.read_text(encoding="utf-8")
    tree = ast.parse(src)
    hex_hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if HEX_LITERAL_RE.search(node.value):
                hex_hits.append(f"line {node.lineno}: {node.value!r}")
    assert not hex_hits, "Hardcoded #hex color literals found:\n" + "\n".join(hex_hits)


# ---------------------------------------------------------------------------
# 11. Tooltip length guard: all static & runtime tooltips <= 20 non-whitespace chars
# ---------------------------------------------------------------------------
def test_m22_all_tooltips_at_most_20_non_whitespace_chars(app: QApplication) -> None:
    src = HOME_VIEW_PATH.read_text(encoding="utf-8")
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "setToolTip":
            assert node.args
            arg = node.args[-1]
            assert isinstance(arg, ast.Constant) and isinstance(arg.value, str)
            visible_len = len(re.sub(r"\s+", "", arg.value))
            assert 0 < visible_len <= 20, f"Static tooltip too long ({visible_len}): {arg.value!r}"

    view = MusicDynamicHomeView()
    try:
        view.set_active_genre_banner("华语流行")
        view.resize(1100, 720)
        view.show()
        _flush(app)

        tips_checked = 0
        for child in [view, *view.findChildren(QWidget)]:
            tip = child.toolTip()
            if tip:
                tips_checked += 1
                visible_len = len(re.sub(r"\s+", "", tip))
                assert visible_len <= 20, f"Runtime tooltip too long ({visible_len}) on {child.objectName()}: {tip!r}"
        assert tips_checked >= 6
    finally:
        view.shutdown()
        view.close()
        view.deleteLater()
        _flush(app)


# ---------------------------------------------------------------------------
# 12. 150% DPI font scaling zero vertical clipping
# ---------------------------------------------------------------------------
def test_m22_150_dpi_scaled_font_zero_vertical_clipping(app: QApplication) -> None:
    view = MusicDynamicHomeView()
    try:
        big_font = QFont(view.font())
        base_pt = big_font.pointSizeF() if big_font.pointSizeF() > 0 else 10.0
        big_font.setPointSizeF(round(base_pt * 1.5, 1))
        app.setFont(big_font)
        view.setFont(big_font)
        view.apply_theme("obsidian")
        view.set_active_genre_banner("古典交响", playlist_count=6)
        view.resize(1240, 820)
        view.show()
        _flush(app)

        for widget in (
            view.hifi_section.hifi_console_btn,
            view.hifi_section.cnhifi_btn,
            view.hifi_section.eyebrow_label,
            view.charts_header.active_genre_pill,
            view.charts_header.genre_radio_btn,
            view.charts_header.clear_filter_btn,
        ):
            fm = QFontMetrics(widget.font())
            assert widget.height() >= fm.height() + 4, (
                f"Vertical clipping on {widget.objectName()}: h={widget.height()} < fm.h+4={fm.height() + 4}"
            )
            assert widget.contentsRect().height() >= fm.height(), (
                f"Contents height clipping on {widget.objectName()}: ch={widget.contentsRect().height()} < fm.h={fm.height()}"
            )

        for card in view.hifi_section.showcase_cards:
            fm_t = QFontMetrics(card.title_label.font())
            fm_s = QFontMetrics(card.subtitle_label.font())
            assert card.title_label.height() >= fm_t.lineSpacing()
            assert card.subtitle_label.height() >= fm_s.lineSpacing()
    finally:
        view.shutdown()
        view.close()
        view.deleteLater()
        _flush(app)


# ---------------------------------------------------------------------------
# 13. Theme propagation to mounted child widgets & explicit theme_key override
# ---------------------------------------------------------------------------
def test_m22_theme_propagation_and_explicit_override(app: QApplication) -> None:
    studio_theme.apply("obsidian", app=app)
    view = MusicDynamicHomeView()
    try:
        hero, for_you, genre, charts = _mount_five_preview_layers(view)
        view.resize(1140, 740)
        view.show()
        _flush(app)

        view.apply_theme("alabaster")
        _flush(app)
        assert view._theme_name == "alabaster"
        assert hero.applied_themes[-1] == "alabaster"
        assert for_you.applied_themes[-1] == "alabaster"
        assert genre.applied_themes[-1] == "alabaster"
        assert charts.applied_themes[-1] == "alabaster"

        # Legacy alias normalizes to alabaster and still propagates to mounted child layers
        view.apply_theme("paper")
        _flush(app)
        assert view._theme_name == "alabaster"
        assert hero.applied_themes[-1] == "alabaster"
        assert for_you.applied_themes[-1] == "alabaster"
        assert genre.applied_themes[-1] == "alabaster"
        assert charts.applied_themes[-1] == "alabaster"

        studio_theme.apply("alabaster", app=app)
        _flush(app)
        assert view._theme_name == "alabaster"

        # Legacy alias "midnight" normalizes to "obsidian" on global theme change
        studio_theme.apply("midnight", app=app)
        _flush(app)
        assert view._theme_name == "obsidian"
    finally:
        studio_theme.apply("obsidian", app=app)
        view.shutdown()
        view.close()
        view.deleteLater()
        _flush(app)


# ---------------------------------------------------------------------------
# 14. Full 5-layer flagship screenshot rendering (obsidian & alabaster)
# ---------------------------------------------------------------------------
def test_m22_render_flagship_screenshots_obsidian_and_alabaster(app: QApplication, tmp_path: Path) -> None:
    extra_dirs = [
        Path(p.strip())
        for p in os.environ.get("COZONE_M22_SCREENSHOT_DIRS", "").split(os.pathsep)
        if p.strip()
    ]
    out_dirs = [tmp_path, *extra_dirs]
    luminances: dict[str, float] = {}

    for theme_name in ("obsidian", "alabaster"):
        studio_theme.apply(theme_name, app=app)
        view = MusicDynamicHomeView()
        try:
            _mount_five_preview_layers(view)
            view.set_hifi_status_summary("WASAPI 独占 · 24bit/192kHz · 高解析声场试音就绪")
            view.set_active_genre_banner("爵士与蓝调", playlist_count=6)
            view.resize(1280, 1080)
            view.show()
            _flush(app, ticks=6)

            pm = view.grab()
            assert not pm.isNull()
            assert pm.width() == 1280 and pm.height() == 1080
            img = pm.toImage()
            assert not img.isNull()

            # Sample average luminance across canvas grid to confirm dark vs light rendering
            samples = []
            for y in range(20, img.height(), 60):
                for x in range(20, img.width(), 80):
                    c = img.pixelColor(x, y)
                    samples.append(0.2126 * c.redF() + 0.7152 * c.greenF() + 0.0722 * c.blueF())
            luminances[theme_name] = sum(samples) / max(1, len(samples))

            filename = f"M22_homeview_{theme_name}.png"
            for folder in out_dirs:
                folder.mkdir(parents=True, exist_ok=True)
                target = folder / filename
                assert pm.save(str(target), "PNG"), f"Failed saving {target}"
                assert target.is_file() and target.stat().st_size > 10_000
        finally:
            view.shutdown()
            view.close()
            view.deleteLater()
            _flush(app)

    assert luminances["obsidian"] < 0.20, f"Obsidian render unexpectedly bright: {luminances['obsidian']:.3f}"
    assert luminances["alabaster"] > 0.70, f"Alabaster render unexpectedly dark: {luminances['alabaster']:.3f}"


# ---------------------------------------------------------------------------
# 15. Inline genre-filter banner live sync with MusicGenreMatrixWidget & Shelf
# ---------------------------------------------------------------------------
def test_m22_inline_genre_filter_live_matrix_and_shelf_refresh(app: QApplication) -> None:
    view = MusicDynamicHomeView()
    matrix = MusicGenreMatrixWidget(expanded=True)
    shelf = MusicCardGridSection(layout_mode="grid", cover_side=176, auto_height=True)
    try:
        all_cards = [
            FreePlaylistCard(
                card_id=f"all_{idx}",
                source="qq",
                title=f"全站热歌精选歌单 {idx + 1}",
                subtitle="多平台实时热榜",
                category="hot",
                badge="热榜",
            )
            for idx in range(8)
        ]
        kpop_cards = [
            FreePlaylistCard(
                card_id=f"kpop_{idx}",
                source="qq",
                title=f"K-Pop 韩流精选歌单 {idx + 1}",
                subtitle="首尔热单与舞台主打无损合集",
                category="kpop",
                badge="K-Pop",
            )
            for idx in range(5)
        ]

        shelf.set_cards(all_cards)
        matrix_radios: list[str] = []
        matrix.genre_radio_requested.connect(matrix_radios.append)
        matrix.genre_selected.connect(lambda gid: shelf.set_cards(kpop_cards if gid == "kpop" else all_cards))

        view.set_genre_widget(matrix)
        view.set_charts_widget(shelf)
        view.resize(1120, 760)
        view.show()
        _flush(app)

        assert not view.charts_header.genre_filter_bar.isVisible()

        # Click K-Pop card directly inside MusicGenreMatrixWidget
        kpop_card = matrix.card_for_genre("kpop")
        assert kpop_card is not None
        QTest.mouseClick(kpop_card, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QPoint(18, 18))
        _flush(app)

        assert view.active_genre_id == "kpop"
        assert view.active_genre_label == "K-Pop 韩流"
        assert view.active_genre_playlist_count == 5
        assert view.charts_header.genre_filter_bar.isVisible()
        assert view.charts_header.active_genre_pill.text() == "当前曲风：K-Pop 韩流 · 5 个精选歌单"
        assert view.charts_header.genre_radio_btn.text() == "开启曲风无损电台"
        assert view.charts_header.clear_filter_btn.text() == "显示全部"

        # Inline filter header sits directly above the filtered playlist shelf
        bar_y = view.charts_header.genre_filter_bar.mapTo(view._scroll_content, QPoint(0, 0)).y()
        bar_bot = bar_y + view.charts_header.genre_filter_bar.height()
        shelf_y = shelf.mapTo(view._scroll_content, QPoint(0, 0)).y()
        assert bar_bot <= shelf_y + 4

        # Filtered shelf refreshed cleanly with zero vertical clipping
        assert shelf.model.rowCount() == 5
        last_idx = shelf.model.index(4, 0)
        last_rect = shelf.view.visualRect(last_idx)
        assert last_rect.isValid()
        assert last_rect.bottom() <= shelf.view.viewport().height() + 2

        # When only genre_matrix.genre_radio_requested is wired (as in MusicHubPage),
        # clicking inline "开启曲风无损电台" forwards "kpop" seamlessly!
        view.charts_header.genre_radio_btn.click()
        _flush(app)
        assert matrix_radios == ["kpop"]

        # When view.genre_radio_requested has a direct listener, it emits without double-triggering matrix
        view_radios: list[str] = []
        view.genre_radio_requested.connect(view_radios.append)
        view.charts_header.genre_radio_btn.click()
        _flush(app)
        assert view_radios == ["kpop"]
        assert matrix_radios == ["kpop"]

        # Clicking "显示全部" when unconnected clears filter & matrix selection cleanly
        view.charts_header.clear_filter_btn.click()
        _flush(app)
        assert view.active_genre_label == ""
        assert view.active_genre_id == ""
        assert matrix.active_genre() == ""
        assert not view.charts_header.genre_filter_bar.isVisible()
    finally:
        view.shutdown()
        view.close()
        view.deleteLater()
        _flush(app)


# ---------------------------------------------------------------------------
# 16. 4-theme switching & narrow 940x620 layout with Matrix + ShelfCards
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("theme_name", STUDIO_THEMES)
def test_m22_four_theme_switching_with_matrix_and_shelf_cards_at_940x620(
    app: QApplication,
    theme_name: str,
) -> None:
    view = MusicDynamicHomeView()
    matrix = MusicGenreMatrixWidget(expanded=False)
    shelf = MusicCardGridSection("榜单与甄选歌单", "无损精选", layout_mode="grid", cover_side=176, auto_height=True)
    try:
        cards = [
            FreePlaylistCard(
                card_id=f"c_{i}",
                source="wy",
                title=f"韩流与都市精选歌单 {i + 1}",
                subtitle="FLAC 无损精选曲目",
                category="kpop",
                badge="Hi-Res",
            )
            for i in range(6)
        ]
        shelf.set_cards(cards)
        view.set_genre_widget(matrix)
        view.set_charts_widget(shelf)
        view.set_active_genre_banner("K-Pop 韩流", playlist_count=6, genre_id="kpop")
        view.resize(940, 620)
        view.show()
        _flush(app)

        # Explicit 4-theme switch propagates to HomeView, GenreMatrix, and MusicCardGridSection
        view.apply_theme(theme_name)
        _flush(app)
        assert view._theme_name == theme_name
        assert matrix.palette_tokens()["theme_key"] == theme_name
        assert shelf.delegate._theme_name == theme_name

        # Verify shelf card palette contrast >= 4.5:1 for this theme
        pal = card_surface_palette(theme_name)
        assert wcag_contrast_ratio(pal["title_fg"], pal["card_bg"]) >= 4.5
        assert wcag_contrast_ratio(pal["sub_fg"], pal["card_bg"]) >= 4.5
        assert wcag_contrast_ratio(pal["play_fg"], pal["play_bg"]) >= 4.5

        # Verify zero horizontal overflow at narrow 940x620
        vp_w = view.scroll_area.viewport().width()
        assert view._scroll_content.width() <= vp_w
        for widget in (
            matrix,
            shelf,
            view.charts_header.genre_filter_bar,
            view.charts_header.active_genre_pill,
            view.charts_header.genre_radio_btn,
            view.charts_header.clear_filter_btn,
        ):
            tl = widget.mapTo(view.scroll_area.viewport(), QPoint(0, 0))
            assert tl.x() >= 0, f"{widget.objectName()} clipped left on {theme_name}"
            assert tl.x() + widget.width() <= vp_w + 1, f"{widget.objectName()} overflowed right on {theme_name}"

        # Verify zero vertical clipping & zero overlap in inline filter bar
        bar = view.charts_header.genre_filter_bar
        for ctrl in (
            view.charts_header.active_genre_pill,
            view.charts_header.genre_radio_btn,
            view.charts_header.clear_filter_btn,
        ):
            assert ctrl.contentsRect().height() >= QFontMetrics(ctrl.font()).height()
        rects = [
            QRect(ctrl.mapTo(bar, QPoint(0, 0)), ctrl.size())
            for ctrl in (
                view.charts_header.active_genre_pill,
                view.charts_header.genre_radio_btn,
                view.charts_header.clear_filter_btn,
            )
        ]
        for i in range(len(rects)):
            for j in range(i + 1, len(rects)):
                assert rects[i].intersected(rects[j]).isEmpty(), f"Overlap on {theme_name}: {rects[i]} vs {rects[j]}"
    finally:
        view.shutdown()
        view.close()
        view.deleteLater()
        _flush(app)


# ---------------------------------------------------------------------------
# 17. Zero hardware model branding & zero #hex QSS across all 3 modules + test
# ---------------------------------------------------------------------------
def test_m22_zero_hardware_model_branding_and_clean_qss_across_all_modules() -> None:
    checked_paths = (
        HOME_VIEW_PATH,
        GENRE_MATRIX_PATH,
        SHELF_CARDS_PATH,
        Path(__file__).resolve(),
    )
    brand_hits: list[str] = []
    for path in checked_paths:
        text = path.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), 1):
            if BANNED_MODEL_BRANDING_RE.search(line):
                brand_hits.append(f"{path.name}:{lineno}: {line.strip()}")
    assert not brand_hits, "Hardcoded hardware model strings found:\n" + "\n".join(brand_hits)

    for src_path in (HOME_VIEW_PATH, GENRE_MATRIX_PATH, SHELF_CARDS_PATH):
        src = src_path.read_text(encoding="utf-8")
        tree = ast.parse(src)
        hex_hits = [
            f"{src_path.name}:{node.lineno}: {node.value!r}"
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and HEX_LITERAL_RE.search(node.value)
        ]
        assert not hex_hits, "Hardcoded #hex color literals found:\n" + "\n".join(hex_hits)

