"""v1.1.5 S01 regression suite: OmniBar top-left workspace button deduplication & fallback."""
from __future__ import annotations

import ast
import os
from pathlib import Path
import re
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics, QKeyEvent, QMouseEvent
from PySide6.QtWidgets import QApplication, QLabel, QLineEdit, QPushButton, QWidget

from cozone.core import settings as S
from cozone.gui.studio import omnibar as omnibar_mod
from cozone.gui.studio import theme as studio_theme_mod
from cozone.gui.studio.omnibar import (
    OmniBar,
    WorkspaceSwitcherPopover,
    _ensure_contrast,
    _rel_luminance,
    _wcag_contrast,
)
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush(app: QApplication, ticks: int = 4) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    for _ in range(ticks):
        app.processEvents()


def _make_stub_host(tmp_path: Path):
    sched = SimpleNamespace(
        paused=False,
        tasks={},
        total_speed=lambda: 0.0,
    )
    settings_obj = S.Settings(out_dir=str(tmp_path / "dl"))
    return SimpleNamespace(
        s=settings_obj,
        sched=sched,
        analyse_text=lambda _raw: {"count": 0, "platforms": [], "candidates": [], "needs_netdisk_code": False},
        unread_notice_count=lambda: 0,
    )


@pytest.fixture(autouse=True)
def _isolate_env(qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    prev_pref = studio_theme.preference
    prev_accent = studio_theme.accent_key
    prev_density = studio_theme.density
    prev_scale = studio_theme.scale_pct
    prev_reduced = studio_theme.reduced_motion
    prev_feel = studio_theme.motion_feel
    prev_font = QFont(qapp.font())

    app_root = tmp_path / "app"
    app_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(S, "app_dir", lambda: app_root)
    monkeypatch.setenv("OG_INTENT_PROBE", "0")
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_SKIP_ONBOARDING", "1")
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    try:
        yield
    finally:
        qapp.setFont(prev_font)
        studio_theme.apply(
            prev_pref,
            app=qapp,
            accent=prev_accent,
            density=prev_density,
            scale=prev_scale,
            reduced_motion=prev_reduced,
            motion_feel=prev_feel,
        )
        _flush(qapp)


def test_workspace_btn_hidden_by_default_when_nav_rail_visible(qapp: QApplication, tmp_path: Path) -> None:
    host_win = QWidget()
    host_win.resize(1280, 720)
    bar = OmniBar(_make_stub_host(tmp_path), host_win)
    bar.setGeometry(0, 0, 1280, bar.height())
    try:
        # Before show: explicit hidden flags must already reflect nav_rail_visible=True.
        assert bar._nav_rail_visible is True
        assert bar.workspace_btn.isHidden() is True
        assert bar._brand_chev.isHidden() is True
        assert bar.rail_btn.isHidden() is False
        assert bar.workspace_btn.isEnabled() is True

        host_win.show()
        _flush(qapp)

        # After show: only rail_btn is visible on the top-left.
        assert bar.rail_btn.isVisible() is True
        assert bar.workspace_btn.isVisible() is False
        assert bar._brand_chev.isVisible() is False

        # API compatibility across workspace switches while hidden.
        expected_titles = {
            "cinema": "影院",
            "live": "直播",
            "music": "音乐",
            "ebook": "电子书",
            "grab": "采集",
        }
        for ws_id, title in expected_titles.items():
            bar.set_workspace_mode(ws_id)
            _flush(qapp)
            assert bar._brand_title.text() == title
            assert bar.workspace_btn.isVisible() is False
            assert bar._brand_chev.isHidden() is True
            assert bar.input.isVisible() is (ws_id == "grab")

        # Programmatic click still emits workspace_toggle_clicked for backward compatibility.
        toggled: list[bool] = []
        bar.workspace_toggle_clicked.connect(lambda: toggled.append(True))
        bar.workspace_btn.click()
        _flush(qapp)
        assert toggled == [True]
    finally:
        bar.shutdown()
        host_win.close()
        host_win.deleteLater()
        _flush(qapp)


def test_nav_rail_hidden_fallback_shows_workspace_btn_and_popover(qapp: QApplication, tmp_path: Path) -> None:
    host_win = QWidget()
    host_win.resize(1024, 680)
    bar = OmniBar(_make_stub_host(tmp_path), host_win)
    bar.setGeometry(0, 0, 1024, bar.height())
    ws_pop = WorkspaceSwitcherPopover(host_win, bar.workspace_btn)
    ws_pop.visibility_changed.connect(bar.set_workspace_open)
    bar.workspace_toggle_clicked.connect(ws_pop.toggle)

    selected: list[str] = []
    ws_pop.workspace_selected.connect(selected.append)

    try:
        host_win.show()
        _flush(qapp)
        assert bar.workspace_btn.isVisible() is False

        # Switch to hidden-rail fallback mode: workspace_btn + chevron both become visible.
        bar.set_nav_rail_visible(False)
        _flush(qapp)
        assert bar._nav_rail_visible is False
        assert bar.workspace_btn.isHidden() is False
        assert bar.workspace_btn.isVisible() is True
        assert bar._brand_chev.isHidden() is False
        assert bar._brand_chev.isVisible() is True
        assert not bar._brand_chev.pixmap().isNull()

        # Click fallback workspace_btn -> opens WorkspaceSwitcherPopover cleanly inside host bounds.
        bar.workspace_btn.click()
        _flush(qapp)
        assert ws_pop.isVisible() is True
        assert bar.workspace_btn.isChecked() is True
        assert host_win.rect().contains(ws_pop.geometry())

        # Clicking outside dismisses popover cleanly without error (guards eventFilter regression).
        outside_press = QMouseEvent(
            QEvent.MouseButtonPress,
            QPointF(900.0, 500.0),
            QPointF(host_win.mapToGlobal(QPoint(900, 500))),
            Qt.LeftButton,
            Qt.LeftButton,
            Qt.NoModifier,
        )
        QApplication.sendEvent(host_win, outside_press)
        _flush(qapp)
        assert ws_pop.isVisible() is False
        assert bar.workspace_btn.isChecked() is False

        # Re-open and pick "ebook" workspace via popover item button.
        bar.workspace_btn.click()
        _flush(qapp)
        assert ws_pop.isVisible() is True
        ws_pop._item_btns["ebook"].click()
        _flush(qapp)
        assert selected == ["ebook"]
        assert ws_pop.isVisible() is False

        # Escape dismissal works in fallback mode too.
        bar.workspace_btn.click()
        _flush(qapp)
        assert ws_pop.isVisible() is True
        QApplication.sendEvent(ws_pop, QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier))
        _flush(qapp)
        assert ws_pop.isVisible() is False

        # Restoring left nav rail hides workspace_btn and chevron again.
        bar.set_nav_rail_visible(True)
        _flush(qapp)
        assert bar.workspace_btn.isHidden() is True
        assert bar.workspace_btn.isVisible() is False
        assert bar._brand_chev.isHidden() is True
    finally:
        ws_pop.dismiss()
        bar.shutdown()
        host_win.close()
        host_win.deleteLater()
        _flush(qapp)


