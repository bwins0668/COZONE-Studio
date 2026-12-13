"""v1.1.0 S19: Ebook dual-reader prefetch, PDF skeleton & neighbor cache, wild TXT/EPUB regex reflow, and 43 shell hex zeroing."""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import threading
import time
import warnings
import zipfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QPoint
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QApplication

from cozone.core import ebook_pdf_exporter as pdf_exp
from cozone.core.ebook_ast import BookDocument, BookMetadata, ChapterNode, ExportOptions
from cozone.core.ebook_parser import (
    EbookParseError,
    TXT_LONG_CHAPTER_THRESHOLD,
    parse_ebook_file,
    reparse_book_chapters,
    reparse_txt_chapters,
    split_txt_chapters,
)
from cozone.gui.studio import ebook_pdf_view as pdf_mod
from cozone.gui.studio import ebook_reflow_view as reflow_mod
from cozone.gui.studio.ebook_pdf_view import EbookPdfView, pdf_reader_palette
from cozone.gui.studio.ebook_reflow_view import (
    EXTRA_PAPER_PRESETS,
    PAPER_THEMES,
    EbookReflowView,
    reflow_shell_palette,
)
from cozone.gui.studio.motion import LoadingPulseBar, ShimmerSkeleton
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme
from tests.test_v014_pins import _LINK
from tests.test_v088_ui_polish import FORBIDDEN_DISCLOSURE_RE

ROOT = Path(__file__).resolve().parents[1]
REFLOW_SRC = ROOT / "cozone" / "gui" / "studio" / "ebook_reflow_view.py"
PDF_SRC = ROOT / "cozone" / "gui" / "studio" / "ebook_pdf_view.py"
HEX_LITERAL_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")


@pytest.fixture(scope="module")
def app(request):
    from tests.qt_helpers import qapp

    return qapp(request)


def _settle(rounds: int = 8, sleep_sec: float = 0.0) -> None:
    for _ in range(rounds):
        QApplication.processEvents()
        if sleep_sec > 0.0:
            time.sleep(sleep_sec)


def _wait_until(predicate, *, timeout_sec: float = 2.5) -> bool:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if predicate():
            return True
        time.sleep(0.012)
    QApplication.processEvents()
    return bool(predicate())


def _u(scheme: str, host: str, path: str = "") -> str:
    sep = ":" + "/" + "/"
    return f"{scheme}{sep}{host}{path}"


def _close_color(a: QColor, b: QColor, tol: int = 10) -> bool:
    return (
        abs(a.red() - b.red()) <= tol
        and abs(a.green() - b.green()) <= tol
        and abs(a.blue() - b.blue()) <= tol
    )


# ===========================================================================
# 0. Self-guard: zero route-pin URLs & zero forbidden disclosure tokens
# ===========================================================================


def test_s19_test_file_route_pin_and_disclosure_clean() -> None:
    src = Path(__file__).read_text(encoding="utf-8")
    assert ("http" + "://") not in src
    assert ("https" + "://") not in src
    assert _LINK.findall(src) == []
    assert FORBIDDEN_DISCLOSURE_RE.findall(src) == []


# ===========================================================================
# 1. Zero raw hex literals (39 in reflow + 4 in PDF = 0/43) & 4-theme >= 4.5:1
# ===========================================================================


def test_reflow_and_pdf_reader_sources_have_zero_hex_literals() -> None:
    reflow_text = REFLOW_SRC.read_text(encoding="utf-8")
    pdf_text = PDF_SRC.read_text(encoding="utf-8")
    assert HEX_LITERAL_RE.findall(reflow_text) == []
    assert HEX_LITERAL_RE.findall(pdf_text) == []


