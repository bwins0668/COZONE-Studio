"""v0.16 G1 pixel tests of the main window's task table (in the default suite): what the 进度 / 状态 / 平台 cells paint,
measured in device pixels at DPR 1.0 and 1.5 in both themes.

* 进度 with a known share (a single work) fills the LEFT part of its track (±0.05) and never a whole row below 80 %;
  its text sits right of the bar.
* A profile fed a gallery-dl-like event stream (the total grows by one for every file found, so it is always about
  「done + downloading」) never shows a share while it runs: a sliding block of at most a quarter of the track that
  moves between two frames 400 ms apart; only the done event makes it a full green bar (amber when the listing was cut).
* 获取中 (nothing found yet): no 「%」, two frames differ.
* Colours by display status: 失败 red (hue 0 ± 15°), 完成 green, 不完整 / 部分失败 amber, 已暂停 grey; on a selected row
  every fill stands >= 3:1 out from the selection and from the track; pills and platform dots >= 3:1.
* A selected row of the real table has no base-coloured vertical line.
"""
from __future__ import annotations

import time

import pytest
from PySide6.QtCore import QModelIndex, QRect, Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QApplication, QStyle, QStyleOptionViewItem

from cozone.core import task_display as TD
from cozone.core.models import TaskSpec
from cozone.core.scheduler import CANCELED, DONE, FAILED, PAUSED, QUEUED, RUNNING, TaskState
from cozone.gui import task_model as TM
from cozone.gui import theme as T
from tests import qt_helpers
from tests.visual import pixels as px

THEMES = ("light", "dark")
CELLS = ((208, 32), (141, 17))            # the 进度 column at 100 % (G1's layout), the audit's measuring cell


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture(params=THEMES)
def theme_name(request):
    T.apply(request.param)
    yield request.param
    T.apply("light")


def _st(kind="single", status=RUNNING, platform="instagram", url="https://www.instagram.com/p/DQ7aBcDe/", **fields):
    st = TaskState(spec=TaskSpec(url=url, platform=platform, kind=kind, out_dir="x"))
    st.status = status
    for k, v in fields.items():
        setattr(st, k, v)
    return st


class _Index:
    """What a delegate asks of its index: the task (UserRole) and the display text."""

    def __init__(self, st, text=""):
        self.st, self.text = st, text

    def data(self, role=Qt.DisplayRole):
        return self.st if role == Qt.UserRole else self.text


def _paint(delegate, st, cell, *, dpr, selected=False, text="", now=None):
    bg = T.token("sel" if selected else "surface")
    if now is not None:
        delegate.clock = lambda: now

    def paint(p, r):
        opt = QStyleOptionViewItem()
        opt.rect = QRect(0, 0, *cell)
        opt.font = QApplication.font()
        opt.palette = QApplication.palette()
        opt.state = QStyle.State_Enabled | (QStyle.State_Selected if selected else QStyle.State_None)
        delegate.paint(p, opt, _Index(st, text))
    return px.render(paint, cell, dpr=dpr, bg=bg)


def _track(cell, dpr) -> QRect:
    bar, _slot = TM.progress_layout(QRect(0, 0, *cell))
    return px.device_rect(T.bar_track(bar, dpr).toRect(), dpr)


def _fill_cols(img, track, colour):
    return px.filled_columns(img, lambda c: px.near(c, colour, 12), track.center().y())


# ====================================================================== a known share
@pytest.mark.parametrize("dpr", px.DPRS)
@pytest.mark.parametrize("cell", CELLS)
@pytest.mark.parametrize("value", [0.25, 0.75])
def test_ratio_fills_the_left_part_of_the_track(theme_name, dpr, cell, value):
    st = _st(total=4, ok=int(value * 4))                       # a single work: the share is known
    assert TD.progress_mode(st) == "ratio" and TD.progress_value(st) == pytest.approx(value)
    img = _paint(TM.ProgressDelegate(), st, cell, dpr=dpr)
    track = _track(cell, dpr)
    fill = T.progress_fill("accent")
    cols = _fill_cols(img, track, fill)
    assert cols and len(px.runs(cols)) == 1, (theme_name, dpr, cell, value, px.runs(cols))
    run = px.runs(cols)[0]
    assert abs(run[0] - track.left()) <= 1, ("the fill starts at the left end", run, track)
    share = (run[1] - run[0] + 1) / track.width()
    assert abs(share - value) <= 0.05, (theme_name, dpr, cell, value, share)
    is_fill = lambda c: px.near(c, fill, 12)  # noqa: E731
    assert px.full_rows(img, is_fill, track.left(), track.right()) == [], "a whole filled row below 80 %"
    assert px.near(px.color_at(img, track.right() - 2, track.center().y()), T.track_color(), 12)
    # the text 「25%」 is right of the bar, never on it
    ink = px.matching(img, lambda c: px.near(c, T.token("text"), 40), QRect(0, 0, img.width(), img.height()))
    assert ink and min(x for x, _y in ink) > track.right(), "the percentage sits right of the bar"


