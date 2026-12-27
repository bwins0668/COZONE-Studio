"""WS-D3 (G03) verification suite for v1.7.0.

Covers:
1. FnWorker(parent=None) unconditional release() on normal & early-return/destroyed-widget paths
   across ebook_pdf_view, ebook_reflow_view, and page_ebook, plus QMenu.deleteLater() and
   start_offline_cache cross-book book_gen isolation.
2. PDF search 220ms debounce + 16-page incremental QTimer(0) chunked scanning & cancellation.
3. Reflow view 60ms resize coalescing, no-op size early return, inactive engine skip, and
   zero synchronous SQLite queries during resize.
4. EbookStore partial covering index idx_book_chapters_cached, legacy backfill, <5ms query
   latency over 50MB chapter blobs, and detach_live_ebook_stores_for_path Windows mmap
   hot-replace + seamless auto-reconnect.
"""
from __future__ import annotations

import os
from pathlib import Path
import sqlite3
import threading
import time
from types import SimpleNamespace

from PySide6.QtCore import QEvent, QSize, Qt
from PySide6.QtGui import QResizeEvent
from PySide6.QtWidgets import QApplication, QMenu
import pytest

from cozone.core.ebook_ast import AnnotationItem, BookDocument, BookMetadata, ChapterNode
import cozone.core.ebook_store as ebook_store_mod
from cozone.core.ebook_store import (
    EbookStore,
    detach_live_ebook_stores_for_path,
    shared_ebook_store,
)
import cozone.gui.studio.ebook_pdf_view as pdf_view_mod
from cozone.gui.studio.ebook_pdf_view import EbookPdfView
import cozone.gui.studio.ebook_reflow_view as reflow_view_mod
from cozone.gui.studio.ebook_reflow_view import EbookReflowView
import cozone.gui.studio.page_ebook as page_ebook_mod
from cozone.gui.studio.page_ebook import EbookHubPage
from cozone.gui.studio.theme import studio_theme


@pytest.fixture(scope="module")
def app():
    qt_app = QApplication.instance() or QApplication([])
    studio_theme.apply("obsidian", app=qt_app, accent="cobalt", density="comfortable", scale=100, reduced_motion=True)
    return qt_app


def _spin_events(duration_ms: int = 40) -> None:
    qt_app = QApplication.instance()
    if qt_app is None:
        return
    deadline = time.monotonic() + (duration_ms / 1000.0)
    while time.monotonic() < deadline:
        qt_app.processEvents()
        time.sleep(0.004)
    qt_app.processEvents()


def _wait_until(pred, *, timeout_s: float = 4.0) -> bool:
    qt_app = QApplication.instance()
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if qt_app is not None:
            qt_app.processEvents()
        if pred():
            return True
        time.sleep(0.008)
    if qt_app is not None:
        qt_app.processEvents()
    return bool(pred())


def _sample_doc(book_id: str, title: str, chapters: list[tuple[str, str]]) -> BookDocument:
    meta = BookMetadata(book_id=book_id, title=title, authors=["测试作者"], format_hint="txt")
    nodes = [
        ChapterNode(index=i, title=ct, content_text=body)
        for i, (ct, body) in enumerate(chapters)
    ]
    return BookDocument(metadata=meta, chapters=nodes)


# ---------------------------------------------------------------------------
# 1. FnWorker release(), QMenu.deleteLater(), is_qt_valid(), Cross-Book Bleed
# ---------------------------------------------------------------------------