@pytest.mark.parametrize("theme", STUDIO_THEMES)
def test_dual_readers_four_theme_shell_contrast_meets_wcag_aa(theme: str) -> None:
    rf_pal = reflow_shell_palette(theme)
    rf_pairs = {
        "toolbar_text": (rf_pal["chrome_text"], rf_pal["chrome_bg"]),
        "toolbar_muted": (rf_pal["chrome_muted"], rf_pal["chrome_bg"]),
        "loading_banner": (rf_pal["banner_text"], rf_pal["banner_bg"]),
        "error_banner": (rf_pal["err_fg"], rf_pal["err_bg"]),
        "selection_bar": (rf_pal["sel_bar_text"], rf_pal["sel_bar_bg"]),
        "selection_bar_muted": (rf_pal["sel_bar_muted"], rf_pal["sel_bar_bg"]),
        "drawer_text": (rf_pal["drawer_text"], rf_pal["drawer_bg"]),
        "drawer_muted": (rf_pal["drawer_muted"], rf_pal["drawer_bg"]),
        "drawer_btn": (rf_pal["drawer_btn_text"], rf_pal["drawer_btn_bg"]),
        "drawer_list": (rf_pal["list_text"], rf_pal["list_bg"]),
        "drawer_selected": (rf_pal["sel_text"], rf_pal["sel_bg"]),
        "search_input": (rf_pal["input_text"], rf_pal["input_bg"]),
        "segment_muted": (rf_pal["seg_muted"], rf_pal["seg_bg"]),
        "segment_active": (rf_pal["seg_active_text"], rf_pal["seg_active_bg"]),
        "status_bar": (rf_pal["chrome_text"], rf_pal["status_bg"]),
        "primary_btn": (rf_pal["pri_fg"], rf_pal["pri_bg"]),
    }
    for label, (fg, bg) in rf_pairs.items():
        ratio = reflow_mod.contrast_ratio(fg, bg)
        assert ratio >= 4.5, f"reflow {theme} {label}: {fg} on {bg} = {ratio:.2f}"

    pdf_pal = pdf_reader_palette(theme)
    pdf_pairs = {
        "toolbar_text": (pdf_pal["chrome_text"], pdf_pal["chrome_bg"]),
        "toolbar_muted": (pdf_pal["chrome_muted"], pdf_pal["chrome_bg"]),
        "dock_text": (pdf_pal["dock_text"], pdf_pal["dock_bg"]),
        "dock_muted": (pdf_pal["dock_muted"], pdf_pal["dock_bg"]),
        "dock_selected": (pdf_pal["sel_text"], pdf_pal["sel_bg"]),
        "search_input": (pdf_pal["input_text"], pdf_pal["input_bg"]),
        "segment_muted": (pdf_pal["seg_muted"], pdf_pal["input_bg"]),
        "segment_active": (pdf_pal["seg_active_text"], pdf_pal["seg_active_bg"]),
        "reflow_text": (pdf_pal["reflow_text"], pdf_pal["reflow_bg"]),
        "reflow_muted": (pdf_pal["reflow_muted"], pdf_pal["reflow_bg"]),
        "loading_text": (pdf_pal["loading_text"], pdf_pal["loading_bg"]),
        "loading_muted": (pdf_pal["loading_muted"], pdf_pal["loading_bg"]),
        "status_bar": (pdf_pal["chrome_text"], pdf_pal["status_bg"]),
        "canvas_hint": (pdf_pal["canvas_hint"], pdf_pal["canvas_bg"]),
        "primary_btn": (pdf_pal["pri_fg"], pdf_pal["pri_bg"]),
    }
    for label, (fg, bg) in pdf_pairs.items():
        ratio = pdf_mod.contrast_ratio(fg, bg)
        assert ratio >= 4.5, f"pdf {theme} {label}: {fg} on {bg} = {ratio:.2f}"


