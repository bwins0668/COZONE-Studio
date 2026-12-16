"""v1.1.6 M19 tests: 6-Family x 24 Full-Genre dynamic exploration matrix UI."""
from __future__ import annotations

import ast
from pathlib import Path
import re
import sys
from types import ModuleType, SimpleNamespace

import pytest
from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPushButton, QWidget

from cozone.gui.studio import music_genre_matrix as MGM
from cozone.gui.studio.music_genre_matrix import (
    ALL_24_GENRES_FALLBACK,
    ALL_FAMILY_ID,
    COLLAPSE_TEXT,
    EXPAND_ALL_TEXT,
    GENRE_FAMILIES_FALLBACK,
    HIRES_BADGE_TEXT,
    MusicGenreMatrixWidget,
    RADIO_BUTTON_TEXT,
    RADIO_BUTTON_TOOLTIP,
)
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme, wcag_contrast_ratio
from tests import qt_helpers

REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO_ROOT / "cozone" / "gui" / "studio" / "music_genre_matrix.py"
HEX_LITERAL_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")

EXPECTED_24_GENRES: tuple[str, ...] = (
    "cpop",
    "cantopop",
    "western_pop",
    "jpop",
    "kpop",
    "indie",
    "classical",
    "jazz_blues",
    "audiophile_vocal",
    "new_age_ambient",
    "chamber_solo",
    "live_soundboard",
    "rock_metal",
    "folk_acoustic",
    "rnb_soul",
    "hiphop",
    "edm_synthwave",
    "city_pop_funk",
    "guofeng_folk",
    "gufeng_opera",
    "ost_score",
    "acg_anime",
    "game_ost",
    "podcast",
)

EXPECTED_FAMILY_TABS: tuple[tuple[str, str], ...] = (
    ("all", "全部曲风 (24)"),
    ("pop_region", "流行与地区"),
    ("hifi_instrumental", "发烧与器乐"),
    ("rock_groove", "摇滚与律动"),
    ("eastern_screen", "国风与银幕"),
)


@pytest.fixture(scope="module")
def app(request) -> QApplication:
    qapp = qt_helpers.qapp(request)
    studio_theme.apply("obsidian", app=qapp)
    return qapp


def _flush(qapp: QApplication, ticks: int = 4) -> None:
    for _ in range(ticks):
        qapp.processEvents()


def _make_matrix(
    qapp: QApplication,
    *,
    width: int = 1120,
    expanded: bool = False,
    theme_name: str = "obsidian",
    initial_genre: str = "",
) -> MusicGenreMatrixWidget:
    studio_theme.apply(theme_name, app=qapp)
    widget = MusicGenreMatrixWidget(expanded=expanded, initial_genre=initial_genre)
    widget.resize(width, widget.sizeHint().height())
    widget.show()
    _flush(qapp)
    widget.resize(width, max(widget.height(), widget.sizeHint().height()))
    _flush(qapp)
    return widget


def _destroy(widget: QWidget, qapp: QApplication) -> None:
    widget.close()
    widget.deleteLater()
    _flush(qapp, ticks=2)
    qt_helpers.flush_deferred_deletes()


def _rect_in(widget: QWidget, ancestor: QWidget) -> QRect:
    return QRect(widget.mapTo(ancestor, widget.rect().topLeft()), widget.size())


def test_fallback_catalog_has_exact_24_genres_and_4_families() -> None:
    assert len(ALL_24_GENRES_FALLBACK) == 24
    assert len(GENRE_FAMILIES_FALLBACK) == 4
    assert tuple(g.genre_id for g in ALL_24_GENRES_FALLBACK) == EXPECTED_24_GENRES
    assert len(set(g.genre_id for g in ALL_24_GENRES_FALLBACK)) == 24
    family_union = [gid for fam in GENRE_FAMILIES_FALLBACK for gid in fam.genre_ids]
    assert len(family_union) == 24
    assert set(family_union) == set(EXPECTED_24_GENRES)


