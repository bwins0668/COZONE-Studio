"""v1.2.3 contract: two-theme simplification (Dark + Soft Sand Light) & WCAG AA/AAA guarantees."""

from __future__ import annotations

import pytest
from PySide6.QtWidgets import QApplication

from cozone.gui.studio.theme import (
    ACCENT_PRESETS,
    DARK_THEMES,
    STUDIO_THEMES,
    THEME_LABELS,
    TOKENS,
    resolve_studio_theme,
    resolved_tokens,
    studio_theme,
    wcag_contrast_ratio,
)


def test_only_two_studio_themes_obsidian_and_soft_sand_alabaster() -> None:
    assert STUDIO_THEMES == ("obsidian", "alabaster")
    assert DARK_THEMES == frozenset({"obsidian"})
    assert set(TOKENS.keys()) == {"obsidian", "alabaster"}
    assert set(THEME_LABELS.keys()) == {"system", "obsidian", "alabaster"}

    # Legacy saved theme names must gracefully normalize to Dark / Soft Sand Light.
    assert resolve_studio_theme("dark") == "obsidian"
    assert resolve_studio_theme("obsidian") == "obsidian"
    assert resolve_studio_theme("midnight") == "obsidian"
    assert resolve_studio_theme("light") == "alabaster"
    assert resolve_studio_theme("alabaster") == "alabaster"
    assert resolve_studio_theme("paper") == "alabaster"
    assert resolve_studio_theme("warm_paper") == "alabaster"
    assert resolve_studio_theme("warm") == "alabaster"
    assert resolve_studio_theme("soft_sand") == "alabaster"


def test_soft_sand_scheme5_tokens_eliminate_pure_white_glare_and_pass_wcag() -> None:
    tok = TOKENS["alabaster"]
    assert tok["bg"] == "#e4e1db"
    assert tok["surface"] == "#ebe8e2"
    assert tok["card"] == "#f1eee9"
    assert tok["card2"] == "#dbd7cf"
    assert tok["input"] == "#dfdbd3"
    assert tok["text"] == "#35322e"
    assert tok["muted"] == "#5c5750"
    assert tok["accent"] == "#4e5258"
    assert tok["accent_fg"] == "#f3f1ed"

    # Zero pure-white / stark-#fafafa glare on any primary surface token.
    for key in ("bg", "surface", "card", "card2", "input", "menu", "surface0", "surface1", "surface2"):
        assert tok[key].lower() not in {"#ffffff", "#fafafa", "#fefefe", "#fdfdfd"}, f"{key}={tok[key]}"

    # Text on bg/surface/card stays in the comfortable >= 7.0:1 AAA band without harsh 21:1 glare.
    for surf in ("bg", "surface", "card", "card2"):
        ratio = wcag_contrast_ratio(tok["text"], tok[surf])
        assert 7.0 <= ratio <= 12.5, f"text/{surf} contrast {ratio:.2f} outside comfortable AAA band"
        m_ratio = wcag_contrast_ratio(tok["muted"], tok[surf])
        assert m_ratio >= 4.5, f"muted/{surf} contrast {m_ratio:.2f} < 4.5"

    # All 2 themes x 6 accents meet WCAG AA >= 4.5:1 on buttons, text, and status badges.
    for theme_name in STUDIO_THEMES:
        for accent_key in ACCENT_PRESETS:
            rt = resolved_tokens(theme_name, accent_key)
            assert wcag_contrast_ratio(rt["accent_fg"], rt["accent"]) >= 4.5, f"{theme_name}/{accent_key} accent_fg"
            assert wcag_contrast_ratio(rt["accent_fg"], rt["accent_hover"]) >= 4.5, f"{theme_name}/{accent_key} hover"
            assert wcag_contrast_ratio(rt["ok"], rt["ok_bg"]) >= 4.5
            assert wcag_contrast_ratio(rt["warn"], rt["warn_bg"]) >= 4.5
            assert wcag_contrast_ratio(rt["err"], rt["err_bg"]) >= 4.5

    # Legacy alias passed into resolved_tokens maps cleanly instead of falling back to wrong polarity.
    assert resolved_tokens("paper")["bg"] == TOKENS["alabaster"]["bg"]
    assert resolved_tokens("midnight")["bg"] == TOKENS["obsidian"]["bg"]


def _ensure_qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app  # type: ignore[return-value]


def test_control_center_shows_only_system_dark_light_swatches_and_normalizes_legacy() -> None:
    qapp = _ensure_qapp()
    from types import SimpleNamespace
    from cozone.core.settings import Settings
    from cozone.gui.studio.page_control_center import ControlCenterPage

    host = SimpleNamespace(s=Settings())
    page = ControlCenterPage(host)
    try:
        vals = [sw.theme_val for sw in page._theme_swatches]
        assert vals == ["system", "dark", "light"]
        combo_vals = [page.theme_combo.itemData(i) for i in range(page.theme_combo.count())]
        assert combo_vals == ["system", "dark", "light"]

        # Legacy 'paper' setting normalizes cleanly to 'light' swatch.
        s = Settings()
        s.theme = "paper"
        page._populate_widgets_from(s)
        assert page.theme_combo.currentData() == "light"

        # Legacy 'midnight' setting normalizes cleanly to 'dark' swatch.
        s.theme = "midnight"
        page._populate_widgets_from(s)
        assert page.theme_combo.currentData() == "dark"
    finally:
        page.deleteLater()
        qapp.processEvents()
        studio_theme.apply("obsidian", app=qapp, accent="cobalt")