def test_g03_pdf_async_export_releases_worker_on_normal_and_destroyed_paths(app, tmp_path, monkeypatch):
    released: list[object] = []
    orig_release = pdf_view_mod.release

    def _spy_release(w):
        released.append(w)
        return orig_release(w)

    monkeypatch.setattr(pdf_view_mod, "release", _spy_release)

    # Path A: Normal export completion
    view = EbookPdfView()
    try:
        view._page_count = 1
        view._book_title = "测试PDF"
        monkeypatch.setattr(view, "extract_page_text", lambda _idx: "测试正文内容")
        out_txt = tmp_path / "out_normal.txt"
        view._run_async_doc_export(out_txt, "txt")
        assert view._export_worker is not None
        w_normal = view._export_worker
        assert _wait_until(lambda: w_normal in released and view._export_worker is None)
        assert out_txt.is_file()
        assert "已导出" in view.reflow_status_lbl.text()

        # Path B: Destroyed widget / invalid label early-return path
        gate = threading.Event()
        orig_write = view._write_doc_export_sync

        def _slow_write(doc, target, fmt, *, protected_paths=None):
            gate.wait(2.0)
            return orig_write(doc, target, fmt, protected_paths=protected_paths)

        monkeypatch.setattr(view, "_write_doc_export_sync", _slow_write)
        out_dead = tmp_path / "out_dead.txt"
        view._run_async_doc_export(out_dead, "txt")
        w_dead = view._export_worker
        assert w_dead is not None
        monkeypatch.setattr(pdf_view_mod, "_qt_valid", lambda _obj: False)
        gate.set()
        assert _wait_until(lambda: w_dead in released)
    finally:
        monkeypatch.setattr(pdf_view_mod, "_qt_valid", pdf_view_mod._qt_valid)
        view.shutdown()
        view.deleteLater()
        _spin_events(20)


def test_g03_pdf_top_export_menu_always_deletes_later(app, monkeypatch):
    deleted: list[bool] = []

    class _SpyMenu(QMenu):
        def exec(self, *args, **kwargs):
            raise RuntimeError("simulated exec interruption")

        def deleteLater(self):
            deleted.append(True)
            super().deleteLater()

    monkeypatch.setattr(pdf_view_mod, "QMenu", _SpyMenu)
    view = EbookPdfView()
    try:
        with pytest.raises(RuntimeError, match="simulated exec interruption"):
            view._on_top_export_clicked()
        assert deleted == [True]
    finally:
        view.shutdown()
        view.deleteLater()
        _spin_events(20)


class _FakeOnlineSession:
    def __init__(self, book_id: str, title: str, chapters: list[tuple[str, str]], *, gate: threading.Event | None = None):
        self.book_id = book_id
        self.metadata = BookMetadata(book_id=book_id, title=title, authors=["作者"], format_hint="stream")
        self.toc = [SimpleNamespace(title=ct, index=i) for i, (ct, _b) in enumerate(chapters)]
        self._chapters = chapters
        self._gate = gate
        self.closed = False

    def ensure_registered(self) -> str:
        return self.book_id

    def get_chapter(self, idx: int, cancel=None):
        if self._gate is not None:
            self._gate.wait(2.0)
        if 0 <= idx < len(self._chapters):
            ct, body = self._chapters[idx]
            return ChapterNode(index=idx, title=ct, content_text=body)
        return None

    def download_full_book(self, max_workers: int = 6, cancel=None):
        if self._gate is not None:
            self._gate.wait(2.0)
        nodes = [
            ChapterNode(index=i, title=ct, content_text=body)
            for i, (ct, body) in enumerate(self._chapters)
        ]
        return BookDocument(metadata=self.metadata, chapters=nodes)

    def close(self) -> None:
        self.closed = True