def test_all_24_genres_reachable_across_family_tabs_and_expanded_all(app: QApplication) -> None:
    w = _make_matrix(app, expanded=False)
    try:
        # Verify all 5 top family tabs exist with expected Chinese titles.
        for fid, expected_label in EXPECTED_FAMILY_TABS:
            btn = w.tab_button(fid)
            assert btn is not None, f"Missing family tab {fid!r}"
            assert btn.text() == expected_label

        # Collect reachable genres across the 4 specific family tabs.
        reached: list[str] = []
        for fid, _label in EXPECTED_FAMILY_TABS[1:]:
            tab = w.tab_button(fid)
            assert tab is not None
            tab.click()
            _flush(app)
            vis = w.visible_genre_ids()
            assert len(vis) == 6, f"Expected 6 genres in {fid}, got {len(vis)}"
            for gid in vis:
                card = w.card_for_genre(gid)
                assert card is not None and not card.isHidden()
            reached.extend(vis)

        assert len(reached) == 24
        assert set(reached) == set(EXPECTED_24_GENRES)

        # Switching to expanded 'all' reveals all 24 cards simultaneously.
        w.set_expanded(True)
        _flush(app)
        assert w.active_family() == ALL_FAMILY_ID
        assert len(w.visible_genre_ids()) == 24
        assert set(w.visible_genre_ids()) == set(EXPECTED_24_GENRES)
        for gid in EXPECTED_24_GENRES:
            card = w.card_for_genre(gid)
            assert card is not None and not card.isHidden()
    finally:
        _destroy(w, app)


def test_family_tab_emits_family_changed_only_on_actual_change(app: QApplication) -> None:
    w = _make_matrix(app, expanded=False)
    events: list[str] = []
    w.family_changed.connect(events.append)
    try:
        # Clicking already-active 'all' does not emit duplicate signal.
        all_tab = w.tab_button("all")
        assert all_tab is not None
        all_tab.click()
        _flush(app)
        assert events == []

        for fid in ("pop_region", "hifi_instrumental", "rock_groove", "eastern_screen", "all"):
            tab = w.tab_button(fid)
            assert tab is not None
            tab.click()
            _flush(app)
        assert events == ["pop_region", "hifi_instrumental", "rock_groove", "eastern_screen", "all"]
    finally:
        _destroy(w, app)


def test_genre_selected_signal_and_active_state_via_click_and_keyboard(app: QApplication) -> None:
    w = _make_matrix(app, expanded=True)
    selected: list[str] = []
    w.genre_selected.connect(selected.append)
    try:
        assert w.active_genre() == ""

        classical_card = w.card_for_genre("classical")
        assert classical_card is not None
        QTest.mouseClick(classical_card, Qt.LeftButton, Qt.NoModifier, QPoint(16, 16))
        _flush(app)

        assert selected == ["classical"]
        assert w.active_genre() == "classical"
        assert classical_card.is_active() is True
        assert classical_card.property("active") is True

        # Keyboard Space selection on another genre updates active state cleanly.
        jazz_card = w.card_for_genre("jazz_blues")
        assert jazz_card is not None
        jazz_card.setFocus()
        QTest.keyClick(jazz_card, Qt.Key_Space)
        _flush(app)

        assert selected == ["classical", "jazz_blues"]
        assert w.active_genre() == "jazz_blues"
        assert jazz_card.is_active() is True
        assert classical_card.is_active() is False

        # Public setter supports explicit update, invalid ignore, and clear.
        w.set_active_genre("unknown_id_999")
        assert w.active_genre() == "jazz_blues"
        w.set_active_genre("guofeng_folk")
        assert w.active_genre() == "guofeng_folk"
        assert w.card_for_genre("guofeng_folk").is_active() is True
        w.set_active_genre("")
        assert w.active_genre() == ""
        assert w.card_for_genre("guofeng_folk").is_active() is False
    finally:
        _destroy(w, app)


def test_genre_radio_button_emits_radio_signal_without_double_select(app: QApplication) -> None:
    w = _make_matrix(app, expanded=True)
    selected: list[str] = []
    radios: list[str] = []
    w.genre_selected.connect(selected.append)
    w.genre_radio_requested.connect(radios.append)
    try:
        card = w.card_for_genre("audiophile_vocal")
        assert card is not None
        assert card.radio_btn.text() == RADIO_BUTTON_TEXT
        assert card.radio_btn.toolTip() == RADIO_BUTTON_TOOLTIP

        card.radio_btn.click()
        _flush(app)

        assert radios == ["audiophile_vocal"]
        assert selected == []
        assert w.active_genre() == "audiophile_vocal"
        assert card.is_active() is True
    finally:
        _destroy(w, app)


