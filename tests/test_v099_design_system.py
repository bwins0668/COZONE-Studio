"""Offline regression suite for v0.99.0 Design System, QSS Cascade Fixes, Icons & Primitive Calmness."""
from __future__ import annotations

import os
import re

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QByteArray, QCoreApplication, QEvent, Qt
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QPushButton,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from cozone.gui.studio.theme import (
    ACCENT_PRESETS,
    DARK_THEMES,
    STUDIO_THEMES,
    TOKENS,
    _SVG_PATHS,
    build_studio_qss,
    hi_res_badge_spec,
    studio_pixmap,
    studio_theme,
)


NEW_ICONS_V099 = (
    "rotate_cw",
    "flip_h",
    "timer",
    "bookmark",
    "pip",
    "maximize",
    "minimize",
    "step_back",
    "step_forward",
    "subtitles",
    "file",
    "history",
)


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _flush_qt(app: QApplication) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    app.processEvents()


def _relative_luminance(hex_color: str) -> float:
    c = QColor(hex_color)
    return 0.2126 * c.redF() + 0.7152 * c.greenF() + 0.0722 * c.blueF()


@pytest.mark.parametrize("theme_name", STUDIO_THEMES)
def test_primary_pill_cascade_keeps_solid_pri_bg_across_all_themes(qapp, theme_name: str) -> None:
    prev_pref = studio_theme.preference
    prev_accent = studio_theme.accent_key
    prev_density = studio_theme.density
    prev_scale = studio_theme.scale_pct

    expected_bg = "#ffffff" if theme_name in DARK_THEMES else TOKENS[theme_name]["accent"]
    qss = build_studio_qss(theme_name)
    pill_pos = qss.find('QPushButton[pill="true"]')
    pri_pill_pos = qss.find('QPushButton[tier="primary"][pill="true"]')
    ghost_pill_pos = qss.find('QPushButton[tier="ghost"][pill="true"]')
    assert pill_pos >= 0
    assert pri_pill_pos > pill_pos, "Compound [tier='primary'][pill='true'] must follow [pill='true']"
    assert ghost_pill_pos > pill_pos, "Compound [tier='ghost'][pill='true'] must follow [pill='true']"

    host = QWidget()
    host.setObjectName("ogStudioRoot")
    try:
        studio_theme.apply(theme_name, app=qapp, accent="cobalt", density="comfortable", scale=100)
        lay = QHBoxLayout(host)
        btn = QPushButton("应用", host)
        btn.setProperty("tier", "primary")
        btn.setProperty("pill", True)
        btn.setFixedSize(84, 30)
        tbtn = QToolButton(host)
        tbtn.setText("工具")
        tbtn.setProperty("tier", "primary")
        tbtn.setProperty("pill", True)
        tbtn.setFixedSize(84, 30)
        lay.addWidget(btn)
        lay.addWidget(tbtn)
        host.show()
        qapp.processEvents()

        # Sample well inside the pill away from the centered text label and rounded corners.
        for widget in (btn, tbtn):
            img = widget.grab().toImage()
            assert img.pixelColor(10, 15).name() == expected_bg
    finally:
        host.close()
        host.deleteLater()
        studio_theme.apply(
            prev_pref,
            app=qapp,
            accent=prev_accent,
            density=prev_density,
            scale=prev_scale,
        )
        _flush_qt(qapp)


@pytest.mark.parametrize("icon_name", NEW_ICONS_V099)
def test_new_v099_svg_icons_exist_and_render_non_null_pixmaps(qapp, icon_name: str) -> None:
    assert icon_name in _SVG_PATHS
    body = _SVG_PATHS[icon_name]
    assert body.strip()

    try:
        from PySide6.QtSvg import QSvgRenderer

        svg_bytes = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
            f'stroke="#f4f4f6" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">{body}</svg>'
        ).encode("utf-8")
        assert QSvgRenderer(QByteArray(svg_bytes)).isValid()
    except ImportError:
        pass

    pm = studio_pixmap(icon_name, "#f4f4f6", size=18, dpr=2.0)
    assert not pm.isNull()
    assert pm.width() == 36 and pm.height() == 36
    img = pm.toImage()
    painted = sum(
        1
        for y in range(img.height())
        for x in range(img.width())
        if img.pixelColor(x, y).alpha() > 0
    )
    assert painted > 12, f"Icon {icon_name!r} rendered empty pixmap"


