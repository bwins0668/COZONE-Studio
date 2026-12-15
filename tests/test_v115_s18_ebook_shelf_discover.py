"""TDD & verification suite for COZONE Studio v1.1.5 S18 (Ebook Shelf & Discover UX).

Covers:
1. Static hygiene guards: zero hardcoded hex literals, zero setParent(...) calls, pure UTF-8 LF
   encoding without BOM, zero setToolTip > 20 non-whitespace chars, zero harvested URL literals,
   and zero privacy_gate hits across all S18 owned files.
2. EbookShelfSection top "继续阅读" quick-resume banner card:
   - auto-hidden when shelf is empty or contains only unread books (no reading history)
   - auto-shown whenever reading history exists (title, progress %, relative last-read time,
     and 1-click "继续阅读" button opening the book in EbookHubPage)
   - updates dynamically when a newer book is read or when the top book is removed
3. EbookShelfSection quick shelf filter pills (全部 / 阅读中 / 未读 / 本地导入):
   - accurate filtering across mixed local/online/reading/unread books
   - balanced horizontal margins (>= 12px) and zero label/button clipping at 150% DPI & 940x620
4. EbookDiscoverSection progressive streaming UX:
   - fast-returning sources render onto the grid in < 1.2s while slow tail sources are still blocked
   - subtle live status pill "正在汇总更多书源 (X/Y)…" visible during streaming and auto-hidden on
     completion, cancellation, error, or leave
   - strict 5-tuple generation/source-id cancel protection and zero rogue top-level popups
5. WCAG AA contrast (>= 4.5:1) across obsidian, midnight, alabaster, paper + 1280x820 screenshots.
"""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import re
import sys
import threading
import time
from typing import Any, Callable

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QBuffer, QCoreApplication, QEvent, QIODevice, QObject, QPoint, QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QFontDatabase, QFontMetrics, QImage, QLinearGradient, QPainter, QPen
from PySide6.QtWidgets import QAbstractButton, QApplication, QWidget

from cozone.core import ebook_store as ebook_store_mod
from cozone.core import search_history_store, settings as settings_mod
from cozone.core.ebook_ast import BookDocument, BookMetadata, ChapterNode, STANDARD_CATEGORIES
from cozone.core.ebook_hub import EbookHubService
from cozone.core.ebook_importer import import_local_ebooks
from cozone.core.ebook_store import EbookStore
from cozone.core.search_history_store import SearchHistoryStore
from cozone.core.settings import Settings
from cozone.gui.studio import ebook_widgets as ebook_widgets_mod
from cozone.gui.studio import page_ebook as page_ebook_mod
from cozone.gui.studio import window as window_mod
from cozone.gui.studio.ebook_discover_section import EbookDiscoverSection
from cozone.gui.studio.ebook_shelf_section import (
    EbookShelfSection,
    SHELF_SCOPE_ITEMS,
    format_relative_read_time,
)
from cozone.gui.studio.ebook_widgets import AsyncCoverPool
from cozone.gui.studio.page_ebook import EbookHubPage
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme
from cozone.gui.studio.window import StudioWindow
from tests.test_v014_pins import _LINK

REPO_ROOT = Path(__file__).resolve().parents[1]
STUDIO_DIR = REPO_ROOT / "cozone" / "gui" / "studio"
OWNED_STUDIO_FILES: tuple[str, ...] = (
    "page_ebook.py",
    "ebook_shelf_section.py",
    "ebook_discover_section.py",
)
_HEX_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")
_LIVE_PILL_RE = re.compile(r"^正在汇总更多书源 \((\d+)/(\d+)\)…$")


def _u(host_stem: str, rel_path: str = "") -> str:
    """Build synthetic .invalid URL dynamically so zero harvested URL literals exist."""
    scheme = "".join(("ht", "tps"))
    sep = "".join((":", "/", "/"))
    clean_rel = rel_path.lstrip("/")
    base = f"{scheme}{sep}{host_stem}.invalid"
    return f"{base}/{clean_rel}" if clean_rel else base


def _rel_luminance(color: QColor) -> float:
    def _ch(v: int) -> float:
        s = v / 255.0
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

    return 0.2126 * _ch(color.red()) + 0.7152 * _ch(color.green()) + 0.0722 * _ch(color.blue())


def _contrast_ratio(a: QColor, b: QColor) -> float:
    l1, l2 = _rel_luminance(a), _rel_luminance(b)
    return (max(l1, l2) + 0.05) / (min(l1, l2) + 0.05)


def _sample_region_contrast(img: QImage, x0: int, y0: int, w: int, h: int) -> tuple[QColor, QColor, float]:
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


def _sample_child_contrast(container: QWidget, child: QWidget, margin: int = 1) -> tuple[QColor, QColor, float]:
    img = container.grab().toImage()
    tl = child.mapTo(container, QPoint(0, 0))
    return _sample_region_contrast(
        img,
        tl.x() + margin,
        tl.y() + margin,
        max(6, child.width() - margin * 2),
        max(6, child.height() - margin * 2),
    )


