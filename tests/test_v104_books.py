"""Real Studio pages; isolated library, offline probe transport and no installed sources."""
from __future__ import annotations

import json
import os
from pathlib import Path
import time

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QPoint, Qt
from PySide6.QtGui import QColor, QFontDatabase, QImage, QPainter
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QAbstractButton, QApplication, QLabel, QMenu, QPushButton

from cozone.core import ebook_hub, settings
from cozone.core.ebook_importer import import_local_ebooks
from cozone.core.ebook_store import EbookStore
from cozone.gui.studio import page_ebook, window
from cozone.gui.studio.theme import STUDIO_THEMES, resolve_studio_theme, studio_theme
from tests.qt_helpers import qapp

EXPECTED_8_EXPORT_FORMATS = ("txt", "pdf", "epub", "azw3", "mobi", "md", "html", "fb2")
FOUR_THEMES = STUDIO_THEMES


@pytest.fixture
def app(request):
    qt_app = qapp(request)
    for name in ("msyh.ttc", "msyhbd.ttc", "msyhl.ttc", "segoeui.ttf", "simsun.ttc"):
        font = Path("C:/Windows/Fonts") / name
        if font.exists():
            QFontDatabase.addApplicationFont(str(font))
    return qt_app


def settle(rounds: int = 6) -> None:
    for _ in range(rounds):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        QApplication.processEvents()


def shot(win, label: str) -> None:
    settle()
    if folder := os.environ.get("V104_SHOTS"):
        out = Path(folder)
        out.mkdir(parents=True, exist_ok=True)
        tag = Path(os.environ.get("APPDATA", "")).parent.name
        if tag.endswith("red"):
            assert win.grab().save(str(out / f"{label}-{tag}.png"))
        else:
            assert win.grab().save(str(out / f"{label}.png"))


def shot_with_menu(win, menu: QMenu, anchor_btn, label: str) -> None:
    """Composite a top-level Qt.Popup QMenu onto the window grab so offscreen PNGs capture the open dropdown."""
    settle()
    if folder := os.environ.get("V104_SHOTS"):
        out = Path(folder)
        out.mkdir(parents=True, exist_ok=True)
        base_pix = win.grab()
        menu_pix = menu.grab()
        anchor_in_win = anchor_btn.mapTo(win, QPoint(0, anchor_btn.height() + 2))
        px = max(8, min(win.width() - menu_pix.width() - 8, anchor_in_win.x() + anchor_btn.width() - menu_pix.width()))
        py = anchor_in_win.y()
        if py + menu_pix.height() > win.height() - 8:
            py = max(8, anchor_btn.mapTo(win, QPoint(0, 0)).y() - menu_pix.height() - 2)
        painter = QPainter(base_pix)
        painter.drawPixmap(QPoint(px, py), menu_pix)
        painter.end()
        tag = Path(os.environ.get("APPDATA", "")).parent.name
        target = out / (f"{label}-{tag}.png" if tag.endswith("red") else f"{label}.png")
        assert base_pix.save(str(target))


def _rel_luminance(color: QColor) -> float:
    def _channel(v: int) -> float:
        s = v / 255.0
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

    return 0.2126 * _channel(color.red()) + 0.7152 * _channel(color.green()) + 0.0722 * _channel(color.blue())