def test_g03_reflow_workers_release_on_early_return_and_cross_book_isolation(app, monkeypatch):
    released: list[object] = []
    orig_release = reflow_view_mod.release

    def _spy_release(w):
        released.append(w)
        return orig_release(w)

    monkeypatch.setattr(reflow_view_mod, "release", _spy_release)

    view = EbookReflowView()
    view.resize(1100, 720)
    try:
        # 1. _spawn_chapter_fetch: normal completion + stale generation early return
        gate_ch = threading.Event()
        sess_a = _FakeOnlineSession(
            "book_a",
            "书籍甲",
            [("甲第一章", "甲书正文第一段。" * 8), ("甲第二章", "甲书正文第二段。" * 8), ("甲第三章", "甲书正文第三段。" * 8)],
            gate=gate_ch,
        )
        view.open_stream_session(sess_a)
        w_ch_stale = view._chapter_worker
        assert w_ch_stale is not None
        # Simulate stale generation WITHOUT calling _cancel_chapter_worker so _on_fetched executes early return
        view._load_generation += 1
        gate_ch.set()
        assert _wait_until(lambda: w_ch_stale in released)

        # 2. _schedule_upcoming_prefetch: stale generation early return STILL releases worker
        gate_pf = threading.Event()
        sess_pf = _FakeOnlineSession(
            "book_pf",
            "预取书",
            [("第1章", "内容1" * 10), ("第2章", "内容2" * 10), ("第3章", "内容3" * 10)],
            gate=gate_pf,
        )
        view._session = sess_pf
        view._is_online_book = True
        view._chapter_titles = ["第1章", "第2章", "第3章"]
        view._loaded_chapters = {0: ChapterNode(index=0, title="第1章", content_text="内容1" * 10)}
        view._schedule_upcoming_prefetch(0)
        w_pf = view._prefetch_worker
        assert w_pf is not None
        view._prefetch_generation += 1
        gate_pf.set()
        assert _wait_until(lambda: w_pf in released)

        # 3. start_offline_cache: cross-book book_gen isolation (Book A MUST NEVER overwrite Book B!)
        gate_cache_a = threading.Event()
        sess_book_a = _FakeOnlineSession(
            "book_cross_a",
            "跨书甲",
            [("甲章一", "来自甲书的污染正文"), ("甲章二", "来自甲书的第二章")],
            gate=gate_cache_a,
        )
        view.open_stream_session(sess_book_a)
        # Allow initial chapter 0 to settle first
        gate_cache_a.set()
        assert _wait_until(lambda: 0 in view._loaded_chapters)
        gate_cache_a.clear()

        view.start_offline_cache()
        w_cache_a = view._cache_worker
        assert w_cache_a is not None

        # Switch to Book B WITHOUT disconnecting w_cache_a.done (simulating queued signal already in flight!)
        book_b_doc = _sample_doc(
            "book_cross_b",
            "跨书乙",
            [("乙章一", "乙书纯净正文"), ("乙章二", "乙书第二章正文")],
        )
        # Detach _cache_worker ref temporarily so close_book doesn't disconnect its queued done signal
        view._cache_worker = None
        view.open_document(book_b_doc, book_id="book_cross_b")
        assert view._book_id == "book_cross_b"

        # Now let Book A's offline cache finish and deliver its queued _on_done signal!
        gate_cache_a.set()
        assert _wait_until(lambda: w_cache_a in released)
        _spin_events(40)

        # Book B's _doc and _loaded_chapters MUST be untouched!
        assert view._doc is book_b_doc
        assert view._loaded_chapters[0].content_text == "乙书纯净正文"
        assert view._loaded_chapters[1].content_text == "乙书第二章正文"
        assert "污染" not in view._loaded_chapters[0].content_text
    finally:
        view.shutdown()
        view.deleteLater()
        _spin_events(20)


def test_g03_page_ebook_reflow_cache_finished_guards_destroyed_self(app, tmp_path, monkeypatch):
    store = EbookStore(base_dir=tmp_path / "page_eb_db")
    page = EbookHubPage(store=store)
    status_calls: list[tuple] = []
    monkeypatch.setattr(page.store, "set_book_status", lambda *a, **kw: status_calls.append((a, kw)))
    monkeypatch.setattr(page_ebook_mod, "is_qt_valid", lambda _obj: False)
    try:
        page._on_reflow_internal_cache_finished("book_x", "书名", None, None)
        assert status_calls == []
    finally:
        monkeypatch.undo()
        page.shutdown()
        page.deleteLater()
        _spin_events(20)
        store.close()


# ---------------------------------------------------------------------------
# 2. PDF Search 220ms Debounce + 16-Page Incremental Scan & Cancellation
# ---------------------------------------------------------------------------


