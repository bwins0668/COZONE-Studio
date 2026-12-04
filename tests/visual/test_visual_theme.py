"""v0.16 pixel tests of the theme (C15, in the default suite, milliseconds each): what ``gui.theme`` paints, measured
in device pixels at DPR 1.0 and 1.5 in both themes.

* ``paint_progress`` at 25 % / 75 % fills the LEFT part of the track at the full bar height (no full-width row - the
  v0.15 bar grew from the bottom), the rest is the track; the busy block moves between two frames 400 ms apart and
  stays at about a fifth of the track; on a selected row the fill stands >= 3:1 out from the selection.
* Unchecked check boxes and text / number / date boxes have an edge >= 3:1 against the window.
* The glyph icons reach >= 3:1 against the window (with the Windows icon font loaded); the 内核 badge is red.
* ``style_table``: a selected row has no base-coloured vertical line and carries the accent bar at its left.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest
from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QColor, QFontDatabase, QPalette, QStandardItem, QStandardItemModel
from PySide6.QtWidgets import (QApplication, QCheckBox, QDateEdit, QLineEdit, QPlainTextEdit, QSpinBox, QStyle,
                               QStyleOptionButton, QTableView, QVBoxLayout, QWidget)

from cozone.gui import icons
from cozone.gui import theme as T
from tests import qt_helpers
from tests.visual import pixels as px

CELL = (141, 17)                  # the progress cell of the task table (G1's size at 100 %)
THEMES = ("light", "dark")


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture(params=THEMES)
def theme_name(request):
    T.apply(request.param)
    yield request.param
    T.apply("light")


def _track(dpr: float) -> QRect:
    return px.device_rect(T.bar_track(QRect(0, 0, *CELL), dpr).toRect(), dpr)


def _bar(value, *, dpr, role="accent", phase=None, selected=False):
    bg = T.token("sel" if selected else "surface")
    return px.render(lambda p, r: T.paint_progress(p, r, value=value, role=role, phase=phase, selected=selected),
                     CELL, dpr=dpr, bg=bg)


# ====================================================================== progress bar
@pytest.mark.parametrize("dpr", px.DPRS)
@pytest.mark.parametrize("value", [0.25, 0.75])
def test_progress_fills_the_left_part_at_full_bar_height(theme_name, dpr, value):
    img = _bar(value, dpr=dpr)
    fill = T.progress_fill("accent")
    is_fill = lambda c: px.near(c, fill, 10)  # noqa: E731
    track = _track(dpr)
    mid = track.center().y()
    cols = px.filled_columns(img, is_fill, mid)
    assert cols, (theme_name, dpr, value, "no fill at all")
    run = px.runs(cols)[0]
    assert len(px.runs(cols)) == 1, (theme_name, dpr, value, px.runs(cols))
    assert abs(run[0] - track.left()) <= 1, ("the fill starts at the left end of the track", run, track)
    share = (run[1] - run[0] + 1) / track.width()
    assert abs(share - value) <= 0.05, (theme_name, dpr, value, share)
    # the full bar height inside the fill (a column in its middle), and never a full-width row
    x = (run[0] + run[1]) // 2
    rows = px.column_rows(img, is_fill, x)
    assert len(rows) == round(T.BAR_H * dpr), (theme_name, dpr, value, rows)
    assert px.full_rows(img, is_fill) == [], "a full-width filled row: the bar grows from the bottom again"
    # right of the fill: the track
    tx = min(track.right() - 2, run[1] + 3 + round(0.05 * track.width()))
    assert px.near(px.color_at(img, tx, mid), T.track_color(), 10)


@pytest.mark.parametrize("dpr", px.DPRS)
def test_busy_block_moves_and_stays_small(theme_name, dpr):
    fill = T.progress_fill("accent")
    is_fill = lambda c: px.near(c, fill, 10)  # noqa: E731

    def paint_at(p, r, t):
        T.paint_progress(p, r, value=None, role="accent", phase=T.busy_phase(t))

    a, b = px.frames(paint_at, CELL, t0=0.0, dt=0.4, dpr=dpr, bg=T.token("surface"))
    assert px.differing_pixels(a, b) > 0, "two frames 400 ms apart are the same"
    track = _track(dpr)
    for img in (a, b):
        cols = px.filled_columns(img, is_fill, track.center().y())
        assert cols and len(px.runs(cols)) == 1
        share = len(cols) / track.width()
        assert 0.12 <= share <= 0.25, (theme_name, dpr, share)
    # neither a value nor a phase: the track alone
    idle = _bar(None, dpr=dpr)
    assert px.matching(idle, is_fill) == []


@pytest.mark.parametrize("role", ["accent", "ok", "warn", "error", "muted"])
def test_fill_stands_out_on_the_track_and_on_a_selected_row(theme_name, role):
    fill = T.progress_fill(role)
    assert px.contrast(fill, T.track_color()) >= 3.0, (theme_name, role)
    assert px.contrast(T.progress_fill(role, selected=True), T.token("sel")) >= 3.0, (theme_name, role)
    end = px.contrast(T.progress_fill(role, selected=True), T.track_color(selected=True))
    assert end >= 3.0, (theme_name, role, "the end of the fill against the selected row's track")
    img = _bar(0.5, dpr=1.5, role=role, selected=True)
    mid = _track(1.5).center().y()
    assert px.filled_columns(img, lambda c: px.near(c, T.progress_fill(role, selected=True), 10), mid)


# ====================================================================== pills and dots
@pytest.mark.parametrize("selected", [False, True])
def test_status_pills_and_platform_dots_reach_3_to_1(theme_name, selected):
    row = T.token("sel" if selected else "surface")
    for status, role in T.STATUS_ROLE.items():
        fg, bg = T.pill_colors(role, selected)
        assert px.contrast(fg, bg) >= 3.0, (theme_name, status, fg.name(), bg.name())
    for key in ("instagram", "x", "threads", "weibo", "bilibili", "douyin", "tiktok", "xiaohongshu", "youtube", "bt"):
        assert px.contrast(T.dot_color(key), row) >= 3.0, (theme_name, key)
    font = QApplication.font()
    img = px.render(lambda p, r: T.paint_pill(p, r, "下载中", "accent", font=font, selected=selected), (90, 32),
                    dpr=1.5, bg=row)
    _fg, bg = T.pill_colors("accent", selected)
    assert px.matching(img, lambda c: px.near(c, bg, 6)), "the pill's tint is painted"


# ====================================================================== edges of check boxes and inputs
@pytest.mark.parametrize("dpr", px.DPRS)
def test_check_box_and_input_edges_reach_3_to_1(theme_name, dpr):
    host = QWidget()
    lay = QVBoxLayout(host)
    cb = QCheckBox("日期范围")
    controls = [QLineEdit("abc"), QSpinBox(), QDateEdit(), QPlainTextEdit("x")]
    lay.addWidget(cb)
    for w in controls:
        lay.addWidget(w)
    host.resize(260, 220)
    host.setAttribute(Qt.WA_DontShowOnScreen, True)
    host.show()
    QApplication.processEvents()
    try:
        win = host.palette().color(QPalette.Window)
        img = px.render_widget(host, dpr=dpr, bg=win)
        opt = QStyleOptionButton()
        opt.initFrom(cb)
        ind = cb.style().subElementRect(QStyle.SE_CheckBoxIndicator, opt, cb).translated(cb.pos())
        ratio = px.strongest_contrast(img, px.ring(px.device_rect(ind, dpr), 2), win)
        assert ratio >= 3.0, (theme_name, dpr, "check box", round(ratio, 2))
        for w in controls:
            r = px.device_rect(w.geometry(), dpr)
            ratio = px.strongest_contrast(img, px.ring(r, max(1, round(dpr))), win)
            assert ratio >= 3.0, (theme_name, dpr, type(w).__name__, round(ratio, 2))
    finally:
        host.close()
        host.deleteLater()


# ====================================================================== glyph icons
def _icon_font_files() -> list[Path]:
    fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    return [p for p in (fonts / "SegoeIcons.ttf", fonts / "segmdl2.ttf") if p.exists()]


@pytest.fixture
def icon_font():
    files = _icon_font_files()
    if not files:
        pytest.skip("no Windows icon font on this machine")
    ids = [QFontDatabase.addApplicationFont(str(f)) for f in files]
    icons.refresh()
    try:
        if icons.family() is None:
            pytest.skip("the icon font did not load on this platform")
        yield icons.family()
    finally:
        for i in ids:
            if i >= 0:
                QFontDatabase.removeApplicationFont(i)
        icons.refresh()


TOOLBAR = ("folder_open", "sync", "library", "contact", "settings", "pause", "play", "retry", "broom", "log",
           "health", "kernel", "more", "search", "download", "import", "paste", "sliders", "close")


@pytest.mark.parametrize("dpr", px.DPRS)
def test_glyph_icons_reach_3_to_1(theme_name, dpr, icon_font):
    win = T.token("bg")
    for name in TOOLBAR:
        img = px.composite_icon(icons.icon(name), 16, win, dpr=dpr)
        ink = px.matching(img, lambda c: not px.near(c, win, 2))
        assert len(ink) >= 6, (theme_name, name, "no glyph painted")
        ratio = px.strongest_contrast(img, ink, win)
        assert ratio >= 3.0, (theme_name, dpr, name, round(ratio, 2))
    # the 内核 update badge: a red dot at the top right
    img = px.composite_icon(icons.icon("kernel", badge=True), 16, win, dpr=dpr)
    corner = QRect(img.width() // 2, 0, img.width() - img.width() // 2, img.height() // 2)
    reds = px.matching(img, lambda c: px.hue_class(c) == "red", corner)
    assert len(reds) >= 4, (theme_name, dpr, "no badge")


# ====================================================================== tables
def test_style_table_selected_row_has_no_base_line_and_an_accent_bar(theme_name):
    model = QStandardItemModel(6, 4)
    for r in range(6):
        for c in range(4):
            model.setItem(r, c, QStandardItem("" if c else f"行 {r}"))
    view = QTableView()
    view.setModel(model)
    view.setSelectionBehavior(QTableView.SelectRows)
    T.style_table(view)
    view.resize(420, 260)
    view.setAttribute(Qt.WA_DontShowOnScreen, True)
    view.show()
    QApplication.processEvents()
    try:
        assert view.verticalHeader().defaultSectionSize() == T.ROW_H["standard"] and not view.showGrid()
        view.selectRow(2)
        QApplication.processEvents()
        img = px.render_widget(view, dpr=1.0)
        vp = view.viewport()
        row = view.visualRect(model.index(2, 0)).translated(vp.pos())
        base = vp.palette().color(QPalette.Base)
        sel = T.token("sel")
        y0, y1 = row.top() + 2, row.bottom() - 2
        for x in range(vp.x() + 8, vp.x() + vp.width() - 2):
            col = [px.color_at(img, x, y) for y in range(y0, y1 + 1)]
            assert not all(px.near(c, base, 3) for c in col), ("a base-coloured line in the selected row", x)
        assert px.near(px.color_at(img, vp.x() + 20, row.center().y() - 6), sel, 6)
        bar = [px.color_at(img, vp.x() + 3, row.center().y() + d) for d in (-3, 0, 3)]
        assert all(px.near(c, T.token("sel_line"), 40) for c in bar), [c.name() for c in bar]
    finally:
        view.close()
        view.deleteLater()


def test_unchecked_box_is_visible_on_the_window_colour(theme_name):
    """The audit's case: dark, unchecked, on the window colour - the box edge alone (not its label)."""
    cb = QCheckBox("")
    cb.resize(24, 24)
    cb.setAttribute(Qt.WA_DontShowOnScreen, True)
    cb.show()
    QApplication.processEvents()
    try:
        win = QColor(T.token("bg"))
        img = px.render_widget(cb, dpr=1.5, bg=win)
        ratio = px.strongest_contrast(img, px.matching(img, lambda c: True), win)
        assert ratio >= 3.0, (theme_name, round(ratio, 2))
    finally:
        cb.close()
        cb.deleteLater()
