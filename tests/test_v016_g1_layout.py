"""v0.16 G1: the direction A main window - the glyph toolbar (重试失败 ▾, 暂停 / 继续 with their glyphs), the
one-line link box that grows with its lines (Tab moves on), 「下载选项」 opening a card with the SAME option
widgets, 「开始下载」 primary and 「批量导入…」 secondary, the styled task table with its delegates, the log drawer
(closed by default, remembered) and the visible task rows of the plan."""
from __future__ import annotations

import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QApplication, QToolButton

from cozone.core.settings import Settings
from cozone.gui import main_window as mw
from cozone.gui import mw_layout as ML
from cozone.gui import task_model as TM
from cozone.gui import theme as T
from tests import qt_helpers

qt_helpers.silence_message_boxes(mw)


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def _window(og_tmp) -> mw.MainWindow:
    s = Settings.load()
    s.out_dir, s.restore_tasks, s.check_updates = str(og_tmp / "dl"), False, False
    w = mw.MainWindow(s)
    w._set_paused(True)
    return w


@pytest.fixture()
def win(app, fresh_appdata, og_tmp):
    w = _window(og_tmp)
    yield w
    w.hide()
    w.sched.shutdown()
    if w._indexer is not None:
        w._indexer.stop()


def test_toolbar_glyphs_and_the_retry_menu(win):
    w = win
    acts = [a for a in w.toolbar.actions() if not a.isSeparator()]
    assert all(not a.icon().isNull() for a in acts), [a.text() for a in acts if a.icon().isNull()]
    assert w.pause_act.text() == "继续队列"
    w._set_paused(False)
    assert w.pause_act.text() == "暂停队列"
    w._set_paused(True)
    rb = w.toolbar.widgetForAction(w.retry_act)
    assert isinstance(rb, QToolButton) and rb.popupMode() == QToolButton.MenuButtonPopup
    w._fill_retry_menu()
    assert [a.text() for a in w.retry_menu.actions() if not a.isSeparator()] == \
        ["重试失败", "补齐不完整（0）", "重试全部失败"]
    assert w.toolbar.sizeHint().width() < 1030, w.toolbar.sizeHint().width()
    from cozone.gui import icons

    want = ML.TOOLBAR_GLYPH_ICON if icons.family() else ML.TOOLBAR_ICON      # (offscreen: no glyph font, 16 x 16)
    assert w.toolbar.iconSize() == want, w.toolbar.iconSize()


def test_toolbar_glyphs_keep_a_gap_before_their_labels(app, fresh_appdata, og_tmp, monkeypatch):
    """With the glyph font the icon box is wider than the glyph drawn centred in it: the label never touches its
    glyph (Qt puts the label only 2 px after the icon box)."""
    from cozone.gui import icons

    monkeypatch.setattr(icons, "family", lambda: icons.FAMILIES[0])
    w = _window(og_tmp)
    try:
        size = w.toolbar.iconSize()
        assert size == ML.TOOLBAR_GLYPH_ICON and size.width() - size.height() >= 4, size
    finally:
        w.sched.shutdown()