def _contrast_ratio(a: QColor, b: QColor) -> float:
    l1, l2 = _rel_luminance(a), _rel_luminance(b)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def _sample_region_bg_and_peak_fg(img: QImage, x0: int, y0: int, w: int, h: int) -> tuple[QColor, QColor, float]:
    """Extract dominant background color and highest-contrast glyph pixel inside a rendered sub-rectangle."""
    x1 = max(0, min(img.width() - 1, x0))
    y1 = max(0, min(img.height() - 1, y0))
    x2 = max(x1 + 1, min(img.width(), x0 + w))
    y2 = max(y1 + 1, min(img.height(), y0 + h))

    counts: dict[int, int] = {}
    for yy in range(y1, y2):
        for xx in range(x1, x2):
            rgb = img.pixel(xx, yy) & 0x00FFFFFF
            counts[rgb] = counts.get(rgb, 0) + 1
    assert counts, "empty image sample region"
    dom_rgb = max(counts.items(), key=lambda kv: kv[1])[0]
    bg = QColor((dom_rgb >> 16) & 0xFF, (dom_rgb >> 8) & 0xFF, dom_rgb & 0xFF)

    best_fg = bg
    best_ratio = 1.0
    for rgb in counts:
        cand = QColor((rgb >> 16) & 0xFF, (rgb >> 8) & 0xFF, rgb & 0xFF)
        ratio = _contrast_ratio(cand, bg)
        if ratio > best_ratio:
            best_ratio = ratio
            best_fg = cand
    return bg, best_fg, best_ratio


def _import_sample_book(store: EbookStore, tmp_path: Path, filename: str = "星海航道日志.txt") -> str:
    book_file = tmp_path / filename
    book_file.write_text(
        "第一章 启航灯塔\n"
        + "深空航道测绘记录第一段正文。\n" * 24
        + "第二章 远岸信标\n"
        + "远岸信标观测摘要第二段正文。\n" * 24,
        encoding="utf-8",
    )
    ids = import_local_ebooks([book_file], store)
    assert len(ids) == 1
    return ids[0]


@pytest.fixture
def service(tmp_path):
    def source(name, key):
        return dict(bookSourceName=name, bookSourceUrl="https:" + "//" + key + ".invalid",
                    source_id=key, latency_ms=9876, searchUrl="/search",
                    ruleToc=dict(chapterList="li", chapterUrl="a"), ruleContent=dict(content="p"))

    preset = tmp_path / "preset.json"
    preset.write_text(json.dumps([source("离线样本", "fixture_a"), source("第二书库", "fixture_b"),
                                  source("第三书库", "fixture_c")]), encoding="utf-8")
    (tmp_path / "custom_ebook_sources.json").write_text(
        json.dumps([source("自定义书源", "fixture_d")]), encoding="utf-8")

    def restart():
        return ebook_hub.EbookHubService(builtin_sources_path=preset, app_dir_fn=lambda: tmp_path,
                                         include_public_providers=False)

    return restart


@pytest.fixture
def studio(app, tmp_path, monkeypatch, service, request):
    for key in ("OG_DISABLE_BRIDGE", "OG_SKIP_ONBOARDING", "OG_SKIP_UPDATE_CHECK"):
        monkeypatch.setenv(key, "1")
    monkeypatch.setattr(settings, "app_dir", lambda: tmp_path)
    monkeypatch.setattr(window, "app_dir", lambda: tmp_path)
    monkeypatch.setattr("cozone.gui.studio.page_live.probe_channels", lambda *a, **kw: [])
    monkeypatch.setattr(page_ebook.EbookDiscoverSection, "ensure_initial_load", lambda self: None)
    monkeypatch.setattr(page_ebook, "EbookHubService", service)
    store = EbookStore(base_dir=tmp_path / "library")
    monkeypatch.setattr(page_ebook, "shared_ebook_store", lambda: store)
    opts = settings.Settings(out_dir=str(tmp_path / "downloads"))
    opts.theme = getattr(request, "param", "obsidian")
    opts.watch_clipboard = opts.health_probe = opts.check_updates = opts.restore_tasks = False
    opts.auto_update_kernel = False
    studio_theme.apply(opts.theme, app=app, reduced_motion=True)
    win = window.StudioWindow(opts)
    try:
        win.host.set_paused(True)
        win.resize(1260, 830)
        win.show()
        win.activateWindow()
        win.switch_workspace("ebook", target_page="ebook_sources")
        settle()
        assert win.page_ebook.sources_table.rowCount() == 4
        yield win
    finally:
        win.shutdown()
        win.close()
        win.deleteLater()
        settle()
        store.close()