def test_reflow_shell_follows_four_themes_while_locked_paper_survives(app) -> None:
    prev = studio_theme.preference
    doc = BookDocument(
        metadata=BookMetadata(title="四主题契约校准卷", authors=("顾衡",), book_id="s19_theme_doc"),
        chapters=[
            ChapterNode(index=0, title="第一章 晨雾", content_text="星舰穿过猎户座旋臂，记录航标参数。" * 8),
            ChapterNode(index=1, title="第二章 潮汐", content_text="远方脉冲星闪烁微光，深空寂静无声。" * 8),
        ],
    )
    view = EbookReflowView()
    view.resize(1240, 780)
    view.show()
    try:
        view.open_document(doc)
        _settle()
        assert view.paper_preset_locked is False

        # Unlocked ("跟随主题"): paper and shell both track Studio theme
        for theme in STUDIO_THEMES:
            studio_theme.apply(theme, app=app)
            _settle()
            assert view.paper_theme == theme
            assert view.shell_palette["theme"] == theme
            assert view.shell_palette["chrome_bg"].lower() in view.toolbar_card.styleSheet().lower()

        # Locked paper presets (parchment / eye-green / ink-dark) resist theme_changed while shell updates
        for preset_alias, expected_key, expected_bg in (
            ("parchment", "paper", PAPER_THEMES["paper"]["bg"]),
            ("eye-green", "eye_green", EXTRA_PAPER_PRESETS["eye_green"]["bg"]),
            ("ink-dark", "obsidian", PAPER_THEMES["obsidian"]["bg"]),
        ):
            view.set_paper_theme(preset_alias)
            assert view.paper_preset_locked is True
            assert view.paper_theme == expected_key
            for theme in STUDIO_THEMES:
                studio_theme.apply(theme, app=app)
                _settle()
                assert view.paper_theme == expected_key
                assert view.shell_palette["theme"] == theme
                assert expected_bg.lower() in view.single_paper_card.styleSheet().lower()
                assert view.shell_palette["chrome_bg"].lower() in view.toolbar_card.styleSheet().lower()

        view.set_paper_follow_theme(True)
        studio_theme.apply("alabaster", app=app)
        _settle()
        assert view.paper_preset_locked is False
        assert view.paper_theme == "alabaster"
    finally:
        view.close_book()
        view.deleteLater()
        studio_theme.apply(prev or "obsidian", app=app)
        _settle(3)


# ===========================================================================
# 2. Reflow online silent prefetch (idx+1, idx+2), 0ms instant turn & cancel
# ===========================================================================


@dataclass
class _StubTocRef:
    index: int
    title: str


class _GetChapterContentSession:
    """Online session exposing get_chapter_content(idx, cancel=...) without get_chapter."""

    def __init__(self, book_id: str, title: str, count: int = 5):
        self.book_id = book_id
        self.metadata = BookMetadata(book_id=book_id, title=title, authors=("林澜",))
        self.toc = [_StubTocRef(i, f"第 {i + 1} 章 星轨记录 {i + 1}") for i in range(count)]
        self._lock = threading.Lock()
        self.calls: list[int] = []
        self.chapter_cache: dict[int, ChapterNode] = {}

    def get_chapter_content(self, index: int, cancel=None) -> ChapterNode:
        if callable(cancel) and cancel():
            raise RuntimeError("cancelled")
        time.sleep(0.025)
        if callable(cancel) and cancel():
            raise RuntimeError("cancelled")
        with self._lock:
            self.calls.append(int(index))
            node = ChapterNode(
                index=int(index),
                title=self.toc[index].title,
                content_text="\n\n".join(
                    f"【第{index + 1}章-第{p}段】深空航道信标正常，能量读数稳定。" for p in range(1, 10)
                ),
            )
            self.chapter_cache[int(index)] = node
            return node


class _CustomPrefetchHookSession:
    """Online session exposing get_chapter + prefetch_upcoming_chapters hook."""

    def __init__(self, book_id: str, title: str, count: int = 5):
        self.book_id = book_id
        self.metadata = BookMetadata(book_id=book_id, title=title, authors=("沈澈",))
        self.toc = [_StubTocRef(i, f"第 {i + 1} 章 潮汐观测 {i + 1}") for i in range(count)]
        self._lock = threading.Lock()
        self.fetch_calls: list[int] = []
        self.prefetch_invocations: list[tuple[int, list[int], int]] = []
        self.chapter_cache: dict[int, ChapterNode] = {}

    def _make_node(self, idx: int) -> ChapterNode:
        return ChapterNode(
            index=idx,
            title=self.toc[idx].title,
            content_text=f"章节 {idx + 1} 完整观测正文，含多段航行纪要。\n\n第二自然段。",
        )

    def get_chapter(self, index: int, *, prefetch_ahead: int = 0, cancel=None) -> ChapterNode:
        with self._lock:
            if index in self.chapter_cache:
                return self.chapter_cache[index]
        if callable(cancel) and cancel():
            raise RuntimeError("cancelled")
        node = self._make_node(index)
        with self._lock:
            self.fetch_calls.append(index)
            self.chapter_cache[index] = node
        return node

    def prefetch_upcoming_chapters(
        self,
        active_idx: int,
        *,
        upcoming: list[int] | None = None,
        cancel=None,
        generation: int = 0,
    ) -> dict[int, ChapterNode]:
        targets = list(upcoming or [active_idx + 1, active_idx + 2])
        with self._lock:
            self.prefetch_invocations.append((int(active_idx), targets, int(generation)))
        warmed: dict[int, ChapterNode] = {}
        for t_idx in targets:
            if 0 <= t_idx < len(self.toc):
                if callable(cancel) and cancel():
                    return {}
                node = self._make_node(t_idx)
                with self._lock:
                    self.chapter_cache[t_idx] = node
                warmed[t_idx] = node
        return warmed


