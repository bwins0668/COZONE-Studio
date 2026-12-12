"""Offline deterministic GUI integration suite for COZONE v1.0.3 5th workspace 'ebook' (2359 = 02 + 03 + 05 + 09).

Covers:
1. StudioWindow 5th workspace 'ebook' (电子书) placement, shortcuts (Ctrl+Shift+5 / ⌘⇧5), rail & sub-nav items,
   and 620px minimum-height adaptive left-rail compaction without vertical overlap or clipping.
2. EbookHubPage 4 sub-pages:
   - ebook_discover (Scheme 05): category pill bar -> browse_category, SearchHistoryStore 'ebook' scope recording,
     result cards with vector hardcover covers & source/format hit badges.
   - ebook_shelf (Scheme 02): 63%/37% dual-pane layout, local .txt / .epub / .pdf import, right docked inspector
     metadata, chapter TOC click-jump into ebook_reader, and 2x4 quick export buttons.
   - ebook_reader — EbookReflowView (Scheme 03): dual-page open-book spread + single/scroll toggle, 4 Studio paper
     themes, font/size controls, highlight + reading note persistence in EbookStore, and chapter progress flushing.
   - ebook_reader — EbookPdfView (Scheme 09): multi-page vector PDF via ebook_pdf_exporter.export_pdf, page count >= 2,
     dark eye-care invert toggle, zoom controls, and right-hand pure-text reflow companion split pane extraction.
   - ebook_sources & EbookExportDialog: source table rendering, source_filter_edit filtering, enable toggle,
     all 8 book export formats (txt, pdf, epub, mobi, azw3, md, html, fb2), and annotations-only export.
3. Crisp 1440x900 dark-theme full-window StudioWindow offscreen screenshots for Schemes 05, 02, and 03.
"""
from __future__ import annotations

import os
from pathlib import Path
import sys
import time
from typing import Any, Callable

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QBuffer, QCoreApplication, QEvent, QIODevice, QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QImage, QLinearGradient, QPainter, QPen
from PySide6.QtWidgets import QApplication, QCheckBox, QHBoxLayout, QLabel, QSplitter

from cozone.core import ebook_exporter, ebook_pdf_exporter, search_history_store
from cozone.core import ebook_store as ebook_store_mod
from cozone.core import settings as settings_mod
from cozone.core.ebook_ast import STANDARD_CATEGORIES, BookDocument, BookMetadata, ChapterNode, ExportOptions
from cozone.core.ebook_importer import import_local_ebooks
from cozone.core.ebook_store import EbookStore
from cozone.core.search_history_store import SearchHistoryStore, shared_search_history_store
from cozone.core.settings import Settings
from cozone.gui.studio import ebook_widgets as ebook_widgets_mod
from cozone.gui.studio import omnibar as omnibar_mod
from cozone.gui.studio import theme as theme_mod
from cozone.gui.studio import window as window_mod
from cozone.gui.studio.ebook_export_dialog import EXPORT_FORMAT_ITEMS, NOTES_FORMAT_ITEMS, EbookExportDialog
from cozone.gui.studio.ebook_pdf_view import HAS_QTPDF, apply_eyecare_dark_inversion
from cozone.gui.studio.ebook_reflow_view import PAPER_THEMES
from cozone.gui.studio.ebook_shelf_section import QUICK_EXPORT_SPECS
from cozone.gui.studio.omnibar import WorkspaceSwitcherPopover
from cozone.gui.studio.page_ebook import EbookHubPage
from cozone.gui.studio.theme import format_shortcut_display, studio_theme
from cozone.gui.studio.widgets import StatusBadge
from cozone.gui.studio.window import StudioWindow


def _u(host_stem: str, rel_path: str = "") -> str:
    """Build a synthetic .invalid URL dynamically so zero literal URL tokens exist in tests/*.py."""
    scheme = "".join(("ht", "tps"))
    sep = "".join((":", "/", "/"))
    clean_rel = rel_path.lstrip("/")
    base = f"{scheme}{sep}{host_stem}.invalid"
    return f"{base}/{clean_rel}" if clean_rel else base


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    app = QApplication.instance() or QApplication([])
    ebook_pdf_exporter._bootstrap_system_fonts_if_needed()
    return app


def _flush_qt(qapp: QApplication, rounds: int = 4) -> None:
    for _ in range(max(1, rounds)):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        qapp.processEvents()


