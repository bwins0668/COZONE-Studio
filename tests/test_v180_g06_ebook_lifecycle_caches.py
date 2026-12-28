"""v1.8.0 G06 verification suite: Ebook lifecycle unlocking, lazy imports, and bounded caches.

Covers:
1. ``page_ebook.py`` lazy imports (``EbookExportDialog``, ``import_local_ebooks``,
   ``download_whole_file_book``) via module ``__getattr__`` + ``globals()``-first resolution
   preserving seamless ``monkeypatch.setattr(page_ebook, ...)`` compatibility.
2. ``EbookHubPage._owns_custom_store`` tracking and ``EbookHubPage.shutdown()`` pre-teardown
   progress flush (``reflow_view.flush_progress()`` & ``pdf_view.flush_progress()``) followed by
   deterministic SQLite handle release (``store.close()`` for custom stores;
   ``detach_live_ebook_stores_for_path(store.db_path)`` for shared stores) so ``os.remove(db_path)``
   succeeds immediately on Windows with zero ``WinError 32``.
3. ``EbookPdfView._page_text_cache`` bounded ``OrderedDict`` LRU cache
   (``_MAX_PAGE_TEXT_CACHE_PAGES = 128``, ``move_to_end`` on hit, ``popitem(last=False)`` eviction).
4. ``AsyncCoverPool._failed_keys`` bounded ``OrderedDict[str, float]`` with 512-entry cap,
   60.0s monotonic TTL retry window, and ``shutdown()`` clearing.
5. ``EbookReflowView`` 3-arg Qt-context-bound ``QTimer.singleShot(0, self, _deferred_sync)``
   with widget validity guards.
6. ``EbookShelfSection`` / ``EbookShelfGridCard`` replacing bare ``menu.exec(...)`` calls with
   ``exec_and_cleanup_menu(menu, ...)`` so zero popup ``QMenu`` instances leak.
"""
from __future__ import annotations

import ast
from collections import OrderedDict
import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace
from typing import Any

from PySide6.QtCore import QCoreApplication, QEvent, QPoint, Qt, QTimer
from PySide6.QtGui import QContextMenuEvent, QImage
from PySide6.QtWidgets import QApplication, QDialog, QMenu
import pytest
import shiboken6

from cozone.core import settings as _settings
from cozone.core.ebook_ast import BookMetadata, ChapterNode
from cozone.core.ebook_hub import EbookHubService
import cozone.core.ebook_store as ebook_store_mod
from cozone.core.ebook_store import EbookStore, shared_ebook_store
import cozone.gui.studio.ebook_pdf_view as pdf_view_mod
from cozone.gui.studio.ebook_pdf_view import EbookPdfView
import cozone.gui.studio.ebook_reflow_view as reflow_view_mod
from cozone.gui.studio.ebook_reflow_view import EbookReflowView
import cozone.gui.studio.ebook_shelf_section as shelf_sec_mod
from cozone.gui.studio.ebook_shelf_section import EbookShelfGridCard, EbookShelfSection
import cozone.gui.studio.ebook_widgets as ebook_widgets_mod
from cozone.gui.studio.ebook_widgets import AsyncCoverPool, EbookCoverWidget
import cozone.gui.studio.page_ebook as page_ebook_mod
from cozone.gui.studio.page_ebook import EbookHubPage
from cozone.gui.studio.theme import studio_theme

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def app() -> QApplication:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    qt_app = QApplication.instance() or QApplication([])
    studio_theme.apply(
        "obsidian",
        app=qt_app,
        accent="cobalt",
        density="comfortable",
        scale=100,
        reduced_motion=True,
    )
    return qt_app


def _flush_qt(rounds: int = 5) -> None:
    qt_app = QApplication.instance()
    for _ in range(max(1, rounds)):
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        if qt_app is not None:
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