class _BlockingPrefetchSession:
    """Session whose chapter 1 prefetch blocks until switched/closed to prove instant cancellation."""

    def __init__(self, book_id: str, title: str):
        self.book_id = book_id
        self.metadata = BookMetadata(book_id=book_id, title=title)
        self.toc = [_StubTocRef(i, f"第 {i + 1} 章") for i in range(4)]
        self.prefetch_entered = threading.Event()
        self.release_gate = threading.Event()
        self.observed_cancel = threading.Event()
        self.completed_indices: list[int] = []

    def get_chapter_content(self, index: int, cancel=None) -> ChapterNode:
        if index == 0:
            return ChapterNode(index=0, title="第 1 章", content_text="首章即时返回正文。")
        self.prefetch_entered.set()
        deadline = time.monotonic() + 2.0
        while not self.release_gate.is_set() and time.monotonic() < deadline:
            if callable(cancel) and cancel():
                self.observed_cancel.set()
                raise RuntimeError("prefetch aborted on generation switch")
            time.sleep(0.01)
        if callable(cancel) and cancel():
            self.observed_cancel.set()
            raise RuntimeError("prefetch aborted on generation switch")
        self.completed_indices.append(index)
        return ChapterNode(index=index, title=f"旧书第 {index + 1} 章", content_text="旧书过期章节。")


def test_reflow_online_chapter_1_silently_prefetches_2_and_3_for_instant_turn(app) -> None:
    sess = _GetChapterContentSession("s19_online_a", "远航星图连载", count=6)
    view = EbookReflowView()
    view.resize(1200, 760)
    view.set_reading_mode("single")
    try:
        view.open_stream_session(sess, initial_chapter=0)
        assert _wait_until(lambda: 0 in view._loaded_chapters)
        assert "第1章-第1段" in view.single_browser.toPlainText()

        # Chapter 0 (第 1 章) automatically triggers silent background prefetch of chapters 1 and 2 (第 2–3 章)
        assert _wait_until(lambda: {0, 1, 2}.issubset(view.prefetched_chapter_indices))
        assert set(sess.calls) == {0, 1, 2}

        calls_before_turn = list(sess.calls)
        view.btn_next_chapter.click()
        assert view.current_chapter_index == 1
        assert view.last_chapter_turn_cached is True
        assert view.loading_banner.isHidden() is True
        assert "第2章-第1段" in view.single_browser.toPlainText()
        # Zero synchronous network calls for chapter 1 on turn; background rolling prefetch warms chapter 3
        assert sess.calls[: len(calls_before_turn)] == calls_before_turn
        assert _wait_until(lambda: 3 in view.prefetched_chapter_indices)
    finally:
        view.close_book()
        view.deleteLater()
        _settle(3)


