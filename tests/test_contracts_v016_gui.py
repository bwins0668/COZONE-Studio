"""v0.16 contract, GUI foundation (C2 theme, C3 icons, C4 filter bars, C5 guards, C10 / C11 hooks, C13 proxy, C8 tiers,
C15 test bootstrap): the interfaces the four groups build on, offscreen in the pytest process."""
from __future__ import annotations

import importlib.util
import inspect
import itertools
import time
from pathlib import Path

import pytest
from PySide6.QtCore import QPoint, QPointF, Qt, QTimer
from PySide6.QtGui import QAction, QColor, QIcon, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (QApplication, QComboBox, QDialog, QDialogButtonBox, QLineEdit, QMessageBox, QPushButton,
                               QScrollArea, QSpinBox, QVBoxLayout, QWidget)

from cozone.core import platforms as PF
from cozone.core import task_display as TD
from cozone.core.models import TaskSpec
from cozone.core.scheduler import DONE, PAUSED, PRIORITY_AUTO, PRIORITY_NORMAL, QUEUED, TaskState
from cozone.core.settings import Settings
from cozone.core.task_state import PRIORITY_BULK
from cozone.gui import app as A
from cozone.gui import facets as F
from cozone.gui import guards as G
from cozone.gui import icons as I
from cozone.gui import main_window as mw
from cozone.gui import mw_bulk as MB
from cozone.gui import mw_safety as MS
from cozone.gui import mw_selfcheck as SC
from cozone.gui import mw_tasks as MT
from cozone.gui import task_archive as TA
from cozone.gui import task_model as TM
from cozone.gui import theme as T
from tests import qt_helpers

qt_helpers.silence_message_boxes(mw)

_cd_spec = importlib.util.spec_from_file_location("colour_delta", Path(__file__).parent / "tools" / "colour_delta.py")
CD = importlib.util.module_from_spec(_cd_spec)
_cd_spec.loader.exec_module(CD)

ROLES = ("bg surface surface2 input btn btn_hover border border_strong border_hover divider text muted subtle "
         "disabled hover pressed sel sel_line track scroll menu accent accent_hover accent_pressed accent_text "
         "on_accent ok warn error info error_fill tooltip box stage").split()


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture(autouse=True)
def _light():
    yield
    T.apply("light")


def _st(url="https://www.instagram.com/nasa/", platform="instagram", kind="profile", status=QUEUED, **fields):
    st = TaskState(spec=TaskSpec(url=url, platform=platform, kind=kind, out_dir="x"))
    st.status = status
    for k, v in fields.items():
        setattr(st, k, v)
    return st


# ====================================================================== C2 theme
def test_tokens_cover_every_role_and_platform_in_both_themes():
    for th in T.THEMES:
        for role in ROLES:
            assert QColor(T.TOKENS[th][role]).isValid(), (th, role)
        for key in PF.keys():
            assert QColor(T.TOKENS[th][f"platform:{key}"]).isValid(), (th, key)
        # text on its surfaces, muted text, the accent under white text, the check-box edge
        t = {k: QColor(v) for k, v in T.TOKENS[th].items()}
        assert T.contrast(t["text"], t["bg"]) >= 7 and T.contrast(t["text"], t["surface"]) >= 7
        assert T.contrast(t["muted"], t["bg"]) >= 4.5 and T.contrast(t["muted"], t["surface"]) >= 4.5
        assert T.contrast(t["on_accent"], t["accent"]) >= 4.5
        for edge in ("box", "edge"):
            assert T.contrast(t[edge], t["bg"]) >= 3.0 and T.contrast(t[edge], t["input"]) >= 3.0, (th, edge)
    # re-spaced platform hues: no two platforms within 18 degrees (v0.15: five reds within 25 degrees); v0.17: a
    # platform shown in the neutral grey has no hue of its own (theme.NEUTRAL_PLATFORMS); v0.18: the hue rule holds
    # among the ten of v0.16, a pair a platform added since v0.17 is part of differs by ΔE00 >= 14 instead
    hues = sorted(QColor(T.TOKENS["dark"][f"platform:{k}"]).hueF() * 360 for k in PF.keys()
                  if k != "x" and k not in T.NEUTRAL_PLATFORMS and PF.info(k).since < 17)
    gaps = [b - a for a, b in zip(hues, hues[1:], strict=False)] + [hues[0] + 360 - hues[-1]]
    assert min(gaps) >= 18, gaps
    for th in T.THEMES:
        colours = {k: T.TOKENS[th][f"platform:{k}"] for k in PF.keys() if k not in T.NEUTRAL_PLATFORMS}
        for a, b in itertools.combinations(colours, 2):
            if PF.info(a).since >= 17 or PF.info(b).since >= 17:
                assert CD.delta_e(colours[a], colours[b]) >= CD.MIN_DELTA_E, (th, a, b)
    assert T.RADIUS == {"small": 4, "control": 6, "card": 8} and T.SPACE == (4, 8, 12, 16, 24)   # v0.52 modern flat: sharper corners
    assert T.TYPE == {"caption": 9.0, "body": 10.5, "title": 13.0, "display": 18.0}   # v0.52 modern flat type scale
    assert T.ROW_H == {"compact": 28, "standard": 32} and T.BAR_H == 6