def status(page):
    cell = page.sources_table.cellWidget(0, 5)
    return " ".join(label.text() for label in cell.findChildren(QLabel))


# ---------------------------------------------------------------------------
# C02 · 书架与书源页（8 格式下拉菜单键盘可达、940/1260 窄栏折叠与双按钮无裁切）
# ---------------------------------------------------------------------------


def test_c02_export_format_dropdown_eight_formats_and_keyboard(studio, tmp_path):
    page = studio.page_ebook
    shelf = page.shelf_sec

    bid = _import_sample_book(page.store, tmp_path)
    shelf.refresh_shelf(select_book_id=bid)
    studio.switch_workspace("ebook", target_page="ebook_shelf")
    studio.resize(940, 620)
    settle()

    # 1. Shelf inspector merges 8 export buttons into a single keyboard-reachable dropdown menu
    assert hasattr(shelf, "export_format_menu_btn"), "shelf inspector must expose export_format_menu_btn"
    assert hasattr(shelf, "export_format_menu"), "shelf inspector must expose export_format_menu"
    menu_btn = shelf.export_format_menu_btn
    menu: QMenu = shelf.export_format_menu
    assert menu_btn.isVisible() and menu_btn.isEnabled()
    assert menu_btn.focusPolicy() == Qt.StrongFocus
    assert menu_btn.menu() is menu

    # Old 8 inline buttons must not clutter/clip the inspector layout visibly
    visible_old_cells = [b for b in shelf.export_format_buttons.values() if b.isVisible()]
    assert not visible_old_cells, f"expected 8 inline export buttons merged into dropdown, saw {len(visible_old_cells)}"

    shelf_actions = [act for act in menu.actions() if not act.isSeparator()]
    shelf_fmt_map = {str(act.data() or "").lower(): act for act in shelf_actions}
    assert tuple(shelf_fmt_map.keys()) == EXPECTED_8_EXPORT_FORMATS
    for fmt in EXPECTED_8_EXPORT_FORMATS:
        assert fmt.upper() in shelf_fmt_map[fmt].text().upper()

    # Real keyboard navigation on the popup menu (focus -> popup -> arrow keys -> Return)
    menu_btn.setFocus(Qt.TabFocusReason)
    settle()
    assert menu_btn.hasFocus()
    menu.popup(menu_btn.mapToGlobal(QPoint(0, menu_btn.height())))
    settle()
    assert menu.isVisible()
    menu.setActiveAction(shelf_fmt_map["txt"])
    settle()
    shot_with_menu(studio, menu, menu_btn, "C02-shelf-export-menu-940x620")
    for _ in range(3):
        QTest.keyClick(menu, Qt.Key_Down)
        settle(2)
    assert menu.activeAction() is shelf_fmt_map["azw3"]
    QTest.keyClick(menu, Qt.Key_Return)
    settle()
    assert page._last_export_dialog is not None
    assert page._last_export_dialog.selected_format() == "azw3"
    page._last_export_dialog.close()
    settle()

    # Verify all 8 formats open EbookExportDialog pre-selected to that exact format
    for fmt in EXPECTED_8_EXPORT_FORMATS:
        shelf_fmt_map[fmt].trigger()
        settle(2)
        dlg = page._last_export_dialog
        assert dlg is not None and dlg.selected_format() == fmt
        dlg.close()
        settle(2)

    # 2. Sources section transcode strip also merges 8 formats into a keyboard-reachable dropdown menu
    studio.switch_workspace("ebook", target_page="ebook_sources")
    settle()
    assert hasattr(page, "btn_export_format_menu"), "sources page must expose btn_export_format_menu"
    assert hasattr(page, "export_format_menu"), "sources page must expose export_format_menu"
    src_menu_btn = page.btn_export_format_menu
    src_menu: QMenu = page.export_format_menu
    assert src_menu_btn.isVisible() and src_menu_btn.isEnabled()
    assert src_menu_btn.focusPolicy() == Qt.StrongFocus
    assert src_menu_btn.menu() is src_menu
    assert not [b for b in page.quick_export_buttons.values() if b.isVisible()]

    src_actions = [act for act in src_menu.actions() if not act.isSeparator()]
    src_fmt_map = {str(act.data() or "").lower(): act for act in src_actions}
    assert tuple(src_fmt_map.keys()) == EXPECTED_8_EXPORT_FORMATS
    src_menu.popup(src_menu_btn.mapToGlobal(QPoint(0, src_menu_btn.height())))
    settle(2)
    src_menu.setActiveAction(src_fmt_map["fb2"])
    QTest.keyClick(src_menu, Qt.Key_Return)
    settle()
    assert page._last_export_dialog is not None
    assert page._last_export_dialog.selected_format() == "fb2"
    page._last_export_dialog.close()
    settle()