def test_input_band_one_line_that_grows(win):
    w = win
    w.resize(1000, 640)
    w.show()
    QApplication.processEvents()
    assert w.input.height() == ML.INPUT_MIN_H and w.input.tabChangesFocus()
    assert w.preview.isHidden(), "no 识别到 line while the box is empty"
    assert w.paste_btn.parent() is w.input and w.paste_btn.isVisible()
    assert w.input.placeholderText() == ML.INPUT_PLACEHOLDER and "Ctrl+Enter" in w.input.toolTip()
    w.input.setPlainText("a\nb\nc")
    QApplication.processEvents()
    assert w.input.height() == ML.INPUT_MIN_H + 2 * w.input.fontMetrics().lineSpacing()
    w.input.setPlainText("https://x.com/a")
    w._preview_links()
    QApplication.processEvents()
    assert not w.preview.isHidden() and w.preview.toolTip().startswith("识别到：")
    w.input.setPlainText("\n".join(f"https://x.com/nasa/status/{i}" for i in range(20)))
    QApplication.processEvents()
    assert w.input.height() == ML.INPUT_MIN_H + (ML.INPUT_MAX_LINES - 1) * w.input.fontMetrics().lineSpacing()
    w.input.clear()
    w._preview_links()
    QApplication.processEvents()
    assert w.input.height() == ML.INPUT_MIN_H and w.preview.isHidden()
    # Tab moves on: no tab character typed into the links
    w.input.setFocus()
    QApplication.sendEvent(w.input, QKeyEvent(QEvent.KeyPress, Qt.Key_Tab, Qt.NoModifier, "\t"))
    assert "\t" not in w.input.toPlainText()
    assert T.tier_of(w.go_btn) == "primary" and w.go_btn.text() == "开始下载" and "Ctrl+Enter" in w.go_btn.toolTip()
    assert T.tier_of(w.bulk_btn) == "secondary" and w.bulk_btn.text() == "批量导入…"


def test_options_card_holds_the_same_widgets(win):
    w = win
    w.resize(1000, 640)
    w.show()
    QApplication.processEvents()
    fly = w.options_flyout
    for name in ("cb_img", "cb_vid", "cb_audio", "cb_documents", "max_items", "cb_incr", "cb_date",
                 "date_from", "date_to", "cb_captions"):
        assert fly.isAncestorOf(getattr(w, name)), name
    assert w.options_btn.summary == "图片 + 视频 · 只补新内容 · 不限日期 · 存文案" or "图片" in w.options_btn.summary
    w.cb_vid.setChecked(False)
    w.cb_audio.setChecked(False)
    w.cb_documents.setChecked(False)
    w.cb_date.setChecked(True)
    w.max_items.setValue(50)
    assert w.options_btn.summary.startswith("仅图片 · 主页最多 50 条") and "–" in w.options_btn.summary
    assert w.options_btn.accessibleName().startswith("下载选项：仅图片")
    assert fly.isHidden()
    w.options_btn.click()
    QApplication.processEvents()
    assert fly.isVisible() and w.options_btn.open
    assert fly.geometry().right() <= w.centralWidget().width() and fly.geometry().bottom() <= w.centralWidget().height()
    QApplication.sendEvent(w.input, QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier))
    assert fly.isHidden() and not w.options_btn.open, "Esc closes the card"
    w.options_btn.click()
    QApplication.processEvents()
    assert fly.isVisible()
    w.options_btn.click()
    QApplication.processEvents()
    assert fly.isHidden(), "the button closes it again"


def test_task_table_is_styled_with_its_delegates(win):
    w = win
    t = w.table
    assert t.property("ogTable") is True and not t.showGrid()
    assert t.verticalHeader().defaultSectionSize() == T.ROW_H["standard"]
    want = {0: TM.PlatformDelegate, 1: TM.MutedDelegate, TM.COL_TARGET: TM.TargetDelegate,
            TM.COL_STATUS: TM.StatusDelegate, TM.COL_PROGRESS: TM.ProgressDelegate, TM.COL_FILES: TM.FilesDelegate,
            TM.COL_INFO: TM.InfoDelegate}
    for col, cls in want.items():
        assert isinstance(t.itemDelegateForColumn(col), cls), col


def test_log_drawer_is_closed_by_default_and_remembered(app, fresh_appdata, og_tmp):
    w = _window(og_tmp)
    try:
        w.resize(1000, 640)
        w.set_workspace("downloads")  # v0.26: the drawer lives in Downloads.
        w.show()
        QApplication.processEvents()
        assert w._log_open is False and w.log.isHidden() and w.cb_verbose.isVisible()
        closed = w.split.sizes()[1]
        assert closed <= 40, closed
        w.log_toggle.click()
        QApplication.processEvents()
        assert w._log_open and w.log.isVisible() and w.split.sizes()[1] > closed + 60
        total = sum(w.split.sizes())
        w.split.setSizes([total - 230, 230])
        QApplication.processEvents()
        opened = w.split.sizes()[1]
        assert opened > closed + 100
        w._save_ui_state()
    finally:
        w.hide()
        w.sched.shutdown()
    w2 = _window(og_tmp)
    try:
        assert w2._log_open is True and not w2.log.isHidden()
        assert w2._log_h == opened, "the drawer opens at the height it had"
    finally:
        w2.sched.shutdown()