def test_token_lookup_follows_the_applied_theme():
    T.apply("dark")
    assert T.current() == "dark" and T.token("bg") == QColor(T.TOKENS["dark"]["bg"])
    assert T.token_hex("text", "light") == T.TOKENS["light"]["text"]
    assert T.token("platform:no-such") == T.token("muted")
    with pytest.raises(KeyError):
        T.token("no-such-role")
    T.apply("light")
    assert T.current() == "light" and T.token("bg") == QColor(T.TOKENS["light"]["bg"])


def test_status_roles_cover_every_display_status():
    assert set(TD.LABELS) <= set(T.STATUS_ROLE)
    assert T.STATUS_ROLE[TD.FAILED] == "error" and T.STATUS_ROLE[TD.DONE] == "ok"
    assert T.STATUS_ROLE[TD.INCOMPLETE] == T.STATUS_ROLE[TD.PARTIAL] == "warn"
    assert T.STATUS_ROLE[TD.RUNNING] == "accent" and T.STATUS_ROLE[TD.PAUSED] == "muted"


def test_style_sheet_is_large_and_parses_without_a_warning(qt_style_sheet_guard):
    for th in T.THEMES:
        css = T.stylesheet(th)
        assert T.rule_count(css) >= 120, T.rule_count(css)
        for part in ("QComboBox", "QAbstractSpinBox", "QDateTimeEdit", "QCheckBox::indicator", "QGroupBox::indicator",
                     'QPushButton[tier="primary"]', 'QPushButton[tier="danger"]', 'QPushButton[tier="quiet"]',
                     "QMenu", "QTabBar::tab", "QScrollBar", "QHeaderView::section", "QToolTip", "QProgressBar",
                     "qt_toolbar_ext_button"):
            assert part in css, (th, part)
        T.apply(th)
        w = QPushButton("x")
        w.ensurePolished()
        w.deleteLater()
    assert not qt_style_sheet_guard, qt_style_sheet_guard


def test_bootstrap_sets_fusion_palette_sheet_and_wheel_guard():
    app = QApplication.instance()
    T.bootstrap(app, "dark")
    assert T.is_dark() and app.styleSheet() == T.stylesheet("dark")
    assert any(isinstance(c, G.WheelGuard) for c in app.children())
    assert T._fusion_applied
    T.bootstrap(app, "light")
    assert sum(isinstance(c, G.WheelGuard) for c in app.children()) == 1, "installed once"
    # run_gui goes through it (one start-up path)
    assert "theme.bootstrap(app, settings.theme)" in inspect.getsource(A.run_gui)


def test_app_keeps_the_old_names():
    for name in ("ACCENT", "SEMANTIC_COLORS", "ui_color", "ui_hex", "is_dark", "current_theme", "apply_theme",
                 "contrast", "palette_is_dark", "BOX_BORDER"):
        assert getattr(A, name) is getattr(T, name), name
    assert A.apply_theme is T.apply


def test_register_qss_adds_scoped_rules_only():
    calls = []

    def builder(theme):
        calls.append(theme)
        return f"QLabel#ogContractProbe {{ color: {T.TOKENS[theme]['warn']}; }}"

    try:
        T.register_qss("contract_probe", builder)
        assert "QLabel#ogContractProbe" in T.stylesheet("dark")
        assert T.TOKENS["dark"]["warn"] in T.stylesheet("dark").split("contract_probe")[1]
        assert QApplication.instance().styleSheet().count("ogContractProbe") == 1, "the themed app got it at once"
        with pytest.raises(ValueError):
            T.register_qss("contract_bad", lambda th: "QLabel { color: red; }")
        assert "contract_bad" not in T._EXTRA
    finally:
        T._EXTRA.pop("contract_probe", None)
        T.apply("light")


