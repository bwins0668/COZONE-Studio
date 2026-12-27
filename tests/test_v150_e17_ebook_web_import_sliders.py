"""COZONE v1.5.0 E17 verification suite:
1. Static hygiene guards on cozone/core/ebook_store.py and cozone/gui/studio/page_ebook.py:
   - Pure UTF-8 LF without BOM, 0 hardcoded #RRGGBB hex, 0 bare `except Exception: pass`,
     all `setToolTip(...)` copy <= 20 chars.
2. Transactional `EbookStore.import_web_ebook_capsule(payload)` importing COZONE-Web Schema v3
   ebook fields losslessly into `ebook_library.db`:
   - `ebook_bookshelf` with ms -> sec timestamp normalization (`ts / 1000.0 if ts >= 1e11 else float(ts)`),
     `/api/proxy/image?u=...` cover unwrapping, and non-destructive upsert preserving local chapters/paths.
   - Dict-shaped `ebook_progress` (`{book_id: {chapter_index, percent, scroll_ratio, updated_at, ...}}`)
     with freshness merge and automatic parent book creation.
   - `ebook_bookmarks` split (`note` non-empty -> `annotations` with `'amber' -> 'sand'` mapping;
     `note` empty -> `bookmarks`), cross-book ID collision safety, and idempotency.
   - `ebook_prefs` -> `reader_prefs` (both Desktop EbookReflowView keys and lossless Web keys).
   - Security filtering (prototype pollution rejection, welfare/sensitive stripping) and true SQLite
     atomic rollback on mid-transaction failure.
3. `page_ebook.py` horizontal `QSlider` audit & click-to-jump + wheel fine-step behavior:
   - `70%` left-click jumps directly to `~70%` (not `pageStep=10` drift) on `reflow_view.progress_slider`,
     `pdf_view.page_slider`, and dynamically audited font-size / line-height / margin sliders.
   - Smooth live drag, wheel fine-step (`±singleStep`), inverted slider support, and >= 4.5:1 WCAG AA
     contrast in both `obsidian` and `alabaster`.
"""
from __future__ import annotations

import ast
import os
from pathlib import Path
import re
import sqlite3
from typing import Any
from urllib.parse import quote

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QColor, QFontDatabase, QImage, QMouseEvent, QWheelEvent
from PySide6.QtWidgets import QApplication, QSlider, QWidget

from cozone.core import ebook_store as ebook_store_mod
from cozone.core.ebook_ast import ANNOTATION_COLORS, BookDocument, BookMetadata, ChapterNode
from cozone.core.ebook_hub import EbookHubService
from cozone.core.ebook_store import EbookStore, import_web_ebook_capsule
from cozone.gui.studio.ebook_widgets import AsyncCoverPool
from cozone.gui.studio.page_ebook import (
    EbookHubPage,
    audit_ebook_horizontal_sliders,
    install_ebook_slider_click_jump,
)
from cozone.gui.studio.theme import studio_theme

REPO_ROOT = Path(__file__).resolve().parents[1]
STORE_SRC = REPO_ROOT / "cozone" / "core" / "ebook_store.py"
PAGE_EBOOK_SRC = REPO_ROOT / "cozone" / "gui" / "studio" / "page_ebook.py"
HEX_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")


def _u(host: str, rel_path: str = "") -> str:
    """Build synthetic .invalid URL dynamically without literal URL strings."""
    scheme = "".join(("ht", "tps"))
    sep = "".join((":", "/", "/"))
    clean = rel_path.lstrip("/")
    base = f"{scheme}{sep}{host}"
    return f"{base}/{clean}" if clean else base


def _rel_luminance(color: QColor) -> float:
    def _ch(v: int) -> float:
        s = v / 255.0
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

    return 0.2126 * _ch(color.red()) + 0.7152 * _ch(color.green()) + 0.0722 * _ch(color.blue())


def _contrast_ratio(a: QColor, b: QColor) -> float:
    l1, l2 = _rel_luminance(a), _rel_luminance(b)
    return (max(l1, l2) + 0.05) / (min(l1, l2) + 0.05)