def test_g03_pdf_search_debounce_and_16_page_chunked_cancellation(app, monkeypatch):
    view = EbookPdfView()
    try:
        view._page_count = 1000
        view._search_model = None
        scanned_pages: list[int] = []

        def _fake_extract(p_idx: int) -> str:
            scanned_pages.append(p_idx)
            if p_idx in (3, 25, 48):
                return f"page {p_idx} contains quantum needle"
            return f"page {p_idx} plain content"

        monkeypatch.setattr(view, "extract_page_text", _fake_extract)

        # Rapid keystrokes must NOT scan synchronously
        view.search_edit.setText("q")
        view.search_edit.setText("qu")
        view.search_edit.setText("quantum")
        _spin_events(40)
        assert scanned_pages == []
        assert view._search_debounce_timer.isActive()
        assert view._search_debounce_timer.interval() == 220

        # Trigger debounce timeout directly to inspect single-slice page budget
        view._search_debounce_timer.stop()
        view._on_search_debounce_timeout()
        assert len(scanned_pages) == 16
        assert scanned_pages == list(range(16))
        assert view._search_scan_timer.isActive()
        assert len(view._search_matches) == 1  # page 3 hit in first slice

        # Cancel mid-scan by changing search keyword -> remaining 984 pages MUST NOT be scanned
        gen_before = view._search_gen
        view.search_edit.setText("")
        assert view._search_gen > gen_before
        assert not view._search_scan_timer.isActive()
        assert not view._search_debounce_timer.isActive()
        count_after_cancel = len(scanned_pages)
        _spin_events(60)
        assert len(scanned_pages) == count_after_cancel
        assert len(scanned_pages) < 100

        # Verify full incremental completion on a 64-page PDF + immediate Enter flush
        scanned_pages.clear()
        view._page_count = 64
        view.search_edit.setText("quantum")
        assert scanned_pages == []
        # Explicit find_next_match flushes debounce immediately (first slice = 16 pages; go_to_page(3) also renders reflow)
        assert view.find_next_match() is True
        assert view._search_scan_page == 16
        assert set(scanned_pages) == set(range(16))
        # Let remaining slices (pages 16..63) complete via QTimer(0)
        assert _wait_until(lambda: not view._search_scan_timer.isActive() and view._search_scan_page == 64)
        assert set(scanned_pages) == set(range(64))
        assert len(view._search_matches) == 3
        assert view.search_match_lbl.text().endswith("/3")

        # close_book must cleanly stop timers
        view.search_edit.setText("needle")
        assert view._search_debounce_timer.isActive()
        view.close_book()
        assert not view._search_debounce_timer.isActive()
        assert not view._search_scan_timer.isActive()
    finally:
        view.shutdown()
        view.deleteLater()
        _spin_events(20)


# ---------------------------------------------------------------------------
# 3. Reflow 60ms Resize Coalesce + Inactive Engine Skip + 0 SQLite Queries
# ---------------------------------------------------------------------------