def test_set_tier_marks_the_button():
    b = QPushButton("删除")
    for tier in ("primary", "quiet", "danger"):
        T.set_tier(b, tier)
        assert b.property("tier") == tier and T.tier_of(b) == tier
    T.set_tier(b, "secondary")
    assert T.tier_of(b) == "secondary"
    with pytest.raises(ValueError):
        T.set_tier(b, "loud")
    legacy = QPushButton("开始下载")
    legacy.setObjectName("primary")
    assert T.tier_of(legacy) == "primary"


def test_style_table_rows_grid_header():
    from PySide6.QtGui import QStandardItemModel
    from PySide6.QtWidgets import QTableView

    view = QTableView()
    view.setModel(QStandardItemModel(3, 3))
    view.setAlternatingRowColors(True)
    T.style_table(view)
    assert view.verticalHeader().defaultSectionSize() == 32 and not view.showGrid()
    assert not view.alternatingRowColors() and view.hasMouseTracking() and view.property("ogTable") is True
    h = view.horizontalHeader()
    assert h.defaultAlignment() & Qt.AlignLeft and not h.highlightSections()
    T.style_table(view, density="compact")
    assert view.verticalHeader().defaultSectionSize() == 28
    assert sum(isinstance(c, T._RowPainter) for c in view.children()) == 1


def test_busy_phase_wraps_with_the_period():
    assert T.busy_phase(0.0) == 0.0
    assert abs(T.busy_phase(T.BUSY_PERIOD / 4) - 0.25) < 1e-9
    assert abs(T.busy_phase(T.BUSY_PERIOD * 3.5) - 0.5) < 1e-9


# ====================================================================== C3 icons
def test_icons_glyph_table_and_fallback():
    for name in ("folder_open", "sync", "library", "contact", "settings", "pause", "play", "retry", "broom", "log",
                 "health", "kernel", "more", "search", "filter", "download", "import", "paste", "sliders", "warning",
                 "error", "info", "check", "close", "copy", "delete", "link", "chev_up", "chev_down"):
        assert name in I.GLYPHS, name
    assert I.FAMILIES == ("Segoe Fluent Icons", "Segoe MDL2 Assets")
    ic = I.icon("kernel", badge=True)
    assert isinstance(ic, QIcon) and not ic.isNull()
    pm = ic.pixmap(16, 16)
    assert not pm.isNull() and pm.width() == 16
    I.refresh()
    if I.family() is None:                               # offscreen without fonts: the QStyle picture instead
        from PySide6.QtGui import QPainter, QPixmap

        target = QPixmap(16, 16)
        target.fill(Qt.transparent)
        p = QPainter(target)
        assert I.draw(p, target.rect(), "kernel", "text") is False
        p.end()


def test_update_badge_uses_the_kernel_glyph(win):
    win._set_update_badge(True, "有新版本")
    assert win._update_badge is True and not win.update_act.icon().isNull()
    assert win.update_act.toolTip() == "有新版本" and win.update_act.text() == "内核"
    win._set_update_badge(False)
    assert win._update_badge is False


# ====================================================================== C4 facets
def _platform_facets(counts):
    return [F.Facet(k, PF.label(k), n, platform=k) for k, n in counts.items()]


def test_facet_model_selection_rules():
    m = F.FacetModel()
    seen = []
    m.selection_changed.connect(lambda s: seen.append(s))
    m.set_facets(_platform_facets({"instagram": 7, "douyin": 6, "bilibili": 5}))
    assert m.total() == 18 and m.selection() == frozenset()
    m.pick("douyin")
    assert m.selection() == {"douyin"}
    m.pick("douyin")                                       # a second click: everything again
    assert m.selection() == frozenset()
    m.pick("douyin")
    m.pick("instagram", add=True)
    assert m.selection() == {"douyin", "instagram"}
    m.pick("douyin", add=True)
    assert m.selection() == {"instagram"}
    m.pick("")
    assert m.selection() == frozenset() and seen[-1] == frozenset()
    m.set_facets(_platform_facets({"instagram": 1}), total=40)
    assert m.total() == 40
    m.set_selection({"youtube"})                           # selected but absent: listed with 0 so it can be undone
    assert [f.key for f in m.facets()] == ["instagram", "youtube"] and m.facet("youtube").count == 0