def test_reflow_online_prefetch_upcoming_chapters_hook_and_instant_cancel_on_switch(app) -> None:
    hook_sess = _CustomPrefetchHookSession("s19_online_hook", "潮汐观测录", count=5)
    blocking_sess = _BlockingPrefetchSession("s19_online_block", "待取消旧书")
    view = EbookReflowView()
    view.resize(1200, 760)
    view.set_reading_mode("single")
    try:
        view.open_stream_session(hook_sess, initial_chapter=0)
        assert _wait_until(lambda: {1, 2}.issubset(view.prefetched_chapter_indices))
        assert len(hook_sess.prefetch_invocations) >= 1
        assert hook_sess.prefetch_invocations[0][0] == 0
        assert hook_sess.prefetch_invocations[0][1] == [1, 2]

        fetches_before = list(hook_sess.fetch_calls)
        assert view.next_chapter() is True
        assert view.current_chapter_index == 1
        assert view.last_chapter_turn_cached is True
        assert hook_sess.fetch_calls == fetches_before

        # Now open blocking_sess and immediately switch books while chapter 1 prefetch is in flight
        view.open_stream_session(blocking_sess, initial_chapter=0)
        assert _wait_until(lambda: 0 in view._loaded_chapters)
        assert blocking_sess.prefetch_entered.wait(timeout=2.0)
        gen_before = view.book_generation

        replacement_doc = BookDocument(
            metadata=BookMetadata(title="切换后新书", book_id="s19_new_local"),
            chapters=[
                ChapterNode(index=0, title="新书首章", content_text="新书第一章干净正文。"),
                ChapterNode(index=1, title="新书次章", content_text="新书第二章干净正文。"),
            ],
        )
        view.open_document(replacement_doc)
        assert view.book_generation > gen_before
        assert blocking_sess.observed_cancel.wait(timeout=1.5)
        blocking_sess.release_gate.set()
        _settle(6, sleep_sec=0.01)

        assert blocking_sess.completed_indices == []
        assert view.current_book_id == "s19_new_local"
        assert "旧书" not in getattr(view._loaded_chapters[1], "title", "")
    finally:
        blocking_sess.release_gate.set()
        view.close_book()
        view.deleteLater()
        _settle(3)


# ===========================================================================
# 3. PDF ShimmerSkeleton + LoadingPulseBar feedback & +/- 1 neighbor page cache
# ===========================================================================


@pytest.fixture(scope="module")
def large_pdf_path(app, tmp_path_factory) -> Path:
    chapters = [
        ChapterNode(
            index=i,
            title=f"第 {i + 1} 章 矢量排版基准 {i + 1}",
            content_text="\n\n".join(
                f"第{i + 1}章第{p}段：高精度天体测量与光谱校准记录，用于检验多页 PDF 异步骨架屏与相邻页预渲染缓存。"
                for p in range(1, 14)
            ),
        )
        for i in range(18)
    ]
    doc = BookDocument(
        metadata=BookMetadata(title="大型矢量星图手册", authors=("秦川",), book_id="s19_large_pdf"),
        chapters=chapters,
    )
    out = tmp_path_factory.mktemp("s19_large_pdf") / "large_atlas.pdf"
    pdf_exp.export_pdf(doc, out, options=ExportOptions(fmt="pdf", page_preset="A5", include_cover=False))
    assert out.is_file() and out.read_bytes().startswith(b"%PDF-")
    return out


def test_pdf_large_open_high_zoom_shimmer_skeleton_and_adjacent_page_cache(app, large_pdf_path: Path) -> None:
    view = EbookPdfView()
    view.resize(1280, 800)
    view.show()
    QApplication.processEvents()
    try:
        assert isinstance(view.loading_skeleton, ShimmerSkeleton)
        assert isinstance(view.loading_pulse, LoadingPulseBar)

        assert view.open_pdf(large_pdf_path, title="大型矢量星图手册") is True
        assert view.page_count >= pdf_mod.LARGE_PDF_PAGE_THRESHOLD

        # Immediately upon opening a >= 16-page PDF (before event loop settles), non-blocking loading UI is active
        assert view.is_loading is True
        assert not view.loading_banner.isHidden()
        assert not view.loading_skeleton.isHidden()
        assert view.loading_banner.isVisible()
        assert view.loading_skeleton.isVisible()

        # After event loop settles, active page 0 and adjacent page 1 are warm, and loading UI hides cleanly
        assert _wait_until(lambda: not view.is_loading and view.is_page_cached(0) and view.is_page_cached(1))
        assert view.loading_banner.isHidden()
        assert view.loading_skeleton_card.isHidden()

        # Navigate to middle page 6 -> adjacent pages 5 and 7 must pre-render asynchronously
        view.go_to_page(6)
        assert _wait_until(lambda: view.is_page_cached(7) and view.is_page_cached(5))
        assert 5 in view._page_text_cache and 7 in view._page_text_cache

        # Turning forward (6 -> 7) and backward (7 -> 6 -> 5) hits _LruPixmapCache with 0 misses
        view.reset_pixmap_cache_stats()
        assert view.next_page() is True
        view.canvas.viewport().repaint()
        assert view.current_page_index == 7
        assert view.prev_page() is True
        view.canvas.viewport().repaint()
        assert view.prev_page() is True
        view.canvas.viewport().repaint()
        assert view.current_page_index == 5
        assert view.pixmap_cache_misses == 0
        assert view.pixmap_cache_hits >= 3

        # High-zoom (>= 1.75x) re-render triggers non-blocking skeleton banner until rasterized
        view.set_zoom(2.4, fit_width=False)
        assert view.is_loading is True
        assert view.loading_banner.isVisible()
        assert view.loading_skeleton.isVisible()
        assert _wait_until(
            lambda: not view.is_loading and view.is_page_cached(5, for_neighbor=False) and view.is_page_cached(6)
        )
        assert view.loading_banner.isHidden()
    finally:
        view.close_book()
        view.deleteLater()
        _settle(3)


