"""真实离屏阅读、临时图书库；不连接书源。"""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QPushButton, QWidget

from cozone.core.ebook_exporter import export_epub
from cozone.core.ebook_importer import import_local_ebooks
from cozone.core.ebook_pdf_exporter import export_pdf
from cozone.core.ebook_store import EbookStore
from cozone.gui.studio.ebook_pdf_view import EbookPdfView, HAS_QTPDF
from cozone.gui.studio.ebook_reflow_view import EbookReflowView
from tests.qt_helpers import qapp


TEXT = "唯一段首" + "长段文字。" * 499 + "唯一中段" + "读到末尾。" * 499 + "唯一的段尾标志"


def settle(rounds: int = 8) -> None:
    for _ in range(rounds):
        QApplication.processEvents()


def shot(widget, name: str) -> None:
    if folder := os.getenv("V104_SHOTS"):
        from cozone.gui.studio.theme import build_studio_palette, studio_theme

        app_inst = QApplication.instance()
        prev_qss = app_inst.styleSheet() if app_inst is not None else ""
        prev_pal = app_inst.palette() if app_inst is not None else None
        applied = False
        if app_inst is not None and "#studioShell" not in prev_qss:
            studio_theme.apply("obsidian", app=app_inst, accent="cobalt")
            app_inst.setPalette(build_studio_palette("obsidian", accent_key="cobalt"))
            applied = True
        try:
            QApplication.processEvents()
            out = Path(folder)
            out.mkdir(parents=True, exist_ok=True)
            assert widget.grab().save(str(out / (name + ".png")))
        finally:
            if applied and app_inst is not None:
                if prev_pal is not None:
                    app_inst.setPalette(prev_pal)
                app_inst.setStyleSheet(prev_qss)


def add(store: EbookStore, path: Path, text: str):
    path.write_text(text, encoding="utf-8")
    (bid,) = import_local_ebooks([path], store)
    return store.load_book_document(bid), bid


def _build_distinct_chapter_body(tag: str, count: int = 160) -> str:
    paras = [
        f"【{tag}-段落{i:03d}】远航日志记录第{i:03d}号航标坐标与星图观测摘要，确保每行锚点唯一可辨识。"
        for i in range(count)
    ]
    return "\n".join(paras)


def _top_scroll_line_info(browser) -> tuple[int, float, float, str]:
    """Return (char_offset, line_top_y, line_height, snippet) for the topmost visible line in scroll mode."""
    doc = browser.document()
    lay = doc.documentLayout()
    _ = lay.documentSize()
    y = float(browser.verticalScrollBar().value())
    plain = doc.toPlainText()
    block = doc.begin()
    best = (0, 0.0, max(20.0, float(browser.fontMetrics().lineSpacing())), plain[:18].strip())
    while block.isValid():
        rect = lay.blockBoundingRect(block)
        blay = block.layout()
        if blay is not None:
            for i in range(blay.lineCount()):
                line = blay.lineAt(i)
                l_top = rect.top() + line.y()
                l_h = max(16.0, line.height())
                off = block.position() + line.textStart()
                line_end = min(len(plain), off + max(1, line.textLength()))
                seg = plain[off:line_end].replace("\n", "").strip()
                if not seg:
                    seg = plain[off : off + 18].split("\n", 1)[0].strip()
                if l_top + l_h * 0.5 >= y:
                    return off, l_top, l_h, seg
                best = (off, l_top, l_h, seg)
        block = block.next()
    return best


def _offset_line_y(browser, char_offset: int) -> tuple[float, float]:
    """Return (expected_clamped_scroll_y, line_height) for char_offset in current browser layout."""
    doc = browser.document()
    lay = doc.documentLayout()
    _ = lay.documentSize()
    plain_len = max(1, len(doc.toPlainText()))
    clamped = max(0, min(int(char_offset), plain_len - 1))
    block = doc.findBlock(clamped)
    rect = lay.blockBoundingRect(block)
    blay = block.layout()
    sb_max = float(browser.verticalScrollBar().maximum())
    if blay is not None and blay.lineCount() > 0:
        line = blay.lineForTextPosition(max(0, clamped - block.position()))
        if line.isValid():
            raw_y = rect.top() + line.y()
            return max(0.0, min(raw_y, sb_max)), max(16.0, line.height())
    return max(0.0, min(rect.top(), sb_max)), max(20.0, float(browser.fontMetrics().lineSpacing()))