def test_facet_model_keeps_order_while_frozen():
    m = F.FacetModel()
    m.set_facets(_platform_facets({"instagram": 7, "douyin": 6}))
    m.freeze()
    m.set_facets(_platform_facets({"youtube": 1, "douyin": 9, "instagram": 8}))
    assert [f.key for f in m.facets()] == ["instagram", "douyin"] and m.facet("douyin").count == 9
    m.thaw()
    assert [f.key for f in m.facets()] == ["youtube", "douyin", "instagram"]


def _bar(counts, *, width=900, multi=True, max_rows=2, title="平台"):
    m = F.FacetModel()
    bar = F.FacetBar(title, m, multi=multi, max_rows=max_rows)
    m.set_facets(_platform_facets(counts))
    bar.resize(width, 80)
    bar.setAttribute(Qt.WA_DontShowOnScreen, True)
    bar.show()
    QApplication.processEvents()
    return m, bar


def test_facet_bar_title_counts_and_clicks():
    m, bar = _bar({"instagram": 1830, "douyin": 6, "bilibili": 5})
    try:
        assert bar.title_label.isVisible() and bar.title_label.text() == "平台" and bar.accessibleName() == "平台"
        assert bar.all_chip.label == "全部" and bar.all_chip.count == "1,841" and bar.all_chip.isChecked()
        ig = bar.chips["instagram"]
        assert ig.count == "1,830" and ig.accessibleName().startswith("Instagram 1,830")
        assert ig.geometry().left() > bar.title_label.geometry().right()
        QTest.mouseClick(ig, Qt.LeftButton)
        assert m.selection() == {"instagram"} and ig.isChecked() and not bar.all_chip.isChecked()
        QTest.mouseClick(bar.chips["douyin"], Qt.LeftButton, Qt.ControlModifier)
        assert m.selection() == {"instagram", "douyin"}
        QTest.mouseClick(bar.all_chip, Qt.LeftButton)
        assert m.selection() == frozenset()
        got = []
        bar.context_requested.connect(lambda k, p: got.append((k, p)))
        ev_pos = QPoint(5, 5)
        from PySide6.QtGui import QContextMenuEvent

        QApplication.sendEvent(bar.chips["bilibili"], QContextMenuEvent(QContextMenuEvent.Mouse, ev_pos,
                                                                         bar.chips["bilibili"].mapToGlobal(ev_pos)))
        assert got and got[0][0] == "bilibili" and isinstance(got[0][1], QPoint)
        # counts change in place: the same chip objects, new numbers
        before = dict(bar.chips)
        m.set_facets(_platform_facets({"instagram": 1831, "douyin": 6, "bilibili": 5}))
        assert bar.chips == before and bar.chips["instagram"].count == "1,831"
    finally:
        bar.deleteLater()


def test_facet_bar_single_select_ignores_ctrl():
    m, bar = _bar({"instagram": 1, "douyin": 2}, multi=False, title="状态")
    try:
        QTest.mouseClick(bar.chips["instagram"], Qt.LeftButton)
        QTest.mouseClick(bar.chips["douyin"], Qt.LeftButton, Qt.ControlModifier)
        assert m.selection() == {"douyin"}
    finally:
        bar.deleteLater()


def test_facet_bar_wraps_and_overflows_into_a_menu():
    counts = {k: 1000 + i for i, k in enumerate(PF.keys())}
    m, bar = _bar(counts, width=200 * len(counts))      # (v0.18: wide enough for every registry platform, as 2400 was)
    try:
        assert bar.height() == F.CHIP_H and not bar.hidden_keys and not bar.more_chip.isVisible()
        bar.resize(520, 80)
        QApplication.processEvents()
        assert bar.height() == 2 * F.CHIP_H + F.ROW_GAP, "two rows"
        assert bar.hidden_keys and bar.more_chip.isVisible() and bar.more_chip.label == f"+{len(bar.hidden_keys)}"
        shown = bar.visible_keys()
        assert sorted(shown + bar.hidden_keys) == sorted(counts)
        for c in [bar.all_chip, *bar.chips.values(), bar.more_chip]:
            if c.isVisible():
                assert c.geometry().right() <= bar.width(), c.label
        selected = bar.hidden_keys[-1]
        m.set_selection({selected})
        assert selected in bar.visible_keys(), "v0.18 keeps the selected platform reachable as a visible chip"
        assert not bar.more_chip.isChecked(), "the overflow is checked only if it contains a selected platform"
        # one row only
        m1, bar1 = _bar(counts, width=520, max_rows=1)
        assert bar1.height() == F.CHIP_H and bar1.hidden_keys
        bar1.deleteLater()
    finally:
        bar.deleteLater()


