"""v1.1.5 S02 tests: Two-tier AnimatedNavRail/NavRailButton hierarchy, NavSectionHeader & Command Palette polish."""
from __future__ import annotations

import ast
import os
from pathlib import Path
import re
import sys

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPalette
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QVBoxLayout,
    QWidget,
)

from cozone.gui.studio import widgets as widgets_mod
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme
from cozone.gui.studio.widgets import AnimatedNavRail, NavRailButton, NavSectionHeader
from cozone.gui.studio.widgets_palette import GlobalCommandPalette, classify_command_entry

REPO_ROOT = Path(__file__).resolve().parents[1]
TOOLS_DIR = str(REPO_ROOT / "tools")
if TOOLS_DIR not in sys.path:
    sys.path.insert(0, TOOLS_DIR)

import release_gate  # type: ignore[import-not-found]
import studio_visual_audit as sva  # type: ignore[import-not-found]


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush(app: QApplication, ticks: int = 4) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    for _ in range(ticks):
        app.processEvents()


def _make_demo_rail(theme_name: str, *, collapsed: bool) -> tuple[QWidget, AnimatedNavRail, dict[str, NavRailButton], NavSectionHeader]:
    studio_theme.apply(theme_name, accent="cobalt", density="comfortable", scale=100, reduced_motion=True)
    host = QWidget()
    host.resize(320, 720)
    lay = QHBoxLayout(host)
    lay.setContentsMargins(0, 0, 0, 0)
    lay.setSpacing(0)

    rail = AnimatedNavRail(host)
    rail.setFixedWidth(68 if collapsed else 208)
    rlay = QVBoxLayout(rail)
    rlay.setContentsMargins(8 if collapsed else 12, 10, 8 if collapsed else 10, 10)
    rlay.setSpacing(4)

    btns: dict[str, NavRailButton] = {}
    for key, label, short, icon_name in (
        ("cinema", "影院", "影院", "film"),
        ("live", "直播", "直播", "tv"),
        ("music", "音乐", "音乐", "music"),
        ("grab", "采集", "采集", "download"),
        ("ebook", "电子书", "电子书", "book"),
    ):
        b = NavRailButton("" if collapsed else f"  {label}", rail)
        b.setCheckable(True)
        b.set_nav_tier("primary")
        b.set_short_label(short)
        b.set_collapsed(collapsed)
        b.setFixedHeight(42 if collapsed else 36)
        b.setIconSize(QSize(18, 18))
        b.setProperty("_icon_name", icon_name)
        b.setIcon(studio_theme.icon(icon_name, role="accent" if key == "cinema" else "muted", size=18))
        b.setChecked(key == "cinema")
        rlay.addWidget(b)
        btns[key] = b

    sec_hdr = NavSectionHeader("影院分类", rail)
    sec_hdr.set_collapsed(collapsed)
    rlay.addWidget(sec_hdr)

    for key, label, short, icon_name in (
        ("cinema_discover", "热映片库", "片库", "grid"),
        ("cinema_watch", "在线播放", "播放", "play"),
        ("cinema_watchlist", "追剧与历史", "追剧", "star"),
        ("cinema_sources", "免登片源", "片源", "layers"),
    ):
        b = NavRailButton("" if collapsed else f"  {label}", rail)
        b.setCheckable(True)
        b.set_nav_tier("secondary")
        b.set_short_label(short)
        b.set_collapsed(collapsed)
        b.setFixedHeight(42 if collapsed else 36)
        b.setIconSize(QSize(18, 18))
        b.setProperty("_icon_name", icon_name)
        b.setIcon(studio_theme.icon(icon_name, role="text" if key == "cinema_discover" else "muted", size=18))
        b.setChecked(key == "cinema_discover")
        if key == "cinema_watch":
            b.set_live_playing(True)
        rlay.addWidget(b)
        btns[key] = b

    rlay.addStretch(1)

    for key, label, short, icon_name in (
        ("update", "检查更新", "更新", "upgrade"),
        ("accounts", "账号与会员", "账号", "user"),
        ("control", "控制中心", "设置", "settings"),
    ):
        b = NavRailButton("" if collapsed else f"  {label}", rail)
        b.setCheckable(key == "control")
        b.set_nav_tier("utility")
        b.set_short_label(short)
        b.set_collapsed(collapsed)
        b.setFixedHeight(42 if collapsed else 36)
        b.setIconSize(QSize(18, 18))
        b.setProperty("_icon_name", icon_name)
        b.setIcon(studio_theme.icon(icon_name, role="muted", size=18))
        rlay.addWidget(b)
        btns[key] = b

    lay.addWidget(rail)
    lay.addStretch(1)
    rail.set_active_button(btns["cinema_discover"], animate=False)
    return host, rail, btns, sec_hdr