@pytest.mark.parametrize("theme_name", STUDIO_THEMES)
def test_qss_roles_tool_subtle_calm_surfaces_and_radius_grid(theme_name: str) -> None:
    qss = build_studio_qss(theme_name)

    required_selectors = (
        'QLabel[role="strong"]',
        'QLabel[role="danger"]',
        'QLabel[role="err"]',
        'QLabel[role="warn"]',
        'QLabel[role="ok"]',
        'QLabel[role="body"]',
        'QLabel[role="h1"]',
        'QLabel[role="h2"]',
        'QPushButton[chrome="tool"]',
        'QPushButton[tier="subtle"]',
        'QPushButton[tier="primary"][pill="true"]',
        'QPushButton[tier="ghost"][pill="true"]',
        "#studioNextBanner",
        'QTableView[chromeless="true"]',
        'QListView[chromeless="true"]',
        'QTreeWidget[chromeless="true"]',
        '"JetBrains Mono"',
        "QSplitter::handle",
        "QComboBox QAbstractItemView",
        "QTabWidget::pane",
        'QTabWidget[chromeless="true"]::pane',
        'studioModal="true"',
        "QMainWindow",
        "#studioNavRail",
    )
    for selector in required_selectors:
        assert selector in qss, f"Missing {selector!r} in build_studio_qss({theme_name!r})"

    # Calm flat surfaces: no vertical qlineargradient on cards or hero cards, no dashed empty state,
    # no thick 3px left toast accent stripe.
    card_block = re.search(r"QFrame#studioCard,\s*QFrame\[card=\"true\"\]\s*\{([^}]*)\}", qss)
    assert card_block and "qlineargradient" not in card_block.group(1)

    hero_block = re.search(r"QFrame#studioHeroCard\s*\{([^}]*)\}", qss)
    assert hero_block and "qlineargradient" not in hero_block.group(1)

    empty_block = re.search(r"QFrame#studioEmptyState\s*\{([^}]*)\}", qss)
    assert empty_block
    assert "dashed" not in empty_block.group(1)
    assert "background: transparent;" in empty_block.group(1)

    toast_block = re.search(r"QFrame#studioToast,\s*QFrame#studioToastCard\s*\{([^}]*)\}", qss)
    assert toast_block and "border-left:" not in toast_block.group(1)

    # 4-step radius grid (0/4/6/8/12px) plus true half-height pills/tracks (2/13/17/19px).
    allowed_radii = {0, 2, 4, 6, 8, 12, 13, 17, 19}
    found_radii = {int(m.group(1)) for m in re.finditer(r"border-radius:\s*(\d+)px", qss)}
    disallowed = found_radii - allowed_radii
    assert not disallowed, f"Off-grid border-radius values in {theme_name!r}: {sorted(disallowed)}"

    # Token locks preserved.
    assert TOKENS["obsidian"]["accent"] == "#f4f4f6"
    assert TOKENS["obsidian"]["console_rim"] == "#e4e4e7"
    assert ACCENT_PRESETS["cobalt"]["dark"]["accent"] == "#f4f4f6"


def test_label_roles_render_semantic_weight_and_color_inside_ogstudio(qapp) -> None:
    prev_pref = studio_theme.preference
    win = QMainWindow()
    win.setObjectName("ogStudio")
    try:
        studio_theme.apply("obsidian", app=qapp, accent="cobalt")
        central = QWidget(win)
        win.setCentralWidget(central)
        lay = QVBoxLayout(central)

        strong_lbl = QLabel("Strong", central)
        strong_lbl.setProperty("role", "strong")
        err_lbl = QLabel("Error", central)
        err_lbl.setProperty("role", "err")
        danger_lbl = QLabel("Danger", central)
        danger_lbl.setProperty("role", "danger")
        lay.addWidget(strong_lbl)
        lay.addWidget(err_lbl)
        lay.addWidget(danger_lbl)

        win.show()
        qapp.processEvents()

        assert strong_lbl.font().weight() >= 600
        assert danger_lbl.font().weight() >= 600

        # Confirm err label actually draws reddish err token pixels inside #ogStudio.
        img = err_lbl.grab().toImage()
        has_reddish = any(
            img.pixelColor(x, y).red() > img.pixelColor(x, y).blue() + 30
            for y in range(img.height())
            for x in range(img.width())
        )
        assert has_reddish, "QLabel[role='err'] inside #ogStudio must not be overridden to plain text color"
    finally:
        win.close()
        win.deleteLater()
        studio_theme.apply(prev_pref, app=qapp)
        _flush_qt(qapp)