def _dual_spread_text(view: EbookReflowView) -> str:
    """Extract exact plain text rendered across the active left+right dual spread pages."""
    canvas = view.spread_canvas
    doc = canvas.text_document()
    lay = doc.documentLayout()
    _ = lay.documentSize()
    ph = max(1.0, doc.pageSize().height())
    left_pg = canvas.left_page_index
    right_pg = left_pg + 1
    y_min = left_pg * ph - 1.0
    y_max = min(canvas.total_pages, right_pg + 1) * ph - 1.0
    chunks: list[str] = []
    block = doc.begin()
    while block.isValid():
        rect = lay.blockBoundingRect(block)
        blay = block.layout()
        btxt = block.text()
        if blay is not None:
            for i in range(blay.lineCount()):
                line = blay.lineAt(i)
                ly = rect.top() + line.y()
                if y_min <= ly < y_max:
                    chunks.append(btxt[line.textStart() : line.textStart() + line.textLength()])
        block = block.next()
    return "".join(chunks)


@pytest.fixture
def reader(request, tmp_path):
    app = qapp(request)
    store = EbookStore(base_dir=tmp_path / "db")
    view = EbookReflowView()
    view.resize(940, 620)
    view.show()
    settle()
    try:
        yield view, store
    finally:
        view.close()
        view.deleteLater()
        app.processEvents()
        store.close()


def pages(view):
    browser = view.single_browser
    displayed = []
    chapter = view.current_chapter_index
    for index in range(view.total_pages):
        settle()
        assert view.current_chapter_index == chapter
        assert view.current_page_index == index
        assert browser.verticalScrollBar().maximum() == 0
        displayed.append(browser.toPlainText())
        if index + 1 < view.total_pages:
            QTest.keyClick(browser, Qt.Key_PageDown)
    for index in reversed(range(view.total_pages)):
        settle()
        assert view.current_chapter_index == chapter
        assert view.current_page_index == index
        assert browser.toPlainText() == displayed[index]
        if index:
            QTest.keyClick(browser, Qt.Key_PageUp)
    return "".join(displayed)


def test_b06_one_paragraph_exact_forward_and_back(reader, tmp_path):
    view, store = reader
    assert len(TEXT) == 5005
    doc, bid = add(store, tmp_path / "长段.txt", "第一章 旅途\n" + TEXT)
    assert len(doc.chapters) == 1 and doc.chapters[0].content_text == TEXT
    view.open_document(doc, book_id=bid, store=store)
    view.set_reading_mode("single")
    settle()
    assert view.total_pages > 1
    for width, size in ((940, 17), (940, 30), (640, 30)):
        view.resize(width, 620)
        view.set_font_size(size)
        settle()
        shot(view, f"B06-single-{width}-{size}")
        assert pages(view) == doc.chapters[0].title + "\n" + TEXT


def test_b06_epub_boundaries_progress_and_reflow(reader, tmp_path):
    view, store = reader
    doc, _ = add(store, tmp_path / "旅程.txt", "第一章 出发\n" + TEXT + "\n第二章 终点\n" + TEXT[::-1])
    epub = export_epub(doc, tmp_path / "旅行.epub")
    bid, = import_local_ebooks([epub], store)
    doc = store.load_book_document(bid)
    first = len(doc.chapters) - 2
    assert first >= 0
    view.open_document(doc, book_id=bid, store=store, initial_chapter=first)
    view.set_reading_mode("single")
    settle()
    for idx, expected in enumerate((TEXT, TEXT[::-1]), start=first):
        assert view.current_chapter_index == idx
        assert view.total_pages > 1
        assert pages(view) == doc.chapters[idx].title + "\n" + expected
        for _ in range(view.total_pages - 1):
            view.flush_progress()
            assert store.get_progress(bid)["progress_pct"] < 99.5
            assert view.next_page()
        assert view.single_browser.toPlainText().endswith(expected[-7:])
        if idx == first:
            assert view.next_page()
            assert view.current_chapter_index == first + 1
            assert view.prev_page()
            assert view.single_browser.toPlainText().endswith(expected[-7:])
            assert view.next_page()
    shot(view, "B06-epub-end")
    assert not view.next_page()
    view.flush_progress()
    assert store.get_progress(bid)["progress_pct"] == 100
    assert view.prev_page()
    view.flush_progress()
    assert store.get_progress(bid)["progress_pct"] < 99.5