# ====================================================================== count mode, fed like gallery-dl
def _apply(st, ev) -> None:
    """The scheduler's handling of the worker events that move the bar (core/scheduler.py ``_run`` / ``_finish``)."""
    t = ev["t"]
    if t == "total":
        st.total = max(st.total, int(ev["n"]))
    elif t == "file":
        setattr(st, ev["status"], getattr(st, ev["status"]) + 1)
        st.total = max(st.total, st.finished)
    elif t == "done":
        st.status, st.incomplete = DONE, bool(ev.get("incomplete"))
        st.message = ("不完整：" if st.incomplete else "") + f"完成：新下载 {st.ok}，已存在 {st.skip}"


def _gallery_dl_stream(n=40, inflight=3, incomplete=False):
    """gallery-dl's way: add_total(1) for every file it finds, then the download (a few run at once) reports it."""
    out = []
    for i in range(n):
        out.append({"t": "total", "n": i + 1})
        if i >= inflight:
            out.append({"t": "file", "status": "ok" if i % 5 else "skip"})
    out += [{"t": "file", "status": "ok"}] * inflight
    out.append({"t": "done", "ok": 0, "skip": 0, "fail": 0, "incomplete": incomplete})
    return out


@pytest.mark.parametrize("dpr", px.DPRS)
@pytest.mark.parametrize("incomplete", [False, True])
def test_count_mode_never_fakes_a_share_until_done(theme_name, dpr, incomplete):
    cell = CELLS[0]
    st = _st(kind="profile", url="https://www.instagram.com/travel.lens/")
    delegate = TM.ProgressDelegate()
    track = _track(cell, dpr)
    fill = T.progress_fill("accent")
    seen = 0
    for k, ev in enumerate(_gallery_dl_stream(incomplete=incomplete)):
        _apply(st, ev)
        if ev["t"] == "done":
            break
        if k % 7:
            continue
        assert TD.progress_mode(st) in ("count", "busy"), (k, st.total, st.finished)
        a = _paint(delegate, st, cell, dpr=dpr, now=0.0)
        b = _paint(delegate, st, cell, dpr=dpr, now=0.4)
        for img in (a, b):
            cols = _fill_cols(img, track, fill)
            assert cols and max(len(range(r0, r1 + 1)) for r0, r1 in px.runs(cols)) <= 0.25 * track.width(), \
                (k, "a share is painted while the list is still read")
        assert px.differing_pixels(a, b) > 0, "the block must move between two frames 400 ms apart"
        assert "%" not in TD.progress_text(st) and "列表读取中" in TD.progress_text(st)
        seen += 1
    assert seen >= 5
    assert st.status == DONE and TD.progress_value(st) == 1.0
    img = _paint(delegate, st, cell, dpr=dpr, now=0.0)
    want = T.progress_fill("warn" if incomplete else "ok")
    cols = _fill_cols(img, track, want)
    assert cols and px.runs(cols)[0][0] - track.left() <= 1 and track.right() - px.runs(cols)[-1][1] <= 1, \
        "after done: the whole track in the final colour"
    assert px.hue_class(want) == ("amber" if incomplete else "green")


@pytest.mark.parametrize("dpr", px.DPRS)
def test_fetching_shows_no_percent_and_moves(theme_name, dpr):
    st = _st(kind="profile", url="https://www.instagram.com/travel.lens/", total=0)
    assert TD.display_status(st) == TD.FETCHING and TD.progress_text(st) == TD.FETCHING_TEXT
    delegate = TM.ProgressDelegate()
    a = _paint(delegate, st, CELLS[0], dpr=dpr, now=0.0)
    b = _paint(delegate, st, CELLS[0], dpr=dpr, now=0.4)
    assert px.differing_pixels(a, b) > 0, "获取中: the block moves"
    assert "%" not in TD.progress_text(st)


# ====================================================================== colours, selection, pills, dots
FINAL = [
    ("failed", dict(status=FAILED, total=4, ok=2, fail=2), "red"),
    ("done", dict(status=DONE, total=4, ok=4), "green"),
    ("incomplete", dict(status=DONE, total=4, ok=4, incomplete=True, kind="profile",
                        url="https://www.instagram.com/travel.lens/"), "amber"),
    ("partial", dict(status=DONE, total=4, ok=3, fail=1), "amber"),
    ("paused", dict(status=PAUSED, total=4, ok=2), "gray"),
]


