"""C01: measure actual icon/text paint calls, rail-mapped hit targets, focus borders, and grouped scroll."""
from __future__ import annotations

import os
from pathlib import Path

from PySide6.QtCore import QPoint, QRect, QRectF, Qt
from PySide6.QtGui import QFontDatabase, QPainter
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from cozone.gui.studio import widgets
from tests.test_ebook_workspace_2359_gui import (
    _flush_qt,
    _isolated_ebook_env as _isolated_ebook_env,
    _make_studio_window,
    _teardown_window,
)


def _rail_rect(win, btn: widgets.NavRailButton) -> QRect:
    return QRect(btn.mapTo(win.nav_rail, QPoint(0, 0)), btn.size())


def test_c01_rail_paint_and_keyboard(tmp_path, monkeypatch, _isolated_ebook_env):
    app = QApplication.instance() or QApplication([])
    for name in ("msyh.ttc", "msyhbd.ttc", "segoeui.ttf", "seguisb.ttf"):
        if (path := Path("C:/Windows/Fonts") / name).is_file():
            QFontDatabase.addApplicationFont(str(path))
    win = _make_studio_window(app, tmp_path)
    paints: dict[widgets.NavRailButton, tuple[QRectF, QRectF]] = {}
    icons: dict[widgets.NavRailButton, QRectF] = {}

    class InspectPainter(QPainter):
        def drawPixmap(self, *args):  # noqa: N802
            if isinstance(self.device(), widgets.NavRailButton) and len(args) >= 3 and hasattr(args[2], "width"):
                x, y, pm = args[0], args[1], args[2]
                icons[self.device()] = QRectF(float(x), float(y), float(pm.width()), float(pm.height()))
            return super().drawPixmap(*args)

        def drawText(self, *args):  # noqa: N802
            if isinstance(self.device(), widgets.NavRailButton) and args[-1] == self.device()._short_label:
                rect, flags, text = args
                paints[self.device()] = (QRectF(rect), self.boundingRect(rect, flags, text))
            return super().drawText(*args)

    monkeypatch.setattr(widgets, "QPainter", InspectPainter)
    try:
        win.show()
        win.activateWindow()
        win.switch_workspace("grab")
        _flush_qt(app)
        for height in (620, 669, 670, 700, 759, 760):
            for collapsed in (True, False):
                win.resize(940, height)
                win._set_rail_collapsed(collapsed)
                control = win._nav_buttons["control"]
                control.setFocus(Qt.TabFocusReason)
                _flush_qt(app)
                assert win.height() == height and win._rail_collapsed == collapsed
                assert control.hasFocus() and control.isVisible()
                paints.clear()
                icons.clear()
                snap = win.grab()
                if base := os.getenv("V104_SHOTS"):
                    assert snap.save(str(Path(base) / f"C01-{height}-{'slim' if collapsed else 'wide'}.png"))
                visible = [b for b in win.nav_rail.findChildren(widgets.NavRailButton) if b.isVisible()]
                assert len(visible) == 14
                rail_boxes = [_rail_rect(win, b) for b in visible]
                for btn, rbox in zip(visible, rail_boxes):
                    assert btn.height() >= 28 and btn.width() >= 24
                    assert win.nav_rail.rect().contains(rbox), (height, collapsed, btn._short_label, rbox, win.nav_rail.rect())
                    assert not btn.icon().isNull()
                    assert btn.accessibleName().strip()
                    if collapsed:
                        rect, ink = paints[btn]
                        ic_rect = icons[btn]
                        assert QRectF(btn.rect()).contains(ic_rect), (btn._short_label, btn.rect(), ic_rect)
                        assert QRectF(btn.rect()).contains(ink), (btn._short_label, btn.rect(), ink)
                        assert rect.contains(ink)
                        assert ic_rect.bottom() <= ink.top() + 1.0, (btn._short_label, ic_rect, ink)
                    else:
                        assert btn.fontMetrics().height() + 4 <= btn.height()
                        assert btn.fontMetrics().horizontalAdvance(btn.text()) + btn.iconSize().width() + 24 < btn.width()
                assert not any(
                    a.intersects(b)
                    for i, a in enumerate(rail_boxes)
                    for j, b in enumerate(rail_boxes)
                    if i != j
                )

        # Grouped scroll under constrained height when MiniNowPlayingCard is active at 620px:
        # bottom system buttons remain pinned & unclipped while upper buttons keep full font height and auto-scroll on focus.
        win.resize(940, 620)
        win._set_rail_collapsed(True)
        win.mini_player.set_track_state("测试曲目", "测试歌手", True, True, progress_pct=42.0)
        win._apply_adaptive_rail_metrics()
        _flush_qt(app)
        assert win.mini_player.isVisible()
        control = win._nav_buttons["control"]
        assert win.nav_rail.rect().contains(_rail_rect(win, control))
        last_sub = win._nav_buttons["discover"]
        last_sub.setFocus(Qt.TabFocusReason)
        _flush_qt(app)
        vp = win._nav_scroll.viewport()
        vp_box = QRect(last_sub.mapTo(vp, QPoint(0, 0)), last_sub.size())
        assert vp.rect().contains(vp_box), (vp.rect(), vp_box)
        paints.clear()
        snap_scroll = win.grab()
        if base := os.getenv("V104_SHOTS"):
            assert snap_scroll.save(str(Path(base) / "C01-620-slim-grouped-scroll.png"))
        rect_ctrl, ink_ctrl = paints[control]
        assert QRectF(control.rect()).contains(ink_ctrl) and rect_ctrl.contains(ink_ctrl)

        QTest.mouseClick(control, Qt.LeftButton)
        _flush_qt(app)
        assert win._current_page == "control"
    finally:
        _teardown_window(app, win)