def test_facet_bar_trailing_badges_and_state():
    m, bar = _bar({"instagram": 3, "douyin": 2}, width=900)
    try:
        search = QLineEdit()
        search.setFixedWidth(220)
        bar.set_trailing(search)
        QApplication.processEvents()
        assert bar.trailing() is search and search.parent() is bar
        assert search.geometry().right() == bar.width() - 1 and search.geometry().top() < F.CHIP_H
        m.set_facets([F.Facet("instagram", "Instagram", 3, platform="instagram", badge="⏸", tooltip="已暂停"),
                      F.Facet("douyin", "抖音", 2, platform="douyin", enabled=False)])
        ig = bar.chips["instagram"]
        assert ig.badge == "⏸" and ig.toolTip() == "已暂停" and "⏸" in ig.accessibleName()
        assert not bar.chips["douyin"].isEnabled()
        m.set_selection({"instagram"})
        state = bar.save_state()
        m.clear_selection()
        assert bar.restore_state(state) and m.selection() == {"instagram"}
        assert bar.restore_state("not json") is False and m.selection() == {"instagram"}
    finally:
        bar.deleteLater()


def test_a_bar_deleted_before_its_model_never_raises(monkeypatch):
    """The main window's / bulk manager's model may outlive a bar (a closed dialog): its signals must not reach
    the deleted chips (a slot that raises would show 「程序内部出错了」 once the global exception hook exists)."""
    import sys

    import shiboken6

    errors = []
    monkeypatch.setattr(sys, "excepthook", lambda *a: errors.append(a[1]))
    m, bar = _bar({"instagram": 3, "douyin": 2})
    shiboken6.delete(bar)
    m.set_selection({"douyin"})
    m.set_facets(_platform_facets({"douyin": 4}))
    m.clear_selection()
    QApplication.processEvents()
    assert errors == []


# ====================================================================== C5 guards
def test_wheel_guard_unfocused_controls_ignore_the_wheel():
    app = QApplication.instance()
    G.install_wheel_guard(app)
    area = QScrollArea()
    page = QWidget()
    lay = QVBoxLayout(page)
    combo, spin = QComboBox(), QSpinBox()
    combo.addItems(["全部", "排队中", "下载中"])
    spin.setRange(0, 99)
    lay.addWidget(combo)
    lay.addWidget(spin)
    for _ in range(30):
        lay.addWidget(QLineEdit())
    area.setWidget(page)
    area.resize(300, 200)
    area.setAttribute(Qt.WA_DontShowOnScreen, True)
    area.show()
    QApplication.processEvents()
    try:
        assert combo.focusPolicy() == Qt.StrongFocus and spin.focusPolicy() == Qt.StrongFocus

        def wheel(w, dy=-120):
            pos = QPointF(w.width() / 2, w.height() / 2)
            ev = QWheelEvent(pos, QPointF(w.mapToGlobal(pos.toPoint())), QPoint(0, 0), QPoint(0, dy), Qt.NoButton,
                             Qt.NoModifier, Qt.NoScrollPhase, False)
            QApplication.sendEvent(w, ev)
            QApplication.processEvents()

        bar = area.verticalScrollBar()
        wheel(combo)
        wheel(spin)
        assert combo.currentIndex() == 0 and spin.value() == 0, "unfocused: no change"
        assert bar.value() > 0, "the page under them scrolled instead"
        spin.setFocus()
        QApplication.processEvents()
        if spin.hasFocus():                                  # (offscreen focus needs an active window)
            wheel(spin, 120)
            assert spin.value() == 1
    finally:
        area.close()
        area.deleteLater()