@pytest.mark.parametrize("dpr", px.DPRS)
@pytest.mark.parametrize("name, fields, hue", FINAL, ids=[f[0] for f in FINAL])
def test_fill_colour_follows_the_display_status(theme_name, dpr, name, fields, hue):
    st = _st(**fields)
    role = T.STATUS_ROLE[TD.display_status(st)]
    img = _paint(TM.ProgressDelegate(), st, CELLS[0], dpr=dpr)
    track = _track(CELLS[0], dpr)
    colour = px.color_at(img, track.left() + 2, track.center().y())
    assert px.near(colour, T.progress_fill(role), 12), (name, colour.name(), T.progress_fill(role).name())
    assert px.hue_class(colour) == hue, (name, colour.name())
    if hue == "red":
        h, _s, _v = px.hsv(colour)
        assert min(h, 360 - h) <= 15, (name, h)


@pytest.mark.parametrize("role", ["accent", "ok", "warn", "error", "muted"])
def test_fills_stand_out_on_a_selected_row(theme_name, role):
    fill, sel, track = T.progress_fill(role, True), T.token("sel"), T.track_color(True)
    assert px.contrast(fill, sel) >= 3.0, (theme_name, role, fill.name(), sel.name())
    assert px.contrast(fill, track) >= 3.0, (theme_name, role, fill.name(), track.name())


@pytest.mark.parametrize("dpr", px.DPRS)
def test_selected_cell_paints_the_fill_on_the_selection(theme_name, dpr):
    st = _st(total=4, ok=2)
    img = _paint(TM.ProgressDelegate(), st, CELLS[0], dpr=dpr, selected=True)
    track = _track(CELLS[0], dpr)
    y = track.center().y()
    fill = px.color_at(img, track.left() + 2, y)
    empty = px.color_at(img, track.right() - 2, y)
    assert px.near(fill, T.progress_fill("accent", True), 12) and px.near(empty, T.track_color(True), 12)
    assert px.contrast(fill, T.token("sel")) >= 3.0 and px.contrast(fill, empty) >= 3.0


STATUSES = [QUEUED, RUNNING, DONE, FAILED, PAUSED, CANCELED]


@pytest.mark.parametrize("dpr", px.DPRS)
@pytest.mark.parametrize("selected", [False, True])
def test_status_pills_and_platform_dots_reach_3_to_1(theme_name, dpr, selected):
    row = T.token("sel" if selected else "surface")
    for status in STATUSES:
        st = _st(status=status, total=2, ok=1 if status != FAILED else 0, fail=1 if status == FAILED else 0)
        fg, bg = T.pill_colors(T.STATUS_ROLE[TD.display_status(st)], selected)
        assert px.contrast(fg, bg) >= 3.0, (status, fg.name(), bg.name())
        img = _paint(TM.StatusDelegate(), st, (92, 32), dpr=dpr, selected=selected)
        assert px.matching(img, lambda c, b=bg: px.near(c, b, 10)), (status, "the pill is painted")
    for p in ("instagram", "x", "threads", "weibo", "bilibili", "douyin", "tiktok", "xiaohongshu", "youtube", "bt"):
        st = _st(platform=p, url="https://example.com/a")
        img = _paint(TM.PlatformDelegate(), st, (112, 32), dpr=dpr, selected=selected, text=TM.label_platform(p))
        dot = T.dot_color(p)
        assert px.contrast(dot, row) >= 3.0, (p, dot.name(), row.name())
        assert px.matching(img, lambda c, d=dot: px.near(c, d, 10)), (p, "the dot is painted")