def test_b06_multi_paragraph_and_single_dual_mode_switch_reach_tail(reader, tmp_path):
    view, store = reader
    p1 = "首段引子：" + "星海航道测绘记录。" * 240 + "【首段收束】"
    p2 = "中段短句：灯塔信号稳定。"
    p3 = "末段长文：" + "深空观测日志连续条目。" * 240 + "唯一的段尾标志"
    multi_text = f"第一章 多段混排\n{p1}\n{p2}\n{p3}"
    doc, bid = add(store, tmp_path / "多段混排.txt", multi_text)

    view.open_document(doc, book_id=bid, store=store)
    view.resize(940, 620)
    view.set_font_size(22)
    view.set_reading_mode("single")
    settle()

    assert view.total_pages > 3
    collected_pages: list[str] = []
    for idx in range(view.total_pages):
        settle()
        assert view.current_page_index == idx
        assert view.single_browser.verticalScrollBar().maximum() == 0
        collected_pages.append(view.single_browser.toPlainText())
        if idx + 1 < view.total_pages:
            assert view.next_page()

    # Every character of title + p1 + p2 + p3 must appear in exact order without skip or duplication
    expected_chars = (doc.chapters[0].title + p1 + p2 + p3).replace("\n", "")
    actual_chars = "".join(collected_pages).replace("\n", "")
    assert actual_chars == expected_chars
    assert collected_pages[-1].endswith("唯一的段尾标志")

    # Switch between single and dual modes at 940x620 and large font, verify tail marker reachable in dual
    view.go_to_chapter(0, target_page=0)
    view.set_reading_mode("dual")
    settle()
    assert view.reading_mode == "dual"
    assert view.spread_canvas.total_pages > 2

    dual_seen: list[str] = []
    while True:
        settle()
        dual_seen.append(_dual_spread_text(view))
        if not view.next_page():
            break
    shot(view, "B06-dual-tail")
    assert "唯一的段尾标志" in dual_seen[-1]
    assert "".join(dual_seen).replace("\n", "") == expected_chars

    # Switch back from dual tail to single mode: reading anchor at tail must remain readable to end
    view.set_reading_mode("single")
    settle()
    while view.next_page():
        settle()
    assert view.single_browser.toPlainText().endswith("唯一的段尾标志")