def test_hi_res_badge_spec_adapts_contrast_between_obsidian_and_alabaster(qapp) -> None:
    prev_pref = studio_theme.preference
    samples = (
        ("DSD64 / DSF", "DSD"),
        ("FLAC | 96kHz/24bit", "Hi-Res"),
        ("WAV 无损", "无损"),
        ("MP3 320k", "320k"),
        ("VIP 专享", "VIP"),
    )
    try:
        studio_theme.apply("obsidian", app=qapp)
        dark_specs = {}
        for raw, expected_lbl in samples:
            spec = hi_res_badge_spec(raw)
            assert spec is not None and spec[0] == expected_lbl
            dark_specs[expected_lbl] = spec
        assert hi_res_badge_spec("MP3 128k") is None

        studio_theme.apply("alabaster", app=qapp)
        light_specs = {}
        for raw, expected_lbl in samples:
            spec = hi_res_badge_spec(raw)
            assert spec is not None and spec[0] == expected_lbl
            light_specs[expected_lbl] = spec
        assert hi_res_badge_spec("MP3 128k") is None

        for label in ("DSD", "Hi-Res", "无损", "320k", "VIP"):
            dark_fg = dark_specs[label][1]
            light_fg = light_specs[label][1]
            assert dark_fg.lower() != light_fg.lower(), f"{label} foreground did not adapt to light theme"
            assert _relative_luminance(dark_fg) > 0.55, f"Dark fg {dark_fg} too dim for obsidian"
            assert _relative_luminance(light_fg) < 0.42, f"Light fg {light_fg} too bright for alabaster"
    finally:
        studio_theme.apply(prev_pref, app=qapp)
        _flush_qt(qapp)


def test_studio_card_interactive_flag_controls_console_hover(qapp) -> None:
    from cozone.gui.studio.motion import ConsoleHoverController
    from cozone.gui.studio.widgets import StudioCard

    static_card = StudioCard()
    interactive_card = StudioCard(interactive=True)
    try:
        assert static_card._console_hover is None
        assert isinstance(interactive_card._console_hover, ConsoleHoverController)
        # Rendering both cards offscreen must succeed cleanly.
        for card in (static_card, interactive_card):
            card.resize(220, 120)
            pm = card.grab()
            assert not pm.isNull()
    finally:
        static_card.close()
        static_card.deleteLater()
        interactive_card.close()
        interactive_card.deleteLater()
        _flush_qt(qapp)


def test_primitives_de_ai_ified_toast_empty_drop_and_palette(qapp) -> None:
    from cozone.gui.studio.widgets import (
        AnimatedNavRail,
        DropZoneOverlay,
        EmptyState,
        NavRailButton,
        PillSegment,
        _ToastItem,
    )
    from cozone.gui.studio.widgets_palette import GlobalCommandPalette

    host = QWidget()
    host.resize(640, 420)
    try:
        # 1. _ToastItem uses vector close icon and no noisy countdown bar
        toast = _ToastItem(host, "保存成功", level="ok", duration_ms=3000)
        assert toast._close_btn.text() == ""
        assert not toast._close_btn.icon().isNull()
        assert toast.wants_bar_tick() is False
        assert toast.step_bar() is False
        toast._timer.stop()

        # 2. EmptyState retains all locked attributes and uses calm transparent icon badge
        empty = EmptyState("暂无内容", "稍后重试", icon_name="inbox", parent=host)
        for attr in ("title_lbl", "sub_lbl", "icon_badge", "action_btn", "secondary_btn", "_btn_wrap", "set_content"):
            assert hasattr(empty, attr)
        assert "border-radius: 24px" not in empty.icon_badge.styleSheet()
        assert not empty.icon_badge.pixmap().isNull()

        # 3. DropZoneOverlay paints translucent veil without throwing & without duplicate DashLine
        ov = DropZoneOverlay(host)
        ov.setGeometry(0, 52, 640, 368)
        ov._veil_t = 1.0
        img = QImage(640, 368, QImage.Format_ARGB32)
        img.fill(Qt.transparent)
        ov.render(img)
        assert img.pixelColor(4, 4).alpha() > 0
        # Edge where the old duplicate DashLine used to be drawn (x=16, y=100) should match veil color.
        assert img.pixelColor(16, 100) == img.pixelColor(4, 4)

        # 4. PillSegment, AnimatedNavRail, NavRailButton render cleanly
        seg = PillSegment([("a", "一"), ("b", "二")], host)
        seg.resize(160, 32)
        assert not seg.grab().isNull()

        rail = AnimatedNavRail(host)
        rail.resize(180, 200)
        nav_btn = NavRailButton("影院", rail)
        nav_btn.setCheckable(True)
        nav_btn.setChecked(True)
        nav_btn.setGeometry(8, 12, 164, 38)
        nav_btn.show()
        rail.set_active_button(nav_btn, animate=False)
        assert not rail.grab().isNull()

        # 5. GlobalCommandPalette preserves empty placeholderText & non-empty accessibleName
        pal = GlobalCommandPalette(host, lambda: [("打开设置", "Ctrl+,", lambda: None)])
        assert pal._input.placeholderText() == ""
        assert bool(pal._input.accessibleName().strip())
    finally:
        host.close()
        host.deleteLater()
        _flush_qt(qapp)