def test_c02_narrow_940_and_1260_shelf_reader_sources_no_clipping(studio, tmp_path):
    page = studio.page_ebook
    shelf = page.shelf_sec

    def _assert_buttons_unclipped(root_widget, context: str) -> None:
        for btn in root_widget.findChildren(QAbstractButton):
            if not btn.isVisible():
                continue
            txt = btn.text().strip()
            if not txt:
                continue
            need_w = btn.fontMetrics().horizontalAdvance(txt) - 1
            assert btn.width() >= need_w, (
                f"[{context}] button {txt!r} ({btn.objectName()}) width={btn.width()} < textAdvance={need_w}"
            )
            assert not btn.visibleRegion().isEmpty(), (
                f"[{context}] button {txt!r} ({btn.objectName()}) has empty visibleRegion"
            )

    # 1. Screen 1: Empty shelf at 940x620 — tools fold into '更多' without losing entries
    studio.resize(940, 620)
    studio.switch_workspace("ebook", target_page="ebook_shelf")
    shelf.refresh_shelf()
    settle()
    assert shelf.catalog_stack.currentWidget() is shelf.empty_state
    assert hasattr(shelf, "more_btn") and shelf.more_btn.isVisible()
    shelf_more_texts = " | ".join(a.text() for a in shelf.more_menu.actions() if not a.isSeparator())
    assert "导入本地书籍" in shelf_more_texts and "批量导出" in shelf_more_texts
    assert shelf.filter_edit.isVisible() and shelf.filter_edit.width() >= 110
    _assert_buttons_unclipped(shelf, "shelf-empty-940")
    shot(studio, "C02-shelf-empty-940x620")

    # 2. Screen 2: Unopened reader at 940x620 — empty guidance & both navigation signals wired in page_ebook
    studio.switch_workspace("ebook", target_page="ebook_reader")
    settle()
    reflow = page.reflow_view
    assert reflow.current_book_id == ""
    assert hasattr(reflow, "empty_state") and reflow.empty_state.isVisible()
    assert not reflow.bottom_bar.isVisible()
    QTest.mouseClick(reflow.btn_empty_go_discover, Qt.LeftButton)
    settle()
    assert page.current_section() == "ebook_discover"
    studio.switch_workspace("ebook", target_page="ebook_reader")
    settle()
    shot(studio, "C02-shelf-reader-empty-nav-940x620")
    QTest.mouseClick(reflow.btn_empty_go_shelf, Qt.LeftButton)
    settle()
    assert page.current_section() == "ebook_shelf"

    # 3. Screen 3: Selected book on shelf at 940x620
    bid = _import_sample_book(page.store, tmp_path)
    shelf.refresh_shelf(select_book_id=bid)
    deadline = time.monotonic() + 5.0
    while shelf.toc_list.count() == 0 and time.monotonic() < deadline:
        QTest.qWait(15)
    settle()
    assert shelf.selected_book_id() == bid
    _assert_buttons_unclipped(shelf, "shelf-selected-940")
    shot(studio, "C02-shelf-selected-940x620")

    # 4. Screen 4: Sources page at 940x620 AND 1260x830 — filter pills unclipped, '更多' menu keeps entries,
    #    and inline '测速' + custom '移除' coexist without truncation or overlap
    for width, height, tag in ((940, 620, "940x620"), (1260, 830, "1260x830")):
        studio.resize(width, height)
        studio.switch_workspace("ebook", target_page="ebook_sources")
        settle()

        assert page.source_filter_edit.isVisible() and page.source_filter_edit.width() >= 120
        assert page.source_kind_segment.isVisible()
        for seg_btn in page.source_kind_segment.findChildren(QPushButton):
            assert seg_btn.isVisible()
            txt_w = seg_btn.fontMetrics().horizontalAdvance(seg_btn.text())
            assert seg_btn.width() >= txt_w + 10, (
                f"[{tag}] source filter pill {seg_btn.text()!r} truncated: width={seg_btn.width()}, txt={txt_w}"
            )

        if width == 940:
            assert hasattr(page, "btn_sources_more") and page.btn_sources_more.isVisible()
            more_labels = " | ".join(a.text() for a in page.sources_more_menu.actions() if not a.isSeparator())
            assert "导入阅读3.0书源" in more_labels
            assert "打开多格式导出弹窗" in more_labels
            page.sources_more_menu.popup(
                page.btn_sources_more.mapToGlobal(QPoint(0, page.btn_sources_more.height()))
            )
            settle(2)
            shot_with_menu(studio, page.sources_more_menu, page.btn_sources_more, "C02-sources-more-menu-940x620")
            page.sources_more_menu.close()
            settle(2)
        else:
            assert page.btn_import_legado.isVisible()
            assert page.btn_open_exporter.isVisible()

        tbl = page.sources_table
        assert tbl.horizontalScrollBar().maximum() == 0, f"[{tag}] unexpected horizontal scrollbar on sources_table"

        builtin_cell = tbl.cellWidget(0, 6)
        builtin_btns = [b for b in builtin_cell.findChildren(QPushButton) if b.isVisible()]
        assert [b.text() for b in builtin_btns] == ["测速"]

        custom_cell = tbl.cellWidget(3, 6)
        custom_btns = [b for b in custom_cell.findChildren(QPushButton) if b.isVisible()]
        assert [b.text() for b in custom_btns] == ["测速", "移除"]

        vp_rect = tbl.viewport().rect()
        for b in (*builtin_btns, *custom_btns):
            min_txt_w = b.fontMetrics().horizontalAdvance(b.text()) + 14
            assert b.width() >= min_txt_w, f"[{tag}] inline button {b.text()!r} width={b.width()} < {min_txt_w}"
            top_left = b.mapTo(tbl.viewport(), QPoint(0, 0))
            bot_right = b.mapTo(tbl.viewport(), QPoint(b.width() - 1, b.height() - 1))
            assert vp_rect.contains(top_left) and vp_rect.contains(bot_right), (
                f"[{tag}] inline button {b.text()!r} clipped outside table viewport: {top_left}..{bot_right} vs {vp_rect}"
            )

        b_probe, b_rm = custom_btns
        p_right = b_probe.mapTo(custom_cell, QPoint(b_probe.width() - 1, 0)).x()
        r_left = b_rm.mapTo(custom_cell, QPoint(0, 0)).x()
        assert b_probe.geometry().right() < r_left, (
            f"[{tag}] inline '测速' and '移除' overlap: {b_probe.geometry()} vs {b_rm.geometry()} ({p_right} >= {r_left})"
        )

        _assert_buttons_unclipped(page.sources_sec, f"sources-{tag}")
        shot(studio, f"C02-sources-{tag}")