# ====================================================================== the real table: a selected row is one band
def test_selected_row_of_the_task_table_has_no_base_line(app, fresh_appdata, og_tmp, theme_name):
    from cozone.core.settings import Settings
    from cozone.gui.main_window import MainWindow

    s = Settings.load()
    s.out_dir, s.restore_tasks, s.check_updates = str(og_tmp / "dl"), False, False
    w = MainWindow(s)
    try:
        w._set_paused(True)
        for i, kind in enumerate(("single", "profile", "single")):
            st = w.sched.add(TaskSpec(url=f"https://x.com/u{i}/status/{i}" if kind == "single" else f"https://x.com/u{i}",
                                      platform="x", kind=kind, out_dir=w.s.out_dir))
            st.status, st.total, st.ok = (RUNNING, 4, 1) if i == 1 else (DONE, 1, 1)
            w.bridge.changed.emit(st)
        QApplication.processEvents()
        w.resize(900, 500)
        w.set_workspace("downloads")  # Render the visible task table in the three-workspace UI.
        w.show()
        QApplication.processEvents()
        w.table.selectRow(1)
        QApplication.processEvents()
        assert w.table.isVisible(), "the selected-row scenario needs the visible Downloads table"
        vp = w.table.viewport()
        img = px.render_widget(vp)
        band = QRect()
        for c in range(w.proxy.columnCount()):
            band = band.united(w.table.visualRect(w.proxy.index(1, c, QModelIndex())))
        # Horizontal scrolling may leave the row's full content outside the image.
        band = band.intersected(vp.rect())
        assert not band.isEmpty() and img.rect().contains(band), "the selected band must contain valid image pixels"
        base = vp.palette().color(vp.backgroundRole())
        y0, y1 = band.top() + 3, band.bottom() - 3
        xs = [x for x in range(band.left() + 2, min(band.right() - 1, img.width()))
              if all(px.near(QColor(img.pixel(x, y)), base, 3) for y in range(y0, y1 + 1))]
        lines = [(a, b) for a, b in px.runs(xs) if b - a + 1 <= 2]
        assert not lines, (theme_name, lines)
        sel = T.token("sel")
        # The right edge now contains the V3 action buttons. Sample unadorned
        # left padding beyond the selection marker, rather than a button fill.
        assert w.table.horizontalScrollBar().value() == 0
        assert px.near(px.color_at(img, band.left() + 8, band.center().y()), sel, 12), "the row band is the selection"
    finally:
        w.hide()
        w.sched.shutdown()


def test_row_paint_cost(app, theme_name):
    """Painting one table row (every delegate) stays well under the plan's 1.0 ms (a loose bound against slips)."""
    st = _st(kind="profile", url="https://www.instagram.com/travel.lens/", total=1830, ok=1700, skip=100,
             cur_name="a.jpg", cur_done=1, cur_total=2)
    cells = [(TM.PlatformDelegate(), (112, 32), "Instagram"), (TM.StatusDelegate(), (92, 32), ""),
             (TM.ProgressDelegate(), (208, 32), "")]
    n = 200
    t0 = time.perf_counter()
    for _ in range(n):
        for d, cell, text in cells:
            _paint(d, st, cell, dpr=1.0, text=text)
    per_row = (time.perf_counter() - t0) / n * 1000
    assert per_row < 5.0, f"{per_row:.2f} ms per row (incl. the image setup)"


# ====================================================================== review additions
def test_the_progress_text_fits_its_slot():
    """「1,830 个文件 · 列表读取中」 in a slot that is wide enough; 「1,830 个文件」 when it is not; elided below that -
    never wider than the slot (the 信息 column and the tooltip say 列表读取中)."""
    from PySide6.QtGui import QFontMetrics

    st = _st(kind="profile", url="https://www.instagram.com/travel.lens/", total=1830, ok=1700, skip=100)
    full = TD.progress_text(st)
    assert full == "1,830 个文件 · 列表读取中"
    fm = QFontMetrics(T.tabular(QApplication.font()))
    head = "1,830 个文件"
    assert TM.progress_label(st, fm, fm.horizontalAdvance(full) + 1) == full
    assert TM.progress_label(st, fm, fm.horizontalAdvance(head) + 1) == head
    narrow = fm.horizontalAdvance(head) // 2
    short = TM.progress_label(st, fm, narrow)
    assert short != head and fm.horizontalAdvance(short) <= narrow


def test_info_reads_muted_only_for_rows_that_need_nothing(theme_name):
    """信息 (InfoDelegate): queued / paused / cancelled / 完成 rows in the muted colour; 失败 / 不完整 / 部分失败 /
    running rows in the text colour."""
    from PySide6.QtGui import QPalette

    muted = T.token("muted")
    for fields, want_muted in ((dict(status=DONE, total=1, ok=1), True), (dict(status=QUEUED), True),
                               (dict(status=PAUSED), True), (dict(status=CANCELED), True),
                               (dict(status=FAILED), False), (dict(status=DONE, total=2, ok=1, fail=1), False),
                               (dict(status=DONE, total=2, ok=2, incomplete=True, kind="profile",
                                     url="https://www.instagram.com/travel.lens/"), False),
                               (dict(status=RUNNING, total=2, ok=1), False)):
        st = _st(**fields)
        m = TM.TaskModel()
        m.upsert(st)
        opt = QStyleOptionViewItem()
        opt.rect = QRect(0, 0, 300, 32)
        opt.palette = QApplication.palette()
        TM.InfoDelegate().initStyleOption(opt, m.index(0, TM.COL_INFO))
        got = opt.palette.color(QPalette.Text)
        assert (got == muted) is want_muted, (fields, got.name(), muted.name())