def test_b07_scroll_progress_no_clobber_reopen_restart_reflow_and_fast_switch(reader, tmp_path):
    view, store = reader
    body_a = _build_distinct_chapter_body("甲书", 180)
    body_b = _build_distinct_chapter_body("乙书", 180)
    doc_a, bid_a = add(store, tmp_path / "甲书.txt", "第一章 远航甲\n" + body_a)
    doc_b, bid_b = add(store, tmp_path / "乙书.txt", "第一章 远航乙\n" + body_b)

    view.resize(940, 620)
    view.open_document(doc_a, book_id=bid_a, store=store)
    view.set_reading_mode("scroll")
    settle()

    sb = view.single_browser.verticalScrollBar()
    assert sb.maximum() > 800
    target_75 = int(round(sb.maximum() * 0.75))
    sb.setValue(target_75)
    settle()
    view.flush_progress()

    anchor_off_a, _, line_h_a, anchor_snip_a = _top_scroll_line_info(view.single_browser)
    saved_a = store.get_progress(bid_a)
    assert saved_a is not None
    assert saved_a["scroll_ratio"] == pytest.approx(0.75, abs=0.04)
    assert saved_a["char_offset"] > 0
    assert len(anchor_snip_a) >= 8

    # 1. Reopen in the SAME reader instance: must NOT write back 0 during doc.clear()/render
    view.open_document(doc_a, book_id=bid_a, store=store)
    settle()
    after_reopen_db = store.get_progress(bid_a)
    assert after_reopen_db is not None
    assert after_reopen_db["scroll_ratio"] > 0.65
    assert abs(sb.value() - target_75) <= line_h_a

    # 2. Exit & restart (fresh EbookReflowView + fresh EbookStore on same db folder)
    view.close_book()
    store2 = EbookStore(base_dir=tmp_path / "db")
    view2 = EbookReflowView()
    view2.resize(940, 620)
    view2.show()
    settle()
    try:
        doc_a2 = store2.load_book_document(bid_a)
        view2.open_document(doc_a2, book_id=bid_a, store=store2)
        settle()
        sb2 = view2.single_browser.verticalScrollBar()
        assert view2.reading_mode == "scroll"
        assert abs(sb2.value() - target_75) <= line_h_a
        _, _, _, snip_restarted = _top_scroll_line_info(view2.single_browser)
        assert anchor_snip_a[:10] in view2.single_browser.toPlainText()
        assert snip_restarted[:8] == anchor_snip_a[:8]
        shot(view2, "B07-scroll-restored-75")

        # 3. Font size change (17 -> 26 -> 17): scroll restoration error <= 1 line from anchor_off_a
        view2.set_font_size(26)
        settle()
        exp_y_26, lh_26 = _offset_line_y(view2.single_browser, anchor_off_a)
        assert abs(sb2.value() - exp_y_26) <= lh_26

        view2.set_font_size(17)
        settle()
        exp_y_17, lh_17 = _offset_line_y(view2.single_browser, anchor_off_a)
        assert abs(sb2.value() - exp_y_17) <= lh_17

        # 4. Switch layout modes: scroll -> single -> dual -> scroll
        # Paginated modes must contain the same reading anchor; returning to scroll stays within <= 1 line
        view2.set_reading_mode("single")
        settle()
        assert anchor_snip_a[:10] in view2.single_browser.toPlainText()

        view2.set_reading_mode("dual")
        settle()
        assert view2.reading_mode == "dual"
        assert anchor_snip_a[:10] in _dual_spread_text(view2)

        view2.set_reading_mode("scroll")
        settle()
        exp_y_back, lh_back = _offset_line_y(view2.single_browser, anchor_off_a)
        assert abs(sb2.value() - exp_y_back) <= lh_back

        # 5. Rapid book switching (甲书 75% <-> 乙书 30%) without cross-book scroll clobber
        doc_b2 = store2.load_book_document(bid_b)
        view2.open_document(doc_b2, book_id=bid_b, store=store2)
        view2.set_reading_mode("scroll")
        settle()
        target_30_b = int(round(sb2.maximum() * 0.30))
        sb2.setValue(target_30_b)
        settle()
        anchor_off_b, _, lh_b, _ = _top_scroll_line_info(view2.single_browser)

        # Rapidly switch A -> B -> A without manual flush calls in between
        view2.open_document(doc_a2, book_id=bid_a, store=store2)
        view2.open_document(doc_b2, book_id=bid_b, store=store2)
        settle()
        exp_b, lh_b_now = _offset_line_y(view2.single_browser, anchor_off_b)
        assert abs(sb2.value() - exp_b) <= max(lh_b, lh_b_now)

        view2.open_document(doc_a2, book_id=bid_a, store=store2)
        settle()
        exp_a, lh_a_now = _offset_line_y(view2.single_browser, anchor_off_a)
        assert abs(sb2.value() - exp_a) <= max(lh_17, lh_a_now)
    finally:
        view2.close()
        view2.deleteLater()
        QApplication.processEvents()
        store2.close()