def test_expand_collapse_toggle_updates_visibility_and_preserves_active_genre(app: QApplication) -> None:
    w = _make_matrix(app, expanded=False)
    try:
        assert w.is_expanded() is False
        assert w.expand_toggle_btn.text() == EXPAND_ALL_TEXT
        assert len(w.visible_genre_ids()) == 8

        # Expand via button click -> all 24 visible, button switches to collapse copy.
        w.expand_toggle_btn.click()
        _flush(app)
        assert w.is_expanded() is True
        assert w.expand_toggle_btn.text() == COLLAPSE_TEXT
        assert len(w.visible_genre_ids()) == 24

        # Select a non-featured genre ('podcast'), then collapse -> stays visible!
        w.set_active_genre("podcast")
        w.expand_toggle_btn.click()
        _flush(app)
        assert w.is_expanded() is False
        assert w.expand_toggle_btn.text() == EXPAND_ALL_TEXT
        assert len(w.visible_genre_ids()) == 8
        assert "podcast" in w.visible_genre_ids()
        assert w.card_for_genre("podcast").is_active() is True
    finally:
        _destroy(w, app)


def test_hires_badge_shown_for_audiophile_genres_and_hidden_for_podcast(app: QApplication) -> None:
    w = _make_matrix(app, expanded=True)
    try:
        for gid in ("classical", "jazz_blues", "audiophile_vocal", "chamber_solo", "live_soundboard"):
            card = w.card_for_genre(gid)
            assert card is not None
            assert card.hires_badge.text() == HIRES_BADGE_TEXT
            assert not card.hires_badge.isHidden(), f"Expected Hi-Res badge visible on {gid}"

        for gid in ("podcast", "cpop", "kpop"):
            card = w.card_for_genre(gid)
            assert card is not None
            assert card.hires_badge.isHidden(), f"Expected Hi-Res badge hidden on {gid}"
    finally:
        _destroy(w, app)