def test_g03_reflow_resize_coalesce_inactive_engine_skip_and_zero_sqlite(app, tmp_path, monkeypatch):
    store = EbookStore(base_dir=tmp_path / "reflow_resize_db")
    long_paras = [f"第{i}段测试正文，用于验证重排分页与窗口缩放合并逻辑。" * 5 for i in range(18)]
    doc = _sample_doc("book_resize_1", "缩放性能测试书", [("第一章", "\n\n".join(long_paras))])
    store.upsert_book(doc.metadata, source_type="local", format_name="txt", total_chapters=1)
    store.save_chapters("book_resize_1", doc.chapters)
    store.add_bookmark("book_resize_1", chapter_index=0, page_index=0, char_offset=10, title="测试书签")
    store.add_annotation(
        AnnotationItem(
            annotation_id="ann_resize_1",
            book_id="book_resize_1",
            chapter_index=0,
            chapter_title="第一章",
            page_index=0,
            start_offset=0,
            end_offset=12,
            quote_text="第0段测试正文",
            note_text="批注",
            color_key="sand",
        )
    )

    view = EbookReflowView()
    view.resize(1160, 720)
    view.show()
    try:
        view.open_document(doc, book_id="book_resize_1", store=store)
        view.set_reading_mode("dual")
        _spin_events(40)

        # Spy on SQLite annotation/bookmark reads, active chapter render, and both engines
        ann_queries = [0]
        bm_queries = [0]
        render_calls = [0]
        single_pag_calls = [0]
        dual_pag_calls = [0]

        orig_list_ann = store.list_annotations
        orig_list_bm = store.list_bookmarks
        orig_render = view._render_active_chapter
        orig_single_pag = view._paginate_single_paragraphs
        orig_dual_set = view.spread_canvas.set_chapter_content

        def _spy_list_ann(*a, **kw):
            ann_queries[0] += 1
            return orig_list_ann(*a, **kw)

        def _spy_list_bm(*a, **kw):
            bm_queries[0] += 1
            return orig_list_bm(*a, **kw)

        def _spy_render(*a, **kw):
            render_calls[0] += 1
            return orig_render(*a, **kw)

        def _spy_single_pag(*a, **kw):
            single_pag_calls[0] += 1
            return orig_single_pag(*a, **kw)

        def _spy_dual_set(*a, **kw):
            dual_pag_calls[0] += 1
            return orig_dual_set(*a, **kw)

        monkeypatch.setattr(store, "list_annotations", _spy_list_ann)
        monkeypatch.setattr(store, "list_bookmarks", _spy_list_bm)
        monkeypatch.setattr(view, "_render_active_chapter", _spy_render)
        monkeypatch.setattr(view, "_paginate_single_paragraphs", _spy_single_pag)
        monkeypatch.setattr(view.spread_canvas, "set_chapter_content", _spy_dual_set)

        # A. Same-size no-op resizeEvent returns early without starting timer
        same_sz = view.size()
        view.resizeEvent(QResizeEvent(same_sz, same_sz))
        assert not view._resize_reflow_timer.isActive()
        assert render_calls[0] == 0

        # B. Rapid 10x resize burst in "dual" mode coalesces into 1 reflow after 60ms,
        # skips single_browser pagination, and performs 0 SQLite queries!
        assert view._resize_reflow_timer.interval() == 60
        for step in range(10):
            view.resize(1100 + step * 12, 700 + step * 6)
        assert render_calls[0] == 0
        assert view._resize_reflow_timer.isActive()

        assert _wait_until(lambda: render_calls[0] == 1 and not view._resize_reflow_timer.isActive())
        _spin_events(90)
        assert render_calls[0] == 1
        assert dual_pag_calls[0] == 1
        assert single_pag_calls[0] == 0
        assert ann_queries[0] == 0
        assert bm_queries[0] == 0

        # C. Switch to "single" mode: dual spread_canvas MUST be skipped!
        render_calls[0] = 0
        dual_pag_calls[0] = 0
        single_pag_calls[0] = 0
        view.set_reading_mode("single")
        _spin_events(30)
        assert dual_pag_calls[0] == 0
        assert single_pag_calls[0] >= 1

        # Rapid resize in "single" mode: 1 coalesced reflow, 0 dual calls, 0 SQLite queries
        ann_queries[0] = 0
        bm_queries[0] = 0
        render_calls[0] = 0
        dual_pag_calls[0] = 0
        single_pag_calls[0] = 0
        for step in range(8):
            view.resize(980 + step * 10, 660 + step * 5)
        assert render_calls[0] == 0
        assert _wait_until(lambda: render_calls[0] == 1 and not view._resize_reflow_timer.isActive())
        _spin_events(90)
        assert render_calls[0] == 1
        assert dual_pag_calls[0] == 0
        assert single_pag_calls[0] == 1
        assert ann_queries[0] == 0
        assert bm_queries[0] == 0

        # D. Switch to "scroll" mode: dual spread_canvas MUST also be skipped!
        dual_pag_calls[0] = 0
        view.set_reading_mode("scroll")
        _spin_events(30)
        assert dual_pag_calls[0] == 0

        # E. shutdown stops resize timer cleanly
        view.resize(1040, 680)
        assert view._resize_reflow_timer.isActive()
        view.shutdown()
        assert not view._resize_reflow_timer.isActive()
    finally:
        view.shutdown()
        view.deleteLater()
        _spin_events(20)
        store.close()


# ---------------------------------------------------------------------------
# 4. EbookStore Partial Covering Index, Legacy Backfill, 50MB Perf & Hot-Restore
# ---------------------------------------------------------------------------