def test_settle_default_leaves_one_default_button():
    dlg = QDialog()
    box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
    other = QPushButton("刷新")
    lay = QVBoxLayout(dlg)
    lay.addWidget(QLineEdit())
    lay.addWidget(other)
    lay.addWidget(box)
    G.settle_default(dlg)
    dlg.setAttribute(Qt.WA_DontShowOnScreen, True)
    dlg.show()
    QApplication.processEvents()
    QApplication.processEvents()
    try:
        buttons = dlg.findChildren(QPushButton)
        assert not any(b.isDefault() or b.autoDefault() for b in buttons), "Enter presses nothing"
        G.settle_default(dlg, other)
        assert other.isDefault() and not other.autoDefault()
        assert [b for b in buttons if b.isDefault()] == [other]
    finally:
        dlg.close()
        dlg.deleteLater()


def test_confirm_defaults_to_cancel():
    box = G.confirm_box(None, "删除任务", "删除 3 个任务？", ok_text="删除", danger=True)
    try:
        assert box.defaultButton() is box._og_cancel and box.escapeButton() is box._og_cancel
        assert box._og_cancel.text() == "取消" and box._og_ok.text() == "删除"
        assert T.tier_of(box._og_ok) == "danger" and box.icon() == QMessageBox.Warning
    finally:
        box.deleteLater()

    def answer(click_ok: bool):
        def go():
            for w in QApplication.topLevelWidgets():
                if isinstance(w, QMessageBox) and w.isVisible():
                    (w._og_ok if click_ok else w._og_cancel).click()
        QTimer.singleShot(50, go)

    answer(False)
    assert G.confirm(None, "t", "x", ok_text="移除") is False
    answer(True)
    assert G.confirm(None, "t", "x", ok_text="移除") is True


# ====================================================================== C13 / C8 / C1 task model
def test_proxy_platform_sets_display_statuses_and_bulk_source():
    m = TM.TaskModel()
    p = TM.TaskFilterProxy()
    p.setSourceModel(m)
    ig = _st()
    dy = _st("https://www.douyin.com/user/MS4wLjABAAAAx", "douyin")
    inc = _st("https://weibo.com/u/1", "weibo", status=DONE, total=40, ok=12, skip=3, incomplete=True)
    bulk = _st("https://x.com/a/status/1", "x", kind="single", priority=PRIORITY_BULK)
    auto = _st("https://www.tiktok.com/@a", "tiktok", priority=PRIORITY_AUTO)
    for st in (ig, dy, inc, bulk, auto):
        m.upsert(st)

    def shown():
        return {p.task_at(r).id for r in range(p.rowCount())}

    p.set_platforms({"instagram", "douyin"})
    assert shown() == {ig.id, dy.id} and p.active and p.platform == ""
    p.set_platform("weibo")
    assert shown() == {inc.id} and p.platforms == {"weibo"} and p.platform == "weibo"
    p.set_platform("")
    assert len(shown()) == 5 and not p.active
    p.set_statuses(frozenset({TD.INCOMPLETE}))                # a display status
    assert shown() == {inc.id}
    p.set_statuses(frozenset({DONE}))                         # the scheduler's status still works
    assert shown() == {inc.id}
    p.set_statuses(TD.ACTION_STATUSES)                        # 需要处理
    assert shown() == {inc.id}
    p.set_statuses(None)
    p.set_source(TM.SOURCE_BULK)
    assert shown() == {bulk.id}
    p.set_source(TM.SOURCE_AUTO)
    assert shown() == {auto.id}
    p.set_source(TM.SOURCE_MANUAL)
    assert shown() == {ig.id, dy.id, inc.id}
    p.clear()
    assert len(shown()) == 5 and p.platforms == frozenset()


def test_tiers_tips_sources_and_platform_colours():
    assert ("批量导入", TM.SOURCE_BULK) in TM.SOURCE_FILTERS and TM.SOURCE_FILTERS[0] == ("全部来源", "")
    auto, bulk, manual = _st(priority=PRIORITY_AUTO), _st(priority=PRIORITY_BULK), _st(priority=PRIORITY_NORMAL)
    assert TM.is_auto_task(auto) and not TM.is_auto_task(bulk) and not TM.is_auto_task(manual)
    assert TA.is_auto({"priority": PRIORITY_AUTO}) and not TA.is_auto({"priority": PRIORITY_BULK})
    assert not TA.is_auto({}) and not TA.is_auto({"priority": "junk"})
    m = TM.TaskModel()
    for st in (auto, bulk, manual):
        m.upsert(st)
    tip = lambda r: m.data(m.index(r, TM.COL_STATUS), Qt.ToolTipRole)  # noqa: E731
    assert tip(0) == TM.PRIORITY_TIP and tip(1) == TM.BULK_PRIORITY_TIP and tip(2) is None
    bulk.status = PAUSED
    assert tip(1) == TM.BULK_PRIORITY_TIP
    assert list(TM.PLATFORM_COLORS) == list(PF.keys())