@pytest.mark.parametrize("size, rows", [((1280, 800), 14), ((1180, 760), 13), ((1000, 640), 8)])
def test_visible_task_rows(win, size, rows):
    """The plan's targets with a notice showing (offscreen fonts; the screenshot run checks them with the real ones)."""
    w = win
    w.set_workspace("downloads")  # Measure the visible table, preserving every row target.
    w.notify("平台探测：抖音 探针失败（限流）", title="平台探测", level="warn")
    w.resize(*size)
    w.show()
    QApplication.processEvents()
    if (w.width(), w.height()) != size:
        pytest.skip(f"the offscreen screen gave {w.width()}×{w.height()}")
    got = w.table.viewport().height() // w.table.verticalHeader().defaultSectionSize()
    assert got >= rows, (size, got)


def test_column_widths_are_remembered_with_their_version(app, fresh_appdata, og_tmp):
    w = _window(og_tmp)
    try:
        w.table.horizontalHeader().resizeSection(TM.COL_TARGET, 260)
        w._save_ui_state()
    finally:
        w.sched.shutdown()
    w2 = _window(og_tmp)
    try:
        assert w2.table.horizontalHeader().sectionSize(TM.COL_TARGET) == 260
        st = w2._ui_settings()
        st.setValue("table/header_ver", "0")                 # (saved for other columns: not used)
        st.sync()
    finally:
        w2.sched.shutdown()
    w3 = _window(og_tmp)
    try:
        assert w3.table.horizontalHeader().sectionSize(TM.COL_TARGET) == ML.TABLE_WIDTHS[TM.COL_TARGET]
    finally:
        w3.sched.shutdown()


def test_a_long_id_is_elided_in_the_middle():
    from PySide6.QtWidgets import QStyleOptionViewItem

    from cozone.core.models import TaskSpec
    from cozone.core.scheduler import TaskState

    m = TM.TaskModel()
    st = TaskState(spec=TaskSpec(url="https://www.douyin.com/user/MS4wLjABAAAAv7iSuuXDJGDvJkmH_ZzfFNwL8SHNvY9S5",
                                 platform="douyin", kind="profile", out_dir="x"))
    m.upsert(st)
    opt = QStyleOptionViewItem()
    TM.TargetDelegate().initStyleOption(opt, m.index(0, TM.COL_TARGET))
    assert opt.textElideMode == Qt.ElideMiddle


def test_the_log_keeps_its_place_while_new_lines_arrive(win):
    """P1: reading further up in the log, a new line of the same task no longer throws the pane back to the top."""
    from cozone.core.models import TaskSpec

    w = win
    w._set_log_open(True)
    w.resize(1000, 640)
    w.show()
    st = w.sched.add(TaskSpec(url="https://x.com/nasa/status/1", platform="x", kind="single", out_dir=w.s.out_dir))
    st.logs.extend(("12:00:00", "info", f"line {i}") for i in range(300))
    QApplication.processEvents()
    w.table.selectRow(0)
    QApplication.processEvents()
    bar = w.log.verticalScrollBar()
    assert bar.value() == bar.maximum() > 0, "a new task's log starts at its end"
    bar.setValue(bar.maximum() // 2)
    middle = bar.value()
    st.logs.append(("12:00:01", "info", "one more"))
    w._show_log()
    assert bar.value() == middle
    bar.setValue(bar.maximum())
    st.logs.append(("12:00:02", "info", "and another"))
    w._show_log()
    assert bar.value() == bar.maximum(), "at the end it follows the new lines"