def test_b07_two_bookmarks_independent_jump_and_delete_one(reader, tmp_path):
    view, store = reader
    body = _build_distinct_chapter_body("书签章", 200)
    doc, bid = add(store, tmp_path / "双书签.txt", "第一章 双书签定位\n" + body)

    view.resize(940, 620)
    view.open_document(doc, book_id=bid, store=store)
    view.set_reading_mode("scroll")
    settle()

    sb = view.single_browser.verticalScrollBar()
    assert sb.maximum() > 900

    # Add bookmark 1 at 25%
    y_25 = int(round(sb.maximum() * 0.25))
    sb.setValue(y_25)
    settle()
    off_25, _, lh_25, snip_25 = _top_scroll_line_info(view.single_browser)
    assert view.toggle_bookmark() is True
    assert len(store.list_bookmarks(bid)) == 1

    # Add bookmark 2 at 75% -> count MUST become 2 (not 1 -> 0!)
    y_75 = int(round(sb.maximum() * 0.75))
    sb.setValue(y_75)
    settle()
    off_75, _, lh_75, snip_75 = _top_scroll_line_info(view.single_browser)
    assert off_75 > off_25 + 500
    assert view.toggle_bookmark() is True
    bms = store.list_bookmarks(bid)
    assert len(bms) == 2
    assert view.bookmark_list.count() == 2

    # Open drawer to bookmarks tab for real UI verification & screenshot
    view.btn_toc.setChecked(True)
    view.drawer_tabs.set_current("bookmarks", emit=True)
    settle()
    shot(view, "B07-two-bookmarks-drawer")

    # Jump to 25% bookmark via drawer item 0 -> error <= 1 line
    item_0 = view.bookmark_list.item(0)
    view._on_bookmark_item_clicked(item_0)
    settle()
    exp_25, lh_25_now = _offset_line_y(view.single_browser, off_25)
    assert abs(sb.value() - exp_25) <= max(lh_25, lh_25_now)

    # Jump to 75% bookmark via drawer item 1 -> error <= 1 line
    item_1 = view.bookmark_list.item(1)
    view._on_bookmark_item_clicked(item_1)
    settle()
    exp_75, lh_75_now = _offset_line_y(view.single_browser, off_75)
    assert abs(sb.value() - exp_75) <= max(lh_75, lh_75_now)

    # Switch to paginated single mode: both bookmarks must remain independently reachable with matching anchor
    view.btn_toc.setChecked(False)
    view.set_reading_mode("single")
    settle()
    view._on_bookmark_item_clicked(view.bookmark_list.item(0))
    settle()
    assert snip_25[:10] in view.single_browser.toPlainText()

    view._on_bookmark_item_clicked(view.bookmark_list.item(1))
    settle()
    assert snip_75[:10] in view.single_browser.toPlainText()

    # Delete the 25% bookmark, keep the 75% bookmark, verify remaining bookmark still jumps accurately
    view.set_reading_mode("scroll")
    settle()
    sb.setValue(0)
    settle()
    view.bookmark_list.setCurrentRow(0)
    view.btn_bm_del.click()
    settle()

    remaining = store.list_bookmarks(bid)
    assert len(remaining) == 1
    assert view.bookmark_list.count() == 1
    view._on_bookmark_item_clicked(view.bookmark_list.item(0))
    settle()
    exp_75_after, lh_75_after = _offset_line_y(view.single_browser, off_75)
    assert abs(sb.value() - exp_75_after) <= lh_75_after


def test_b07_pdf_page_progress_and_annotations_no_regression(reader, tmp_path):
    view, store = reader
    # 1. Reading annotations (highlight + note) persist and jump accurately across scroll & single modes
    body = _build_distinct_chapter_body("批注章", 140)
    doc, bid = add(store, tmp_path / "批注回归.txt", "第一章 批注与高亮\n" + body)
    view.open_document(doc, book_id=bid, store=store)
    view.set_reading_mode("scroll")
    settle()

    full_plain = view.single_browser.toPlainText()
    quote = "【批注章-段落095】远航日志记录第095号航标坐标"
    q_pos = full_plain.index(quote)
    view._show_selection_bar(quote, q_pos, q_pos + len(quote))
    view.color_dots["lavender"].click()
    view.note_edit.setText("第九十五号关键航标")
    view._on_commit_note()
    settle()

    anns = store.list_annotations(bid)
    assert len(anns) == 1
    assert anns[0].quote_text == quote
    assert anns[0].note_text == "第九十五号关键航标"
    assert anns[0].start_offset == q_pos

    # Scroll to top, click annotation in drawer -> must jump to q_pos within <= 1 line
    sb = view.single_browser.verticalScrollBar()
    sb.setValue(0)
    settle()
    view._on_annotation_item_clicked(view.annotation_list.item(0))
    settle()
    exp_ann_y, lh_ann = _offset_line_y(view.single_browser, q_pos)
    assert abs(sb.value() - exp_ann_y) <= lh_ann

    view.set_reading_mode("single")
    settle()
    assert quote in view.single_browser.toPlainText()

    # 2. Existing PDF page index & zoom persistence in EbookStore + EbookPdfView must not regress
    pdf_src_text = "\n".join(
        f"第 {c} 章 矢量页面验证\n" + ("矢量排版段落测试文本。" * 180)
        for c in range(1, 5)
    )
    pdf_doc, _ = add(store, tmp_path / "pdf源.txt", pdf_src_text)
    pdf_file = export_pdf(pdf_doc, tmp_path / "多页矢量.pdf")
    (pdf_bid,) = import_local_ebooks([pdf_file], store)

    if HAS_QTPDF:
        pv1 = EbookPdfView()
        pv1.resize(960, 640)
        pv1.show()
        settle()
        try:
            assert pv1.open_pdf(pdf_file, book_id=pdf_bid, title="多页矢量", store=store) is True
            assert pv1.page_count >= 3
            pv1.go_to_page(2)
            pv1.set_zoom(1.35)
            settle()
            pv1.close_book()
        finally:
            pv1.close()
            pv1.deleteLater()
            QApplication.processEvents()

        saved_pdf = store.get_progress(pdf_bid)
        assert saved_pdf is not None
        assert saved_pdf["page_index"] == 2
        assert saved_pdf["zoom_factor"] == pytest.approx(1.35, abs=0.05)

        pv2 = EbookPdfView()
        pv2.resize(960, 640)
        pv2.show()
        settle()
        try:
            assert pv2.open_pdf(pdf_file, book_id=pdf_bid, title="多页矢量", store=store) is True
            settle()
            assert pv2.current_page_index == 2
            assert pv2.zoom_factor == pytest.approx(1.35, abs=0.05)
        finally:
            pv2.close()
            pv2.deleteLater()
            QApplication.processEvents()