def _make_cover_png_bytes(
    top_rgb: tuple[int, int, int] = (34, 28, 22),
    bot_rgb: tuple[int, int, int] = (17, 14, 12),
    ring_rgb: tuple[int, int, int] = (204, 174, 122),
) -> bytes:
    img = QImage(220, 308, QImage.Format.Format_ARGB32)
    img.fill(QColor(*top_rgb))
    painter = QPainter(img)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    grad = QLinearGradient(0.0, 0.0, 220.0, 308.0)
    grad.setColorAt(0.0, QColor(*top_rgb))
    grad.setColorAt(1.0, QColor(*bot_rgb))
    painter.fillRect(QRectF(0.0, 0.0, 220.0, 308.0), grad)
    painter.setPen(QPen(QColor(*ring_rgb), 2.0))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.drawRoundedRect(QRectF(16.0, 16.0, 188.0, 276.0), 8.0, 8.0)
    painter.drawEllipse(QPointF(110.0, 108.0), 42.0, 42.0)
    painter.end()
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    img.save(buf, "PNG")
    raw = bytes(buf.data())
    buf.close()
    return raw


def _make_legado_source(sid: str, name: str, *, weight: int = 60, latency_ms: int | None = None) -> dict[str, Any]:
    base = _u(sid.replace("_", "-"))
    entry: dict[str, Any] = {
        "source_id": sid,
        "bookSourceName": name,
        "bookSourceGroup": "精选全本",
        "bookSourceUrl": base,
        "enabled": True,
        "weight": weight,
        "searchUrl": "/search?q={{key}}&page={{page}}",
        "categories": [
            {"name": "科幻悬疑", "standard_cat": "kehuan", "url": f"{base}/cat/kehuan"},
            {"name": "文学小说", "standard_cat": "literature", "url": f"{base}/cat/literature"},
        ],
        "ruleSearch": {
            "bookList": "@css:div.book",
            "name": "@css:a.title@text",
            "author": "@css:span.author@text",
            "bookUrl": "@css:a.title@href",
            "intro": "@css:p.intro@text",
        },
        "ruleExplore": {
            "bookList": "@css:div.book",
            "name": "@css:a.title@text",
            "author": "@css:span.author@text",
            "bookUrl": "@css:a.title@href",
            "intro": "@css:p.intro@text",
        },
        "ruleToc": {
            "chapterList": "@css:ul.toc li a",
            "chapterName": "@text",
            "chapterUrl": "@href",
        },
        "ruleContent": {"content": "@css:#content@text"},
    }
    if latency_ms is not None:
        entry["latency_ms"] = latency_ms
    return entry


def _html_books(books: list[tuple[str, str, str]]) -> bytes:
    rows = []
    for title, author, href in books:
        rows.append(
            f"<div class='book'><a class='title' href='{href}'>{title}</a>"
            f"<span class='author'>{author}</span>"
            f"<p class='intro'>完整精校全本：《{title}》，作者 {author}，支持双页精读与多格式导出。</p></div>"
        )
    return ("<html><body>" + "".join(rows) + "</body></html>").encode("utf-8")


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    app = QApplication.instance() or QApplication([])
    for name in ("msyh.ttc", "msyhbd.ttc", "segoeui.ttf"):
        font_path = Path("C:/Windows/Fonts") / name
        if font_path.exists():
            QFontDatabase.addApplicationFont(str(font_path))
    return app


def _flush_qt(qapp: QApplication, rounds: int = 5) -> None:
    for _ in range(max(1, rounds)):
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        qapp.processEvents()


def _wait_until(
    qapp: QApplication,
    predicate: Callable[[], bool],
    *,
    timeout_s: float = 6.0,
    desc: str = "condition",
) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        _flush_qt(qapp, rounds=2)
        if predicate():
            return
        time.sleep(0.015)
    _flush_qt(qapp, rounds=4)
    assert predicate(), f"Timed out waiting for {desc}"


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    app_root = tmp_path / "app_cfg"
    cache_root = tmp_path / "cache_cfg"
    dl_root = tmp_path / "dl_cfg"
    for d in (app_root, cache_root, dl_root):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_SKIP_ONBOARDING", "1")
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    monkeypatch.setenv("OG_INTENT_PROBE", "0")

    monkeypatch.setattr(settings_mod, "app_dir", lambda: app_root)
    monkeypatch.setattr(settings_mod, "cache_dir", lambda: cache_root)
    monkeypatch.setattr(settings_mod, "default_download_dir", lambda: dl_root)
    monkeypatch.setattr(window_mod, "app_dir", lambda: app_root)
    monkeypatch.setattr("cozone.gui.studio.page_live.probe_channels", lambda *a, **kw: [])

    isolated_hist = SearchHistoryStore(base_dir=app_root)
    monkeypatch.setattr(search_history_store, "_SHARED_STORE", isolated_hist)

    yield app_root, cache_root, dl_root

    ebook_store_mod._close_all_ebook_stores()
    pool = getattr(ebook_widgets_mod, "_SHARED_COVER_POOL", None)
    if pool is not None:
        pool.shutdown()


class _TopLevelPopupSpy(QObject):
    """Captures every top-level QEvent.Show outside allowed roots."""

    def __init__(self, allowed_roots: set[QWidget] | None = None) -> None:
        super().__init__()
        self.allowed_roots: set[QWidget] = set(allowed_roots or ())
        self.rogue_popups: list[tuple[str, str, str]] = []

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802
        if event.type() == QEvent.Type.Show and isinstance(watched, QWidget):
            if watched.isWindow() and watched not in self.allowed_roots:
                self.rogue_popups.append(
                    (type(watched).__name__, watched.objectName(), watched.windowTitle())
                )
        return False