def test_g03_ebook_store_legacy_backfill_covering_index_and_50mb_perf(tmp_path):
    db_file = tmp_path / "legacy_ebook.db"

    # 1. Seed a legacy pre-v1.7.0 DB without idx_book_chapters_cached and with cached_at = 0.0
    raw = sqlite3.connect(str(db_file))
    try:
        raw.executescript(
            """
            CREATE TABLE books (
                book_id TEXT PRIMARY KEY,
                source_type TEXT NOT NULL DEFAULT 'online',
                provider_id TEXT NOT NULL DEFAULT '',
                source_name TEXT NOT NULL DEFAULT '',
                remote_id TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL,
                subtitle TEXT NOT NULL DEFAULT '',
                authors_json TEXT NOT NULL DEFAULT '[]',
                isbn TEXT NOT NULL DEFAULT '',
                language TEXT NOT NULL DEFAULT '',
                publisher TEXT NOT NULL DEFAULT '',
                pub_year TEXT NOT NULL DEFAULT '',
                category TEXT NOT NULL DEFAULT '',
                description TEXT NOT NULL DEFAULT '',
                format TEXT NOT NULL DEFAULT '',
                file_path TEXT NOT NULL DEFAULT '',
                file_size INTEGER NOT NULL DEFAULT 0,
                content_sha256 TEXT NOT NULL DEFAULT '',
                cover_path TEXT NOT NULL DEFAULT '',
                cover_url TEXT NOT NULL DEFAULT '',
                source_url TEXT NOT NULL DEFAULT '',
                total_chapters INTEGER NOT NULL DEFAULT 0,
                total_pages INTEGER NOT NULL DEFAULT 0,
                word_count INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'ready',
                is_favorite INTEGER NOT NULL DEFAULT 0,
                tags_json TEXT NOT NULL DEFAULT '[]',
                added_at REAL NOT NULL,
                last_opened_at REAL NOT NULL DEFAULT 0.0
            );
            CREATE TABLE book_chapters (
                book_id TEXT NOT NULL REFERENCES books(book_id) ON DELETE CASCADE,
                chapter_index INTEGER NOT NULL,
                chapter_id TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL,
                level INTEGER NOT NULL DEFAULT 1,
                href TEXT NOT NULL DEFAULT '',
                content_html TEXT NOT NULL DEFAULT '',
                content_text TEXT NOT NULL DEFAULT '',
                word_count INTEGER NOT NULL DEFAULT 0,
                char_offset INTEGER NOT NULL DEFAULT 0,
                source_url TEXT NOT NULL DEFAULT '',
                cached_at REAL NOT NULL DEFAULT 0.0,
                PRIMARY KEY (book_id, chapter_index)
            );
            INSERT INTO books (book_id, title, total_chapters, added_at)
            VALUES ('legacy_b1', '旧版测试书', 3, 1700000000.0);
            INSERT INTO book_chapters (book_id, chapter_index, title, content_text, content_html, cached_at)
            VALUES
                ('legacy_b1', 0, '第一章', '有效文本内容', '', 0.0),
                ('legacy_b1', 1, '第二章', '', '<p>有效HTML内容</p>', 0.0),
                ('legacy_b1', 2, '第三章', '   ', '  ', 0.0);
            """
        )
        raw.commit()
    finally:
        raw.close()

    store = EbookStore(db_path=db_file)
    try:
        # Verify legacy backfill & partial covering index
        bk = store.get_book("legacy_b1")
        assert bk is not None
        assert bk["cached_chapter_count"] == 2
        assert store.cached_chapter_indices("legacy_b1") == {0, 1}
        assert store.get_cached_chapter_counts("legacy_b1") == (2, 3)
        assert store.is_book_fully_cached("legacy_b1") is False

        # Verify chapter 2 stays cached_at == 0.0 and chapters 0,1 backfilled to 1.0
        rows = store._run_locked(
            lambda c: c.execute(
                "SELECT chapter_index, cached_at FROM book_chapters WHERE book_id = 'legacy_b1' ORDER BY chapter_index"
            ).fetchall()
        )
        assert float(rows[0]["cached_at"]) == 1.0
        assert float(rows[1]["cached_at"]) == 1.0
        assert float(rows[2]["cached_at"]) == 0.0

        # Verify EXPLAIN QUERY PLAN proves USING COVERING INDEX idx_book_chapters_cached
        for sql, params in (
            (ebook_store_mod._JOINED_BOOKS_SELECT + " WHERE b.book_id = ?", ("legacy_b1",)),
            ("SELECT COUNT(*) FROM book_chapters WHERE book_id = ? AND cached_at > 0", ("legacy_b1",)),
            ("SELECT chapter_index FROM book_chapters WHERE book_id = ? AND cached_at > 0", ("legacy_b1",)),
        ):
            plan_rows = store._run_locked(lambda c, s=sql, p=params: c.execute(f"EXPLAIN QUERY PLAN {s}", p).fetchall())
            plan_txt = " | ".join(str(r[-1]) for r in plan_rows)
            assert "USING COVERING INDEX idx_book_chapters_cached" in plan_txt, plan_txt

        # Saving TOC stub over cached chapter 0 must keep cached_at > 0; saving real content to ch 2 completes book
        store.save_chapters("legacy_b1", [ChapterNode(index=0, title="第一章改名", content_text="")])
        assert store.cached_chapter_indices("legacy_b1") == {0, 1}
        store.save_chapter_atomic("legacy_b1", ChapterNode(index=2, title="第三章", content_text="补齐正文"))
        assert store.cached_chapter_indices("legacy_b1") == {0, 1, 2}
        assert store.is_book_fully_cached("legacy_b1") is True

        # 2. Performance over ~50MB of chapter blobs: covering index avoids overflow-page I/O (< 5ms!)
        big_meta = BookMetadata(book_id="big_50mb", title="五十兆测试大书", authors=["作者"], format_hint="stream")
        store.upsert_book(big_meta, source_type="online", format_name="stream", total_chapters=50)
        blob_1mb = ("汉" * 349525)  # ~1.0 MiB in UTF-8 (3 bytes/char)
        store.save_chapters(
            "big_50mb",
            [ChapterNode(index=i, title=f"第{i + 1}章", content_text=blob_1mb) for i in range(50)],
        )
        assert db_file.stat().st_size >= 45 * 1024 * 1024

        # Warm page table and measure multiple reads
        _ = store.get_book("big_50mb")
        t0 = time.perf_counter()
        bk_big = store.get_book("big_50mb")
        elapsed_get_ms = (time.perf_counter() - t0) * 1000.0

        t1 = time.perf_counter()
        cnts = store.get_cached_chapter_counts("big_50mb")
        elapsed_cnt_ms = (time.perf_counter() - t1) * 1000.0

        t2 = time.perf_counter()
        fully = store.is_book_fully_cached("big_50mb")
        elapsed_full_ms = (time.perf_counter() - t2) * 1000.0

        assert bk_big is not None and bk_big["cached_chapter_count"] == 50
        assert cnts == (50, 50)
        assert fully is True
        assert elapsed_get_ms < 5.0, f"get_book took {elapsed_get_ms:.2f}ms"
        assert elapsed_cnt_ms < 5.0, f"get_cached_chapter_counts took {elapsed_cnt_ms:.2f}ms"
        assert elapsed_full_ms < 5.0, f"is_book_fully_cached took {elapsed_full_ms:.2f}ms"
    finally:
        store.close()