def test_c02_reader_empty_state_guidance_and_signals(reader, tmp_path):
    view, store = reader
    # Before opening any book: must show guidance empty state, never "0 / 0 章" or "本章完"
    assert view.current_book_id == ""
    assert hasattr(view, "empty_state")
    assert view.stage_stack.currentWidget() is view.empty_state
    assert not view.spread_canvas.isVisible()
    assert not view.bottom_bar.isVisible()

    visible_texts = [
        lbl.text()
        for lbl in view.findChildren(QLabel)
        if lbl.isVisible() and lbl.text().strip()
    ]
    joined = " | ".join(visible_texts)
    assert "0 / 0 章" not in joined
    assert "0 章" not in joined
    assert "本章完" not in joined

    btn_shelf = getattr(view, "btn_empty_go_shelf", None)
    btn_discover = getattr(view, "btn_empty_go_discover", None)
    assert isinstance(btn_shelf, QPushButton) and btn_shelf.isVisible() and btn_shelf.isEnabled()
    assert isinstance(btn_discover, QPushButton) and btn_discover.isVisible() and btn_discover.isEnabled()
    assert "书架" in btn_shelf.text()
    assert "书城" in btn_discover.text()

    shelf_hits: list[int] = []
    back_hits: list[int] = []
    discover_hits: list[int] = []
    view.go_shelf_requested.connect(lambda: shelf_hits.append(1))
    view.back_requested.connect(lambda: back_hits.append(1))
    view.go_discover_requested.connect(lambda: discover_hits.append(1))

    btn_shelf.setFocus()
    QTest.keyClick(btn_shelf, Qt.Key_Space)
    settle()
    assert len(shelf_hits) == 1
    assert len(back_hits) >= 1

    btn_discover.setFocus()
    QTest.keyClick(btn_discover, Qt.Key_Space)
    settle()
    assert len(discover_hits) == 1

    shot(view, "C02-reader-empty-940x620")

    # Opening a book enters reading stage; closing it returns cleanly to empty state
    doc, bid = add(store, tmp_path / "短书.txt", "第一章 晨光\n清晨第一缕阳光照亮书页。")
    view.open_document(doc, book_id=bid, store=store)
    settle()
    assert view.stage_stack.currentWidget() is not view.empty_state
    assert view.bottom_bar.isVisible()

    view.close_book()
    settle()
    assert view.stage_stack.currentWidget() is view.empty_state
    assert not view.bottom_bar.isVisible()


@dataclass
class _DummyRef:
    title: str