# ---------------------------------------------------------------------------
# C03 · 书源表四主题可读性（冷启动 + 动态切换，表头/表体/选中/悬停/禁用/焦点/行内按钮 >= 4.5:1）
# ---------------------------------------------------------------------------


def test_c03_sources_table_four_themes_cold_start_and_runtime_contrast(studio, app, service):
    page = studio.page_ebook
    tbl = page.sources_table

    page.hub.set_source_enabled("fixture_c", False)
    page.refresh_sources()
    settle()

    def _verify_theme_table(target_page, theme_name: str, *, mode_label: str) -> None:
        tok = studio_theme.token
        resolved = resolve_studio_theme(theme_name)
        assert studio_theme.name == resolved
        table = target_page.sources_table
        assert "#111115" not in table.styleSheet().lower(), "hardcoded #111115 must be removed from sources_table"

        assert _contrast_ratio(QColor(tok("muted")), QColor(tok("surface"))) >= 4.5, f"{theme_name} header token < 4.5"
        assert _contrast_ratio(QColor(tok("text")), QColor(tok("card"))) >= 4.5, f"{theme_name} body token < 4.5"
        assert _contrast_ratio(QColor(tok("text")), QColor(tok("sel"))) >= 4.5, f"{theme_name} selected token < 4.5"
        assert _contrast_ratio(QColor(tok("text")), QColor(tok("hover"))) >= 4.5, f"{theme_name} hover token < 4.5"
        assert _contrast_ratio(QColor(tok("text")), QColor(tok("card2"))) >= 4.5, f"{theme_name} inline button token < 4.5"

        table.selectRow(0)
        table.setFocus(Qt.TabFocusReason)
        settle()

        hdr = table.horizontalHeader()
        hdr_img = hdr.grab().toImage()
        sec1_x = hdr.sectionViewportPosition(1)
        sec1_w = hdr.sectionSize(1)
        hdr_bg, hdr_fg, hdr_ratio = _sample_region_bg_and_peak_fg(
            hdr_img, sec1_x + 4, 3, max(24, sec1_w - 8), max(12, hdr.height() - 6)
        )
        assert hdr_ratio >= 4.5, (
            f"[{mode_label}/{theme_name}] rendered header contrast {hdr_ratio:.2f} < 4.5 (bg={hdr_bg.name()}, fg={hdr_fg.name()})"
        )

        vp_img = table.viewport().grab().toImage()
        r_body = table.visualRect(table.model().index(1, 1)).adjusted(4, 4, -4, -4)
        body_bg, body_fg, body_ratio = _sample_region_bg_and_peak_fg(
            vp_img, r_body.x(), r_body.y(), min(160, r_body.width()), r_body.height()
        )
        assert body_ratio >= 4.5, (
            f"[{mode_label}/{theme_name}] rendered body contrast {body_ratio:.2f} < 4.5 (bg={body_bg.name()}, fg={body_fg.name()})"
        )
        if resolved == "alabaster":
            assert _rel_luminance(body_bg) > 0.75, (
                f"[{mode_label}/{theme_name}] light theme rendered dark table background {body_bg.name()}"
            )
        else:
            assert _rel_luminance(body_bg) < 0.15, (
                f"[{mode_label}/{theme_name}] dark theme rendered unexpected background {body_bg.name()}"
            )

        r_sel = table.visualRect(table.model().index(0, 1)).adjusted(4, 4, -4, -4)
        sel_bg, sel_fg, sel_ratio = _sample_region_bg_and_peak_fg(
            vp_img, r_sel.x(), r_sel.y(), min(160, r_sel.width()), r_sel.height()
        )
        assert sel_ratio >= 4.5, (
            f"[{mode_label}/{theme_name}] rendered selected contrast {sel_ratio:.2f} < 4.5 (bg={sel_bg.name()}, fg={sel_fg.name()})"
        )

        r_hover = table.visualRect(table.model().index(1, 1))
        QTest.mouseMove(table.viewport(), r_hover.center())
        settle(2)
        vp_hover_img = table.viewport().grab().toImage()
        hov_bg, hov_fg, hov_ratio = _sample_region_bg_and_peak_fg(
            vp_hover_img, r_hover.x() + 4, r_hover.y() + 4, min(160, r_hover.width() - 8), r_hover.height() - 8
        )
        assert hov_ratio >= 4.5, (
            f"[{mode_label}/{theme_name}] rendered hover contrast {hov_ratio:.2f} < 4.5 (bg={hov_bg.name()}, fg={hov_fg.name()})"
        )
        QTest.mouseMove(target_page, QPoint(0, 0))
        QCoreApplication.sendEvent(table.viewport(), QEvent(QEvent.Type.Leave))
        settle(2)

        r_dis = table.visualRect(table.model().index(2, 1)).adjusted(4, 4, -4, -4)
        dis_row_bg, dis_row_fg, dis_row_ratio = _sample_region_bg_and_peak_fg(
            vp_img, r_dis.x(), r_dis.y(), min(160, r_dis.width()), r_dis.height()
        )
        assert dis_row_ratio >= 4.5, (
            f"[{mode_label}/{theme_name}] disabled-source row text contrast {dis_row_ratio:.2f} < 4.5"
        )

        custom_cell = table.cellWidget(3, 6)
        inline_btns = [b for b in custom_cell.findChildren(QPushButton) if b.isVisible()]
        assert len(inline_btns) == 2
        for btn in inline_btns:
            b_img = btn.grab().toImage()
            b_bg, b_fg, b_ratio = _sample_region_bg_and_peak_fg(
                b_img, 3, 3, max(16, btn.width() - 6), max(12, btn.height() - 6)
            )
            assert b_ratio >= 4.5, (
                f"[{mode_label}/{theme_name}] inline button {btn.text()!r} contrast {b_ratio:.2f} < 4.5 "
                f"(bg={b_bg.name()}, fg={b_fg.name()})"
            )

        probe_btn = inline_btns[0]
        probe_btn.setFocus(Qt.TabFocusReason)
        settle(2)
        f_img = probe_btn.grab().toImage()
        _, _, f_ratio = _sample_region_bg_and_peak_fg(
            f_img, 3, 3, max(16, probe_btn.width() - 6), max(12, probe_btn.height() - 6)
        )
        assert f_ratio >= 4.5, f"[{mode_label}/{theme_name}] focused inline button contrast {f_ratio:.2f} < 4.5"

        probe_btn.setEnabled(False)
        settle(2)
        d_img = probe_btn.grab().toImage()
        d_bg, _, d_ratio = _sample_region_bg_and_peak_fg(
            d_img, 3, 3, max(16, probe_btn.width() - 6), max(12, probe_btn.height() - 6)
        )
        assert d_ratio > 1.5, f"[{mode_label}/{theme_name}] disabled button invisible ({d_ratio:.2f})"
        if resolved == "alabaster":
            assert _rel_luminance(d_bg) > 0.70, f"[{mode_label}/{theme_name}] disabled button stuck on dark bg {d_bg.name()}"
        probe_btn.setEnabled(True)
        table.setFocus(Qt.TabFocusReason)
        settle(2)

    studio.resize(1260, 830)
    studio.switch_workspace("ebook", target_page="ebook_sources")
    for theme_name in ("alabaster", "paper", "midnight", "obsidian"):
        studio_theme.apply(theme_name, app=app, reduced_motion=True)
        settle()
        _verify_theme_table(page, theme_name, mode_label="runtime")
        shot(studio, f"C03-sources-{theme_name}")

    for theme_name in FOUR_THEMES:
        studio_theme.apply(theme_name, app=app, reduced_motion=True)
        cold_page = page_ebook.EbookHubPage(store=page.store, hub=service())
        cold_page.resize(1090, 720)
        cold_page.switch_section("ebook_sources")
        cold_page.show()
        settle()
        try:
            _verify_theme_table(cold_page, theme_name, mode_label="cold-start")
        finally:
            cold_page.shutdown()
            cold_page.close()
            cold_page.deleteLater()
            settle()

    studio_theme.apply("obsidian", app=app, reduced_motion=True)
    settle()
    assert tbl.rowCount() == 4