# ---------------------------------------------------------------------------
# 1. NavRailButton tier API, slim dock icon sizing, expanded indent & live dot
# ---------------------------------------------------------------------------
def test_nav_rail_button_tier_defaults_validation_and_properties(qapp: QApplication) -> None:
    btn = NavRailButton("热映片库")
    try:
        assert btn.nav_tier == "secondary"
        assert btn.property("nav_tier") == "secondary"
        assert btn.expanded_left_indent() == 8
        assert btn.dock_icon_size() == 16
        assert btn.live_playing is False

        btn.set_nav_tier("primary")
        assert btn.nav_tier == "primary"
        assert btn.property("nav_tier") == "primary"
        assert btn.expanded_left_indent() == 0
        assert btn.dock_icon_size() == 19

        btn.set_nav_tier("UTILITY")
        assert btn.nav_tier == "utility"
        assert btn.expanded_left_indent() == 0
        assert btn.dock_icon_size() == 16

        btn.set_live_playing(True)
        assert btn.live_playing is True
        assert btn.property("live_playing") is True
        btn.set_live_playing(False)
        assert btn.live_playing is False

        with pytest.raises(ValueError):
            btn.set_nav_tier("invalid_tier")
    finally:
        btn.deleteLater()
        _flush(qapp)


def test_nav_rail_two_tier_dock_and_expanded_paint_geometry(qapp: QApplication, monkeypatch: pytest.MonkeyPatch) -> None:
    icon_rects: dict[NavRailButton, QRectF] = {}
    text_fonts: dict[NavRailButton, QFont] = {}
    text_rects: dict[NavRailButton, QRectF] = {}
    ellipses: dict[NavRailButton, list[QRectF]] = {}
    capsule_pens: dict[NavRailButton, list[int]] = {}

    class _SpyPainter(QPainter):
        def drawPixmap(self, *args):  # noqa: N802
            dev = self.device()
            if isinstance(dev, NavRailButton) and len(args) >= 3 and hasattr(args[2], "width"):
                x, y, pm = args[0], args[1], args[2]
                dpr = max(1.0, float(pm.devicePixelRatio() or 1.0))
                icon_rects[dev] = QRectF(float(x), float(y), float(pm.width()) / dpr, float(pm.height()) / dpr)
            return super().drawPixmap(*args)

        def drawText(self, *args):  # noqa: N802
            dev = self.device()
            if isinstance(dev, NavRailButton) and len(args) >= 3 and isinstance(args[0], QRectF):
                text_fonts[dev] = QFont(self.font())
                text_rects[dev] = QRectF(args[0])
            return super().drawText(*args)

        def drawEllipse(self, *args):  # noqa: N802
            dev = self.device()
            if isinstance(dev, NavRailButton) and len(args) == 1 and isinstance(args[0], QRectF):
                ellipses.setdefault(dev, []).append(QRectF(args[0]))
            return super().drawEllipse(*args)

        def drawRoundedRect(self, *args):  # noqa: N802
            dev = self.device()
            if isinstance(dev, NavRailButton) and len(args) >= 1 and isinstance(args[0], QRectF):
                capsule_pens.setdefault(dev, []).append(int(self.pen().style().value))
            return super().drawRoundedRect(*args)

    monkeypatch.setattr(widgets_mod, "QPainter", _SpyPainter)

    # A. Slim 68px dock mode
    host_dock, rail_dock, btns_dock, _hdr_dock = _make_demo_rail("obsidian", collapsed=True)
    host_dock.show()
    _flush(qapp)
    try:
        rail_dock.grab()
        pri = btns_dock["cinema"]
        sec = btns_dock["cinema_discover"]
        watch = btns_dock["cinema_watch"]
        util = btns_dock["control"]

        # Primary checked: 19px icon, bold caption, bordered elevated capsule
        assert icon_rects[pri].width() == pytest.approx(19.0, abs=0.5)
        assert icon_rects[pri].height() == pytest.approx(19.0, abs=0.5)
        assert text_fonts[pri].weight() >= QFont.Weight.Bold
        assert int(Qt.PenStyle.SolidLine.value) in capsule_pens.get(pri, [])

        # Secondary checked: 16px icon, soft pill highlight (NoPen), DemiBold caption
        assert icon_rects[sec].width() == pytest.approx(16.0, abs=0.5)
        assert icon_rects[sec].height() == pytest.approx(16.0, abs=0.5)
        assert text_fonts[sec].weight() == QFont.Weight.DemiBold
        assert int(Qt.PenStyle.SolidLine.value) not in capsule_pens.get(sec, [])

        # Utility: 16px icon, calm normal weight
        assert icon_rects[util].width() == pytest.approx(16.0, abs=0.5)
        assert text_fonts[util].weight() == QFont.Weight.Normal

        # Live playing indicator dot on cinema_watch: crisp 6x6 dot painted
        watch_dots = ellipses.get(watch, [])
        assert any(abs(r.width() - 6.0) < 0.1 and abs(r.height() - 6.0) < 0.1 for r in watch_dots)
        assert not ellipses.get(sec, [])

        # Live dot + numeric badge never collide in slim dock mode
        watch.set_badge(5, "accent")
        ellipses.clear()
        rail_dock.grab()
        watch_dots_with_badge = ellipses.get(watch, [])
        dot_6 = next(r for r in watch_dots_with_badge if abs(r.width() - 6.0) < 0.1)
        dot_8 = next(r for r in watch_dots_with_badge if abs(r.width() - 8.0) < 0.1)
        assert not dot_6.intersects(dot_8)
    finally:
        host_dock.close()
        host_dock.deleteLater()
        _flush(qapp)

    # B. Expanded 208px rail mode
    icon_rects.clear()
    text_fonts.clear()
    text_rects.clear()
    ellipses.clear()
    capsule_pens.clear()
    host_exp, rail_exp, btns_exp, _hdr_exp = _make_demo_rail("alabaster", collapsed=False)
    host_exp.show()
    _flush(qapp)
    try:
        rail_exp.grab()
        pri = btns_exp["cinema"]
        sec = btns_exp["cinema_discover"]
        watch = btns_exp["cinema_watch"]
        util = btns_exp["control"]

        # Exact 8px left content indent for secondary vs primary/utility in expanded mode
        assert icon_rects[pri].left() == pytest.approx(11.0, abs=0.5)
        assert icon_rects[sec].left() == pytest.approx(19.0, abs=0.5)
        assert icon_rects[sec].left() - icon_rects[pri].left() == pytest.approx(8.0, abs=0.5)
        assert icon_rects[util].left() == pytest.approx(11.0, abs=0.5)

        assert text_fonts[pri].weight() >= QFont.Weight.Bold
        assert text_fonts[sec].weight() == QFont.Weight.DemiBold
        assert text_fonts[util].weight() == QFont.Weight.Normal

        # Live playing indicator dot on expanded button: 6x6 vertically centered on right
        watch_dots = ellipses.get(watch, [])
        dot_6 = next(r for r in watch_dots if abs(r.width() - 6.0) < 0.1 and abs(r.height() - 6.0) < 0.1)
        assert abs(dot_6.center().y() - (watch.height() / 2.0)) <= 1.0
        assert dot_6.right() <= watch.width() - 6.0
    finally:
        host_exp.close()
        host_exp.deleteLater()
        _flush(qapp)