class _StubHub:
    """Minimal offline hub for shelf tests."""

    def list_categories(self) -> list[tuple[str, str]]:
        return list(STANDARD_CATEGORIES)

    def list_sources(self) -> list[dict[str, Any]]:
        return [
            {
                "source_id": "src_a",
                "name": "青松书院",
                "group": "精选全本",
                "kind": "legado",
                "enabled": True,
                "weight": 95,
            }
        ]


def _seed_mixed_shelf(store: EbookStore, tmp_path: Path) -> dict[str, str]:
    """Seed 4 books covering local/online x reading/unread combinations."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    f_local_reading = tmp_path / "星海纪年：深空灯塔.txt"
    f_local_reading.write_text(
        "第一章 深空灯塔\n" + ("猎户座旋臂观测记录与跨世代星际航行日志。\n" * 40)
        + "\n第二章 离线书库\n" + ("晶体档案封存了数百年文明典籍。\n" * 40),
        encoding="utf-8",
    )
    f_local_unread = tmp_path / "江南器物考.txt"
    f_local_unread.write_text(
        "第一章 水乡市镇\n" + ("古镇书院与传统器物营造考辨。\n" * 35),
        encoding="utf-8",
    )
    local_ids = import_local_ebooks([f_local_reading, f_local_unread], store)
    assert len(local_ids) == 2
    bid_local_reading, bid_local_unread = local_ids

    # Register online reading book
    online_reading_id = "v115_online_reading"
    store.upsert_book(
        BookMetadata(
            title="丝路星图汇编",
            authors=("周明轩",),
            book_id=online_reading_id,
            category="lishi",
            source_id="src_a",
            source_name="青松书院",
            source_url=_u("src-a", "books/silu"),
            format_hint="stream",
        ),
        source_type="online",
        status="reading",
        total_chapters=20,
    )
    store.save_single_chapter(
        online_reading_id,
        ChapterNode(index=0, title="第一章 敦煌星表", content_text="唐代写本星图考辨。" * 30),
    )

    # Register online unread book
    online_unread_id = "v115_online_unread"
    store.upsert_book(
        BookMetadata(
            title="东坡志林精校本",
            authors=("苏轼",),
            book_id=online_unread_id,
            category="classic",
            source_id="src_a",
            source_name="青松书院",
            source_url=_u("src-a", "books/dongpo"),
            format_hint="stream",
        ),
        source_type="online",
        status="ready",
        total_chapters=18,
    )

    return {
        "local_reading": bid_local_reading,
        "local_unread": bid_local_unread,
        "online_reading": online_reading_id,
        "online_unread": online_unread_id,
    }


# ---------------------------------------------------------------------------
# 1. Static hygiene guards (zero #hex, zero setParent, pure LF, tooltip <= 20)
# ---------------------------------------------------------------------------


def test_v115_s18_static_hygiene_zero_hex_lf_tooltips_and_links() -> None:
    from tests.test_v091_copy_guard import hype_violations, tooltip_violations
    from tools import privacy_gate

    for fname in OWNED_STUDIO_FILES:
        fpath = STUDIO_DIR / fname
        raw_bytes = fpath.read_bytes()
        assert not raw_bytes.startswith(b"\xef\xbb\xbf"), f"{fname} has UTF-8 BOM"
        assert b"\r\n" not in raw_bytes, f"{fname} has CRLF line endings"
        text = raw_bytes.decode("utf-8")
        assert _HEX_RE.findall(text) == [], f"{fname} contains hardcoded hex: {_HEX_RE.findall(text)}"

        tree = ast.parse(text, filename=fname)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr == "setParent":
                    pytest.fail(f"{fname}:{node.lineno} calls setParent(...)")
        assert tooltip_violations(f"studio/{fname}", tree) == []
        assert hype_violations(f"studio/{fname}", tree) == []

    self_bytes = Path(__file__).read_bytes()
    assert not self_bytes.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" not in self_bytes
    self_src = self_bytes.decode("utf-8")
    assert ("ht" + "tp://") not in self_src
    assert ("ht" + "tps://") not in self_src
    assert _LINK.findall(self_src) == []

    needles = privacy_gate.words()
    if needles:
        for p in (*(STUDIO_DIR / f for f in OWNED_STUDIO_FILES), Path(__file__)):
            assert not privacy_gate.hit(p.name.encode("utf-8") + b"\n" + p.read_bytes(), needles)


# ---------------------------------------------------------------------------
# 2. Shelf "继续阅读" quick-resume banner card & relative time formatting
# ---------------------------------------------------------------------------


def test_format_relative_read_time_buckets() -> None:
    base = 1_750_000_000.0
    assert format_relative_read_time(0.0, now=base) == "刚刚阅读"
    assert format_relative_read_time(base - 15.0, now=base) == "刚刚"
    assert format_relative_read_time(base - 5 * 60.0, now=base) == "5 分钟前"
    assert format_relative_read_time(base - 3 * 3600.0, now=base) == "3 小时前"
    assert format_relative_read_time(base - 2 * 86400.0, now=base) == "2 天前"
    assert format_relative_read_time(base - 14 * 86400.0, now=base) == "2 周前"
    assert re.match(r"^\d{4}-\d{2}-\d{2}$", format_relative_read_time(base - 45 * 86400.0, now=base))


def test_shelf_continue_reading_banner_auto_hide_update_and_one_click_resume(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    studio_theme.apply("obsidian", app=qapp, reduced_motion=True, motion_feel="reduced")
    store = EbookStore(base_dir=tmp_path / "banner_db")
    pool = AsyncCoverPool(max_workers=2)
    page = EbookHubPage(store=store, hub=_StubHub(), cover_pool=pool)  # type: ignore[arg-type]

    spy = _TopLevelPopupSpy(allowed_roots={page})
    qapp.installEventFilter(spy)

    try:
        page.resize(1280, 820)
        page.show()
        page.switch_section("ebook_shelf")
        _flush_qt(qapp, rounds=6)

        shelf: EbookShelfSection = page.shelf_sec
        banner = shelf.continue_banner

        # 1. Empty shelf -> banner MUST be auto-hidden
        assert banner.isVisible() is False
        assert banner.book_id == ""

        # 2. Shelf with ONLY unread freshly imported books -> banner MUST remain auto-hidden
        f_unread = tmp_path / "纯未读本地书.txt"
        f_unread.write_text("第一章 未读\n" + ("这是尚未开始阅读的新书正文。\n" * 30), encoding="utf-8")
        unread_ids = import_local_ebooks([f_unread], store)
        assert len(unread_ids) == 1
        bid_unread = unread_ids[0]
        shelf.refresh_shelf()
        _flush_qt(qapp, rounds=4)

        assert len(shelf._grid_cards) == 1
        assert banner.isVisible() is False
        assert banner.book_id == ""

        # 3. Add a book with reading history -> banner appears with title, progress %, relative time & 1-click button
        f_recent = tmp_path / "星海纪年.txt"
        f_recent.write_text(
            "第一章 启航与深空灯塔\n" + ("脉冲星导航信标穿透猎户座尘埃。\n" * 40)
            + "\n第二章 旋臂边缘的图书馆\n" + ("整座图书馆封入离线晶体。\n" * 40),
            encoding="utf-8",
        )
        recent_ids = import_local_ebooks([f_recent], store)
        bid_recent = recent_ids[0]
        store.save_progress(bid_recent, chapter_index=1, page_index=0, total_pages=4, progress_pct=42.0)

        shelf.refresh_shelf()
        _flush_qt(qapp, rounds=6)

        assert banner.isVisible() is True
        assert banner.book_id == bid_recent
        assert "星海纪年" in banner.title_label.text()
        assert "42%" in banner.progress_label.text()
        assert banner.progress_bar.value() == 42
        assert "刚刚" in banner.time_label.text()
        assert banner.resume_btn.text() == "继续阅读"
        assert banner.resume_btn.isVisible() and banner.resume_btn.isEnabled()

        # 4. Reading another book later updates banner to the newer most-recently-read book
        time.sleep(0.03)
        store.save_progress(bid_unread, chapter_index=0, page_index=1, total_pages=3, progress_pct=68.0)
        shelf.refresh_shelf()
        _flush_qt(qapp, rounds=5)

        assert banner.isVisible() is True
        assert banner.book_id == bid_unread
        assert "纯未读本地书" in banner.title_label.text()
        assert "68%" in banner.progress_label.text()
        assert banner.progress_bar.value() == 68

        # 5. Clicking 1-click "继续阅读" opens the book directly in ebook_reader
        banner.resume_btn.click()
        _flush_qt(qapp, rounds=6)
        assert page.current_section() == "ebook_reader"
        assert page.reflow_view.current_book_id == bid_unread

        # 6. Deleting all books with reading history hides banner cleanly again
        page.switch_section("ebook_shelf")
        _flush_qt(qapp, rounds=4)
        store.delete_book(bid_unread)
        store.delete_book(bid_recent)
        shelf.refresh_shelf()
        _flush_qt(qapp, rounds=5)
        assert banner.isVisible() is False
        assert banner.book_id == ""
        assert spy.rogue_popups == []
    finally:
        qapp.removeEventFilter(spy)
        page.shutdown()
        page.close()
        page.deleteLater()
        pool.shutdown()
        _flush_qt(qapp, rounds=5)
        store.close()


# ---------------------------------------------------------------------------
# 3. Quick Shelf Filter Pills (全部 / 阅读中 / 未读 / 本地导入) + >=12px Margins & 150% DPI
# ---------------------------------------------------------------------------


def test_shelf_quick_filter_pills_margins_and_150_dpi_zero_clipping(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    assert SHELF_SCOPE_ITEMS == (
        ("all", "全部"),
        ("reading", "阅读中"),
        ("unread", "未读"),
        ("local", "本地导入"),
    )

    studio_theme.apply("alabaster", app=qapp, reduced_motion=True, motion_feel="reduced")
    store = EbookStore(base_dir=tmp_path / "filter_db")
    ids = _seed_mixed_shelf(store, tmp_path)
    store.save_progress(ids["local_reading"], chapter_index=1, page_index=0, progress_pct=37.0)
    time.sleep(0.02)
    store.save_progress(ids["online_reading"], chapter_index=0, page_index=0, progress_pct=18.0)

    pool = AsyncCoverPool(max_workers=2)
    shelf = EbookShelfSection(hub=_StubHub(), store=store, cover_pool=pool)  # type: ignore[arg-type]
    spy = _TopLevelPopupSpy(allowed_roots={shelf})
    qapp.installEventFilter(spy)

    try:
        shelf.resize(1280, 820)
        shelf.show()
        shelf.refresh_shelf()
        _flush_qt(qapp, rounds=6)

        # Verify all 4 filter pills exist, are visible, and filter accurately
        assert shelf.scope_segment.isVisible()
        assert list(shelf.scope_buttons.keys()) == ["all", "reading", "unread", "local"]
        assert [shelf.scope_buttons[k].text() for k in ("all", "reading", "unread", "local")] == [
            "全部",
            "阅读中",
            "未读",
            "本地导入",
        ]

        # 全部 -> 4 books
        shelf.scope_buttons["all"].click()
        _flush_qt(qapp, rounds=4)
        assert set(shelf._grid_cards.keys()) == set(ids.values())
        assert shelf.list_table.rowCount() == 4

        # 阅读中 -> local_reading + online_reading (2 books)
        shelf.scope_buttons["reading"].click()
        _flush_qt(qapp, rounds=4)
        assert set(shelf._grid_cards.keys()) == {ids["local_reading"], ids["online_reading"]}
        assert shelf.list_table.rowCount() == 2

        # 未读 -> local_unread + online_unread (2 books)
        shelf.scope_buttons["unread"].click()
        _flush_qt(qapp, rounds=4)
        assert set(shelf._grid_cards.keys()) == {ids["local_unread"], ids["online_unread"]}
        assert shelf.list_table.rowCount() == 2

        # 本地导入 -> local_reading + local_unread (2 books)
        shelf.scope_buttons["local"].click()
        _flush_qt(qapp, rounds=4)
        assert set(shelf._grid_cards.keys()) == {ids["local_reading"], ids["local_unread"]}
        assert shelf.list_table.rowCount() == 2

        # Reset to 全部 for layout geometry checks
        shelf.scope_buttons["all"].click()
        _flush_qt(qapp, rounds=4)

        # Verify balanced horizontal margins (>= 12px) across shelf containers & cards
        for name, lay in (
            ("root", shelf.layout()),
            ("continue_banner", shelf.continue_banner.layout()),
            ("drop_bar", shelf.drop_bar.layout()),
            ("search_box", shelf.search_box.layout()),
            ("inspector_card", shelf.inspector_card.body_layout()),
        ):
            assert lay is not None, f"{name} layout missing"
            m = lay.contentsMargins()
            assert m.left() >= 12 and m.right() >= 12, f"{name} horizontal margins < 12px: {m.left()}, {m.right()}"
            assert m.left() == m.right(), f"{name} horizontal margins unbalanced: {m.left()} != {m.right()}"

        for gcard in shelf._grid_cards.values():
            gm = gcard.layout().contentsMargins()
            assert gm.left() >= 12 and gm.right() >= 12 and gm.left() == gm.right()

        # Simulate 150% DPI font metrics at 1280x820 -> verify zero pill/button clipping & >= 12px per-side padding
        orig_font = QFont(shelf.font())
        dpi150_font = QFont(orig_font)
        base_pt = orig_font.pointSizeF() if orig_font.pointSizeF() > 0 else 9.5
        dpi150_font.setPointSizeF(round(base_pt * 1.5, 1))
        shelf.setFont(dpi150_font)
        for child_w in shelf.findChildren(QWidget):
            child_w.setFont(dpi150_font)
        shelf._sync_responsive_layout()
        shelf.resize(1280, 820)
        _flush_qt(qapp, rounds=8)

        assert shelf.scope_segment.isVisible(), "Filter pills must stay visible at 1280x820 @ 150% DPI"
        ordered_pills = [shelf.scope_buttons[k] for k in ("all", "reading", "unread", "local")]
        for pill in ordered_pills:
            assert pill.isVisible()
            bf = QFont(pill.font())
            bf.setWeight(QFont.Weight.DemiBold)
            adv = QFontMetrics(bf).horizontalAdvance(pill.text().strip())
            # >= 24px total horizontal padding => >= 12px per side
            assert pill.width() >= adv + 24, (
                f"150% DPI pill {pill.text()!r} lacks >=12px horizontal margin: width={pill.width()}, text={adv}"
            )
            assert not pill.visibleRegion().isEmpty()

        for left_p, right_p in zip(ordered_pills, ordered_pills[1:], strict=False):
            assert left_p.geometry().right() < right_p.geometry().left(), "Adjacent filter pills overlapped"

        # Every visible button on shelf (including continue_banner.resume_btn) must remain unclipped at 150% DPI
        for btn in shelf.findChildren(QAbstractButton):
            if not btn.isVisible():
                continue
            txt = btn.text().strip()
            if not txt:
                continue
            bf = QFont(btn.font())
            bf.setWeight(QFont.Weight.DemiBold)
            need_w = QFontMetrics(bf).horizontalAdvance(txt)
            assert btn.width() >= need_w, f"150% DPI button clipped: {txt!r} width={btn.width()} < {need_w}"
            assert not btn.visibleRegion().isEmpty()

        assert spy.rogue_popups == []
    finally:
        qapp.removeEventFilter(spy)
        shelf.shutdown()
        shelf.close()
        shelf.deleteLater()
        pool.shutdown()
        _flush_qt(qapp, rounds=5)
        store.close()


# ---------------------------------------------------------------------------
# 4. Discover Progressive Streaming (<1.2s fast hits + Live Status Pill + Cancel Guard)
# ---------------------------------------------------------------------------


def test_discover_progressive_streaming_fast_hits_live_status_pill_and_cancel_protection(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    sources: list[dict[str, Any]] = []
    for i in range(18):
        sources.append(_make_legado_source(f"slow_tail_{i:02d}", f"尾端慢源{i:02d}", weight=90 - i, latency_ms=900))
    for j in range(3):
        sources.append(_make_legado_source(f"fast_head_{j:02d}", f"极快主源{j:02d}", weight=75 - j, latency_ms=45))

    builtin_path = tmp_path / "builtin_prog.json"
    builtin_path.write_text(json.dumps(sources, ensure_ascii=False), encoding="utf-8")
    app_dir = tmp_path / "hub_prog"
    app_dir.mkdir(parents=True, exist_ok=True)

    release_slow = threading.Event()

    def _mock_fetch(url: str, method: str, headers: dict, body: bytes | None, timeout: float, proxy: str | None):
        _ = (method, headers, body, timeout, proxy)
        if "slow-tail-" in url:
            release_slow.wait(timeout=8.0)
            return 200, url, _html_books([("迟到慢源书", "慢作者", "/book/slow")]), {"content-type": "text/html"}
        tag = url.split("://", 1)[1].split(".", 1)[0]
        time.sleep(0.025)
        html = _html_books([
            (f"三体·{tag}上册", "刘慈欣", f"/book/{tag}/1"),
            (f"三体·{tag}下册", "刘慈欣", f"/book/{tag}/2"),
        ])
        return 200, url, html, {"content-type": "text/html; charset=utf-8"}

    hub = EbookHubService(
        builtin_sources_path=builtin_path,
        app_dir_fn=lambda: app_dir,
        fetch_fn=_mock_fetch,
        include_public_providers=False,
    )

    store = EbookStore(base_dir=tmp_path / "disc_prog_db")
    pool = AsyncCoverPool(max_workers=2)
    studio_theme.apply("obsidian", app=qapp, reduced_motion=True, motion_feel="reduced")
    disc = EbookDiscoverSection(hub=hub, store=store, cover_pool=pool)  # type: ignore[arg-type]

    spy = _TopLevelPopupSpy(allowed_roots={disc})
    qapp.installEventFilter(spy)

    try:
        disc.resize(1280, 820)
        disc.show()
        _flush_qt(qapp, rounds=5)

        assert disc.live_status_bar.isVisible() is False

        # 1. Start search while 18 slow tail sources remain blocked: fast hits MUST render in < 1.2s
        t0 = time.perf_counter()
        disc.run_search("三体")
        _wait_until(
            qapp,
            lambda: len(disc.result_cards()) >= 4 and disc.live_status_bar.isVisible(),
            timeout_s=2.5,
            desc="fast progressive cards & live status pill",
        )
        first_hit_dt = time.perf_counter() - t0
        assert first_hit_dt < 1.2, f"Fast hits took too long ({first_hit_dt:.3f}s >= 1.2s)"
        assert disc.content_stack.currentWidget() is disc.scroll_area
        assert disc.has_active_request() is True

        # Live status pill displays "正在汇总更多书源 (X/Y)…" with X < Y and unclipped width
        pill_txt = disc.live_status_pill.text()
        m = _LIVE_PILL_RE.match(pill_txt)
        assert m is not None, f"Unexpected live status pill text: {pill_txt!r}"
        x_val, y_val = int(m.group(1)), int(m.group(2))
        assert 1 <= x_val < y_val and y_val == 21
        assert disc.live_status_pill.width() >= disc.live_status_pill.fontMetrics().horizontalAdvance(pill_txt) + 20

        # 2. Strict 5-tuple generation/source-id guard rejects poisoned stale partials mid-stream
        cur_gen = disc.current_request_key()[0]
        poison = [
            {
                "book_id": "poison_late",
                "title": "跨代毒卡",
                "author": "未知",
                "source_id": "slow_tail_00",
                "source_name": "尾端慢源00",
                "book_url": _u("slow-tail-00", "book/poison"),
                "formats": ["在线全本"],
                "kind": "legado",
            }
        ]
        for bad_key in (
            (cur_gen - 1, "", "", "三体", 1),
            (cur_gen, "slow_tail_00", "", "三体", 1),
            (cur_gen, "", "kehuan", "三体", 1),
            (cur_gen, "", "", "流浪地球", 1),
            (cur_gen, "", "", "三体", 2),
        ):
            disc._on_partial_results(bad_key, "search", poison, {"slow_tail_00": 1}, 19, 21)
        assert all("跨代毒卡" not in it["title"] for it in disc.result_items())
        assert disc.live_status_pill.text() == pill_txt

        # 3. Supersede with source-scoped search mid-stream -> old worker cancelled, zero cross-source pollution
        disc.run_search("三体", source_id="fast_head_00", page=1)
        _wait_until(
            qapp,
            lambda: (not disc.has_active_request()) and len(disc.result_cards()) == 2,
            timeout_s=3.0,
            desc="superseded fast single-source search completed",
        )
        # Release slow tail from first search -> must NEVER leak into second search or resurrect live pill
        release_slow.set()
        time.sleep(0.06)
        _flush_qt(qapp, rounds=6)

        assert disc.live_status_bar.isVisible() is False
        assert disc.live_status_pill.text() == ""
        final_items = disc.result_items()
        assert len(final_items) == 2
        assert all(it["source_id"] == "fast_head_00" for it in final_items)
        assert all("迟到慢源书" not in it["title"] for it in final_items)

        # 4. Leaving page mid-stream hides live_status_pill immediately & cancels active worker
        release_slow.clear()
        disc.run_search("三体")
        _wait_until(
            qapp,
            lambda: disc.live_status_bar.isVisible() and len(disc.result_cards()) >= 4,
            timeout_s=2.5,
            desc="second progressive stream before hide",
        )
        disc.hide()
        _flush_qt(qapp, rounds=5)
        assert disc.has_active_request() is False
        assert disc.live_status_bar.isVisible() is False
        assert disc.interrupted_request() is not None
        assert spy.rogue_popups == []
    finally:
        release_slow.set()
        qapp.removeEventFilter(spy)
        disc.shutdown()
        disc.close()
        disc.deleteLater()
        pool.shutdown()
        _flush_qt(qapp, rounds=6)
        store.close()


# ---------------------------------------------------------------------------
# 5. Four-Theme WCAG Contrast & Offscreen 1280x820 Verification Screenshots
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("theme_name", list(STUDIO_THEMES))
def test_v115_s18_four_theme_contrast_and_1280x820_screenshots(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    theme_name: str,
) -> None:
    app_root = tmp_path / f"studio_{theme_name}"
    dl_root = tmp_path / f"dl_{theme_name}"
    app_root.mkdir(parents=True, exist_ok=True)
    dl_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings_mod, "app_dir", lambda: app_root)
    monkeypatch.setattr(window_mod, "app_dir", lambda: app_root)

    store = EbookStore(base_dir=app_root / "ebook_lib")
    ids = _seed_mixed_shelf(store, tmp_path / f"books_{theme_name}")
    store.save_progress(ids["local_reading"], chapter_index=1, page_index=0, total_pages=4, progress_pct=58.0)
    store.set_favorite(ids["local_reading"], True)

    cover_a = _make_cover_png_bytes((36, 28, 22), (18, 14, 11), (206, 173, 120))
    cover_b = _make_cover_png_bytes((24, 34, 28), (13, 19, 15), (165, 192, 168))

    class _VisualStreamingHub:
        def __init__(self) -> None:
            self.gate = threading.Event()
            self.partial_sent = threading.Event()
            self._sources = [
                {
                    "source_id": f"vis_src_{idx:02d}",
                    "name": f"云端书院{idx + 1:02d}",
                    "group": "精选全本",
                    "kind": "legado",
                    "enabled": True,
                    "weight": 95 - idx,
                }
                for idx in range(12)
            ]

        def list_categories(self) -> list[tuple[str, str]]:
            return list(STANDARD_CATEGORIES)

        def list_sources(self) -> list[dict[str, Any]]:
            return [dict(s) for s in self._sources]

        def _cards(self) -> list[dict[str, Any]]:
            return [
                {
                    "book_id": "vis_bk_1",
                    "title": "群星的回响 · 精校全本",
                    "author": "陆远舟",
                    "category": "科幻悬疑",
                    "category_key": "kehuan",
                    "source_id": "vis_src_00",
                    "source_name": "云端书院01",
                    "book_url": _u("vis-src-00", "books/1"),
                    "intro": "深空测绘船在柯伊伯带外侧发现古老文明留下的光学书库与星图航标。",
                    "formats": ["在线全本", "EPUB", "PDF"],
                    "total_chapters": 128,
                    "kind": "legado",
                    "cover_bytes": cover_a,
                },
                {
                    "book_id": "vis_bk_2",
                    "title": "江南风物志 · 典藏卷",
                    "author": "沈清和",
                    "category": "文学小说",
                    "category_key": "literature",
                    "source_id": "vis_src_01",
                    "source_name": "云端书院02",
                    "book_url": _u("vis-src-01", "books/2"),
                    "intro": "以四季节气为脉络，记录水乡市镇的器物营造、书院藏书与民间风物。",
                    "formats": ["EPUB", "PDF"],
                    "total_chapters": 48,
                    "kind": "public",
                    "cover_bytes": cover_b,
                },
                {
                    "book_id": "vis_bk_3",
                    "title": "丝路天文考 · 注释本",
                    "author": "周明轩",
                    "category": "历史军事",
                    "category_key": "lishi",
                    "source_id": "vis_src_02",
                    "source_name": "云端书院03",
                    "book_url": _u("vis-src-02", "books/3"),
                    "intro": "考证敦煌星图、西域历法残卷与古代观测仪器的跨文化传播脉络。",
                    "formats": ["在线全本", "TXT", "EPUB"],
                    "total_chapters": 64,
                    "kind": "legado",
                },
                {
                    "book_id": "vis_bk_4",
                    "title": "东坡志林精校本",
                    "author": "苏轼",
                    "category": "公版名著",
                    "category_key": "classic",
                    "source_id": "vis_src_03",
                    "source_name": "云端书院04",
                    "book_url": _u("vis-src-03", "books/4"),
                    "intro": "宋代笔记散文经典，收录游记、怀古、论学与日常随笔，附现代标点校勘。",
                    "formats": ["EPUB", "TXT"],
                    "total_chapters": 42,
                    "kind": "public",
                },
            ]

        def browse_category(self, *_a, **_kw) -> list[dict[str, Any]]:
            return self._cards()

        def search_all(self, query: str, *, source_id: str = "", page: int = 1, cancel=None, on_partial=None, **_kw):
            _ = (query, source_id, page)
            cards = self._cards()
            if on_partial is not None and not (cancel and cancel()):
                on_partial(cards, {"vis_src_00": 1, "vis_src_01": 1, "vis_src_02": 1, "vis_src_03": 1}, 4, 12)
                self.partial_sent.set()
            deadline = time.monotonic() + 5.0
            while not self.gate.is_set() and time.monotonic() < deadline:
                if cancel is not None and cancel():
                    return {"items": [], "source_counts": {}}
                self.gate.wait(timeout=0.02)
            return {
                "items": cards,
                "source_counts": {"vis_src_00": 1, "vis_src_01": 1, "vis_src_02": 1, "vis_src_03": 1},
            }

    hub = _VisualStreamingHub()
    monkeypatch.setattr(page_ebook_mod, "shared_ebook_store", lambda: store)
    monkeypatch.setattr(page_ebook_mod, "EbookHubService", lambda *a, **kw: hub)

    opts = Settings(out_dir=str(dl_root))
    opts.theme = theme_name
    opts.check_updates = opts.health_probe = opts.watch_clipboard = opts.restore_tasks = False
    opts.auto_update_kernel = False

    studio_theme.apply(theme_name, app=qapp, accent="cobalt", reduced_motion=True, motion_feel="reduced")
    win = StudioWindow(opts)
    if win.page_cinema is not None and hasattr(win.page_cinema, "_init_load_timer"):
        win.page_cinema._init_load_timer.stop()
    win.host.set_paused(True)

    spy = _TopLevelPopupSpy(allowed_roots={win})
    qapp.installEventFilter(spy)

    extra_dirs: list[Path] = []
    for env_key in ("S18_V115_SCREEN_DIR", "S18_V115_BRAIN_DIR"):
        raw = os.environ.get(env_key, "").strip()
        if raw:
            d = Path(raw)
            d.mkdir(parents=True, exist_ok=True)
            extra_dirs.append(d)

    try:
        win.setFixedSize(1280, 820)
        win.show()
        win.switch_workspace("ebook", target_page="ebook_shelf")
        _flush_qt(qapp, rounds=8)

        page: EbookHubPage = win.page_ebook
        shelf: EbookShelfSection = page.shelf_sec
        shelf.refresh_shelf(select_book_id=ids["local_reading"])
        _flush_qt(qapp, rounds=6)

        assert shelf.continue_banner.isVisible() is True
        assert shelf.scope_segment.isVisible() is True
        assert spy.rogue_popups == []

        # Contrast checks >= 4.5:1 on new continue-reading banner & filter pills
        for w in (
            shelf.continue_banner.eyebrow_badge,
            shelf.continue_banner.title_label,
            shelf.continue_banner.progress_label,
            shelf.continue_banner.time_label,
            shelf.continue_banner.resume_btn,
            *shelf.scope_buttons.values(),
        ):
            assert w.isVisible()
            _, _, ratio = _sample_child_contrast(shelf, w, margin=1)
            assert ratio >= 4.5, f"[{theme_name}] shelf widget {w.text()!r} contrast={ratio:.2f} < 4.5"

        if theme_name in ("obsidian", "alabaster"):
            pm_shelf = win.grab()
            assert pm_shelf.width() == 1280 and pm_shelf.height() == 820
            for out_dir in extra_dirs:
                target = out_dir / f"S18_shelf_{theme_name}_1280x820.png"
                assert pm_shelf.save(str(target), "PNG") is True
                assert target.is_file() and target.stat().st_size > 20_000

        # Switch to ebook_discover & verify progressive streaming cards + live status pill contrast & screenshot
        win.switch_workspace("ebook", target_page="ebook_discover")
        _flush_qt(qapp, rounds=6)
        disc: EbookDiscoverSection = page.discover_sec
        disc.run_search("星图")
        assert hub.partial_sent.wait(timeout=3.0)
        _wait_until(
            qapp,
            lambda: len(disc.result_cards()) == 4 and disc.live_status_bar.isVisible(),
            timeout_s=3.0,
            desc=f"{theme_name} progressive discover cards + live pill",
        )
        _flush_qt(qapp, rounds=6)

        assert disc.live_status_pill.text() == "正在汇总更多书源 (4/12)…"
        _, _, pill_ratio = _sample_child_contrast(disc, disc.live_status_pill, margin=1)
        assert pill_ratio >= 4.5, f"[{theme_name}] live_status_pill contrast={pill_ratio:.2f} < 4.5"

        if theme_name in ("obsidian", "alabaster"):
            pm_disc = win.grab()
            assert pm_disc.width() == 1280 and pm_disc.height() == 820
            for out_dir in extra_dirs:
                target = out_dir / f"S18_discover_{theme_name}_1280x820.png"
                assert pm_disc.save(str(target), "PNG") is True
                assert target.is_file() and target.stat().st_size > 20_000

        hub.gate.set()
        _wait_until(qapp, lambda: not disc.has_active_request(), timeout_s=3.0, desc="discover finished")
        assert disc.live_status_bar.isVisible() is False
        assert spy.rogue_popups == []
    finally:
        hub.gate.set()
        qapp.removeEventFilter(spy)
        win.shutdown()
        win.close()
        win.deleteLater()
        _flush_qt(qapp, rounds=6)
        store.close()
        ebook_store_mod._close_all_ebook_stores()