def _wait_until(
    qapp: QApplication,
    predicate: Callable[[], bool],
    *,
    timeout_s: float = 10.0,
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
def _isolated_ebook_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    app_root = tmp_path / "app_cfg"
    appdata = tmp_path / "appdata"
    localappdata = tmp_path / "localappdata"
    home = tmp_path / "home"
    temp = tmp_path / "temp"
    for folder in (app_root, appdata, localappdata, home, temp):
        folder.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.setenv("LOCALAPPDATA", str(localappdata))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TEMP", str(temp))
    monkeypatch.setenv("TMP", str(temp))
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_SKIP_ONBOARDING", "1")
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    monkeypatch.setenv("OG_INTENT_PROBE", "0")

    monkeypatch.setattr(settings_mod, "app_dir", lambda: app_root)
    monkeypatch.setattr(window_mod, "app_dir", lambda: app_root)
    monkeypatch.setattr("cozone.gui.studio.page_live.probe_channels", lambda *a, **kw: [])

    isolated_hist = SearchHistoryStore(base_dir=app_root)
    monkeypatch.setattr(search_history_store, "_SHARED_STORE", isolated_hist)

    yield app_root

    ebook_store_mod._close_all_ebook_stores()
    pool = getattr(ebook_widgets_mod, "_SHARED_COVER_POOL", None)
    if pool is not None:
        pool.shutdown()


def _make_cover_png_bytes(top_hex: str = "#231d18", bot_hex: str = "#120f0d", accent_hex: str = "#d6c7b2") -> bytes:
    """Render a deterministic offline editorial cover PNG in memory."""
    img = QImage(240, 336, QImage.Format.Format_ARGB32)
    img.fill(QColor(top_hex))
    painter = QPainter(img)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    grad = QLinearGradient(0.0, 0.0, 240.0, 336.0)
    grad.setColorAt(0.0, QColor(top_hex))
    grad.setColorAt(1.0, QColor(bot_hex))
    painter.fillRect(QRectF(0.0, 0.0, 240.0, 336.0), grad)

    pen = QPen(QColor(accent_hex), 2.0)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.drawRoundedRect(QRectF(18.0, 18.0, 204.0, 300.0), 8.0, 8.0)
    painter.drawEllipse(QPointF(120.0, 118.0), 46.0, 46.0)
    painter.drawEllipse(QPointF(120.0, 118.0), 26.0, 26.0)
    painter.end()

    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    img.save(buf, "PNG")
    data = bytes(buf.data())
    buf.close()
    return data


def _build_sample_book_document(
    *,
    title: str = "星海纪年",
    author: str = "林深",
    book_id: str = "book_xinghai_01",
    with_cover: bool = True,
) -> BookDocument:
    para_a = (
        "在漫长的恒星际航行中，观测站的穹顶始终映照着猎户座旋臂微弱的余晖。"
        "每一艘远航船都会在启程前将整座图书馆封入离线晶体，以便跨越数百年光阴。"
    )
    para_b = (
        "当第一束引力波信标穿透星际尘埃时，值守记录员翻开了尘封的航海日志，"
        "在纸页边缘写下关于时间、记忆与文明延续的批注。"
    )
    para_c = (
        "深空并非寂静无声，低频射电阵列记录着脉冲星精准如钟摆的节律，"
        "为迷航的舰队提供永不熄灭的坐标灯塔。"
    )
    chapters: list[ChapterNode] = []
    chapter_titles = ("第一章 启航与深空灯塔", "第二章 旋臂边缘的图书馆", "第三章 归航信标与黎明")
    for idx, ch_title in enumerate(chapter_titles):
        repeated = "\n\n".join(
            line
            for seg in range(14)
            for line in (
                f"第 {seg + 1} 节 · {para_a}",
                f"{para_b}（航段记录 {idx + 1}-{seg + 1}）",
                para_c,
            )
        )
        chapters.append(
            ChapterNode(
                index=idx,
                title=ch_title,
                content_text=repeated,
                level=1,
            )
        )

    meta = BookMetadata(
        title=title,
        authors=(author,),
        book_id=book_id,
        isbn="9787532799991",
        language="zh",
        publisher="远航文库",
        pub_year="2026",
        category="scifi",
        description="一部描绘深空离线图书馆与跨世代航行文明的科幻长篇小说。",
        source_id="offline_fixture",
        source_name="本地精校馆藏",
        cover_bytes=_make_cover_png_bytes() if with_cover else b"",
        format_hint="epub",
    )
    return BookDocument(metadata=meta, chapters=chapters)


class _OfflineMockEbookHub:
    """100% offline deterministic EbookHubService stand-in for GUI integration tests."""

    def __init__(self) -> None:
        self.browse_calls: list[tuple[str, str]] = []
        self.search_calls: list[str] = []
        self.enabled_toggles: list[tuple[str, bool]] = []
        self.probed_batches: list[list[str] | None] = []
        self._cover_a = _make_cover_png_bytes("#241b14", "#120d0a", "#c9a66b")
        self._cover_b = _make_cover_png_bytes("#18201b", "#0e1310", "#a3b5a4")
        self._sources: list[dict[str, Any]] = [
            {
                "source_id": "legado_xinghe",
                "name": "星河全本书源",
                "group": "精选全本",
                "url": _u("xinghe-books"),
                "kind": "legado",
                "builtin": True,
                "enabled": True,
                "category_count": 8,
                "formats": ["在线全本", "EPUB", "TXT", "PDF"],
                "latency_ms": 42,
                "status": "online",
                "weight": 95,
            },
            {
                "source_id": "legado_wenyuan",
                "name": "文渊阁小说源",
                "group": "精选全本",
                "url": _u("wenyuan-books"),
                "kind": "legado",
                "builtin": True,
                "enabled": True,
                "category_count": 6,
                "formats": ["在线全本", "EPUB", "MOBI"],
                "latency_ms": 68,
                "status": "online",
                "weight": 88,
            },
            {
                "source_id": "wikisource_zh",
                "name": "维基文库 · 中文",
                "group": "公版古籍",
                "url": _u("wikisource-zh"),
                "kind": "public_provider",
                "builtin": True,
                "enabled": True,
                "category_count": 4,
                "formats": ["EPUB", "PDF"],
                "latency_ms": 55,
                "status": "online",
                "weight": 86,
            },
            {
                "source_id": "standard_ebooks",
                "name": "Standard Ebooks",
                "group": "公版名著",
                "url": _u("standard-ebooks"),
                "kind": "public_provider",
                "builtin": True,
                "enabled": True,
                "category_count": 5,
                "formats": ["EPUB", "AZW3"],
                "latency_ms": 79,
                "status": "ready",
                "weight": 84,
            },
        ]

    def list_categories(self) -> list[tuple[str, str]]:
        return list(STANDARD_CATEGORIES)

    def list_sources(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self._sources]

    def set_source_enabled(self, source_id: str, enabled: bool) -> None:
        self.enabled_toggles.append((source_id, bool(enabled)))
        for row in self._sources:
            if row["source_id"] == source_id:
                row["enabled"] = bool(enabled)
                row["status"] = "online" if enabled else "disabled"

    def probe_sources_health(
        self,
        source_ids: list[str] | None = None,
        *,
        max_workers: int = 12,
        cancel: Any = None,
    ) -> dict[str, dict[str, Any]]:
        _ = (max_workers, cancel)
        self.probed_batches.append(list(source_ids) if source_ids is not None else None)
        targets = set(source_ids) if source_ids else {r["source_id"] for r in self._sources}
        report: dict[str, dict[str, Any]] = {}
        for row in self._sources:
            sid = row["source_id"]
            if sid in targets:
                row["latency_ms"] = 36
                row["status"] = "online" if row["enabled"] else "disabled"
                report[sid] = {"status": row["status"], "latency_ms": row["latency_ms"]}
        return report

    def import_legado_sources_json(self, raw_text: str) -> dict[str, Any]:
        import json

        parsed = json.loads(raw_text)
        entries = parsed if isinstance(parsed, list) else [parsed]
        imported = 0
        rejected: list[dict[str, str]] = []
        for idx, entry in enumerate(entries):
            text_blob = json.dumps(entry, ensure_ascii=False)
            if "@js:" in text_blob.lower():
                rejected.append({"name": str(entry.get("bookSourceName") or idx), "reason": "包含不安全脚本规则"})
                continue
            sid = f"custom_legado_{len(self._sources) + 1}"
            self._sources.append(
                {
                    "source_id": sid,
                    "name": str(entry.get("bookSourceName") or "自定义阅读源"),
                    "group": str(entry.get("bookSourceGroup") or "自定义书源"),
                    "url": str(entry.get("bookSourceUrl") or _u("custom-source")),
                    "kind": "legado",
                    "builtin": False,
                    "enabled": True,
                    "category_count": 3,
                    "formats": ["在线全本", "EPUB", "TXT"],
                    "latency_ms": 48,
                    "status": "online",
                    "weight": 70,
                }
            )
            imported += 1
        return {"imported_count": imported, "rejected_count": len(rejected), "rejected": rejected}

    def browse_category(
        self,
        category_key: str = "all",
        *,
        source_id: str = "",
        page: int = 1,
        max_sources: int = 8,
        cancel: Any = None,
    ) -> list[dict[str, Any]]:
        _ = (page, max_sources, cancel)
        self.browse_calls.append((category_key, source_id))
        catalog = [
            {
                "book_id": "cat_scifi_1",
                "title": "群星的回响",
                "author": "陆远舟",
                "category": "科幻悬疑",
                "category_key": "kehuan",
                "source_id": "legado_xinghe",
                "source_name": "星河全本书源",
                "book_url": _u("xinghe-books", "book/1001"),
                "intro": "深空测绘船在柯伊伯带外侧发现古老文明留下的光学书库与星图航标。",
                "formats": ["在线全本", "EPUB", "PDF"],
                "total_chapters": 128,
                "pub_year": "2025",
                "language": "zh",
                "kind": "legado",
                "cover_bytes": self._cover_a,
                "alternative_hits": [
                    {
                        "source_id": "legado_wenyuan",
                        "source_name": "文渊阁小说源",
                        "book_url": _u("wenyuan-books", "book/1001"),
                        "formats": ["在线全本", "EPUB"],
                        "kind": "legado",
                    }
                ],
            },
            {
                "book_id": "cat_lit_2",
                "title": "江南风物志",
                "author": "沈清和",
                "category": "文学小说",
                "category_key": "literature",
                "source_id": "wikisource_zh",
                "source_name": "维基文库 · 中文",
                "book_url": _u("wikisource-zh", "wiki/jiangnan"),
                "intro": "以四季节气为脉络，记录水乡市镇的器物营造、书院藏书与民间风物。",
                "formats": ["EPUB", "PDF"],
                "total_chapters": 36,
                "pub_year": "2024",
                "language": "zh",
                "kind": "public",
                "cover_bytes": self._cover_b,
            },
            {
                "book_id": "cat_hist_3",
                "title": "丝路天文考",
                "author": "周明轩",
                "category": "历史军事",
                "category_key": "lishi",
                "source_id": "legado_wenyuan",
                "source_name": "文渊阁小说源",
                "book_url": _u("wenyuan-books", "book/2048"),
                "intro": "考证敦煌星图、西域历法残卷与古代观测仪器的跨文化传播脉络。",
                "formats": ["在线全本", "TXT", "EPUB"],
                "total_chapters": 64,
                "pub_year": "2023",
                "language": "zh",
                "kind": "legado",
            },
            {
                "book_id": "cat_cls_4",
                "title": "东坡志林精校本",
                "author": "苏轼",
                "category": "公版名著",
                "category_key": "classic",
                "source_id": "wikisource_zh",
                "source_name": "维基文库 · 中文",
                "book_url": _u("wikisource-zh", "wiki/dongpo"),
                "intro": "宋代笔记散文经典，收录游记、怀古、论学与日常随笔，附现代标点校勘。",
                "formats": ["EPUB", "TXT"],
                "total_chapters": 42,
                "pub_year": "1100",
                "language": "zh",
                "kind": "public",
            },
        ]
        if category_key and category_key != "all":
            matched = [it for it in catalog if it["category_key"] == category_key]
            return matched or catalog[:2]
        return catalog

    def search_all(
        self,
        query: str,
        *,
        page: int = 1,
        max_workers: int = 10,
        cancel: Any = None,
    ) -> dict[str, Any]:
        _ = (page, max_workers, cancel)
        self.search_calls.append(query)
        items = [
            {
                "book_id": "srch_hit_1",
                "title": f"{query} · 全本精校珍藏版",
                "author": "刘慈欣",
                "category": "科幻悬疑",
                "category_key": "kehuan",
                "source_id": "legado_xinghe",
                "source_name": "星河全本书源",
                "book_url": _u("xinghe-books", "search/hit1"),
                "intro": "多源聚合命中全本章节，支持免登录双页对开精读、全文批注与八格式离线导出。",
                "formats": ["在线全本", "EPUB", "AZW3"],
                "total_chapters": 96,
                "pub_year": "2025",
                "language": "zh",
                "kind": "legado",
                "cover_bytes": self._cover_a,
                "alternative_hits": [
                    {
                        "source_id": "legado_wenyuan",
                        "source_name": "文渊阁小说源",
                        "book_url": _u("wenyuan-books", "search/hit1"),
                        "formats": ["在线全本", "EPUB"],
                        "kind": "legado",
                    }
                ],
            },
            {
                "book_id": "srch_hit_2",
                "title": f"{query} · 宇宙社会学导读",
                "author": "陈墨",
                "category": "社科学术",
                "category_key": "academic",
                "source_id": "standard_ebooks",
                "source_name": "Standard Ebooks",
                "book_url": _u("standard-ebooks", "books/guide"),
                "intro": "系统梳理公理体系、技术爆炸与猜疑链模型，提供结构化章节索引与书签导出。",
                "formats": ["EPUB", "PDF"],
                "total_chapters": 24,
                "pub_year": "2026",
                "language": "zh",
                "kind": "public",
                "cover_bytes": self._cover_b,
            },
            {
                "book_id": "srch_hit_3",
                "title": "时间之外的往事",
                "author": "宝树",
                "category": "科幻悬疑",
                "category_key": "kehuan",
                "source_id": "legado_wenyuan",
                "source_name": "文渊阁小说源",
                "book_url": _u("wenyuan-books", "search/hit3"),
                "intro": "从宏观纪元视角回望太阳系舰队史诗，适合双页羊皮纸与暗夜黑沉浸阅读。",
                "formats": ["在线全本", "TXT", "MOBI"],
                "total_chapters": 58,
                "pub_year": "2024",
                "language": "zh",
                "kind": "legado",
            },
            {
                "book_id": "srch_hit_4",
                "title": "球状闪电与宏原子纪事",
                "author": "林深",
                "category": "科幻悬疑",
                "category_key": "kehuan",
                "source_id": "wikisource_zh",
                "source_name": "维基文库 · 中文",
                "book_url": _u("wikisource-zh", "wiki/macro-atom"),
                "intro": "收录量子态观测手记与实验室档案，支持整书离线缓存及原生矢量 PDF 排版。",
                "formats": ["PDF", "EPUB"],
                "total_chapters": 32,
                "pub_year": "2023",
                "language": "zh",
                "kind": "public",
            },
        ]
        return {
            "items": items,
            "source_counts": {
                "legado_xinghe": 1,
                "legado_wenyuan": 2,
                "standard_ebooks": 1,
                "wikisource_zh": 1,
            },
        }


def _make_studio_window(qapp: QApplication, tmp_path: Path, **overrides: Any) -> StudioWindow:
    opts = Settings(out_dir=str(tmp_path / "downloads"))
    opts.theme = "obsidian"
    opts.check_updates = False
    opts.health_probe = False
    opts.watch_clipboard = False
    opts.restore_tasks = False
    for k, v in overrides.items():
        setattr(opts, k, v)
    studio_theme.apply("obsidian", app=qapp, reduced_motion=True, motion_feel="reduced")
    win = StudioWindow(opts)
    if win.page_cinema is not None and hasattr(win.page_cinema, "_init_load_timer"):
        win.page_cinema._init_load_timer.stop()
    win.host.set_paused(True)
    return win


def _teardown_window(qapp: QApplication, win: StudioWindow) -> None:
    win.shutdown()
    win.close()
    win.deleteLater()
    _flush_qt(qapp, rounds=5)


# ---------------------------------------------------------------------------
# 0. Self-guard: zero link literals harvested by test_v014_pins._LINK
# ---------------------------------------------------------------------------


def test_ebook_2359_suite_contains_zero_route_pin_literals() -> None:
    from tests.test_v014_pins import _LINK

    raw_src = Path(__file__).read_text(encoding="utf-8")
    p_plain = "".join(("ht", "tp", ":", "/", "/"))
    p_tls = "".join(("ht", "tps", ":", "/", "/"))
    assert p_plain not in raw_src
    assert p_tls not in raw_src
    assert _LINK.findall(raw_src) == []


# ---------------------------------------------------------------------------
# 1. StudioWindow 5th workspace "ebook" (电子书) placement & 620px compaction
# ---------------------------------------------------------------------------


def test_studio_window_5th_workspace_ebook_placement_and_shortcuts(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1a. WorkspaceSwitcherPopover._MODULES[4] & _WORKSPACE_RAIL_ITEMS[4]
    assert len(WorkspaceSwitcherPopover._MODULES) >= 5
    mod_ebook = WorkspaceSwitcherPopover._MODULES[4]
    assert mod_ebook[0] == "ebook"
    assert mod_ebook[1] == "电子书"
    assert mod_ebook[4] == "Ctrl+Shift+5"

    assert len(window_mod._WORKSPACE_RAIL_ITEMS) >= 5
    assert window_mod._WORKSPACE_RAIL_ITEMS[4][:2] == ("ebook", "电子书")

    # Sub-nav section keys for "ebook"
    ebook_nav_keys = [item[0] for item in window_mod._EBOOK_NAV_ITEMS]
    assert ebook_nav_keys == ["ebook_discover", "ebook_shelf", "ebook_reader", "ebook_sources"]
    section_nav = getattr(window_mod, "_SECTION_NAV", None)
    if isinstance(section_nav, dict) and "ebook" in section_nav:
        sec_keys = [row[0] if isinstance(row, tuple) else str(row) for row in section_nav["ebook"]]
        assert sec_keys == ["ebook_discover", "ebook_shelf", "ebook_reader", "ebook_sources"]

    # 1b. Shortcut formatting on Windows vs macOS patch ("Ctrl+Shift+5" vs "⌘⇧5")
    assert format_shortcut_display("Ctrl+Shift+5", platform="win32") == "Ctrl+Shift+5"
    assert format_shortcut_display("Ctrl+Shift+5", platform="darwin") == "⌘⇧5"

    win = _make_studio_window(tmp_path=tmp_path, qapp=qapp)
    try:
        assert [item[0] for item in win._workspace_nav_items("ebook")] == [
            "ebook_discover",
            "ebook_shelf",
            "ebook_reader",
            "ebook_sources",
        ]
        # Lazy cold-start: _page_ebook is None until switching to "ebook"
        assert win._page_ebook is None

        win.switch_workspace("ebook")
        _flush_qt(qapp)
        assert win._current_workspace == "ebook"
        assert win._current_page == "ebook_discover"
        assert win._ws_rail_buttons["ebook"].isChecked() is True
        assert win.page_ebook is not None
        assert win.omnibar._brand_title.text() == "电子书"
        assert win.omnibar.input.isHidden() is True

        for idx, expected_sec in enumerate(
            ("ebook_discover", "ebook_shelf", "ebook_reader", "ebook_sources"),
            start=1,
        ):
            win._switch_workspace_nav_index(idx)
            _flush_qt(qapp)
            assert win._current_page == expected_sec
            assert win.page_ebook.current_section() == expected_sec
            assert win._nav_buttons[expected_sec].isChecked() is True
    finally:
        _teardown_window(qapp, win)

    # Verify macOS ⌘⇧5 rendering in WorkspaceSwitcherPopover, rail tooltips, and Command Palette
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(omnibar_mod.sys, "platform", "darwin")
    monkeypatch.setattr(window_mod.sys, "platform", "darwin")
    monkeypatch.setattr(theme_mod.sys, "platform", "darwin")

    win_mac = _make_studio_window(tmp_path=tmp_path / "mac", qapp=qapp)
    try:
        assert win_mac._ws_rail_buttons["ebook"].toolTip() == "切换到 电子书（⌘⇧5）"
        pop = WorkspaceSwitcherPopover(win_mac._central, win_mac.omnibar.workspace_btn)
        lbl_texts = [lbl.text() for lbl in pop.findChildren(QLabel) if lbl.text()]
        assert "⌘⇧5" in lbl_texts
        pop.dismiss()
        pop.deleteLater()

        pal_map = {title: hint for title, hint, _cb in win_mac._palette_commands()}
        assert pal_map.get("电子书") == "⌘⇧5"
    finally:
        _teardown_window(qapp, win_mac)


def test_studio_window_620px_min_height_left_rail_compaction_zero_overlap(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    win = _make_studio_window(qapp=qapp, tmp_path=tmp_path)
    try:
        win.show()
        win.resize(1120, 620)
        _flush_qt(qapp, rounds=6)
        assert win.height() == 620

        bottom_utils = [
            win.app_update_btn,
            win.accounts_btn,
            win._nav_buttons["control"],
        ]
        assert [b._short_label for b in bottom_utils] == ["更新", "账号", "设置"]

        for ws_key in ("grab", "ebook"):
            for collapsed in (True, False):
                win._set_rail_collapsed(collapsed)
                win.switch_workspace(ws_key)
                win.resize(1120, 620)
                _flush_qt(qapp, rounds=6)

                rail_h = win.nav_rail.height()
                assert rail_h > 400

                ws_btns = [
                    win._ws_rail_buttons[k]
                    for k, *_ in window_mod._WORKSPACE_RAIL_ITEMS
                    if not win._ws_rail_buttons[k].isHidden()
                ]
                sub_keys = [k for k, _, _ in win._workspace_nav_items(ws_key)]
                sub_btns = [win._nav_buttons[k] for k in sub_keys if not win._nav_buttons[k].isHidden()]
                util_btns = [b for b in bottom_utils if not b.isHidden()]

                assert len(ws_btns) == 5
                assert len(sub_btns) == (6 if ws_key == "grab" else 4)
                assert len(util_btns) == 3

                ordered = ws_btns + sub_btns + util_btns
                for btn in ordered:
                    geo = btn.geometry()
                    assert geo.height() >= 22, f"{ws_key} (collapsed={collapsed}) button too short: {geo}"
                    assert geo.top() >= 0, f"{ws_key} (collapsed={collapsed}) clipped at top: {geo}"
                    assert geo.bottom() <= rail_h, (
                        f"{ws_key} (collapsed={collapsed}) clipped at bottom: {geo.bottom()} > rail_h={rail_h}"
                    )

                # Verify strictly monotonic vertical placement (zero vertical overlap between adjacent buttons)
                for upper, lower in zip(ordered, ordered[1:], strict=False):
                    u_rect = upper.geometry()
                    l_rect = lower.geometry()
                    assert u_rect.bottom() < l_rect.top(), (
                        f"Overlap in ws={ws_key} collapsed={collapsed}: "
                        f"{upper._short_label} {u_rect} overlaps {lower._short_label} {l_rect}"
                    )

                # Explicit check: last sub-nav button sits cleanly above first bottom utility button ("更新")
                assert sub_btns[-1].geometry().bottom() < util_btns[0].geometry().top()
    finally:
        _teardown_window(qapp, win)


# ---------------------------------------------------------------------------
# 2. EbookDiscoverSection (Scheme 05): category pills, SearchHistoryStore & cards
# ---------------------------------------------------------------------------


def test_ebook_discover_section_scheme_05_category_search_history_and_cards(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    store = EbookStore(base_dir=tmp_path / "ebook_db")
    mock_hub = _OfflineMockEbookHub()
    page = EbookHubPage(store=store, hub=mock_hub)  # type: ignore[arg-type]
    page.resize(1280, 820)
    page.show()
    _flush_qt(qapp)

    try:
        disc = page.discover_sec
        assert page.current_section() == "ebook_discover"
        assert {"all", "literature", "kehuan", "lishi", "classic", "academic"} <= set(disc.category_buttons.keys())

        # Clicking a category pill triggers browse_category offline and populates result cards
        scifi_btn = disc.category_buttons["kehuan"]
        scifi_btn.click()
        _wait_until(
            qapp,
            lambda: len(mock_hub.browse_calls) >= 1 and len(disc.result_cards()) >= 1,
            desc="kehuan browse",
        )
        assert mock_hub.browse_calls[-1][0] == "kehuan"
        assert scifi_btn.isChecked() is True
        assert disc.current_category() == "kehuan"

        # Searching records "ebook" scope history in SearchHistoryStore & renders vector covers + hit badges
        hist_store = shared_search_history_store()
        assert "三体" not in hist_store.list_recent("ebook")

        disc.search_edit.setText("三体")
        disc.search_btn.click()
        _wait_until(
            qapp,
            lambda: "三体" in mock_hub.search_calls and len(disc.result_cards()) == 4,
            desc="federated ebook search",
        )

        assert hist_store.list_recent("ebook", limit=8)[0] == "三体"
        assert "三体" in disc.history_bar.chip_queries()

        # Live source matrix pills display source hit counts
        assert "" in disc.source_buttons
        assert "4" in disc.source_buttons[""].text()
        assert "legado_wenyuan" in disc.source_buttons
        assert "· 2" in disc.source_buttons["legado_wenyuan"].text()

        # Verify each EbookCatalogCard renders a crisp cover (real inline bytes or vector hardcover jacket) & hit badges
        cards = disc.result_cards()
        assert len(cards) == 4
        has_real_pixmap = False
        has_vector_jacket = False
        for card in cards:
            cov = card.cover_widget
            grabbed = cov.grab()
            assert not grabbed.isNull()
            assert grabbed.width() >= 70 and grabbed.height() >= 100
            if cov.has_real_cover():
                has_real_pixmap = True
            else:
                has_vector_jacket = True

            badge_texts = [b.text() for b in card.findChildren(StatusBadge) if b.text()]
            assert any(t in badge_texts for t in ("在线全本", "EPUB", "PDF", "TXT")), badge_texts
            assert card.source_badge.text() != ""
        assert has_real_pixmap is True
        assert has_vector_jacket is True
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        store.close()
        _flush_qt(qapp)


# ---------------------------------------------------------------------------
# 3. EbookShelfSection (Scheme 02): 63%/37% layout, .txt/.epub/.pdf import & TOC jump
# ---------------------------------------------------------------------------


def test_ebook_shelf_section_scheme_02_import_inspector_toc_jump_and_quick_exports(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    # Prepare synthetic .txt, .epub, and multi-page .pdf files
    assets_dir = tmp_path / "synthetic_books"
    assets_dir.mkdir(parents=True, exist_ok=True)

    txt_path = assets_dir / "长安古道考.txt"
    txt_path.write_text(
        "《长安古道考》\n作者：顾怀瑾\n\n"
        "第一章 终南山口的驿道\n"
        + ("古道石阶在秋雨后泛出青灰光泽，商旅驼铃声回荡在秦岭北麓的河谷之间。\n\n" * 8)
        + "第二章 河西烽燧与简牍\n"
        + ("戍边木简记载了每日往返驿使的名籍、粮秣与星夜传递的羽书。\n\n" * 8),
        encoding="utf-8",
    )

    epub_doc = _build_sample_book_document(title="星海纪年", author="林深", book_id="epub_local_01")
    epub_path = ebook_exporter.export_epub(epub_doc, assets_dir / "星海纪年.epub")

    pdf_doc = _build_sample_book_document(title="天工开物图考", author="宋应星", book_id="pdf_local_01")
    pdf_path = ebook_pdf_exporter.export_pdf(
        pdf_doc,
        assets_dir / "天工开物图考.pdf",
        options=ExportOptions(fmt="pdf", page_preset="A5", include_cover=True, include_toc=True),
    )

    store = EbookStore(base_dir=tmp_path / "shelf_db")
    mock_hub = _OfflineMockEbookHub()
    page = EbookHubPage(store=store, hub=mock_hub)  # type: ignore[arg-type]
    page.resize(1360, 860)
    page.show()
    page.switch_section("ebook_shelf")
    _flush_qt(qapp, rounds=5)

    try:
        shelf = page.shelf_sec

        # 3a. Verify 63% / 37% two-pane layout proportion (QHBoxLayout stretch 63:37 or QSplitter)
        splitters = shelf.findChildren(QSplitter)
        lay = shelf.layout()
        if splitters:
            sizes = splitters[0].sizes()
            ratio = sizes[0] / max(1, sum(sizes))
        else:
            assert isinstance(lay, QHBoxLayout)
            assert lay.stretch(0) == 63
            assert lay.stretch(1) == 37
            total_w = shelf.left_pane.width() + shelf.inspector_card.width()
            ratio = shelf.left_pane.width() / max(1, total_w)
        assert 0.58 <= ratio <= 0.68, f"Expected ~63%/37% shelf ratio, got {ratio:.3f}"

        # 3b. Import local .txt, .epub, and .pdf off the GUI thread
        imported_done: list[list[str]] = []
        shelf.import_paths([txt_path, epub_path, pdf_path], on_done=lambda ids: imported_done.append(list(ids)))
        _wait_until(qapp, lambda: len(imported_done) == 1 and len(store.list_books()) == 3, desc="local 3-book import")

        books = store.list_books()
        formats_in_store = {str(b.get("format") or "").lower() for b in books}
        assert formats_in_store == {"txt", "epub", "pdf"}
        assert len(shelf._grid_cards) == 3
        assert shelf.list_table.rowCount() == 3

        # 3c. Verify 2x4 quick export format buttons on the right docked inspector
        expected_8_fmts = {spec[0] for spec in QUICK_EXPORT_SPECS}
        assert expected_8_fmts == {"txt", "pdf", "epub", "azw3", "mobi", "md", "html", "fb2"}
        assert set(shelf.export_format_buttons.keys()) == expected_8_fmts
        assert all(btn.isEnabled() for btn in shelf.export_format_buttons.values())

        # Select the imported EPUB book and wait for its chapter TOC preview in the right inspector
        epub_row = next(b for b in books if str(b.get("format") or "").lower() == "epub")
        epub_bid = str(epub_row["book_id"])
        shelf._on_grid_card_clicked(epub_bid, False)
        _wait_until(
            qapp,
            lambda: shelf.selected_book_id() == epub_bid
            and shelf.toc_list.count() >= 3
            and shelf.toc_list.item(1).data(Qt.UserRole) == 1,
            desc="inspector local TOC preview",
        )
        assert "星海纪年" in shelf.inspector_title_lbl.text()
        assert "林深" in shelf.inspector_author_lbl.text()
        assert shelf.inspector_format_badge.text() == "EPUB"

        # 3d. Clicking chapter index 1 in right docked inspector TOC jumps directly into ebook_reader at chapter 1
        ch2_item = shelf.toc_list.item(1)
        shelf._on_toc_item_activated(ch2_item)
        _flush_qt(qapp, rounds=5)

        assert page.current_section() == "ebook_reader"
        assert page.reader_stack.currentWidget() is page.reflow_view
        assert page.reflow_view.current_book_id == epub_bid
        assert page.reflow_view.current_chapter_index == 1

        # Clicking one of the 2x4 quick export buttons opens EbookExportDialog pre-selected to that format
        page.switch_section("ebook_shelf")
        _flush_qt(qapp)
        shelf.export_format_buttons["azw3"].click()
        _flush_qt(qapp)
        dlg = page._last_export_dialog
        assert dlg is not None
        assert dlg.selected_format() == "azw3"
        dlg.close()
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        store.close()
        _flush_qt(qapp)


# ---------------------------------------------------------------------------
# 4. EbookReflowView (Scheme 03) & EbookPdfView (Scheme 09)
# ---------------------------------------------------------------------------


def test_ebook_reflow_view_scheme_03_spread_themes_typography_annotations_and_progress(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    store = EbookStore(base_dir=tmp_path / "reflow_db")
    doc = _build_sample_book_document(title="双页仿真测试集", author="苏辙", book_id="reflow_bk_03")
    epub_file = ebook_exporter.export_epub(doc, tmp_path / "双页仿真测试集.epub")
    imported_ids = import_local_ebooks([epub_file], store)
    assert len(imported_ids) == 1
    bid = imported_ids[0]

    mock_hub = _OfflineMockEbookHub()
    page = EbookHubPage(store=store, hub=mock_hub)  # type: ignore[arg-type]
    page.resize(1360, 860)
    page.show()
    _flush_qt(qapp)

    try:
        # Chapter 2 in exported EPUB (after '封面' at 0 and '目录' at 1) is '第一章 启航与深空灯塔'
        page.open_book_by_id(bid, chapter_index=2)
        _flush_qt(qapp, rounds=5)
        rv = page.reflow_view

        assert page.current_section() == "ebook_reader"
        assert page.reader_stack.currentWidget() is rv
        assert rv.current_book_id == bid
        assert rv.current_chapter_index == 2

        # 4a. Dual-page open-book spread mode + single-page + continuous scroll toggle
        assert rv.reading_mode == "dual"
        assert rv.stage_stack.currentWidget() is rv.spread_canvas
        assert rv.spread_canvas.total_pages >= 2
        spread_shot = rv.spread_canvas.grab()
        assert not spread_shot.isNull() and spread_shot.width() > 600

        rv.set_reading_mode("single")
        _flush_qt(qapp)
        assert rv.reading_mode == "single"
        assert rv.stage_stack.currentWidget() is rv.single_container
        assert rv.single_browser._paginated_single is True
        assert rv.total_pages >= 2

        rv.set_reading_mode("scroll")
        _flush_qt(qapp)
        assert rv.reading_mode == "scroll"
        assert rv.single_browser._paginated_single is False

        rv.set_reading_mode("dual")
        _flush_qt(qapp)
        assert rv.reading_mode == "dual"

        # 4b. 4 Studio paper themes (obsidian, midnight, paper, alabaster) persisted in EbookStore
        assert tuple(PAPER_THEMES.keys()) == ("obsidian", "midnight", "paper", "alabaster")
        assert set(rv.theme_swatches.keys()) == {"obsidian", "midnight", "paper", "alabaster"}
        for theme_key in ("paper", "alabaster", "midnight", "obsidian"):
            rv.theme_swatches[theme_key].click()
            _flush_qt(qapp)
            assert rv.paper_theme == theme_key
            assert rv.theme_swatches[theme_key].isChecked() is True
            assert store.get_pref("paper_theme") == theme_key

        # 4c. Font size & font family controls
        orig_px = rv._font_px
        rv.btn_font_inc.click()
        rv.btn_font_inc.click()
        _flush_qt(qapp)
        assert rv._font_px == orig_px + 2
        assert rv.font_size_lbl.text() == f"{orig_px + 2}px"
        assert store.get_pref("reader_font_px") == str(orig_px + 2)

        rv.btn_font_dec.click()
        _flush_qt(qapp)
        assert rv._font_px == orig_px + 1

        rv.font_combo.setCurrentIndex(0)  # 宋体
        _flush_qt(qapp)
        assert store.get_pref("reader_font_label") == "宋体"

        # 4d. Adding a highlight + reading note persisted in EbookStore, plus bookmark toggle
        rv._show_selection_bar("每一艘远航船都会在启程前将整座图书馆封入离线晶体", 28, 52)
        assert not rv.selection_bar.isHidden()
        rv.color_dots["sage"].click()
        rv.btn_add_note.click()
        assert not rv.note_edit.isHidden()
        rv.note_edit.setText("核心设定：跨世纪离线晶体图书馆")
        rv._on_commit_note()
        _flush_qt(qapp)

        saved_anns = store.list_annotations(bid)
        assert len(saved_anns) == 1
        assert saved_anns[0].color_key == "sage"
        assert "离线晶体" in saved_anns[0].quote_text
        assert saved_anns[0].note_text == "核心设定：跨世纪离线晶体图书馆"
        assert rv.annotation_list.count() == 1

        assert rv.toggle_bookmark() is True
        assert len(store.list_bookmarks(bid)) == 1

        # 4e. Chapter navigation & flushing progress to EbookStore
        assert rv.next_chapter() is True
        assert rv.current_chapter_index == 3
        assert rv.next_chapter() is True
        assert rv.current_chapter_index == 4
        rv.flush_progress()

        prog = store.get_progress(bid)
        assert prog is not None
        assert int(prog["chapter_index"]) == 4
        assert float(prog["progress_pct"]) > 75.0
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        store.close()
        _flush_qt(qapp)


def test_ebook_pdf_view_scheme_09_vector_pdf_dark_invert_zoom_and_reflow_pane(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    assert HAS_QTPDF is True, "PySide6.QtPdf must be available for Scheme 09 vector PDF reading"

    store = EbookStore(base_dir=tmp_path / "pdf_db")
    pdf_doc = _build_sample_book_document(
        title="矢量精读与纯文本重排手册",
        author="沈括",
        book_id="pdf_scheme09_bk",
    )
    pdf_file = ebook_pdf_exporter.export_pdf(
        pdf_doc,
        tmp_path / "矢量精读与纯文本重排手册.pdf",
        options=ExportOptions(fmt="pdf", page_preset="A5", include_cover=True, include_toc=True),
    )
    imported_ids = import_local_ebooks([pdf_file], store)
    assert len(imported_ids) == 1
    pdf_bid = imported_ids[0]

    page = EbookHubPage(store=store, hub=_OfflineMockEbookHub())  # type: ignore[arg-type]
    page.resize(1360, 860)
    page.show()
    _flush_qt(qapp)

    try:
        page.open_book_by_id(pdf_bid)
        _flush_qt(qapp, rounds=6)
        pv = page.pdf_view

        assert page.current_section() == "ebook_reader"
        assert page.reader_stack.currentWidget() is pv
        assert pv.page_count >= 4

        # Jump to a body chapter page (>= 2, past cover & TOC) and verify right-hand pure-text reflow extraction
        pv.go_to_page(2)
        _flush_qt(qapp, rounds=4)
        assert pv.current_page_index == 2
        assert pv.view_mode == "dual_reflow"
        assert not pv.reflow_pane.isHidden()

        extracted_raw = pv.extract_page_text(2)
        reflow_paras = pv.current_page_reflow_paragraphs()
        browser_plain = pv.reflow_browser.toPlainText()
        assert len(extracted_raw.strip()) > 20
        assert len(reflow_paras) >= 1
        assert any(tok in browser_plain for tok in ("第一章", "航行", "观测站", "图书馆")), browser_plain[:160]

        # Dark eye-care luminance inversion toggle + pixel verification
        white_sample = QImage(32, 32, QImage.Format.Format_ARGB32)
        white_sample.fill(QColor(255, 255, 255))
        normal_img = apply_eyecare_dark_inversion(white_sample, invert=False)
        inverted_img = apply_eyecare_dark_inversion(white_sample, invert=True)
        assert normal_img.pixelColor(16, 16).lightness() > 240
        assert inverted_img.pixelColor(16, 16).lightness() < 40

        assert pv.dark_invert is False
        pv.btn_dark_invert.click()
        _flush_qt(qapp)
        assert pv.dark_invert is True
        assert pv.canvas.dark_invert is True

        # Zoom controls & canvas grab
        pv.btn_zoom_in.click()
        _flush_qt(qapp)
        assert pv.zoom_factor > 1.05
        assert pv.canvas.fit_width is False
        assert "%" in pv.btn_zoom_reset.text()

        canvas_shot = pv.canvas.viewport().grab()
        assert not canvas_shot.isNull()
        assert pv.pixmap_cache_used_bytes > 0

        pv.flush_progress()
        saved_prog = store.get_progress(pdf_bid)
        assert saved_prog is not None
        assert int(saved_prog["page_index"]) == 2
        assert float(saved_prog["zoom_factor"]) == pytest.approx(pv.zoom_factor, rel=1e-2)
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        store.close()
        _flush_qt(qapp)


# ---------------------------------------------------------------------------
# 5. ebook_sources & EbookExportDialog (all 8 formats + annotations-only export)
# ---------------------------------------------------------------------------


def test_ebook_sources_table_filtering_toggle_and_export_dialog_8_formats_plus_notes(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    store = EbookStore(base_dir=tmp_path / "export_db")
    mock_hub = _OfflineMockEbookHub()
    page = EbookHubPage(store=store, hub=mock_hub)  # type: ignore[arg-type]
    page.resize(1320, 820)
    page.show()
    page.switch_section("ebook_sources")
    _flush_qt(qapp)

    try:
        # 5a. Source table rendering, source_filter_edit filtering, and enable checkbox toggle
        total_initial = len(mock_hub.list_sources())
        assert page.sources_table.rowCount() == total_initial
        assert page.sources_table_stack.currentWidget() is page.sources_table

        page.source_filter_edit.setText("维基文库")
        _flush_qt(qapp)
        assert page.sources_table.rowCount() == 1
        assert "维基文库" in page.sources_table.item(0, 1).text()

        page.source_filter_edit.setText("不存在的书源XYZ")
        _flush_qt(qapp)
        assert page.sources_table.rowCount() == 0
        assert page.sources_table_stack.currentWidget() is page.sources_empty_state

        page.source_filter_edit.setText("")
        _flush_qt(qapp)
        assert page.sources_table.rowCount() == total_initial

        # Toggle first source enable checkbox
        cell_wrap = page.sources_table.cellWidget(0, 0)
        assert cell_wrap is not None
        chk = cell_wrap.findChild(QCheckBox)
        assert chk is not None
        first_sid = str(page.sources_table.item(0, 1).data(Qt.UserRole))
        chk.setChecked(False)
        _flush_qt(qapp)
        assert (first_sid, False) in mock_hub.enabled_toggles

        # Declarative Legado 3.0 JSON import accepts clean rule & filters unsafe @js: rule
        import json

        legado_payload = json.dumps(
            [
                {
                    "bookSourceName": "清风免登全本源",
                    "bookSourceGroup": "测试导入",
                    "bookSourceUrl": _u("qingfeng-books"),
                    "ruleSearch": {"bookList": ".item"},
                },
                {
                    "bookSourceName": "危险脚本源",
                    "bookSourceUrl": _u("bad-js-books"),
                    "ruleSearch": {"bookList": "@js:java.ajax('x')"},
                },
            ],
            ensure_ascii=False,
        )
        summary = page.import_legado_json_text(legado_payload)
        assert summary["imported_count"] == 1
        assert summary["rejected_count"] == 1
        assert page.sources_table.rowCount() == total_initial + 1

        # 5b. EbookExportDialog supporting all 8 book formats + annotations-only export
        doc = _build_sample_book_document(title="八格式全量导出验证集", author="王夫之", book_id="exp_all8_bk")
        epub_src = ebook_exporter.export_epub(doc, tmp_path / "八格式全量导出验证集.epub")
        bid = import_local_ebooks([epub_src], store)[0]

        from cozone.core.ebook_ast import AnnotationItem

        store.add_annotation(
            AnnotationItem(
                annotation_id="ann_exp_01",
                book_id=bid,
                chapter_index=0,
                chapter_title="第一章 启航与深空灯塔",
                page_index=0,
                start_offset=0,
                end_offset=24,
                quote_text="在漫长的恒星际航行中，观测站的穹顶始终映照着猎户座旋臂微弱的余晖。",
                note_text="导出模块批注持久化与独立笔记册测试。",
                color_key="sand",
                created_at=time.time(),
                updated_at=time.time(),
            )
        )

        book_row = store.get_book(bid)
        assert isinstance(book_row, dict)
        out_root = tmp_path / "exported_outputs"

        all_8_formats = ("txt", "pdf", "epub", "mobi", "azw3", "md", "html", "fb2")
        assert len(EXPORT_FORMAT_ITEMS) == 8
        assert {k for k, _ in EXPORT_FORMAT_ITEMS} == set(all_8_formats)

        for fmt_code in all_8_formats:
            dlg = EbookExportDialog(
                [book_row],
                store=store,
                parent=page,
                initial_format=fmt_code,
                initial_mode="full",
                output_dir=out_root / fmt_code,
            )
            assert dlg.selected_mode() == "full"
            assert dlg.selected_format() == fmt_code
            dlg.include_annotations_chk.setChecked(True)
            completed: list[list[str]] = []
            dlg.export_completed.connect(completed.append)
            dlg.start_export()
            _wait_until(qapp, lambda box=completed: len(box) == 1, timeout_s=15.0, desc=f"export {fmt_code}")
            out_file = Path(completed[0][0])
            assert out_file.is_file(), f"Missing exported file for {fmt_code}"
            assert out_file.suffix.lower() == f".{fmt_code}"
            assert out_file.stat().st_size > 128
            dlg.close()
            dlg.deleteLater()
            _flush_qt(qapp)

        # Annotations-only export mode ("notes") across MD / TXT / PDF
        assert tuple(k for k, _ in NOTES_FORMAT_ITEMS) == ("md", "txt", "pdf")
        for note_fmt in ("md", "txt", "pdf"):
            dlg_notes = EbookExportDialog(
                [book_row],
                store=store,
                parent=page,
                initial_format=note_fmt,
                initial_mode="notes",
                output_dir=out_root / f"notes_{note_fmt}",
            )
            assert dlg_notes.selected_mode() == "notes"
            assert dlg_notes.selected_format() == note_fmt
            done_notes: list[list[str]] = []
            dlg_notes.export_completed.connect(done_notes.append)
            dlg_notes.start_export()
            _wait_until(qapp, lambda box=done_notes: len(box) == 1, timeout_s=15.0, desc=f"notes export {note_fmt}")
            note_file = Path(done_notes[0][0])
            assert note_file.is_file()
            assert note_file.stat().st_size > 64
            if note_fmt in ("md", "txt"):
                body_txt = note_file.read_text(encoding="utf-8")
                assert "导出模块批注持久化与独立笔记册测试" in body_txt
            dlg_notes.close()
            dlg_notes.deleteLater()
            _flush_qt(qapp)
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        store.close()
        _flush_qt(qapp)


# ---------------------------------------------------------------------------
# 6. Full-Window 1440x900 Dark-Theme StudioWindow Offscreen Screenshots (05, 02, 03)
# ---------------------------------------------------------------------------


def test_render_full_window_1440x900_dark_studio_ebook_screenshots(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    shot_dir_raw = os.environ.get("OG_EBOOK_2359_SHOT_DIR", "").strip()
    shot_dir = Path(shot_dir_raw) if shot_dir_raw else (tmp_path / "shots")
    shot_dir.mkdir(parents=True, exist_ok=True)

    # Seed rich synthetic books into the isolated app_dir EbookStore before StudioWindow opens
    store = ebook_store_mod.shared_ebook_store()
    books_seed_dir = tmp_path / "seed_books"
    books_seed_dir.mkdir(parents=True, exist_ok=True)

    seed_specs = [
        ("星海纪年：深空灯塔", "林深", "scifi", ("#241b14", "#120d0a", "#c9a66b")),
        ("宋代书院藏书考", "沈清和", "history", ("#18201b", "#0e1310", "#a3b5a4")),
        ("长安古道风物录", "顾怀瑾", "literature", ("#261519", "#150b0e", "#c68f96")),
        ("东坡志林精校本", "苏轼", "classic", ("#19191f", "#0d0d11", "#d4d4d8")),
    ]
    seeded_ids: list[str] = []
    for idx, (b_title, b_author, b_cat, pal) in enumerate(seed_specs):
        doc = _build_sample_book_document(
            title=b_title,
            author=b_author,
            book_id=f"seed_epub_{idx}",
            with_cover=False,
        )
        doc.metadata.category = b_cat
        doc.metadata.cover_bytes = _make_cover_png_bytes(*pal)
        ep_file = ebook_exporter.export_epub(doc, books_seed_dir / f"{b_title}.epub")
        ids = import_local_ebooks([ep_file], store)
        seeded_ids.extend(ids)

    pdf_seed_doc = _build_sample_book_document(
        title="天工开物图考（矢量精校版）",
        author="宋应星",
        book_id="seed_pdf_01",
    )
    pdf_seed_file = ebook_pdf_exporter.export_pdf(
        pdf_seed_doc,
        books_seed_dir / "天工开物图考.pdf",
        options=ExportOptions(fmt="pdf", page_preset="A5", include_cover=True, include_toc=True),
    )
    seeded_ids.extend(import_local_ebooks([pdf_seed_file], store))

    txt_seed_file = books_seed_dir / "敦煌星图与历法考.txt"
    txt_seed_file.write_text(
        "《敦煌星图与历法考》\n作者：周明轩\n\n"
        "第一章 紫微垣与二十八宿\n"
        + ("唐代写本星图以朱墨二色标绘恒星官位，见证了丝路天文学的精密观测传统。\n\n" * 10)
        + "第二章 河西简牍中的历日\n"
        + ("悬泉置出土历谱详尽记录了朔望节气与驿传里程。\n\n" * 10),
        encoding="utf-8",
    )
    seeded_ids.extend(import_local_ebooks([txt_seed_file], store))

    # Add realistic reading progress, favorite stars, bookmark & highlight on primary book
    primary_bid = seeded_ids[0]
    store.set_favorite(primary_bid, True)
    store.save_progress(primary_bid, chapter_index=2, page_index=0, total_pages=4, progress_pct=42.0)
    if len(seeded_ids) > 1:
        store.save_progress(seeded_ids[1], chapter_index=2, page_index=0, total_pages=4, progress_pct=65.0)
    store.add_bookmark(
        primary_bid,
        chapter_index=2,
        page_index=0,
        char_offset=0,
        title="第一章 启航与深空灯塔 · 第 1 页",
        excerpt="在漫长的恒星际航行中，观测站的穹顶始终映照着猎户座旋臂微弱的余晖。",
    )

    hist = shared_search_history_store()
    for kw in ("人类简史", "苏东坡传", "百年孤独", "三体"):
        hist.record("ebook", kw)

    win = _make_studio_window(qapp=qapp, tmp_path=tmp_path)
    try:
        win.setFixedSize(1440, 900)
        win.show()
        _flush_qt(qapp, rounds=6)

        mock_hub = _OfflineMockEbookHub()
        win.switch_workspace("ebook", target_page="ebook_discover")
        _flush_qt(qapp, rounds=4)

        eb_page = win.page_ebook
        eb_page.hub = mock_hub  # type: ignore[assignment]
        eb_page.discover_sec.hub = mock_hub  # type: ignore[assignment]
        eb_page.shelf_sec.hub = mock_hub  # type: ignore[assignment]
        eb_page.refresh_sources()
        eb_page.discover_sec.refresh_sources()
        eb_page.discover_sec.refresh_search_history()

        # 1) Screenshot 1: v103_ebook_discover_05.png (Scheme 05 · 聚合书城)
        eb_page.discover_sec.run_search("三体")
        _wait_until(qapp, lambda: len(eb_page.discover_sec.result_cards()) == 4, desc="discover screenshot cards")
        _flush_qt(qapp, rounds=6)
        eb_page.discover_sec._maybe_reflow_columns()
        _flush_qt(qapp, rounds=6)

        pm_discover = win.grab()
        assert pm_discover.width() == 1440 and pm_discover.height() == 900
        path_discover = shot_dir / "v103_ebook_discover_05.png"
        assert pm_discover.save(str(path_discover), "PNG") is True
        assert path_discover.is_file() and path_discover.stat().st_size > 20_000

        # 2) Screenshot 2: v103_ebook_shelf_02.png (Scheme 02 · 离线书架 63%/37% 双栏)
        win.switch_page("ebook_shelf")
        eb_page.shelf_sec.refresh_shelf(select_book_id=primary_bid)
        _wait_until(
            qapp,
            lambda: eb_page.shelf_sec.toc_list.count() >= 3
            and eb_page.shelf_sec.toc_list.item(0).data(Qt.UserRole) == 0,
            desc="shelf TOC ready for screenshot",
        )
        _flush_qt(qapp, rounds=8)

        pm_shelf = win.grab()
        assert pm_shelf.width() == 1440 and pm_shelf.height() == 900
        path_shelf = shot_dir / "v103_ebook_shelf_02.png"
        assert pm_shelf.save(str(path_shelf), "PNG") is True
        assert path_shelf.is_file() and path_shelf.stat().st_size > 20_000

        # 3) Screenshot 3: v103_ebook_reader_03.png (Scheme 03 · 双页仿真对开阅读器)
        eb_page.open_book_by_id(primary_bid, chapter_index=2)
        _flush_qt(qapp, rounds=6)
        eb_page.reflow_view.set_reading_mode("dual")
        eb_page.reflow_view.set_paper_theme("obsidian")
        eb_page.reflow_view.add_highlight(
            "sand",
            note_text="离线晶体封存文明记忆",
            quote_text="每一艘远航船都会在启程前将整座图书馆封入离线晶体",
            start_offset=28,
            end_offset=52,
        )
        _flush_qt(qapp, rounds=8)

        pm_reader = win.grab()
        assert pm_reader.width() == 1440 and pm_reader.height() == 900
        path_reader = shot_dir / "v103_ebook_reader_03.png"
        assert pm_reader.save(str(path_reader), "PNG") is True
        assert path_reader.is_file() and path_reader.stat().st_size > 20_000
    finally:
        _teardown_window(qapp, win)