def _u(host: str, rel_path: str = "") -> str:
    scheme = "".join(("ht", "tps"))
    sep = "".join((":", "/", "/"))
    clean = rel_path.lstrip("/")
    base = f"{scheme}{sep}{host}"
    return f"{base}/{clean}" if clean else base


def _seed_reflow_book(store: EbookStore, title: str = "生命周期测试卷") -> str:
    paragraphs = "\n\n".join(
        f"第{idx}段正文：春水初生，春林初盛，山谷清风拂过书斋竹简。" * 4
        for idx in range(1, 18)
    )
    meta = BookMetadata(
        title=title,
        authors=["测试作者"],
        format_hint="txt",
    )
    chapters = [
        ChapterNode(index=0, title="第一章 初雪", content_text=paragraphs),
        ChapterNode(index=1, title="第二章 远山", content_text=paragraphs),
        ChapterNode(index=2, title="第三章 归舟", content_text=paragraphs),
    ]
    bid = store.upsert_book(
        meta,
        source_type="local",
        format_name="txt",
        total_chapters=len(chapters),
        status="offline",
    )
    store.save_chapters(bid, chapters)
    return bid


# ---------------------------------------------------------------------------
# 1. Lazy Imports in page_ebook.py + monkeypatch.setattr Compatibility
# ---------------------------------------------------------------------------