def test_is_drag_region_expands_when_workspace_btn_hidden(qapp: QApplication, tmp_path: Path) -> None:
    host_win = QWidget()
    host_win.resize(1200, 680)
    bar = OmniBar(_make_stub_host(tmp_path), host_win)
    bar.set_frameless_controls(True)
    bar.set_workspace_mode("cinema")
    bar.setGeometry(0, 0, 1200, bar.height())

    try:
        host_win.show()
        _flush(qapp)

        mid_y = bar.height() // 2
        rail_geo = bar.rail_btn.geometry()

        # 1) Reveal fallback workspace_btn first so we know its exact occupied geometry.
        bar.set_nav_rail_visible(False)
        _flush(qapp)
        ws_geo = bar.workspace_btn.geometry()
        assert ws_geo.width() >= 84
        assert ws_geo.left() > rail_geo.right()

        # While workspace_btn is visible, clicking its center (or child label) must NOT drag.
        ws_center = ws_geo.center()
        assert bar.is_drag_region(ws_center) is False
        assert bar.is_drag_region(rail_geo.center()) is False
        drag_xs_with_btn = [x for x in range(0, bar.width(), 4) if bar.is_drag_region(QPoint(x, mid_y))]

        # 2) Hide workspace_btn when nav rail is visible: old workspace_btn footprint becomes draggable!
        bar.set_nav_rail_visible(True)
        _flush(qapp)
        assert bar.workspace_btn.isHidden() is True
        assert bar.is_drag_region(ws_center) is True
        assert bar.is_drag_region(QPoint(rail_geo.right() + 18, mid_y)) is True
        assert bar.is_drag_region(rail_geo.center()) is False
        assert bar.is_drag_region(bar.theme_btn.geometry().center()) is False

        drag_xs_dedup = [x for x in range(0, bar.width(), 4) if bar.is_drag_region(QPoint(x, mid_y))]
        assert len(drag_xs_dedup) > len(drag_xs_with_btn), (
            f"Expected expanded drag span when workspace_btn is hidden: "
            f"{len(drag_xs_dedup)} vs {len(drag_xs_with_btn)}"
        )

        # 3) Defensive check: even if childAt were to return hidden workspace_btn or its child label,
        #    is_drag_region() still never blocks caption dragging.
        orig_child_at = bar.childAt
        try:
            bar.childAt = lambda _pt: bar.workspace_btn  # type: ignore[method-assign]
            assert bar.is_drag_region(ws_center) is True
            bar.childAt = lambda _pt: bar._brand_title  # type: ignore[method-assign]
            assert bar.is_drag_region(ws_center) is True
        finally:
            bar.childAt = orig_child_at  # type: ignore[method-assign]
    finally:
        bar.shutdown()
        host_win.close()
        host_win.deleteLater()
        _flush(qapp)