# ====================================================================== C10 / C11 hooks and their call points
def test_bulk_summary_and_hook_stubs():
    s = MB.BulkSummary()
    assert s == (0, 0, 0, 0, 0, 0) and s._fields == ("pending", "resident", "running", "failed", "held",
                                                      "paused_batches")
    s2 = MB.BulkSummary.from_event({"pending": 2984, "held": "5", "junk": 1, "failed": None})
    assert s2.pending == 2984 and s2.held == 5 and s2.failed == 0
    assert MB.BulkSummary.from_event(s2) is s2 and MB.BulkSummary.from_event(None) == MB.BulkSummary()
    for name in ("_bulk_owns", "_bulk_summary", "_bulk_resume_held", "_bulk_release", "_bulk_startup"):
        assert callable(getattr(MB.BulkMixin, name)), name
    assert issubclass(mw.MainWindow, MS.SafetyMixin) and issubclass(mw.MainWindow, MB.BulkMixin)
    for name in ("_login_actions", "_safety_watch", "_on_platform_state", "_login_saved", "_safety_startup"):
        assert callable(getattr(MS.SafetyMixin, name)), name
    assert MS.SafetyMixin()._login_actions([]) == []
    sigs = {m.name().data().decode(): m for i in range(mw._Bridge.staticMetaObject.methodCount())
            for m in [mw._Bridge.staticMetaObject.method(i)]}
    assert "platform_state" in sigs and "bulk_summary" in sigs
    assert [bytes(t).decode() for t in sigs["platform_state"].parameterTypes()] == ["QString"]


def test_every_hook_has_one_owner():
    """A group fills its hooks in place: a second definition in another mixin would shadow it (by the MRO) and leave the
    real one dead - e.g. a _facets_refresh in LayoutMixin would win over the one in TasksMixin."""
    owners = {"_facets_refresh": MT.TasksMixin, "_login_actions": MS.SafetyMixin, "_safety_watch": MS.SafetyMixin,
              "_on_platform_state": MS.SafetyMixin, "_login_saved": MS.SafetyMixin,
              "_safety_startup": MS.SafetyMixin, "_bulk_owns": MB.BulkMixin, "_bulk_summary": MB.BulkMixin,
              "_bulk_resume_held": MB.BulkMixin, "_bulk_release": MB.BulkMixin, "_bulk_startup": MB.BulkMixin,
              "_startup_hooks": mw.MainWindow, "_platform_state_changed": mw.MainWindow,
              "_save_platform_pauses": mw.MainWindow, "_pacing_for": mw.MainWindow,
              # v0.17: the self check's four hooks; v0.18: and _waits_unread
              "_selfcheck_startup": SC.SelfCheckMixin, "_on_sched_health": SC.SelfCheckMixin,
              "_write_failed": SC.SelfCheckMixin, "_write_ok": SC.SelfCheckMixin,
              "_waits_unread": SC.SelfCheckMixin}
    for name, owner in owners.items():
        defined = [k.__name__ for k in mw.MainWindow.__mro__ if name in vars(k)]
        assert defined == [owner.__name__], (name, defined)


@pytest.fixture()
def win(app, fresh_appdata, og_tmp):
    s = Settings.load()
    s.out_dir = str(og_tmp / "dl")
    s.restore_tasks = False
    s.check_updates = False
    w = mw.MainWindow(s)
    w._set_paused(True)
    yield w
    w.sched.shutdown()
    w._save_tasks(force=True)
    if w._indexer is not None:
        w._indexer.stop()