def _sample_widget_contrast(container: QWidget, child: QWidget, margin: int = 2) -> float:
    img: QImage = container.grab().toImage()
    tl = child.mapTo(container, QPoint(0, 0))
    x1 = max(0, min(img.width() - 1, tl.x() + margin))
    y1 = max(0, min(img.height() - 1, tl.y() + margin))
    x2 = max(x1 + 1, min(img.width(), tl.x() + max(8, child.width() - margin)))
    y2 = max(y1 + 1, min(img.height(), tl.y() + max(8, child.height() - margin)))
    counts: dict[int, int] = {}
    for yy in range(y1, y2):
        for xx in range(x1, x2):
            rgb = img.pixel(xx, yy) & 0x00FFFFFF
            counts[rgb] = counts.get(rgb, 0) + 1
    assert counts, "empty sample region"
    dom_rgb = max(counts.items(), key=lambda kv: kv[1])[0]
    bg = QColor((dom_rgb >> 16) & 0xFF, (dom_rgb >> 8) & 0xFF, dom_rgb & 0xFF)
    best_ratio = 1.0
    for rgb in counts:
        cand = QColor((rgb >> 16) & 0xFF, (rgb >> 8) & 0xFF, rgb & 0xFF)
        ratio = _contrast_ratio(cand, bg)
        if ratio > best_ratio:
            best_ratio = ratio
    return best_ratio


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    app = QApplication.instance() or QApplication([])
    for name in ("msyh.ttc", "msyhbd.ttc", "segoeui.ttf"):
        font_path = Path("C:/Windows/Fonts") / name
        if font_path.exists():
            QFontDatabase.addApplicationFont(str(font_path))
    return app


def _flush_qt(qapp: QApplication, rounds: int = 4) -> None:
    for _ in range(max(1, rounds)):
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        qapp.processEvents()