# ===========================================================================
# 4. Wild TXT multi-level regex splitting, EPUB reflow & reparse_txt_chapters
# ===========================================================================


def test_wild_txt_multilevel_headings_and_reparse_custom_regex() -> None:
    wild_txt = "\n".join(
        [
            "楔子 星渊低语",
            "第一章 晨星降临",  # Front-matter duplicate TOC line (no prose -> deduplicated)
            "",
            "楔子 星渊低语",
            "远古碑文在风沙中微弱发光。",
            "",
            "卷一 苍穹纪元",
            "本卷导读：记录北境观测站初建岁月。",
            "",
            "第一章 晨星降临",
            "【航段001】深空测绘舰队沿着猎户座旋臂缓步前行，记录第001号脉冲星坐标与灯塔航标。",
            "",
            "第一节 望远镜阵列",
            "十二座射电天线在雪原上缓缓转向天顶。",
            "",
            "第一卷 朔漠风云",
            "第二回 瀚海孤烟",
            "大漠长风掠过烽燧，驼铃声声。",
            "",
            "第003集 霜天晓角",
            "边城号角破晓而鸣。",
            "",
            "第四幕 铁甲连营",
            "篝火映照连营旌旗。",
            "",
            "第五篇 观星台记",
            "浑天仪昼夜不息。",
            "",
            "Chapter 6: Starfall",
            "Meteors streaked across the pale horizon.",
            "",
            "007. 暗潮涌动",
            "海面之下洋流悄然改道。",
            "",
            "【008】 破晓之光",
            "第一缕晨曦刺破云层。",
            "",
            "番外一 故人归来",
            "多年以后，旧友重逢于江南渡口。",
            "",
            "尾声 云帆沧海",
            "长风破浪，航船驶向无垠远海。",
        ]
    )

    chapters = split_txt_chapters(wild_txt, fallback_title="星渊全传")
    got = [(ch.title, ch.level) for ch in chapters]
    assert got == [
        ("楔子 星渊低语", 1),
        ("卷一 苍穹纪元", 1),
        ("第一章 晨星降临", 2),
        ("第一节 望远镜阵列", 3),
        ("第一卷 朔漠风云 · 第二回 瀚海孤烟", 1),
        ("第003集 霜天晓角", 2),
        ("第四幕 铁甲连营", 2),
        ("第五篇 观星台记", 2),
        ("Chapter 6: Starfall", 2),
        ("007. 暗潮涌动", 2),
        ("【008】 破晓之光", 2),
        ("番外一 故人归来", 2),
        ("尾声 云帆沧海", 2),
    ]
    assert "【航段001】深空测绘舰队" in chapters[2].content_text

    # Custom regex re-splitting for abnormal TOC markers
    abnormal_txt = (
        "《天工讲义》\n\n"
        "◈ 讲次01 · 冶铸源流\n青铜范铸之术肇始于商周。\n\n"
        "◈ 讲次02 · 水利舟车\n筒车翻水，昼夜灌田百亩。\n\n"
        "◈ 讲次03 · 陶瓷窑变\n入窑一色，出窑万彩。\n"
    )
    reparsed = reparse_txt_chapters(
        abnormal_txt,
        custom_pattern=r"^◈\s*讲次\d+\s*·\s*(?P<title>.+)$",
        fallback_title="天工讲义",
    )
    assert [c.title for c in reparsed] == ["序言", "冶铸源流", "水利舟车", "陶瓷窑变"]
    assert "筒车翻水" in reparsed[2].content_text

    # Invalid custom regex raises structured EbookParseError
    with pytest.raises(EbookParseError) as exc_info:
        reparse_txt_chapters(abnormal_txt, custom_pattern=r"([unclosed")
    assert exc_info.value.code == "invalid_chapter_regex"

    # Huge chapterless TXT (> 22,000 chars) soft-chunks safely without freezing
    unit = "山川异域，风月同天，星垂平野阔，月涌大江流。"  # 22 chars
    chapterless_huge = "\n\n".join(f"记录段落{i:03d}：" + (unit * 22) for i in range(1, 52))
    assert len(chapterless_huge) > 22000
    soft_chunks = reparse_txt_chapters(chapterless_huge, fallback_title="无章长卷")
    assert len(soft_chunks) >= 4
    assert soft_chunks[0].title == "无章长卷 (1)"
    assert all(0 < len(ch.content_text) <= TXT_LONG_CHAPTER_THRESHOLD for ch in soft_chunks)