# ---------------------------------------------------------------------------
# C07 · 书源状态（区分预置数据、本机实测、探测失败、结果过期与重启持久化）
# ---------------------------------------------------------------------------


def test_c07_offline_no_sample_latency(studio):
    page = studio.page_ebook
    row = page.hub.list_sources()[0]
    shot(studio, "C07-untested")
    assert "未测速" in status(page) and "9876" not in status(page)
    assert row["status"] == "untested" and row["latency_ms"] is row["latency"] is None
    assert row["preset_latency_ms"] == 9876 and row["checked_at"] is None


def test_c07_local_probe_failure_restart_expiry(studio, service, monkeypatch):
    page = studio.page_ebook
    now = int(time.time())
    clock = [now]

    class Engine:
        def search(self, *args, **kwargs):
            if clock[0] == now:
                return [object()]
            raise OSError("offline fixture")

    time_perf = time.perf_counter

    class Clock:
        time = staticmethod(lambda: clock[0])
        perf_counter = staticmethod(time_perf)

    monkeypatch.setattr(ebook_hub, "time", Clock)
    monkeypatch.setattr(page.hub, "_make_legado_engine", lambda cfg: Engine())

    def probe():
        btn = page.sources_table.cellWidget(0, 6).findChild(QPushButton)
        QTest.mouseClick(btn, Qt.LeftButton)
        deadline = time.monotonic() + 10
        while page._probe_worker is not None and time.monotonic() < deadline:
            QTest.qWait(10)
        settle()
        assert page._probe_worker is None
        return service().list_sources()[0]

    row = probe()
    shot(studio, "C07-online")
    assert row["status"] == "online" and row["checked_at"] == now
    assert row["last_success_at"] == now and row["latency_ms"] != 9876
    assert "在线" in status(page) and time.strftime("%H:%M", time.localtime(now)) in status(page)
    clock[0] += 120
    row = probe()
    page.hub = service()
    page.refresh_sources()
    shot(studio, "C07-offline")
    assert row["status"] == "offline" and row["checked_at"] == now + 120
    assert row["last_success_at"] == now and row["latency_ms"] is None
    assert "不可达" in status(page) and "在线" not in status(page) and "ms" not in status(page)
    tip = page.sources_table.cellWidget(0, 5).toolTip()
    assert "最近成功" in tip and time.strftime("%H:%M", time.localtime(now)) in tip
    clock[0] += 86401
    page.refresh_sources()
    shot(studio, "C07-expired")
    stale = service().list_sources()[0]
    assert stale["status"] == "expired" and stale["checked_at"] == now + 120
    assert "已过期" in status(page) and "在线" not in status(page)
    assert page.hub.list_sources()[1]["status"] == "untested"