# ---------------------------------------------------------------------------
# 2. NavSectionHeader expanded label vs collapsed 22x2 capsule & 4-theme WCAG
# ---------------------------------------------------------------------------
def test_nav_section_header_modes_divider_geometry_and_4_theme_wcag(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    drawn_capsules: list[QRectF] = []

    class _SpyHeaderPainter(QPainter):
        def drawRoundedRect(self, *args):  # noqa: N802
            if isinstance(self.device(), NavSectionHeader) and len(args) >= 1 and isinstance(args[0], QRectF):
                drawn_capsules.append(QRectF(args[0]))
            return super().drawRoundedRect(*args)

    monkeypatch.setattr(widgets_mod, "QPainter", _SpyHeaderPainter)

    host, rail, _btns, hdr = _make_demo_rail("obsidian", collapsed=False)
    host.show()
    _flush(qapp)
    try:
        assert isinstance(hdr, QLabel)
        assert hdr.section_title == "影院分类"
        assert hdr.text() == "影院分类"
        assert hdr.accessibleName() == "影院分类"
        assert hdr.collapsed is False
        assert hdr.height() >= hdr.fontMetrics().height() + 4

        # Verify WCAG >= 4.5:1 across all 4 studio themes on theme_changed
        for th in STUDIO_THEMES:
            studio_theme.apply(th, accent="cobalt", density="comfortable", scale=100, reduced_motion=True)
            _flush(qapp)
            fg = hdr.palette().color(QPalette.ColorRole.WindowText)
            bg = QColor(studio_theme.token("surface"))
            ratio = sva.contrast_ratio(fg, bg)
            assert ratio >= 4.5, f"NavSectionHeader contrast too low in {th}: {ratio:.2f}"
            assert fg.name().lower() == studio_theme.token("muted").lower()

        # Switch to collapsed 68px dock mode: hides text and paints centered 22x2 capsule divider
        rail.setFixedWidth(68)
        hdr.set_collapsed(True)
        _flush(qapp)
        assert hdr.collapsed is True
        assert hdr.text() == ""
        assert hdr.section_title == "影院分类"
        assert hdr.accessibleName() == "影院分类"

        drawn_capsules.clear()
        hdr.grab()
        assert len(drawn_capsules) == 1
        cap = drawn_capsules[0]
        assert cap.width() == pytest.approx(22.0, abs=0.1)
        assert cap.height() == pytest.approx(2.0, abs=0.1)
        assert abs(cap.center().x() - hdr.width() / 2.0) <= 0.6
        assert abs(cap.center().y() - hdr.height() / 2.0) <= 0.6

        # Updating label while collapsed preserves collapsed divider and updates text upon expansion
        hdr.setText("直播分类")
        assert hdr.text() == ""
        assert hdr.section_title == "直播分类"
        hdr.set_collapsed(False)
        assert hdr.text() == "直播分类"
    finally:
        host.close()
        host.deleteLater()
        _flush(qapp)


# ---------------------------------------------------------------------------
# 3. AnimatedNavRail tier-aware gliding bar metrics
# ---------------------------------------------------------------------------
def test_animated_nav_rail_bar_metrics_follow_active_button_tier(qapp: QApplication) -> None:
    host, rail, btns, _hdr = _make_demo_rail("obsidian", collapsed=False)
    host.show()
    _flush(qapp)
    try:
        assert rail._bar_metrics_for(btns["cinema"]) == (3.0, 18.0)
        assert rail._bar_metrics_for(btns["cinema_discover"]) == (2.5, 14.0)
        assert rail._bar_metrics_for(btns["control"]) == (2.2, 12.0)

        rail.set_active_button(btns["cinema"], animate=False)
        assert rail._bar_y == pytest.approx(rail._button_bar_y(btns["cinema"]), abs=0.5)
        rail.set_active_button(btns["control"], animate=False)
        assert rail._bar_y == pytest.approx(rail._button_bar_y(btns["control"]), abs=0.5)
    finally:
        host.close()
        host.deleteLater()
        _flush(qapp)


# ---------------------------------------------------------------------------
# 4. Command Palette two-tier group labels/badges & 4-theme WCAG >= 4.5:1
# ---------------------------------------------------------------------------
def test_command_palette_two_tier_classification_and_wcag_all_4_themes(qapp: QApplication) -> None:
    assert classify_command_entry("影院", "Ctrl+Shift+1") == ("workspace", "工作区", "工作区")
    assert classify_command_entry("采集工作区", "Ctrl+Shift+4") == ("workspace", "工作区", "工作区")
    assert classify_command_entry("采集", "Ctrl+Shift+4") == ("workspace", "工作区", "工作区")
    assert classify_command_entry("电子书", "⌘⇧5") == ("workspace", "工作区", "工作区")
    assert classify_command_entry("采集", "Ctrl+1") == ("subview", "子视图", "子视图")
    assert classify_command_entry("影院 · 追剧与历史", "追剧单与观看进度续播") == ("subview", "子视图", "子视图")
    assert classify_command_entry("聚合书城", "电子书 · 多源全本检索") == ("subview", "子视图", "子视图")
    assert classify_command_entry("控制中心", "Ctrl+7") == ("utility", "工具与设置", "工具")
    assert classify_command_entry("主题 · 深色", "Obsidian") == ("utility", "工具与设置", "工具")

    sample = [
        ("影院", "Ctrl+Shift+1", lambda: None),
        ("直播", "Ctrl+Shift+2", lambda: None),
        ("影院 · 追剧与历史", "追剧单与观看进度续播", lambda: None),
        ("全网搜源", "Ctrl+2", lambda: None),
        ("控制中心", "Ctrl+7", lambda: None),
        ("主题 · 深色", "Obsidian", lambda: None),
    ]

    host = QWidget()
    host.resize(820, 620)
    host.show()
    pal = GlobalCommandPalette(host, sample)
    try:
        for th in STUDIO_THEMES:
            studio_theme.apply(th, accent="cobalt", density="comfortable", scale=100, reduced_motion=True)
            pal.popup()
            _flush(qapp)

            assert [h.text() for h in pal._group_headers] == ["工作区", "子视图", "工具与设置"]
            assert [b.text() for b in pal._tier_badges] == ["工作区", "工作区", "子视图", "子视图", "工具", "工具"]
            # Sub-view rows carry subtle 8px left content indent vs workspace rows
            ws_margins = pal._row_btns[0].layout().contentsMargins()
            sub_margins = pal._row_btns[2].layout().contentsMargins()
            assert sub_margins.left() - ws_margins.left() == 8

            # Verify WCAG >= 4.5:1 on every group header, tier badge, and shortcut pill
            card_bg = QColor(studio_theme.token("card"))
            for hdr in pal._group_headers:
                decls = sva._parse_stylesheet_cached(hdr.styleSheet())
                fg = sva.parse_qss_color(decls[0].decls["color"])
                assert fg is not None
                ratio = sva.contrast_ratio(fg, card_bg)
                assert ratio >= 4.5, f"Palette group header contrast < 4.5 in {th}: {ratio:.2f}"

            for badge in pal._tier_badges:
                decls = sva._parse_stylesheet_cached(badge.styleSheet())
                fg = sva.parse_qss_color(decls[0].decls["color"])
                bg = sva.parse_qss_color(decls[0].decls["background"])
                assert fg is not None and bg is not None
                ratio = sva.contrast_ratio(fg, bg)
                assert ratio >= 4.5, f"Palette tier badge ({badge.text()}) contrast < 4.5 in {th}: {ratio:.2f}"

            for hint_lbl in pal._hint_labels:
                if hint_lbl.objectName() == "studioShortcutPill":
                    decls = sva._parse_stylesheet_cached(hint_lbl.styleSheet())
                    fg = sva.parse_qss_color(decls[0].decls["color"])
                    bg = sva.parse_qss_color(decls[0].decls["background"])
                    assert fg is not None and bg is not None
                    ratio = sva.contrast_ratio(fg, bg)
                    assert ratio >= 4.5, f"Shortcut pill contrast < 4.5 in {th}: {ratio:.2f}"

            pal.dismiss()
            _flush(qapp)
    finally:
        pal.close()
        pal.deleteLater()
        host.close()
        host.deleteLater()
        _flush(qapp)


# ---------------------------------------------------------------------------
# 5. Static hygiene: zero #hex in QSS, short tooltips, zero forbidden disclosure
# ---------------------------------------------------------------------------
def test_owned_files_have_zero_hex_in_qss_and_zero_forbidden_disclosure() -> None:
    hex_re = re.compile(r"#[0-9a-fA-F]{3,8}\b")
    for rel in ("cozone/gui/studio/widgets.py", "cozone/gui/studio/widgets_palette.py"):
        src = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert not release_gate.FORBIDDEN_DISCLOSURE_RE.findall(src), f"Forbidden disclosure hit in {rel}"
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "setStyleSheet":
                for arg in node.args:
                    for sub in ast.walk(arg):
                        if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                            # Exclude Qt objectName selectors like #studioShortcutPill (identifiers starting with non-hex or >8)
                            for m in hex_re.finditer(sub.value):
                                start = m.start()
                                prefix = sub.value[max(0, start - 8) : start]
                                if prefix.endswith(("QLabel", "QWidget", "QFrame", "QPushButton")):
                                    continue
                                raise AssertionError(f"Hardcoded #hex literal {m.group(0)!r} in {rel}:{node.lineno}")