def test_g03_detach_live_ebook_stores_allows_windows_mmap_os_replace_and_auto_reconnect(tmp_path, monkeypatch):
    app_dir = tmp_path / "profile_dir"
    app_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(ebook_store_mod._settings, "app_dir", lambda: app_dir)

    st_shared = shared_ebook_store()
    st_direct = EbookStore(base_dir=app_dir)
    try:
        # Seed v1 data and ensure mmap_size is active (~8MB)
        st_shared.upsert_book(
            BookMetadata(book_id="bk_v1", title="旧库藏书V1", authors=["甲"], format_hint="txt"),
            source_type="local",
            format_name="txt",
        )
        assert st_direct.get_book("bk_v1") is not None
        mmap_val = st_shared._run_locked(lambda c: int(c.execute("PRAGMA mmap_size").fetchone()[0]))
        assert mmap_val > 0

        # Prepare replacement DB file containing v2 data
        repl_path = tmp_path / "replacement_ebook_library.db"
        st_repl = EbookStore(db_path=repl_path)
        st_repl.upsert_book(
            BookMetadata(book_id="bk_v2", title="热恢复新库V2", authors=["乙"], format_hint="epub"),
            source_type="local",
            format_name="epub",
        )
        st_repl.close()

        # Detach all live/shared stores targeting ebook_library.db
        detached_n = detach_live_ebook_stores_for_path(st_shared.db_path)
        assert detached_n >= 2
        assert st_shared._conn is None and st_shared._closed is False
        assert st_direct._conn is None and st_direct._closed is False

        # Clean WAL/SHM sidecars if any remain and atomically replace active DB on Windows (zero WinError 32!)
        for suf in ("-wal", "-shm"):
            Path(f"{st_shared.db_path}{suf}").unlink(missing_ok=True)
        os.replace(repl_path, st_shared.db_path)

        # Seamless auto-reconnect on next access through BOTH existing store references!
        assert st_shared.get_book("bk_v2") is not None
        assert st_shared.get_book("bk_v1") is None
        assert st_direct.get_book("bk_v2")["title"] == "热恢复新库V2"
    finally:
        st_direct.close()
        st_shared.close()
        ebook_store_mod._close_all_ebook_stores()