def test_hook_call_points_in_the_task_list(win, monkeypatch):
    w = win
    calls = []
    monkeypatch.setattr(type(w), "_safety_watch", lambda self, st: calls.append(("watch", st.id)))
    monkeypatch.setattr(type(w), "_bulk_resume_held", lambda self: calls.append(("resume",)) or 0)
    st = w.sched.add(TaskSpec(url="https://x.com/nasa/status/123", platform="x", kind="single", out_dir=w.s.out_dir))
    w._on_task_changed(st)
    assert ("watch", st.id) in calls
    w._set_paused(False)
    w._set_paused(True)
    assert calls.count(("resume",)) == 1, "继续队列 resumes the held bulk batches too"
    # the context menu: the login entries first
    login = QAction("登录 Instagram 并重试")
    monkeypatch.setattr(type(w), "_login_actions", lambda self, sel: [login])
    menus = []

    class _Menu(MT.QMenu):                               # a real exec() would block in a nested event loop
        def exec(self, *a, **k):
            menus.append([x.text() for x in self.actions()])

    monkeypatch.setattr(MT, "QMenu", _Menu)
    QApplication.processEvents()
    w.table.selectRow(0)
    QApplication.processEvents()
    w._context_menu(QPoint(1, 1))
    assert menus and menus[0][0] == "登录 Instagram 并重试" and menus[0][1] == "", menus
    # Delete: rows the bulk queue owns go through _bulk_release, the others are forgotten
    other = w.sched.add(TaskSpec(url="https://x.com/nasa/status/124", platform="x", kind="single",
                                 out_dir=w.s.out_dir))
    released = []
    monkeypatch.setattr(type(w), "_bulk_owns", lambda self, tid: tid == other.id)
    monkeypatch.setattr(type(w), "_bulk_release", lambda self, ids: released.append(set(ids)) or len(ids))
    w._remove([st, other])
    assert released == [{other.id}] and st.id not in w.sched.tasks and other.id in w.sched.tasks
    # the status bar reads the bulk summary
    monkeypatch.setattr(type(w), "_bulk_summary", lambda self: MB.BulkSummary(pending=2984, paused_batches=1))
    w._update_status()
    assert "批量另有 2,984" in w.status_label.text() and "批量已暂停 · 剩 2,984 条" in w.status_text


def test_bulk_release_stub_keeps_v015_behaviour(win):
    w = win
    st = w.sched.add(TaskSpec(url="https://x.com/nasa/status/125", platform="x", kind="single", out_dir=w.s.out_dir))
    assert w._bulk_owns(st.id) is False
    assert w._bulk_release({st.id}) == 1 and st.id not in w.sched.tasks
    assert w._bulk_summary() == MB.BulkSummary()
    w.bridge.bulk_summary.emit({"pending": 7})
    QApplication.processEvents()
    assert w._bulk_summary().pending == 7
    assert w._bulk_resume_held() == 0 and w._bulk_startup() is None


def test_bulk_owns_asks_the_dispatcher(win):
    w = win

    class _Dispatcher:
        task_ids = frozenset({"bulk-row"})

    old = w._bulk_dispatcher
    w._bulk_dispatcher = _Dispatcher()
    try:
        assert w._bulk_owns("bulk-row") is True and w._bulk_owns("manual-row") is False
    finally:
        w._bulk_dispatcher = old


# ====================================================================== C15 the test bootstrap
def test_gui_tests_run_on_the_bootstrapped_theme():
    import re

    app = QApplication.instance()
    strip = lambda css: re.sub(r"url\([^)]*\)", "url()", css)  # noqa: E731 - (picture paths follow %APPDATA%)
    assert strip(app.styleSheet()) == strip(T.stylesheet("light")), "conftest themes the QApplication (bootstrap)"
    assert any(isinstance(c, G.WheelGuard) for c in app.children())


def test_style_sheet_parse_errors_are_caught(qt_style_sheet_guard):
    import shiboken6

    w = QWidget()
    w.setStyleSheet("QWidget { color: red ")            # a missing brace
    w.ensurePolished()
    w.show()
    QApplication.processEvents()
    caught = [m for m in qt_style_sheet_guard if "Could not parse" in m]
    w.close()
    w.setStyleSheet("")                                  # (a later re-polish of all widgets must not warn again)
    shiboken6.delete(w)
    assert caught, "Qt's warning reached the guard"
    qt_style_sheet_guard.clear()                         # (provoked on purpose: the test must not fail for it)


def test_task_display_mode_texts_are_reachable_from_the_gui():
    st = _st(status="running", total=12, ok=10)
    assert TD.progress_mode(st) in TD.MODES and isinstance(TD.progress_text(st), str)
    assert time.time() > 0