class _DummyOnlineSession:
    def __init__(self, title: str, text: str):
        self.book_id = "online_bk_c02"
        self.metadata = _DummyRef(title=title)
        self.toc = [_DummyRef(title="第一章 窄栏在线测试")]
        self._text = text

    def ensure_registered(self) -> str:
        return self.book_id

    def get_chapter(self, idx: int, prefetch_ahead: int = 2, cancel=None):
        return _DummyChapter(index=idx, title="第一章 窄栏在线测试", content_text=self._text)

    def close(self) -> None:
        pass


@dataclass
class _DummyChapter:
    index: int
    title: str
    content_text: str


def _assert_toolbar_unclipped(view: EbookReflowView) -> list[QWidget]:
    tb = view.toolbar_card
    tb_w = tb.width()
    direct_children = [
        w
        for w in (
            view.btn_back,
            view.title_lbl,
            view.status_badge,
            view.mode_segment,
            view.btn_font_dec,
            view.font_size_lbl,
            view.btn_font_inc,
            view.font_combo,
            view.btn_toc,
            view.btn_bookmark,
            view.btn_switch_source,
            view.btn_cache_full,
            view.btn_export,
            getattr(view, "btn_more", None),
        )
        if w is not None and w.isVisible()
    ]
    for i, w in enumerate(direct_children):
        g = w.geometry()
        assert g.left() >= 0, f"{w} clipped on left: {g}"
        assert g.right() <= tb_w, f"{w} clipped on right ({g.right()} > {tb_w})"
        if w is not view.title_lbl:
            assert g.width() >= w.minimumSizeHint().width(), (
                f"{w} compressed below minimumSizeHint ({g.width()} < {w.minimumSizeHint().width()})"
            )
        for other in direct_children[i + 1 :]:
            assert not g.intersects(other.geometry()), f"{w} overlaps {other}: {g} vs {other.geometry()}"
    return direct_children


def test_c02_reader_narrow_940_toolbar_overflow_menu_and_keyboard(reader, tmp_path):
    view, store = reader
    session = _DummyOnlineSession(
        title="深空远航编年史：窄窗口长书名工具栏自适应折叠验证卷",
        text="窄窗口下阅读模式与工具栏按钮不得重叠或裁切。" * 60,
    )
    view.resize(940, 620)
    view.open_stream_session(session, store=store)
    settle(20)

    # At 940x620: mode_segment and all visible toolbar items must fit without clipping or overlap
    assert view.mode_segment.isVisible()
    for seg_btn in view.mode_segment.findChildren(QPushButton):
        assert seg_btn.isVisible()
        assert seg_btn.width() >= seg_btn.minimumSizeHint().width()

    assert hasattr(view, "btn_more") and view.btn_more.isVisible()
    _assert_toolbar_unclipped(view)
    shot(view, "C02-reader-toolbar-940x620")

    # Secondary tools folded into "更多" menu must remain keyboard-reachable
    export_hits: list[int] = []
    switch_hits: list[int] = []
    view.export_requested.connect(lambda: export_hits.append(1))
    view.switch_source_requested.connect(lambda: switch_hits.append(1))

    assert not view.btn_export.isVisible()
    assert not view.btn_switch_source.isVisible()
    assert view.btn_more.focusPolicy() != Qt.NoFocus

    view.btn_more.setFocus(Qt.TabFocusReason)
    QTest.keyClick(view.btn_more, Qt.Key_Space)
    settle()
    assert hasattr(view, "more_menu") and view.more_menu.isVisible()
    shot(view.more_menu, "C02-reader-more-menu-940x620")

    # Navigate and trigger "导出格式" inside more_menu via keyboard
    actions = [a for a in view.more_menu.actions() if not a.isSeparator() and a.isVisible()]
    assert any("导出格式" in a.text() for a in actions)
    assert any("换源" in a.text() for a in actions)
    for act in actions:
        if "导出格式" in act.text():
            view.more_menu.setActiveAction(act)
            break
    QTest.keyClick(view.more_menu, Qt.Key_Return)
    settle()
    assert len(export_hits) == 1

    # Also verify ultra-narrow 640x620 stays unclipped and wide 1360x860 unfolds all primary tools
    view.resize(640, 620)
    settle()
    assert view.btn_more.isVisible()
    _assert_toolbar_unclipped(view)

    view.resize(1360, 860)
    settle()
    _assert_toolbar_unclipped(view)
    assert view.btn_export.isVisible()
    assert not view.btn_more.isVisible()