def test_contrast_helpers_aliased_and_accurate(qapp: QApplication) -> None:
    assert callable(_rel_luminance)
    assert callable(_wcag_contrast)
    assert callable(_ensure_contrast)
    assert omnibar_mod._rel_luminance is studio_theme_mod.relative_luminance
    assert omnibar_mod._wcag_contrast is studio_theme_mod.wcag_contrast_ratio

    black = QColor(0, 0, 0)
    white = QColor(255, 255, 255)
    assert _rel_luminance(black) == pytest.approx(0.0, abs=1e-6)
    assert _rel_luminance(white) == pytest.approx(1.0, abs=1e-6)
    assert _wcag_contrast(black, white) == pytest.approx(21.0, rel=1e-3)
    assert _wcag_contrast(white, white) == pytest.approx(1.0, rel=1e-3)

    for theme_name in STUDIO_THEMES:
        studio_theme.apply(theme_name, app=qapp, accent="cobalt", density="comfortable", scale=100)
        bg_hex = studio_theme.token("surface")
        fg_hex = studio_theme.token("text")
        out = _ensure_contrast(fg_hex, bg_hex)
        assert _wcag_contrast(QColor(out), QColor(bg_hex)) >= 4.5
        # Low-contrast fg == bg must upgrade to >= 4.5:1 automatically.
        fixed = _ensure_contrast(bg_hex, bg_hex)
        assert _wcag_contrast(QColor(fixed), QColor(bg_hex)) >= 4.5
        # Invalid bg safely falls back without crashing.
        assert QColor(_ensure_contrast(fg_hex, "")).isValid()


@pytest.mark.parametrize("theme_name", STUDIO_THEMES)
def test_four_themes_dedup_and_fallback_zero_overlap_and_contrast(
    qapp: QApplication, tmp_path: Path, theme_name: str
) -> None:
    studio_theme.apply(theme_name, app=qapp, accent="cobalt", density="comfortable", scale=100)
    _flush(qapp)

    host_win = QWidget()
    host_win.resize(940, 620)
    bar = OmniBar(_make_stub_host(tmp_path), host_win)
    bar.set_compact(True)
    bar.set_workspace_mode("grab")
    bar.setGeometry(0, 0, 940, bar.height())

    try:
        host_win.show()
        for rail_vis in (True, False):
            bar.set_nav_rail_visible(rail_vis)
            _flush(qapp)
            assert bar.workspace_btn.isVisible() is (not rail_vis)
            vis_ctrls = [
                w
                for w in (
                    bar.rail_btn,
                    bar.workspace_btn,
                    bar.input,
                    bar.mini_btn,
                    bar.help_btn,
                    bar.theme_btn,
                )
                if w.isVisible()
            ]
            for ctrl in vis_ctrls:
                assert bar.rect().contains(ctrl.geometry()), (
                    f"[{theme_name} rail={rail_vis}] {ctrl.objectName()} overflows 940px bar: {ctrl.geometry()}"
                )
            for i, a in enumerate(vis_ctrls):
                for b in vis_ctrls[i + 1 :]:
                    assert not a.geometry().intersects(b.geometry()), (
                        f"[{theme_name} rail={rail_vis}] overlap: {a.geometry()} vs {b.geometry()}"
                    )
            if not rail_vis:
                fm = QFontMetrics(bar._brand_title.font())
                req_h = max(fm.height(), fm.boundingRect(bar._brand_title.text()).height())
                assert bar._brand_title.contentsRect().height() >= req_h
    finally:
        bar.shutdown()
        host_win.close()
        host_win.deleteLater()
        _flush(qapp)