def test_c07_disabled_and_imported_custom_source_never_leak_preset_latency(service):
    hub = service()
    hub.set_source_enabled("fixture_b", False)
    rows = {r["source_id"]: r for r in hub.list_sources()}
    assert rows["fixture_a"]["status"] == "untested"
    assert rows["fixture_a"]["latency_ms"] is None
    assert rows["fixture_b"]["status"] == "disabled"
    assert rows["fixture_b"]["latency_ms"] is None

    imported = hub.import_legado_sources_json(
        json.dumps(
            [
                {
                    "bookSourceName": "新导入样本源",
                    "bookSourceUrl": "https://new-custom.invalid",
                    "source_id": "fixture_new",
                    "latency_ms": 4321,
                    "searchUrl": "/s?q={{key}}",
                    "ruleToc": {"chapterList": "li", "chapterUrl": "a"},
                    "ruleContent": {"content": "p"},
                }
            ]
        )
    )
    assert imported["imported_count"] == 1
    fresh = next(r for r in service().list_sources() if r["source_id"] == "fixture_new")
    assert fresh["status"] == "untested"
    assert fresh["latency_ms"] is None and fresh["latency"] is None
    assert fresh["preset_latency_ms"] == 4321
    assert fresh["checked_at"] is None and fresh["last_success_at"] is None