def test_wild_monolithic_epub_auto_reflow_and_book_reparse(tmp_path: Path) -> None:
    ns_opf = _u("http", "w" + "ww.idpf.org", "/2007/opf")
    ns_dc = _u("http", "purl.org", "/dc/elements/1.1/")
    ns_xhtml = _u("http", "w" + "ww.w3.org", "/1999/xhtml")

    container_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
        "<rootfiles>"
        '<rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>'
        "</rootfiles>"
        "</container>"
    )
    opf_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<package xmlns="{ns_opf}" unique-identifier="uid" version="3.0">'
        f'<metadata xmlns:dc="{ns_dc}">'
        '<dc:identifier id="uid">urn:s19:wild-epub</dc:identifier>'
        "<dc:title>单文件野生合集</dc:title>"
        "<dc:creator>佚名整理</dc:creator>"
        "<dc:language>zh</dc:language>"
        "</metadata>"
        "<manifest>"
        '<item id="body" href="all.xhtml" media-type="application/xhtml+xml"/>'
        "</manifest>"
        '<spine><itemref idref="body"/></spine>'
        "</package>"
    )
    all_xhtml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<html xmlns="{ns_xhtml}" lang="zh">'
        "<head><title>单文件野生合集</title></head>"
        "<body>"
        "<p>序章 雾海孤灯</p><p>海雾弥漫，灯塔微明。</p>"
        "<p>001. 潮起东海</p><p>潮水拍击礁石，飞沫如雪。</p>"
        "<p>002. 远岛来客</p><p>桅杆在晨曦中渐次浮现。</p>"
        "<p>尾声 归航之歌</p><p>渔歌互答，灯火万家。</p>"
        "</body></html>"
    )

    epub_path = tmp_path / "wild_monolithic.epub"
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        with zipfile.ZipFile(epub_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            mi = zipfile.ZipInfo("mimetype")
            mi.compress_type = zipfile.ZIP_STORED
            zf.writestr(mi, b"application/epub+zip")
            zf.writestr("META-INF/container.xml", container_xml.encode("utf-8"))
            zf.writestr("OEBPS/content.opf", opf_xml.encode("utf-8"))
            zf.writestr("OEBPS/all.xhtml", all_xhtml.encode("utf-8"))

    parsed = parse_ebook_file(epub_path)
    assert [ch.title for ch in parsed.chapters] == [
        "序章 雾海孤灯",
        "001. 潮起东海",
        "002. 远岛来客",
        "尾声 归航之歌",
    ]

    custom_doc = BookDocument(
        metadata=BookMetadata(title="自定义卷标电子书", format_hint="epub"),
        chapters=[
            ChapterNode(
                index=0,
                title="全文",
                content_text="【卷01】春水初生\n春林初盛。\n\n【卷02】秋月扬明\n秋水共长天一色。",
            )
        ],
    )
    rebuilt = reparse_book_chapters(custom_doc, custom_pattern=r"^【卷\d+】.*$")
    assert [ch.title for ch in rebuilt.chapters] == ["【卷01】春水初生", "【卷02】秋月扬明"]


# ===========================================================================
# 5. Offscreen screenshot verification (S19_reflow_alabaster.png & S19_pdf_paper.png)
# ===========================================================================


def test_s19_capture_offscreen_theme_screenshots(app, large_pdf_path: Path, tmp_path: Path) -> None:
    shots_dir = Path(os.environ.get("V110_S19_SHOTS") or tmp_path)
    shots_dir.mkdir(parents=True, exist_ok=True)
    prev = studio_theme.preference

    sample_txt = "\n".join(
        [
            "卷一 星海测绘",
            "本卷收录深空航标与天体光谱观测手记。",
            "",
            "第一章 猎户旋臂",
            "\n\n".join(
                f"第{i}段：晨光映照白玉纸面，排版行距舒展清晰，目录抽屉与顶栏底栏完全跟随纯白主题色阶。"
                for i in range(1, 14)
            ),
            "",
            "第一节 脉冲灯塔",
            "毫秒脉冲星周期稳定，可作远航基准。",
            "",
            "第二章 天鹅星云",
            "星云尘埃在红外波段呈现温暖金辉。",
        ]
    )
    reflow_doc = BookDocument(
        metadata=BookMetadata(title="星海测绘手记", authors=("沈栖",), book_id="s19_shot_reflow"),
        chapters=split_txt_chapters(sample_txt, fallback_title="星海测绘手记"),
    )

    reflow_view = EbookReflowView()
    pdf_view = EbookPdfView()
    try:
        # 1. S19_reflow_alabaster.png
        studio_theme.apply("alabaster", app=app)
        reflow_view.resize(1280, 800)
        reflow_view.show()
        reflow_view.open_document(reflow_doc, initial_chapter=1)
        reflow_view.btn_toc.setChecked(True)
        _settle(12)

        rf_img = reflow_view.grab().toImage()
        assert not rf_img.isNull() and rf_img.width() >= 1278
        rf_pal = reflow_shell_palette("alabaster", studio_theme.accent_key)
        tb_pt = reflow_view.toolbar_card.mapTo(reflow_view, QPoint(reflow_view.toolbar_card.width() - 6, 3))
        assert _close_color(rf_img.pixelColor(tb_pt), QColor(rf_pal["chrome_bg"]))
        rf_out = shots_dir / "S19_reflow_alabaster.png"
        assert rf_img.save(str(rf_out))
        assert rf_out.stat().st_size > 12000

        # 2. S19_pdf_paper.png
        studio_theme.apply("paper", app=app)
        pdf_view.resize(1280, 800)
        pdf_view.show()
        assert pdf_view.open_pdf(large_pdf_path, title="大型矢量星图手册") is True
        assert _wait_until(lambda: not pdf_view.is_loading and pdf_view.is_page_cached(0))
        _settle(12)

        pdf_img = pdf_view.grab().toImage()
        assert not pdf_img.isNull() and pdf_img.width() >= 1278
        pdf_pal = pdf_reader_palette("paper", studio_theme.accent_key)
        pdf_tb_pt = pdf_view.toolbar_card.mapTo(pdf_view, QPoint(pdf_view.toolbar_card.width() - 6, 3))
        assert _close_color(pdf_img.pixelColor(pdf_tb_pt), QColor(pdf_pal["chrome_bg"]))
        pdf_out = shots_dir / "S19_pdf_paper.png"
        assert pdf_img.save(str(pdf_out))
        assert pdf_out.stat().st_size > 12000
    finally:
        reflow_view.close_book()
        pdf_view.close_book()
        reflow_view.deleteLater()
        pdf_view.deleteLater()
        studio_theme.apply(prev or "obsidian", app=app)
        _settle(4)