def _send_slider_click(slider: QSlider, ratio: float, qapp: QApplication) -> None:
    x = max(1.0, min(float(slider.width() - 1), float(slider.width()) * float(ratio)))
    y = float(max(1, slider.height() // 2))
    pt = QPointF(x, y)
    gpt = QPointF(slider.mapToGlobal(QPoint(int(round(x)), int(round(y)))))
    press = QMouseEvent(
        QEvent.Type.MouseButtonPress,
        pt,
        gpt,
        Qt.LeftButton,
        Qt.LeftButton,
        Qt.NoModifier,
    )
    release = QMouseEvent(
        QEvent.Type.MouseButtonRelease,
        pt,
        gpt,
        Qt.LeftButton,
        Qt.NoButton,
        Qt.NoModifier,
    )
    QApplication.sendEvent(slider, press)
    QApplication.sendEvent(slider, release)
    _flush_qt(qapp, 2)


def _send_slider_drag(slider: QSlider, start_ratio: float, end_ratio: float, qapp: QApplication) -> None:
    y = float(max(1, slider.height() // 2))
    x0 = max(1.0, min(float(slider.width() - 1), float(slider.width()) * float(start_ratio)))
    x1 = max(1.0, min(float(slider.width() - 1), float(slider.width()) * float(end_ratio)))
    p0 = QPointF(x0, y)
    p1 = QPointF(x1, y)
    gp0 = QPointF(slider.mapToGlobal(QPoint(int(round(x0)), int(round(y)))))
    gp1 = QPointF(slider.mapToGlobal(QPoint(int(round(x1)), int(round(y)))))
    QApplication.sendEvent(
        slider,
        QMouseEvent(QEvent.Type.MouseButtonPress, p0, gp0, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier),
    )
    QApplication.sendEvent(
        slider,
        QMouseEvent(QEvent.Type.MouseMove, p1, gp1, Qt.NoButton, Qt.LeftButton, Qt.NoModifier),
    )
    QApplication.sendEvent(
        slider,
        QMouseEvent(QEvent.Type.MouseButtonRelease, p1, gp1, Qt.LeftButton, Qt.NoButton, Qt.NoModifier),
    )
    _flush_qt(qapp, 2)


def _send_slider_wheel(slider: QSlider, delta_y: int, qapp: QApplication) -> None:
    pt = QPointF(float(max(1, slider.width() // 2)), float(max(1, slider.height() // 2)))
    gpt = QPointF(slider.mapToGlobal(QPoint(int(pt.x()), int(pt.y()))))
    ev = QWheelEvent(
        pt,
        gpt,
        QPoint(0, 0),
        QPoint(0, int(delta_y)),
        Qt.NoButton,
        Qt.NoModifier,
        Qt.ScrollPhase.NoScrollPhase,
        False,
    )
    QApplication.sendEvent(slider, ev)
    _flush_qt(qapp, 2)


def _make_sample_document(book_id: str, total_chapters: int = 100) -> BookDocument:
    meta = BookMetadata(
        title="山海行记测试本",
        authors=("测试作者",),
        book_id=book_id,
        format_hint="txt",
    )
    chapters = [
        ChapterNode(
            index=i,
            title=f"第 {i + 1} 章 远游纪事",
            content_text=f"第 {i + 1} 章正文内容。山色空蒙，溪声渐远，旅人沿青石道拾级而上。" * 6,
        )
        for i in range(total_chapters)
    ]
    return BookDocument(metadata=meta, chapters=chapters)


# ====================================================================== 1. Static Hygiene Gates


def test_e17_owned_files_static_hygiene() -> None:
    for path in (STORE_SRC, PAGE_EBOOK_SRC):
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"BOM found in {path}"
        assert b"\r\n" not in raw, f"CRLF found in {path}"
        src = raw.decode("utf-8")
        assert HEX_RE.findall(src) == [], f"Hardcoded hex literal found in {path}"

        tree = ast.parse(src)
        bare_passes: list[int] = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.ExceptHandler):
                continue
            is_pass_only = len(node.body) == 1 and isinstance(node.body[0], ast.Pass)
            if not is_pass_only:
                continue
            if node.type is None or (isinstance(node.type, ast.Name) and node.type.id == "Exception"):
                bare_passes.append(node.lineno)
        assert not bare_passes, f"Bare `except Exception: pass` in {path} at lines {bare_passes}"


def test_page_ebook_tooltips_within_20_chars() -> None:
    tree = ast.parse(PAGE_EBOOK_SRC.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "setToolTip":
            if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                visible = re.sub(r"\s+", "", node.args[0].value)
                assert len(visible) <= 20, f"Tooltip > 20 chars at L{node.lineno}: {node.args[0].value!r}"


# ====================================================================== 2. EbookStore COZONE-Web Importer


def test_import_web_ebook_capsule_full_lossless_schema_v3(tmp_path: Path) -> None:
    store = EbookStore(base_dir=tmp_path)
    try:
        cover_inner = _u("cdn.books.invalid", "covers/dune.jpg?w=320&token=secret_tok")
        proxied_cover = f"/api/proxy/image?u={quote(cover_inner, safe='')}"
        book_url = _u("source.books.invalid", "book/42?api_key=leak_me&id=42")

        payload: dict[str, Any] = {
            "schema_version": 3,
            "app": "COZONE-Web",
            "exported_at": "2026-06-01T10:00:00.000Z",
            "ebook_bookshelf": [
                {
                    "book_id": "src_alpha:book_001",
                    "title": "星海航程",
                    "author": "林风、苏晴",
                    "cover_url": proxied_cover,
                    "source_id": "src_alpha",
                    "source_name": "清风书源",
                    "book_url": book_url,
                    "kind": "legado",
                    "item_id": "book_001",
                    "format": "epub",
                    "category": "kehuan",
                    "description": "跨越星云的长篇科幻故事",
                    "total_chapters": 120,
                    "is_favorite": True,
                    "tags": ["科幻", "太空歌剧"],
                    "added_at": 1715000000000,       # ms -> 1715000000.0
                    "updated_at": 1715086400500,     # ms -> 1715086400.5
                },
                {
                    "book_id": "pub:book_002",
                    "title": "古道札记",
                    "author": "陈墨",
                    "source_id": "gutenberg",
                    "book_url": _u("pub.books.invalid", "etext/2"),
                    "kind": "public",
                    "added_at": 1714000123.5,        # already seconds (< 1e11)
                    "updated_at": 1714000999,        # already seconds (< 1e11)
                },
            ],
            "ebook_progress": {
                "src_alpha:book_001": {
                    "book_id": "src_alpha:book_001",
                    "chapter_index": 36,
                    "percent": 31.25,
                    "scroll_ratio": 0.42,
                    "total_chapters": 120,
                    "updated_at": 1715090000000,     # ms -> 1715090000.0
                },
                "pub:book_002": {
                    "chapter_index": 25,
                    "total_chapters": 100,
                    "scroll_ratio": 0.5,
                    "updated_at": 1715091000.25,     # sec preserved
                },
                "orphan:book_003": {
                    "title": "孤本进度",
                    "author": "陆青",
                    "source_id": "src_beta",
                    "chapter_index": 4,
                    "total_chapters": 20,
                    "scroll_ratio": 0.0,
                    "updated_at": 1715092000000,
                },
            },
            "ebook_bookmarks": {
                "src_alpha:book_001": [
                    {
                        "id": "bm_note_amber",
                        "chapter_index": 12,
                        "chapter_title": "第 13 章 星门开启",
                        "quote": "星光穿过观测窗洒在星图之上。",
                        "note": "此处埋下后续跃迁伏笔",
                        "color_key": "amber",        # MUST map amber -> sand
                        "created_at": 1715080000000,
                    },
                    {
                        "id": "bm_note_sage",
                        "chapter_index": 18,
                        "chapter_title": "第 19 章 轨道共振",
                        "quote": "重力井边缘传来低沉的谐振。",
                        "note": "物理细节很扎实",
                        "color_key": "sage",
                        "created_at": 1715081000000,
                    },
                    {
                        "id": "bm_plain_1",
                        "chapter_index": 36,
                        "chapter_title": "第 37 章 停泊港",
                        "quote": "飞船缓缓滑入第三号泊位。",
                        "note": "",                  # empty note -> bookmarks table
                        "color_key": "amber",
                        "created_at": 1715085000000,
                    },
                    {
                        "id": "bm_plain_ws",
                        "chapter_index": 37,
                        "chapter_title": "第 38 章 补给站",
                        "quote": "补给舱灯光彻夜长明。",
                        "note": "   ",               # whitespace-only -> bookmarks table
                        "created_at": 1715086000,    # seconds
                    },
                ],
                "pub:book_002": [
                    {
                        "id": "bm_note_slate",
                        "chapter_index": 3,
                        "chapter_title": "卷四",
                        "quote": "青山不改，绿水长流。",
                        "note": "经典名句",
                        "color_key": "slate",        # Web slate -> lavender
                        "created_at": 1715082000000,
                    },
                ],
            },
            "ebook_prefs": {
                "paperTheme": "paper",
                "fontSize": 22,
                "lineHeight": 1.9,
                "maxWidth": 820,
                "fontFamily": "kaiti",
                "readerMode": "slide",
                "pageSpread": "double",
                "auth_token": "MUST_BE_STRIPPED",
                "welfare_pin": "1234",
            },
        }

        res = store.import_web_ebook_capsule(payload)
        assert res["books"] == 2
        assert res["progress"] == 3
        assert res["bookmarks"] == 2
        assert res["annotations"] == 3
        assert res["prefs"] >= 7

        # 1. Verify books metadata & ms->sec timestamps & proxy unwrapping
        b1 = store.get_book("src_alpha:book_001")
        assert b1 is not None
        assert b1["title"] == "星海航程"
        assert b1["authors"] == ["林风", "苏晴"]
        assert b1["provider_id"] == "src_alpha"
        assert b1["source_name"] == "清风书源"
        assert b1["remote_id"] == "book_001"
        assert b1["format"] == "epub"
        assert b1["category"] == "kehuan"
        assert b1["total_chapters"] == 120
        assert b1["is_favorite"] is True
        assert b1["tags"] == ["科幻", "太空歌剧"]
        assert b1["added_at"] == pytest.approx(1715000000.0)
        assert b1["last_opened_at"] == pytest.approx(1715090000.0)
        assert b1["cover_url"] == _u("cdn.books.invalid", "covers/dune.jpg?w=320")
        assert "token=" not in b1["cover_url"]
        assert b1["source_url"] == _u("source.books.invalid", "book/42?id=42")
        assert "api_key=" not in b1["source_url"]

        b2 = store.get_book("pub:book_002")
        assert b2 is not None
        assert b2["added_at"] == pytest.approx(1714000123.5)

        b3 = store.get_book("orphan:book_003")
        assert b3 is not None
        assert b3["title"] == "孤本进度"
        assert b3["authors"] == ["陆青"]
        assert b3["total_chapters"] == 20

        # 2. Verify dict-shaped progress
        p1 = store.get_progress("src_alpha:book_001")
        assert p1 is not None
        assert p1["chapter_index"] == 36
        assert p1["progress_pct"] == pytest.approx(31.25)
        assert p1["scroll_ratio"] == pytest.approx(0.42)
        assert p1["updated_at"] == pytest.approx(1715090000.0)

        p2 = store.get_progress("pub:book_002")
        assert p2 is not None
        assert p2["chapter_index"] == 25
        assert p2["progress_pct"] == pytest.approx(25.5)
        assert p2["scroll_ratio"] == pytest.approx(0.5)
        assert p2["updated_at"] == pytest.approx(1715091000.25)

        p3 = store.get_progress("orphan:book_003")
        assert p3 is not None
        assert p3["chapter_index"] == 4
        assert p3["progress_pct"] == pytest.approx(20.0)
        assert p3["updated_at"] == pytest.approx(1715092000.0)

        # 3. Verify bookmarks vs annotations split & color mapping
        bms1 = store.list_bookmarks("src_alpha:book_001")
        assert [b["bookmark_id"] for b in bms1] == ["bm_plain_1", "bm_plain_ws"]
        assert bms1[0]["title"] == "第 37 章 停泊港"
        assert bms1[0]["excerpt"] == "飞船缓缓滑入第三号泊位。"
        assert bms1[0]["created_at"] == pytest.approx(1715085000.0)
        assert bms1[1]["created_at"] == pytest.approx(1715086000.0)

        anns1 = store.list_annotations("src_alpha:book_001")
        assert [a.annotation_id for a in anns1] == ["bm_note_amber", "bm_note_sage"]
        assert anns1[0].color_key == "sand"
        assert anns1[0].color_key in ANNOTATION_COLORS
        assert anns1[0].chapter_title == "第 13 章 星门开启"
        assert anns1[0].quote_text == "星光穿过观测窗洒在星图之上。"
        assert anns1[0].note_text == "此处埋下后续跃迁伏笔"
        assert anns1[0].created_at == pytest.approx(1715080000.0)
        assert anns1[1].color_key == "sage"

        anns2 = store.list_annotations("pub:book_002")
        assert len(anns2) == 1
        assert anns2[0].color_key == "lavender"
        assert store.list_bookmarks("pub:book_002") == []

        # 4. Verify ebook_prefs persisted to both Desktop & Web keys, excluding secrets
        assert store.get_pref("paper_theme") == "paper"
        assert store.get_pref("reader_font_px") == "22"
        assert store.get_pref("font_size") == "22"
        assert store.get_pref("line_height") == "1.9"
        assert store.get_pref("max_width") == "820"
        assert store.get_pref("font_family") == "kaiti"
        assert store.get_pref("reader_font_label") == "楷体"
        assert store.get_pref("reader_mode") == "slide"
        assert store.get_pref("reader_turn_style") == "slide"
        assert store.get_pref("page_spread") == "double"
        assert store.get_pref("auth_token") == ""
        assert store.get_pref("welfare_pin") == ""

        # 5. Idempotency: re-importing identical capsule creates zero duplicate rows
        store.import_web_ebook_capsule(payload)
        assert len(store.list_books()) == 3
        assert len(store.list_bookmarks("src_alpha:book_001")) == 2
        assert len(store.list_annotations("src_alpha:book_001")) == 2
    finally:
        store.close()


def test_import_web_ebook_capsule_preserves_local_chapters_and_fresher_progress(tmp_path: Path) -> None:
    store = EbookStore(base_dir=tmp_path)
    try:
        local_file = tmp_path / "cached_book.epub"
        local_file.write_bytes(b"EPUB-STUB")
        meta = BookMetadata(title="本地离线藏书", authors=("原作者",), book_id="local_001")
        store.upsert_book(
            meta,
            source_type="local",
            format_name="epub",
            file_path=str(local_file),
            total_chapters=50,
            status="offline",
            is_favorite=True,
        )
        store.save_chapters(
            "local_001",
            [ChapterNode(index=0, title="第一章", content_text="已离线缓存的完整章节正文。")],
        )
        # Seed fresher desktop progress at timestamp 2_000_000_000
        with store._connect() as conn:
            conn.execute(
                "INSERT INTO reading_progress (book_id, chapter_index, progress_pct, updated_at) "
                "VALUES ('local_001', 40, 80.0, 2000000000.0)"
            )

        res = import_web_ebook_capsule(
            {
                "schema_version": 3,
                "ebook_bookshelf": [
                    {
                        "book_id": "local_001",
                        "title": "本地离线藏书",
                        "total_chapters": 50,
                        "status": "ready",
                        "added_at": 1700000000000,
                    }
                ],
                "ebook_progress": {
                    "local_001": {
                        "chapter_index": 5,
                        "percent": 10.0,
                        "updated_at": 1700000000000,  # older than desktop's 2_000_000_000
                    }
                },
            },
            store=store,
        )
        assert res["books"] == 1
        assert res["progress"] == 0

        book = store.get_book("local_001")
        assert book is not None
        assert book["file_path"] == str(local_file)
        assert book["status"] == "offline"
        assert book["is_favorite"] is True
        ch0 = store.get_chapter("local_001", 0)
        assert ch0 is not None and "已离线缓存" in ch0.content_text

        prog = store.get_progress("local_001")
        assert prog is not None
        assert prog["chapter_index"] == 40
        assert prog["progress_pct"] == pytest.approx(80.0)
    finally:
        store.close()


def test_import_web_ebook_capsule_cross_book_id_and_note_upgrade(tmp_path: Path) -> None:
    store = EbookStore(base_dir=tmp_path)
    try:
        store.import_web_ebook_capsule(
            {
                "schema_version": 3,
                "ebook_bookmarks": {
                    "book_a": [
                        {"id": "shared_1", "chapter_index": 1, "chapter_title": "A1", "quote": "QA", "note": ""},
                    ],
                    "book_b": [
                        {"id": "shared_1", "chapter_index": 2, "chapter_title": "B2", "quote": "QB", "note": ""},
                    ],
                },
            }
        )
        bms_a = store.list_bookmarks("book_a")
        bms_b = store.list_bookmarks("book_b")
        assert len(bms_a) == 1 and bms_a[0]["excerpt"] == "QA"
        assert len(bms_b) == 1 and bms_b[0]["excerpt"] == "QB"

        # Single-book bookmark upgraded to noted annotation keeps zero duplicate in bookmarks table
        store.import_web_ebook_capsule(
            {
                "schema_version": 3,
                "ebook_bookmarks": {
                    "book_c": [
                        {"id": "bm_upgrade", "chapter_index": 0, "chapter_title": "C1", "quote": "QC", "note": ""},
                    ]
                },
            }
        )
        assert len(store.list_bookmarks("book_c")) == 1
        assert len(store.list_annotations("book_c")) == 0

        store.import_web_ebook_capsule(
            {
                "schema_version": 3,
                "ebook_bookmarks": {
                    "book_c": [
                        {
                            "id": "bm_upgrade",
                            "chapter_index": 0,
                            "chapter_title": "C1",
                            "quote": "QC",
                            "note": "新增批注",
                            "color_key": "amber",
                        },
                    ]
                },
            }
        )
        assert len(store.list_bookmarks("book_c")) == 0
        anns_c = store.list_annotations("book_c")
        assert len(anns_c) == 1
        assert anns_c[0].note_text == "新增批注"
        assert anns_c[0].color_key == "sand"
    finally:
        store.close()


def test_import_web_ebook_capsule_security_and_transactional_rollback(tmp_path: Path) -> None:
    store = EbookStore(base_dir=tmp_path)
    try:
        # Reject prototype pollution & unsupported schema version
        with pytest.raises(ValueError, match="Prototype pollution"):
            store.import_web_ebook_capsule({"schema_version": 3, "ebook_prefs": {"__proto__": {"polluted": 1}}})
        with pytest.raises(ValueError, match="schema_version"):
            store.import_web_ebook_capsule({"schema_version": 99, "ebook_bookshelf": []})
        with pytest.raises(ValueError, match="mapping"):
            store.import_web_ebook_capsule(["not", "a", "dict"])  # type: ignore[arg-type]

        # Welfare/vhub records are skipped cleanly
        res_w = store.import_web_ebook_capsule(
            {
                "schema_version": 3,
                "ebook_bookshelf": [
                    {"book_id": "welfare:secret", "title": "SkipMe", "kind": "welfare"},
                    {"book_id": "vhub:secret", "title": "SkipMe2", "source_id": "vhub"},
                ],
                "ebook_progress": {"welfare:secret": {"chapter_index": 1, "updated_at": 1715000000000}},
                "ebook_bookmarks": {"vhub:secret": [{"id": "w1", "quote": "x", "note": "y"}]},
            }
        )
        assert res_w["total"] == 0
        assert store.list_books() == []

        # Inject a mid-transaction SQLite failure trigger on reader_prefs -> ENTIRE import rolls back!
        with store._connect() as conn:
            conn.execute(
                "CREATE TRIGGER fail_pref_insert BEFORE INSERT ON reader_prefs "
                "BEGIN SELECT RAISE(ABORT, 'simulated_tx_abort'); END"
            )

        with pytest.raises(sqlite3.IntegrityError, match="simulated_tx_abort"):
            store.import_web_ebook_capsule(
                {
                    "schema_version": 3,
                    "ebook_bookshelf": [
                        {"book_id": "tx_book_1", "title": "事务回滚测试", "added_at": 1715000000000}
                    ],
                    "ebook_progress": {
                        "tx_book_1": {"chapter_index": 10, "percent": 50.0, "updated_at": 1715000000000}
                    },
                    "ebook_bookmarks": {
                        "tx_book_1": [
                            {"id": "tx_bm_1", "chapter_index": 1, "quote": "Q1", "note": ""},
                            {"id": "tx_an_1", "chapter_index": 2, "quote": "Q2", "note": "N2", "color_key": "amber"},
                        ]
                    },
                    "ebook_prefs": {"paperTheme": "paper", "fontSize": 20},
                }
            )

        # Verify zero partial writes leaked into any table
        assert store.get_book("tx_book_1") is None
        assert store.get_progress("tx_book_1") is None
        assert store.list_bookmarks("tx_book_1") == []
        assert store.list_annotations("tx_book_1") == []
        assert store.get_pref("paper_theme") == ""
    finally:
        store.close()


# ====================================================================== 3. Ebook Click-to-Jump Sliders & WCAG


def test_ebook_hub_page_sliders_click_to_jump_and_wheel_fine_step(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    store = EbookStore(base_dir=tmp_path)
    hub = EbookHubService(app_dir_fn=lambda: tmp_path)
    cover_pool = AsyncCoverPool()
    page = EbookHubPage(store=store, hub=hub, cover_pool=cover_pool)
    try:
        page.resize(1260, 830)
        page.show()
        _flush_qt(qapp, 4)

        # Every horizontal QSlider inside EbookHubPage is audited & upgraded
        sliders = page.audit_horizontal_sliders()
        assert page.reflow_view.progress_slider in sliders
        assert page.pdf_view.page_slider in sliders
        for sl in sliders:
            assert sl.property("_ebook_click_jump_installed") is True
            assert len(re.sub(r"\s+", "", sl.toolTip())) <= 20

        # 1. Reflow reader progress slider: 70% click jumps straight to ~70% chapter + wheel fine-step
        doc = _make_sample_document("slider_book_01", total_chapters=100)
        page.reader_stack.setCurrentWidget(page.reflow_view)
        page.switch_section("ebook_reader")
        page.reflow_view.open_document(doc, book_id="slider_book_01", store=store, initial_chapter=0)
        _flush_qt(qapp, 6)

        ps = page.reflow_view.progress_slider
        assert ps.minimum() == 0 and ps.maximum() == 99
        assert ps.width() >= 100
        assert ps.value() == 0

        _send_slider_click(ps, 0.70, qapp)
        assert abs(ps.value() - 70) <= 5, f"Expected ~70 on 70% click, got {ps.value()}"
        assert page.reflow_view.current_chapter_index == ps.value()

        # Wheel fine-step up (+1) & down (-1)
        before_wheel = ps.value()
        _send_slider_wheel(ps, 120, qapp)
        assert ps.value() == before_wheel + 1
        assert page.reflow_view.current_chapter_index == before_wheel + 1

        _send_slider_wheel(ps, -120, qapp)
        assert ps.value() == before_wheel
        assert page.reflow_view.current_chapter_index == before_wheel

        # Smooth drag from 70% -> 25%
        _send_slider_drag(ps, 0.70, 0.25, qapp)
        assert abs(ps.value() - 25) <= 6, f"Expected ~25 after drag, got {ps.value()}"
        assert page.reflow_view.current_chapter_index == ps.value()

        # 2. PDF reader page slider: 70% click jumps straight to ~70% + wheel fine-step
        page.reader_stack.setCurrentWidget(page.pdf_view)
        _flush_qt(qapp, 4)
        pdf_sl = page.pdf_view.page_slider
        pdf_sl.setRange(0, 99)
        pdf_sl.setValue(0)
        assert pdf_sl.width() >= 100

        _send_slider_click(pdf_sl, 0.70, qapp)
        assert abs(pdf_sl.value() - 70) <= 5, f"Expected ~70 on PDF slider 70% click, got {pdf_sl.value()}"

        pdf_before = pdf_sl.value()
        _send_slider_wheel(pdf_sl, 120, qapp)
        assert pdf_sl.value() == pdf_before + 1
        _send_slider_wheel(pdf_sl, -120, qapp)
        assert pdf_sl.value() == pdf_before

        # 3. Dynamic typography/layout horizontal sliders (font size, line height, margin)
        extra_host = QWidget(page)
        extra_host.resize(400, 120)
        font_sl = QSlider(Qt.Horizontal, extra_host)
        font_sl.setRange(12, 30)
        font_sl.setSingleStep(1)
        font_sl.setValue(12)
        font_sl.setGeometry(10, 10, 240, 24)

        lh_sl = QSlider(Qt.Horizontal, extra_host)
        lh_sl.setRange(120, 280)
        lh_sl.setSingleStep(5)
        lh_sl.setValue(120)
        lh_sl.setGeometry(10, 44, 240, 24)

        margin_sl = QSlider(Qt.Horizontal, extra_host)
        margin_sl.setRange(0, 100)
        margin_sl.setSingleStep(2)
        margin_sl.setValue(0)
        margin_sl.setGeometry(10, 78, 240, 24)
        extra_host.show()
        _flush_qt(qapp, 2)

        audited = audit_ebook_horizontal_sliders(extra_host)
        assert set(audited) == {font_sl, lh_sl, margin_sl}
        # Re-installing is idempotent
        assert install_ebook_slider_click_jump(font_sl) is False

        _send_slider_click(font_sl, 0.70, qapp)
        # 12 + 0.70 * 18 = 24.6 -> ~25
        assert abs(font_sl.value() - 25) <= 2
        prev_font = font_sl.value()
        _send_slider_wheel(font_sl, 120, qapp)
        assert font_sl.value() == prev_font + 1

        _send_slider_click(lh_sl, 0.70, qapp)
        # 120 + 0.70 * 160 = 232
        assert abs(lh_sl.value() - 232) <= 10
        prev_lh = lh_sl.value()
        _send_slider_wheel(lh_sl, 120, qapp)
        assert lh_sl.value() == prev_lh + 5

        _send_slider_click(margin_sl, 0.70, qapp)
        assert abs(margin_sl.value() - 70) <= 5
        prev_m = margin_sl.value()
        _send_slider_wheel(margin_sl, -120, qapp)
        assert margin_sl.value() == prev_m - 2

        # Inverted horizontal slider respects upsideDown on click-to-jump
        inv_sl = QSlider(Qt.Horizontal, extra_host)
        inv_sl.setRange(0, 100)
        inv_sl.setValue(0)
        inv_sl.setInvertedAppearance(True)
        inv_sl.setGeometry(10, 10, 240, 24)
        assert install_ebook_slider_click_jump(inv_sl) is True
        _send_slider_click(inv_sl, 0.70, qapp)
        assert abs(inv_sl.value() - 30) <= 5
    finally:
        page.shutdown()
        page.close()
        cover_pool.shutdown()
        store.close()
        _flush_qt(qapp, 4)


def test_web_prefs_restore_into_reflow_view_and_wcag_contrast(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    store = EbookStore(base_dir=tmp_path)
    hub = EbookHubService(app_dir_fn=lambda: tmp_path)
    cover_pool = AsyncCoverPool()
    prev_theme = studio_theme.name
    page = EbookHubPage(store=store, hub=hub, cover_pool=cover_pool)
    try:
        store.import_web_ebook_capsule(
            {
                "schema_version": 3,
                "ebook_prefs": {
                    "paperTheme": "slate",
                    "fontSize": 20,
                    "fontFamily": "kaiti",
                    "readerMode": "slide",
                },
            }
        )
        doc = _make_sample_document("pref_restore_book", total_chapters=12)
        page.resize(1260, 830)
        page.show()
        page.reader_stack.setCurrentWidget(page.reflow_view)
        page.switch_section("ebook_reader")
        page.reflow_view.open_document(doc, book_id="pref_restore_book", store=store, initial_chapter=0)
        _flush_qt(qapp, 5)

        assert page.reflow_view._paper_theme == "midnight"
        assert page.reflow_view._font_px == 20
        assert page.reflow_view._font_label == "楷体"
        assert page.reflow_view._page_turn_style == "slide"

        # Check >= 4.5:1 WCAG AA contrast in obsidian & alabaster on sources header & table
        page.switch_section("ebook_sources")
        for theme_name in ("obsidian", "alabaster"):
            studio_theme.apply(theme_name, app=qapp, accent="cobalt", reduced_motion=True, motion_feel="reduced")
            _flush_qt(qapp, 5)
            ratio_hdr = _sample_widget_contrast(page, page.sources_header_card)
            ratio_btn = _sample_widget_contrast(page.sources_header_card, page.btn_probe_sources)
            assert ratio_hdr >= 4.5, f"Sources header contrast below 4.5:1 in {theme_name}: {ratio_hdr:.2f}"
            assert ratio_btn >= 4.5, f"Sources button contrast below 4.5:1 in {theme_name}: {ratio_btn:.2f}"
    finally:
        studio_theme.apply(prev_theme, app=qapp, accent="cobalt", reduced_motion=True, motion_feel="reduced")
        page.shutdown()
        page.close()
        cover_pool.shutdown()
        store.close()
        _flush_qt(qapp, 4)