def test_toast_banner_clear_and_hide_stop_all_timers(qapp) -> None:
    from PySide6.QtCore import QTimer

    from cozone.gui.studio.widgets import ToastBanner

    host = QWidget()
    host.resize(640, 420)
    toast = ToastBanner(host)
    try:
        host.show()
        toast.flash("消息一", duration_ms=5000, level="info")
        toast.flash("消息二", duration_ms=5000, level="ok")
        qapp.processEvents()
        assert toast.active_count == 2
        assert any(t.isActive() for t in toast.findChildren(QTimer))

        # Hiding stops active toast timers immediately.
        toast.hide()
        qapp.processEvents()
        assert not any(t.isActive() for t in toast.findChildren(QTimer))

        # Re-flash (capped at MAX_VISIBLE=3) and clear(): stops timers, clears items, hides banner.
        toast.flash("消息三", duration_ms=5000, level="warn")
        toast.flash("消息四", duration_ms=5000, level="err")
        qapp.processEvents()
        assert toast.active_count == 3
        toast.clear()
        _flush_qt(qapp)
        assert toast.active_count == 0
        assert toast.isHidden() is True
        assert not any(t.isActive() for t in toast.findChildren(QTimer))
    finally:
        toast.clear()
        host.close()
        host.deleteLater()
        _flush_qt(qapp)


def test_widget_theme_changed_bindings_unbind_cleanly_on_destroy(qapp) -> None:
    import gc

    from PySide6.QtCore import SIGNAL

    from cozone.gui.studio.widgets import (
        DropZoneOverlay,
        KpiMetricCard,
        StatusBadge,
        _BackdropScrim,
    )

    prev_pref = studio_theme.preference
    sig = SIGNAL("theme_changed(QString)")
    base_receivers = studio_theme.receivers(sig)

    host = QWidget()
    host.resize(400, 300)
    try:
        badge = StatusBadge("OK", "ok", host)
        scrim = _BackdropScrim(host)
        drop = DropZoneOverlay(host)
        kpi = KpiMetricCard("速率", "12 MB/s", "实时", role="accent", parent=host)
        assert studio_theme.receivers(sig) >= base_receivers + 4

        # Live theme switch works while widgets exist.
        studio_theme.apply("alabaster", app=qapp)
        qapp.processEvents()
        assert badge.text() == "OK"
        assert kpi.value_lbl.text() == "12 MB/s"
        assert scrim is not None and drop is not None

        # Destroy host + children: every weakref binding unbinds on destroyed.
        host.close()
        host.deleteLater()
        del badge, scrim, drop, kpi, host
        _flush_qt(qapp)
        gc.collect()
        _flush_qt(qapp)

        assert studio_theme.receivers(sig) == base_receivers
        # Subsequent theme switches must not raise on deleted wrappers.
        studio_theme.apply("paper", app=qapp)
        studio_theme.apply("obsidian", app=qapp)
        qapp.processEvents()
    finally:
        studio_theme.apply(prev_pref, app=qapp)
        _flush_qt(qapp)