def test_studio_window_hides_duplicate_workspace_btn_with_rail_visible(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cozone.gui.studio import window as window_mod

    monkeypatch.setattr(window_mod, "app_dir", lambda: tmp_path / "app")
    opts = S.Settings(out_dir=str(tmp_path / "downloads"))
    opts.check_updates = False
    opts.health_probe = False
    win = window_mod.StudioWindow(opts, start_in_tray=False, resume_restored=False)
    if getattr(win, "page_cinema", None) is not None and hasattr(win.page_cinema, "_init_load_timer"):
        win.page_cinema._init_load_timer.stop()

    try:
        win.resize(1280, 820)
        win.show()
        _flush(qapp, 6)

        assert win.nav_rail.isVisible() is True
        assert win.omnibar.rail_btn.isVisible() is True
        assert win.omnibar.workspace_btn.isVisible() is False
        assert win.omnibar._brand_chev.isHidden() is True
        assert win.omnibar._brand_title.text() == "影院"

        # Top-left strip immediately right of rail_btn is clean drag space.
        probe_pt = QPoint(win.omnibar.rail_btn.geometry().right() + 24, win.omnibar.height() // 2)
        assert win.omnibar.is_drag_region(probe_pt) is True

        # Fallback mode restores workspace_btn and allows switching via WorkspaceSwitcherPopover.
        win.omnibar.set_nav_rail_visible(False)
        _flush(qapp)
        assert win.omnibar.workspace_btn.isVisible() is True
        assert win.omnibar._brand_chev.isVisible() is True
        assert win.omnibar.is_drag_region(win.omnibar.workspace_btn.geometry().center()) is False

        win.omnibar.workspace_btn.click()
        _flush(qapp)
        assert win.workspace_popover.isVisible() is True
        win.workspace_popover._item_btns["grab"].click()
        _flush(qapp)
        assert win._current_workspace == "grab"
        assert win.omnibar._brand_title.text() == "采集"
        # Because StudioWindow's nav_rail is visible, switch_workspace re-syncs dedup state.
        assert win.omnibar.workspace_btn.isVisible() is False
    finally:
        win.shutdown()
        win.close()
        win.deleteLater()
        _flush(qapp, 6)


def test_omnibar_static_hygiene_zero_hex_and_short_tooltips() -> None:
    omni_path = Path(__file__).resolve().parents[1] / "cozone" / "gui" / "studio" / "omnibar.py"
    src = omni_path.read_text(encoding="utf-8")

    hex_pat = re.compile(r"#[0-9a-fA-F]{3,8}\b")
    hex_hits = [
        f"{lineno}: {line.strip()}"
        for lineno, line in enumerate(src.splitlines(), 1)
        if hex_pat.search(line)
    ]
    assert not hex_hits, "Hardcoded hex colors in omnibar.py:\n" + "\n".join(hex_hits)

    tree = ast.parse(src)
    long_tips: list[str] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "setToolTip"
            and node.args
            and isinstance(node.args[-1], ast.Constant)
            and isinstance(node.args[-1].value, str)
        ):
            visible = re.sub(r"\s+", "", node.args[-1].value)
            if len(visible) > 20:
                long_tips.append(f"L{node.lineno}: {node.args[-1].value!r} ({len(visible)} chars)")
    assert not long_tips, "Tooltips > 20 non-whitespace chars:\n" + "\n".join(long_tips)