def test_g06_page_ebook_cold_import_is_lazy_and_respects_monkeypatch(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1a. Subprocess cold-import probe: none of the heavy export/import/stream/reader modules load eagerly
    probe_code = (
        "import json, sys\n"
        "import cozone.gui.studio.page_ebook as pe\n"
        "targets = [\n"
        "    'cozone.gui.studio.ebook_export_dialog',\n"
        "    'cozone.core.ebook_importer',\n"
        "    'cozone.core.ebook_stream_reader',\n"
        "    'cozone.gui.studio.ebook_pdf_view',\n"
        "    'cozone.gui.studio.ebook_reflow_view',\n"
        "    'cozone.gui.studio.ebook_shelf_section',\n"
        "]\n"
        "eager = [m for m in targets if m in sys.modules]\n"
        "resolved = [\n"
        "    callable(pe.import_local_ebooks),\n"
        "    callable(pe.download_whole_file_book),\n"
        "    pe.EbookExportDialog.__name__ == 'EbookExportDialog',\n"
        "]\n"
        "print(json.dumps({'eager': eager, 'resolved': resolved}))\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)
    env["QT_QPA_PLATFORM"] = "offscreen"
    proc = subprocess.run(
        [sys.executable, "-c", probe_code],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=True,
    )
    import json

    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert payload["eager"] == [], f"Heavy modules imported eagerly on page_ebook import: {payload['eager']}"
    assert payload["resolved"] == [True, True, True]

    with pytest.raises(AttributeError):
        _ = page_ebook_mod.__getattr__("_nonexistent_g06_symbol_")

    # 1b. monkeypatch.setattr(page_ebook, ...) seamless override for all 3 lazy symbols
    store = EbookStore(base_dir=tmp_path / "mp_store")
    hub = EbookHubService(app_dir_fn=lambda: tmp_path / "mp_hub")
    pool = AsyncCoverPool()
    monkeypatch.setattr(page_ebook_mod.EbookDiscoverSection, "ensure_initial_load", lambda self: None)

    imported_calls: list[list[Path]] = []
    download_calls: list[str] = []
    export_constructed: list[tuple[str, str]] = []

    def _fake_import_local(paths, st, *, cancel=None):
        imported_calls.append(list(paths))
        bid = _seed_reflow_book(st, title="猴子补丁导入书")
        return [bid]

    def _fake_download_whole(url, meta, st, **kwargs):
        download_calls.append(url)
        out = tmp_path / "dl.epub"
        out.write_bytes(b"stub")
        return ("bid_dl_stub", out)

    class _FakeExportDialog(QDialog):
        from PySide6.QtCore import Signal

        export_completed = Signal(list)

        def __init__(self, books, *, store=None, stream_factory=None, parent=None, initial_format="epub", initial_mode="full"):
            super().__init__(parent)
            export_constructed.append((str(initial_format), str(initial_mode)))

        def open(self) -> None:
            return None

    monkeypatch.setattr(page_ebook_mod, "import_local_ebooks", _fake_import_local)
    monkeypatch.setattr(page_ebook_mod, "download_whole_file_book", _fake_download_whole)
    monkeypatch.setattr(page_ebook_mod, "EbookExportDialog", _FakeExportDialog)

    page = EbookHubPage(store=store, hub=hub, cover_pool=pool)
    try:
        sample_txt = tmp_path / "sample.txt"
        sample_txt.write_text("第一章 测试\n正文", encoding="utf-8")
        page.import_and_open_paths([sample_txt])
        assert _wait_until(lambda: len(imported_calls) == 1 and page._import_worker is None)
        assert imported_calls[0] == [sample_txt]

        dl_url = _u("books.example.invalid", "archive/sample.epub")
        bid_dl, dl_path = page._download_direct_or_public_item(
            {"title": "公版测试", "download_url": dl_url, "kind": "direct"},
            stop=lambda: False,
        )
        assert bid_dl == "bid_dl_stub"
        assert dl_path == tmp_path / "dl.epub"
        assert download_calls == [dl_url]

        dlg = page.open_export_dialog([{"book_id": "b1", "title": "导出测试"}], initial_format="md", initial_mode="notes")
        assert isinstance(dlg, _FakeExportDialog)
        assert export_constructed == [("md", "notes")]
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        pool.shutdown()
        _flush_qt()


# ---------------------------------------------------------------------------
# 2. EbookHubPage.shutdown() Progress Flush & Immediate Windows DB Unlock
# ---------------------------------------------------------------------------


def test_g06_shutdown_flushes_progress_and_unlocks_custom_store_for_os_remove(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile_dir = tmp_path / "custom_store_dir"
    store = EbookStore(base_dir=profile_dir)
    db_path = store.db_path
    hub = EbookHubService(app_dir_fn=lambda: profile_dir)
    pool = AsyncCoverPool()
    monkeypatch.setattr(page_ebook_mod.EbookDiscoverSection, "ensure_initial_load", lambda self: None)

    reflow_bid = _seed_reflow_book(store, title="重排进度落盘验证")
    pdf_bid = store.upsert_book(
        BookMetadata(title="PDF进度落盘验证", authors=["作者"], format_hint="pdf"),
        source_type="local",
        format_name="pdf",
        total_pages=10,
        status="offline",
    )

    events: list[str] = []
    page = EbookHubPage(store=store, hub=hub, cover_pool=pool)
    assert page._owns_custom_store is True

    # Open reflow book and move to chapter 1 without manually flushing debounced timer
    page.open_book_by_id(reflow_bid, chapter_index=0)
    _flush_qt()
    rv = page.reflow_view
    rv.go_to_chapter(1)
    assert rv._current_chapter_idx == 1

    # Simulate an active PDF session on page 4 with pending debounced save
    pv = page.pdf_view
    pv._store = store
    pv._book_id = pdf_bid
    pv._page_count = 10
    pv._current_page = 4
    pv._schedule_progress_save()
    assert pv._save_timer.isActive()

    orig_rv_flush = rv.flush_progress
    orig_rv_shutdown = rv.shutdown
    orig_pv_flush = pv.flush_progress
    orig_pv_shutdown = pv.shutdown

    monkeypatch.setattr(rv, "flush_progress", lambda: (events.append("rv_flush"), orig_rv_flush())[1])
    monkeypatch.setattr(rv, "shutdown", lambda: (events.append("rv_shutdown"), orig_rv_shutdown())[1])
    monkeypatch.setattr(pv, "flush_progress", lambda: (events.append("pv_flush"), orig_pv_flush())[1])
    monkeypatch.setattr(pv, "shutdown", lambda: (events.append("pv_shutdown"), orig_pv_shutdown())[1])

    page.shutdown()
    page.close()
    page.deleteLater()
    pool.shutdown()
    _flush_qt()

    # Pre-teardown flush MUST execute before child view shutdown
    assert events.index("rv_flush") < events.index("rv_shutdown")
    assert events.index("pv_flush") < events.index("pv_shutdown")

    # Custom store MUST be closed and immediately deletable on Windows (zero WinError 32)
    assert store._closed is True
    assert store._conn is None
    assert db_path.is_file()

    # Inspect persisted rows via a short-lived read connection, close it, then os.remove(db_path)
    import sqlite3

    check_conn = sqlite3.connect(str(db_path))
    try:
        rows = dict(
            check_conn.execute(
                "SELECT book_id, chapter_index * 100 + page_index FROM reading_progress"
            ).fetchall()
        )
        assert rows[reflow_bid] >= 100  # chapter_index == 1
        assert rows[pdf_bid] == 4  # chapter_index == 0, page_index == 4
    finally:
        check_conn.close()

    os.remove(db_path)
    assert not db_path.exists()


def test_g06_shutdown_detaches_shared_store_for_immediate_os_remove(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shared_dir = tmp_path / "shared_profile_dir"
    shared_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(_settings, "app_dir", lambda: shared_dir)
    monkeypatch.setattr(ebook_store_mod._settings, "app_dir", lambda: shared_dir)
    monkeypatch.setattr(page_ebook_mod.EbookDiscoverSection, "ensure_initial_load", lambda self: None)

    st = shared_ebook_store()
    db_path = st.db_path
    bid = _seed_reflow_book(st, title="共享库句柄释放验证")

    hub = EbookHubService(app_dir_fn=lambda: shared_dir)
    pool = AsyncCoverPool()
    page = EbookHubPage(hub=hub, cover_pool=pool)
    assert page._owns_custom_store is False
    assert page.store is st

    page.open_book_by_id(bid, chapter_index=0)
    _flush_qt()
    page.reflow_view.go_to_chapter(2)
    assert page.reflow_view._current_chapter_idx == 2

    page.shutdown()
    page.close()
    page.deleteLater()
    pool.shutdown()
    _flush_qt()

    # Shared store detached without marking permanently closed, unlocking ebook_library.db immediately
    assert st._conn is None
    assert st._closed is False
    assert db_path.is_file()

    os.remove(db_path)
    assert not db_path.exists()


def test_g06_studio_window_close_flushes_and_unlocks_ebook_db_for_os_remove(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.core.settings import Settings
    from cozone.gui.studio.window import StudioWindow

    win_dir = tmp_path / "studio_win_profile"
    win_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(_settings, "app_dir", lambda: win_dir)
    monkeypatch.setattr(ebook_store_mod._settings, "app_dir", lambda: win_dir)
    monkeypatch.setattr(page_ebook_mod.EbookDiscoverSection, "ensure_initial_load", lambda self: None)

    st = shared_ebook_store()
    db_path = st.db_path
    bid = _seed_reflow_book(st, title="主窗口关闭解锁验证")

    opts = Settings(out_dir=str(tmp_path / "downloads"))
    opts.theme = "obsidian"
    opts.check_updates = False
    opts.health_probe = False
    opts.watch_clipboard = False
    opts.restore_tasks = False
    win = StudioWindow(opts)
    win.host.set_paused(True)
    try:
        win.switch_workspace("ebook")
        _flush_qt()
        win.page_ebook.open_book_by_id(bid, chapter_index=0)
        _flush_qt()
        win.page_ebook.reflow_view.go_to_chapter(1)
        assert win.page_ebook.reflow_view._current_chapter_idx == 1
    finally:
        win.close()
        win.deleteLater()
        _flush_qt(rounds=6)

    assert st._conn is None
    assert db_path.is_file()
    os.remove(db_path)
    assert not db_path.exists()


# ---------------------------------------------------------------------------
# 3. EbookPdfView 128-Page OrderedDict LRU Text Cache
# ---------------------------------------------------------------------------


def test_g06_pdf_view_page_text_cache_128_page_lru_eviction(
    app: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert pdf_view_mod._MAX_PAGE_TEXT_CACHE_PAGES == 128
    assert EbookPdfView._MAX_PAGE_TEXT_CACHE_PAGES == 128

    view = EbookPdfView()
    try:
        assert isinstance(view._page_text_cache, OrderedDict)
        monkeypatch.setattr(pdf_view_mod, "HAS_QTPDF", True)
        view._page_count = 200

        calls: dict[int, int] = {}

        class _FakePdfDoc:
            def getAllText(self, page_idx: int):  # noqa: N802
                calls[page_idx] = calls.get(page_idx, 0) + 1
                return SimpleNamespace(text=lambda p=page_idx: f"Page-{p}-body")

        view._pdf_doc = _FakePdfDoc()

        for p in range(128):
            assert view.extract_page_text(p) == f"Page-{p}-body"
        assert len(view._page_text_cache) == 128
        assert list(view._page_text_cache.keys())[0] == 0

        # Touch pages 0 and 5 -> move_to_end on hit without re-extracting
        assert view.extract_page_text(0) == "Page-0-body"
        assert view.extract_page_text(5) == "Page-5-body"
        assert calls[0] == 1
        assert calls[5] == 1
        assert list(view._page_text_cache.keys())[-2:] == [0, 5]

        # Extract 3 new pages (128, 129, 130) -> evicts oldest untouched pages 1, 2, 3
        for p in (128, 129, 130):
            assert view.extract_page_text(p) == f"Page-{p}-body"
        assert len(view._page_text_cache) == 128
        for evicted in (1, 2, 3):
            assert evicted not in view._page_text_cache
        assert 0 in view._page_text_cache
        assert 5 in view._page_text_cache
        assert 4 in view._page_text_cache
    finally:
        view._pdf_doc = None
        view.shutdown()
        view.deleteLater()
        _flush_qt()


# ---------------------------------------------------------------------------
# 4. AsyncCoverPool._failed_keys 512-Cap + 60.0s TTL + shutdown() Clear
# ---------------------------------------------------------------------------


def test_g06_async_cover_pool_failed_keys_cap_ttl_and_shutdown_clear(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [1000.0]
    monkeypatch.setattr(ebook_widgets_mod.time, "monotonic", lambda: clock[0])

    valid_cover = tmp_path / "recovered_cover.png"
    img = QImage(32, 48, QImage.Format.Format_ARGB32)
    img.fill(Qt.GlobalColor.darkBlue)
    assert img.save(str(valid_cover), "PNG")

    fetch_attempts = [0]
    should_succeed = [False]

    def _fake_resolve(meta, *, referer="", fallback_cover_finder=None, cancel=None):
        fetch_attempts[0] += 1
        if should_succeed[0]:
            return valid_cover
        return None

    monkeypatch.setattr(ebook_widgets_mod, "_invoke_resolve_and_cache_cover", _fake_resolve)

    pool = AsyncCoverPool(max_workers=2)
    widget = EbookCoverWidget()
    try:
        assert isinstance(pool._failed_keys, OrderedDict)
        assert pool._MAX_FAILED_KEYS == 512
        assert pool._FAILED_KEY_TTL_SEC == 60.0

        item = {
            "book_id": "ttl_book_1",
            "title": "封面重试测试",
            "author": "作者",
            "cover_url": _u("covers.example.invalid", "b1.jpg"),
        }
        key = pool.bind_widget(widget, item)
        assert _wait_until(lambda: not pool._inflight and key in pool._failed_keys)
        assert fetch_attempts[0] == 1
        assert pool._failed_keys[key] == pytest.approx(1000.0)

        # Within 60s TTL (59.5s elapsed): retry suppressed
        clock[0] = 1059.5
        pool.bind_widget(widget, item)
        _flush_qt()
        assert not pool._inflight
        assert fetch_attempts[0] == 1

        # Past 60s TTL (60.1s elapsed): expired entry evicted & retried
        clock[0] = 1060.1
        should_succeed[0] = True
        pool.bind_widget(widget, item)
        assert _wait_until(lambda: not pool._inflight and pool.get_cached_pixmap(key) is not None)
        assert fetch_attempts[0] == 2
        assert key not in pool._failed_keys

        # 512-entry bounded eviction: record 520 failures at increasing timestamps
        for idx in range(520):
            clock[0] = 2000.0 + idx
            pool._record_failed_key(f"fail_key_{idx:04d}")
        assert len(pool._failed_keys) == 512
        for old_idx in range(8):
            assert f"fail_key_{old_idx:04d}" not in pool._failed_keys
        for kept_idx in range(8, 520):
            assert f"fail_key_{kept_idx:04d}" in pool._failed_keys

        # shutdown() clears _failed_keys deterministically
        pool.shutdown()
        assert len(pool._failed_keys) == 0
    finally:
        pool.shutdown()
        widget.deleteLater()
        _flush_qt()


# ---------------------------------------------------------------------------
# 5. EbookReflowView 3-Arg Context-Bound QTimer.singleShot(0, self, _deferred_sync)
# ---------------------------------------------------------------------------


def test_g06_reflow_view_uses_3arg_context_bound_singleshot(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reflow_src = (REPO_ROOT / "cozone/gui/studio/ebook_reflow_view.py").read_text(encoding="utf-8")
    tree = ast.parse(reflow_src)
    single_shot_arg_counts: list[tuple[int, int]] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "singleShot"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "QTimer"
        ):
            single_shot_arg_counts.append((node.lineno, len(node.args)))

    assert single_shot_arg_counts, "Expected QTimer.singleShot call in ebook_reflow_view.py"
    for lineno, argc in single_shot_arg_counts:
        assert argc >= 3, f"2-arg QTimer.singleShot without QObject context at line {lineno}"

    # Runtime verification: scroll mode with non-zero scroll_ratio binds self as 2nd arg,
    # and destroying the view before event dispatch causes zero dangling callback crashes.
    store = EbookStore(base_dir=tmp_path / "reflow_timer_store")
    bid = _seed_reflow_book(store, title="滚动锚点定时器上下文验证")
    doc = store.load_book_document(bid)
    assert doc is not None

    captured_calls: list[tuple[Any, ...]] = []
    orig_single_shot = QTimer.singleShot

    def _spy_single_shot(*args):
        captured_calls.append(args)
        return orig_single_shot(*args)

    monkeypatch.setattr(reflow_view_mod.QTimer, "singleShot", _spy_single_shot)

    view = EbookReflowView()
    try:
        view.resize(960, 680)
        view.open_document(doc, book_id=bid, store=store, initial_chapter=0)
        view.set_reading_mode("scroll")
        view._scroll_ratio = 0.45
        captured_calls.clear()
        view._render_active_chapter(doc.chapters[0], char_offset=120)

        assert any(len(c) == 3 and c[0] == 0 and c[1] is view and callable(c[2]) for c in captured_calls)
        deferred_cb = next(c[2] for c in captured_calls if len(c) == 3 and c[1] is view)
    finally:
        store.close()

    # Destroy C++ widget BEFORE processing queued 0ms timer, then flush events & call guard directly
    view.shutdown()
    view.deleteLater()
    _flush_qt(rounds=6)
    assert not shiboken6.isValid(view)
    deferred_cb()  # validity guard inside _deferred_sync must no-op cleanly


# ---------------------------------------------------------------------------
# 6. EbookShelfSection & EbookShelfGridCard exec_and_cleanup_menu Cleanup
# ---------------------------------------------------------------------------


def test_g06_shelf_section_context_menus_use_exec_and_cleanup_menu(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shelf_src = (REPO_ROOT / "cozone/gui/studio/ebook_shelf_section.py").read_text(encoding="utf-8")
    tree = ast.parse(shelf_src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "exec":
            if isinstance(node.func.value, ast.Name) and node.func.value.id == "menu":
                pytest.fail(f"Bare menu.exec(...) found in ebook_shelf_section.py at line {node.lineno}")

    store = EbookStore(base_dir=tmp_path / "shelf_menu_store")
    hub = EbookHubService(app_dir_fn=lambda: tmp_path / "shelf_menu_hub")
    pool = AsyncCoverPool()
    bid = _seed_reflow_book(store, title="右键菜单清理验证")
    book_row = store.get_book(bid)
    assert isinstance(book_row, dict)

    cleaned_menus: list[QMenu] = []

    def _nonblocking_exec_and_cleanup(menu: QMenu, pos=None, action=None):
        menu.setAttribute(Qt.WA_DeleteOnClose, True)
        cleaned_menus.append(menu)
        actions = menu.actions()
        chosen = next((a for a in actions if a.text() == "继续阅读"), actions[0] if actions else None)
        menu.hide()
        menu.deleteLater()
        return chosen

    monkeypatch.setattr(shelf_sec_mod, "exec_and_cleanup_menu", _nonblocking_exec_and_cleanup)

    # 6a. Grid card contextMenuEvent
    card = EbookShelfGridCard(book_row, cover_pool=pool, store=store)
    card_actions: list[tuple[str, str]] = []
    card.context_action_requested.connect(lambda b, act: card_actions.append((b, act)))

    # 6b. Shelf section table _on_table_context_menu
    shelf = EbookShelfSection(hub, store, pool)
    shelf.resize(1100, 720)
    shelf.refresh_shelf(select_book_id=bid)
    _flush_qt()
    table_opens: list[tuple[str, int]] = []
    shelf.open_book_requested.connect(lambda b, ch: table_opens.append((b, ch)))

    baseline_shelf_menus = set(shelf.findChildren(QMenu))

    try:
        ev = QContextMenuEvent(QContextMenuEvent.Reason.Mouse, QPoint(10, 10), QPoint(100, 100))
        card.contextMenuEvent(ev)
        assert card_actions == [(bid, "read")]

        assert shelf.list_table.rowCount() >= 1
        rect = shelf.list_table.visualItemRect(shelf.list_table.item(0, 0))
        shelf._on_table_context_menu(rect.center())
        assert table_opens == [(bid, -1)]

        assert len(cleaned_menus) == 2
        _flush_qt(rounds=6)
        assert all(not shiboken6.isValid(m) for m in cleaned_menus)
        assert card.findChildren(QMenu) == []
        assert set(shelf.findChildren(QMenu)) == baseline_shelf_menus
    finally:
        card.deleteLater()
        shelf.shutdown()
        shelf.deleteLater()
        pool.shutdown()
        store.close()
        _flush_qt()


# ---------------------------------------------------------------------------
# 7. Static Hygiene Gate Across G06 Owned Files
# ---------------------------------------------------------------------------


def test_g06_owned_files_utf8_lf_and_syntax_hygiene() -> None:
    owned_rel_paths = (
        "cozone/gui/studio/page_ebook.py",
        "cozone/gui/studio/ebook_pdf_view.py",
        "cozone/gui/studio/ebook_widgets.py",
        "cozone/gui/studio/ebook_reflow_view.py",
        "cozone/gui/studio/ebook_shelf_section.py",
        "tests/test_v180_g06_ebook_lifecycle_caches.py",
    )
    for rel in owned_rel_paths:
        path = REPO_ROOT / rel
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM found in {rel}"
        assert b"\r\n" not in raw, f"CRLF line endings found in {rel}"
        text = raw.decode("utf-8")
        ast.parse(text, filename=str(path))