def test_lazy_import_syncs_with_music_genre_taxonomy_module(
    app: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_mod = ModuleType("cozone.core.music_genre_taxonomy")
    fake_genres = [
        SimpleNamespace(
            genre_id=g.genre_id,
            family_id=g.family_id,
            title_zh=(g.title_zh if g.genre_id != "classical" else "古典交响乐"),
            short_label=g.short_label,
            subtitle_zh=(g.subtitle_zh if g.genre_id != "classical" else "同步自权威曲风库"),
            hifi_affinity=g.hifi_affinity,
        )
        for g in ALL_24_GENRES_FALLBACK
    ]
    fake_families = [
        SimpleNamespace(
            family_id=f.family_id,
            title_zh=f.title_zh,
            subtitle_zh=f.subtitle_zh,
            genre_ids=f.genre_ids,
        )
        for f in GENRE_FAMILIES_FALLBACK
    ]
    fake_mod.ALL_24_GENRES = tuple(fake_genres)
    fake_mod.GENRE_FAMILIES = tuple(fake_families)
    # Also simulate a pre-cached package attribute on cozone.core (post-M13 merge scenario).
    import cozone.core as core_pkg

    stale_mod = ModuleType("cozone.core.music_genre_taxonomy")
    stale_mod.ALL_24_GENRES = ALL_24_GENRES_FALLBACK
    stale_mod.GENRE_FAMILIES = GENRE_FAMILIES_FALLBACK
    monkeypatch.setattr(core_pkg, "music_genre_taxonomy", stale_mod, raising=False)
    monkeypatch.setitem(sys.modules, "cozone.core.music_genre_taxonomy", fake_mod)

    w = _make_matrix(app, expanded=True)
    try:
        card = w.card_for_genre("classical")
        assert card is not None
        assert card.title_label.text() == "古典交响乐"
        assert card.spec.subtitle_zh == "同步自权威曲风库"
        assert len(w.genre_ids()) == 24
    finally:
        _destroy(w, app)


@pytest.mark.parametrize("font_scale", [1.0, 1.5, 2.0])
def test_zero_vertical_cjk_clipping_at_100_150_and_200_percent_fonts(
    app: QApplication,
    font_scale: float,
) -> None:
    width = int(round(1140 * max(1.0, font_scale * 0.85)))
    w = _make_matrix(app, width=width, expanded=True, initial_genre="classical")
    try:
        base_font = QFont(w.font())
        base_pt = base_font.pointSizeF() if base_font.pointSizeF() > 0 else 9.5
        base_font.setPointSizeF(round(base_pt * font_scale, 2))
        w.setFont(base_font)
        _flush(app)
        w.resize(width, max(w.sizeHint().height(), w.minimumSizeHint().height()) + 24)
        _flush(app)

        fm_root = QFontMetrics(w.font())
        assert w.header_title.height() >= QFontMetrics(w.header_title.font()).height()
        assert w.header_caption.height() >= QFontMetrics(w.header_caption.font()).height()
        assert w.expand_toggle_btn.height() >= QFontMetrics(w.expand_toggle_btn.font()).height() + 4

        for fid, _label in EXPECTED_FAMILY_TABS:
            tab = w.tab_button(fid)
            assert tab is not None
            fm_tab = QFontMetrics(tab.font())
            assert tab.height() >= fm_tab.height() + 6, f"Tab {fid} clipped vertically at {font_scale}x"
            assert tab.width() >= fm_tab.horizontalAdvance(tab.text()) + 12

        for gid in EXPECTED_24_GENRES:
            card = w.card_for_genre(gid)
            assert card is not None and not card.isHidden()
            min_required = fm_root.height() * 2 + 20
            assert card.minimumHeight() >= min_required, (
                f"{gid} minHeight {card.minimumHeight()} < {min_required} at {font_scale}x"
            )
            assert card.height() >= min_required, (
                f"{gid} height {card.height()} < {min_required} at {font_scale}x"
            )
            assert card.title_label.height() >= QFontMetrics(card.title_label.font()).height()
            assert card.subtitle_label.height() >= QFontMetrics(card.subtitle_label.font()).height()
            fm_btn = QFontMetrics(card.radio_btn.font())
            assert card.radio_btn.height() >= fm_btn.height() + 4
            assert card.radio_btn.width() >= fm_btn.horizontalAdvance(RADIO_BUTTON_TEXT) + 12

            # Title and badge must never collide horizontally when badge is visible.
            if not card.hires_badge.isHidden():
                assert card.hires_badge.height() >= QFontMetrics(card.hires_badge.font()).height() + 2
                r_title = _rect_in(card.title_label, card)
                r_badge = _rect_in(card.hires_badge, card)
                assert r_title.intersected(r_badge).isEmpty()

            # Subtitle and radio button must not overlap.
            r_sub = _rect_in(card.subtitle_label, card)
            r_btn = _rect_in(card.radio_btn, card)
            assert r_sub.intersected(r_btn).isEmpty()
    finally:
        _destroy(w, app)


def test_responsive_grid_reflow_and_non_overlapping_cards(app: QApplication) -> None:
    w = _make_matrix(app, width=1160, expanded=True)
    try:
        col_counts: list[int] = []
        for width in (1160, 740, 480):
            w.resize(width, 960)
            _flush(app)
            w.resize(width, max(w.sizeHint().height(), 600))
            _flush(app)
            col_counts.append(w._current_cols)

            rects = [_rect_in(w.card_for_genre(gid), w) for gid in EXPECTED_24_GENRES]
            # Every card stays within horizontal bounds and no two cards overlap.
            for r in rects:
                assert r.left() >= 0 and r.right() <= w.width() + 2
            for i in range(len(rects)):
                for j in range(i + 1, len(rects)):
                    inter = rects[i].intersected(rects[j])
                    assert inter.isEmpty(), f"Cards overlapped at width={width}: {rects[i]} vs {rects[j]}"

        assert col_counts[0] == 4
        assert col_counts[1] <= 3
        assert col_counts[2] <= 2
    finally:
        _destroy(w, app)


@pytest.mark.parametrize("theme_name", STUDIO_THEMES)
def test_four_theme_wcag_contrast_above_4_5_and_live_theme_sync(
    app: QApplication,
    theme_name: str,
) -> None:
    w = _make_matrix(app, expanded=True, theme_name="obsidian", initial_genre="classical")
    try:
        # Both direct apply_theme and global studio_theme.apply sync the widget cleanly.
        studio_theme.apply(theme_name, app=app)
        _flush(app)
        assert w.palette_tokens()["theme_key"] == theme_name

        w.apply_theme(theme_name)
        pal = w.palette_tokens()
        assert pal["theme_key"] == theme_name

        pairs = [
            ("header", pal["header_fg"], pal["root_bg"]),
            ("caption", pal["caption_fg"], pal["root_bg"]),
            ("tab_idle", pal["tab_fg"], pal["tab_bg"]),
            ("tab_hover", pal["tab_hover_fg"], pal["tab_hover_bg"]),
            ("tab_active", pal["tab_active_fg"], pal["tab_active_bg"]),
            ("expand_idle", pal["expand_fg"], pal["expand_bg"]),
            ("expand_hover", pal["expand_fg"], pal["expand_hover_bg"]),
            ("card_title", pal["card_title_fg"], pal["card_bg"]),
            ("card_title_hover", pal["card_title_fg"], pal["card_hover_bg"]),
            ("card_sub", pal["card_sub_fg"], pal["card_bg"]),
            ("card_sub_hover", pal["card_sub_fg"], pal["card_hover_bg"]),
            ("card_active_title", pal["card_active_title_fg"], pal["card_active_bg"]),
            ("card_active_sub", pal["card_active_sub_fg"], pal["card_active_bg"]),
            ("badge", pal["badge_fg"], pal["badge_bg"]),
            ("badge_active", pal["badge_fg"], pal["badge_active_bg"]),
            ("radio_idle", pal["radio_fg"], pal["radio_bg"]),
            ("radio_hover", pal["radio_hover_fg"], pal["radio_hover_bg"]),
            ("radio_active", pal["radio_active_fg"], pal["radio_active_bg"]),
        ]
        for label, fg, bg in pairs:
            ratio = wcag_contrast_ratio(fg, bg)
            assert ratio >= 4.5, f"{theme_name} {label} contrast {ratio:.2f} < 4.5 ({fg} on {bg})"
    finally:
        studio_theme.apply("obsidian", app=app)
        _destroy(w, app)


def test_zero_hex_literals_in_source_and_qss_templates() -> None:
    src = MODULE_PATH.read_text(encoding="utf-8")
    hits = [
        f"L{idx}: {line.strip()}"
        for idx, line in enumerate(src.splitlines(), 1)
        if HEX_LITERAL_RE.search(line) and not line.lstrip().startswith("#")
    ]
    assert not hits, "Hardcoded #hex color literals found:\n" + "\n".join(hits)


def test_all_tooltips_static_and_runtime_at_most_20_non_whitespace_chars(app: QApplication) -> None:
    # Static AST check on every setToolTip call.
    src = MODULE_PATH.read_text(encoding="utf-8")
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
            assert len(compact) <= 20, f"L{node.lineno}: tooltip > 20 chars: {node.args[-1].value!r}"

    # Runtime check across every child widget in the 24-genre matrix.
    w = _make_matrix(app, expanded=True)
    try:
        checked = 0
        for child in [w, *w.findChildren(QWidget)]:
            tip = child.toolTip()
            if tip:
                checked += 1
                compact = re.sub(r"\s+", "", tip)
                assert len(compact) <= 20, f"Runtime tooltip > 20 chars on {child.objectName()}: {tip!r}"
        # At minimum: expand toggle + 5 tabs + 24 cards + 24 radio buttons.
        assert checked >= 54
    finally:
        _destroy(w, app)


def test_render_obsidian_and_paper_screenshots_distinct_and_non_blank(
    app: QApplication,
    tmp_path: Path,
) -> None:
    luminances: dict[str, float] = {}
    for theme_name, active_id in (("obsidian", "classical"), ("paper", "audiophile_vocal")):
        w = _make_matrix(app, width=1160, expanded=True, theme_name=theme_name, initial_genre=active_id)
        try:
            w.resize(1160, w.sizeHint().height() + 12)
            _flush(app)
            pm = w.grab()
            assert not pm.isNull() and pm.width() >= 1000 and pm.height() >= 450
            out = tmp_path / f"M19_genres_{theme_name}.png"
            assert pm.save(str(out), "PNG")
            assert out.is_file() and out.stat().st_size > 10_000

            img = pm.toImage()
            sample_lums = []
            for y in range(10, img.height() - 10, 40):
                for x in range(10, img.width() - 10, 40):
                    c = QColor(img.pixel(x, y))
                    sample_lums.append(0.2126 * c.redF() + 0.7152 * c.greenF() + 0.0722 * c.blueF())
            avg_lum = sum(sample_lums) / max(1, len(sample_lums))
            luminances[theme_name] = avg_lum
        finally:
            _destroy(w, app)

    assert luminances["obsidian"] < 0.20, f"Obsidian theme unexpectedly bright: {luminances['obsidian']:.3f}"
    assert luminances["paper"] > 0.75, f"Paper theme unexpectedly dark: {luminances['paper']:.3f}"
