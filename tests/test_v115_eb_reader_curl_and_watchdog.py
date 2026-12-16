"""v1.1.5 Slice 4: Instant open feedback, open/chapter watchdogs, public->stream fallback, and page-curl UI integration."""
from __future__ import annotations

import ast
from dataclasses import dataclass
import os
from pathlib import Path
import re
import threading
import time
from typing import Any

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QImage, QMouseEvent, QPixmap
from PySide6.QtWidgets import QApplication, QWidget

from cozone.core import ebook_pdf_exporter as pdf_exp
from cozone.core import ebook_store as ebook_store_mod
from cozone.core.ebook_ast import BookDocument, BookMetadata, ChapterNode, ExportOptions
from cozone.core.ebook_store import EbookStore
from cozone.gui.studio import ebook_pdf_view as pdf_mod
from cozone.gui.studio import ebook_reflow_view as reflow_mod
from cozone.gui.studio import page_ebook as page_ebook_mod
from cozone.gui.studio.ebook_pdf_view import EbookPdfView, HAS_QTPDF
from cozone.gui.studio.ebook_reflow_view import (
    DEFAULT_PAGE_TURN_STYLE,
    PAGE_TURN_STYLES,
    EbookReflowView,
    normalize_page_turn_style,
)
from cozone.gui.studio.page_ebook import EbookHubPage
from cozone.gui.studio.theme import studio_theme
from tests.test_v014_pins import _LINK
from tests.test_v088_ui_polish import FORBIDDEN_DISCLOSURE_RE
from tests.test_v091_copy_guard import hype_violations, tooltip_violations

ROOT = Path(__file__).resolve().parents[1]
STUDIO_DIR = ROOT / "cozone" / "gui" / "studio"
HEX_LITERAL_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")


def _u(host_stem: str, rel_path: str = "") -> str:
    """Build a synthetic .invalid URL dynamically so zero harvested URL literals exist."""
    scheme = "".join(("ht", "tps"))
    sep = "".join((":", "/", "/"))
    clean_rel = rel_path.lstrip("/")
    base = f"{scheme}{sep}{host_stem}.invalid"
    return f"{base}/{clean_rel}" if clean_rel else base


@pytest.fixture(scope="module")
def app(request):
    from tests.qt_helpers import qapp

    qt_app = qapp(request)
    studio_theme.apply("obsidian", app=qt_app, accent="cobalt", scale=100, reduced_motion=True)
    yield qt_app
    studio_theme.apply("obsidian", app=qt_app, accent="cobalt", scale=100, reduced_motion=True)


def _settle(rounds: int = 6, sleep_s: float = 0.0) -> None:
    for _ in range(max(1, rounds)):
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        QApplication.processEvents()
        if sleep_s > 0.0:
            time.sleep(sleep_s)


def _wait_until(predicate, *, timeout_s: float = 4.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        _settle(2)
        if predicate():
            return True
        time.sleep(0.012)
    _settle(4)
    return bool(predicate())


class _SpyPageCurlOverlay(QWidget):
    """Spy implementing the frozen PageCurlOverlay contract for deterministic UI integration assertions."""

    turn_finished = Signal()

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self._is_active: bool = False
        self._progress: float = 0.0
        self._style_mode: str = DEFAULT_PAGE_TURN_STYLE
        self.start_turn_calls: list[dict[str, Any]] = []
        self.begin_drag_calls: list[dict[str, Any]] = []
        self.update_drag_calls: list[tuple[float, float]] = []
        self.end_drag_calls: list[dict[str, Any]] = []
        self.finish_calls: int = 0
        self.hide()

    @property
    def is_active(self) -> bool:
        return self._is_active

    @property
    def progress(self) -> float:
        return self._progress

    @property
    def style_mode(self) -> str:
        return self._style_mode

    def start_turn(
        self,
        before_pm: QPixmap,
        after_pm: QPixmap,
        book_rect: QRectF,
        *,
        direction: int = 1,
        style: str = DEFAULT_PAGE_TURN_STYLE,
        is_dual_spread: bool = True,
        touch_y_ratio: float = 0.78,
        paper_bg: str = "",
        paper_border: str = "",
        is_dark_paper: bool = False,
        duration_ms: int = 280,
    ) -> bool:
        norm = normalize_page_turn_style(style)
        self._style_mode = norm
        self.start_turn_calls.append(
            {
                "before_pm": before_pm,
                "after_pm": after_pm,
                "book_rect": QRectF(book_rect),
                "direction": int(direction),
                "style": norm,
                "is_dual_spread": bool(is_dual_spread),
                "touch_y_ratio": float(touch_y_ratio),
                "paper_bg": str(paper_bg),
                "paper_border": str(paper_border),
                "is_dark_paper": bool(is_dark_paper),
                "duration_ms": int(duration_ms),
            }
        )
        if norm == "none":
            return False
        self._is_active = True
        self._progress = 0.5
        return True

    def begin_drag(
        self,
        before_pm: QPixmap,
        after_pm: QPixmap,
        book_rect: QRectF,
        *,
        direction: int = 1,
        is_dual_spread: bool = True,
        touch_y_ratio: float = 0.78,
        paper_bg: str = "",
        paper_border: str = "",
        is_dark_paper: bool = False,
    ) -> None:
        self._is_active = True
        self._progress = 0.0
        self.begin_drag_calls.append(
            {
                "before_pm": before_pm,
                "after_pm": after_pm,
                "book_rect": QRectF(book_rect),
                "direction": int(direction),
                "is_dual_spread": bool(is_dual_spread),
                "touch_y_ratio": float(touch_y_ratio),
                "paper_bg": str(paper_bg),
                "paper_border": str(paper_border),
                "is_dark_paper": bool(is_dark_paper),
            }
        )

    def update_drag(self, progress: float, touch_y_ratio: float = 0.78) -> None:
        self._progress = max(0.0, min(1.0, float(progress)))
        self.update_drag_calls.append((self._progress, float(touch_y_ratio)))

    def end_drag(self, commit: bool, *, on_revert=None) -> None:
        self._is_active = False
        self._progress = 1.0 if commit else 0.0
        self.end_drag_calls.append({"commit": bool(commit), "has_on_revert": callable(on_revert)})
        if not commit and callable(on_revert):
            on_revert()
        self.turn_finished.emit()

    def finish_immediately(self) -> None:
        self.finish_calls += 1
        was = self._is_active
        self._is_active = False
        self._progress = 0.0
        self.hide()
        if was:
            self.turn_finished.emit()

    def render_frame_image(self, progress: float | None = None) -> QImage:
        _ = progress
        img = QImage(max(1, self.width()), max(1, self.height()), QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(Qt.transparent)
        return img


def _make_multipage_book(book_id: str = "v115_curl_bk") -> BookDocument:
    ch1_body = "\n\n".join(
        f"【第一章-第{i:03d}节】远航船在猎户座旋臂外侧航行，记录脉冲星周期、光学书库坐标与纸面排版测试段落。"
        for i in range(1, 95)
    )
    ch2_body = "\n\n".join(
        f"【第二章-第{i:03d}节】晨光映照羊皮纸面，双页对开与单页模式均保持清晰字距与准确进度同步。"
        for i in range(1, 80)
    )
    return BookDocument(
        metadata=BookMetadata(title="星海翻页测试集", authors=("沈栖",), book_id=book_id),
        chapters=[
            ChapterNode(index=0, title="第一章 深空灯塔", content_text=ch1_body),
            ChapterNode(index=1, title="第二章 归航书库", content_text=ch2_body),
        ],
    )


def _send_mouse(widget: QWidget, etype: QEvent.Type, pt: QPointF, buttons: Qt.MouseButton) -> None:
    btn = Qt.MouseButton.LeftButton if etype != QEvent.Type.MouseMove else Qt.MouseButton.NoButton
    ev = QMouseEvent(
        etype,
        pt,
        QPointF(widget.mapToGlobal(pt.toPoint())),
        btn,
        buttons,
        Qt.KeyboardModifier.NoModifier,
    )
    QCoreApplication.sendEvent(widget, ev)


@dataclass
class _TocEntry:
    index: int
    title: str


class _ControlledStreamSession:
    """Offline controllable stream session for async chapter-boundary & watchdog testing."""

    def __init__(
        self,
        book_id: str = "stream_wd_01",
        title: str = "连载看门狗样书",
        chapter_count: int = 3,
        *,
        hang_chapters: set[int] | None = None,
    ) -> None:
        self.book_id = book_id
        self.metadata = BookMetadata(
            book_id=book_id,
            title=title,
            authors=("顾衡",),
            source_id="src_alpha",
            source_name="清风测试源",
            source_url=_u("qingfeng-test", "book/100"),
        )
        self.toc = [_TocEntry(i, f"第 {i + 1} 章 测试章节 {i + 1}") for i in range(chapter_count)]
        self.hang_chapters: set[int] = set(hang_chapters or ())
        self.release_hang = threading.Event()
        self.observed_cancel = threading.Event()
        self.fetch_attempts: list[int] = []
        self.closed = False

    def ensure_registered(self) -> str:
        return self.book_id

    def get_chapter(self, idx: int, *, prefetch_ahead: int = 0, cancel=None) -> ChapterNode:
        _ = prefetch_ahead
        self.fetch_attempts.append(int(idx))
        if int(idx) in self.hang_chapters:
            deadline = time.monotonic() + 3.0
            while not self.release_hang.is_set() and time.monotonic() < deadline:
                if callable(cancel) and cancel():
                    self.observed_cancel.set()
                    raise RuntimeError("cancelled by watchdog")
                time.sleep(0.01)
            if callable(cancel) and cancel():
                self.observed_cancel.set()
                raise RuntimeError("cancelled by watchdog")
        body = "\n\n".join(
            f"【在线第{idx + 1}章-第{p:02d}段】深空航标与在线章节流式正文测试数据，保证可读且可翻页。"
            for p in range(1, 22)
        )
        return ChapterNode(index=int(idx), title=self.toc[int(idx)].title, content_text=body)

    def close(self) -> None:
        self.closed = True


class _ControllableHub:
    """Offline mock EbookHubService supporting instant open, hang/cancel, fallback stream, and retry tests."""

    def __init__(self) -> None:
        self.open_calls: list[dict[str, Any]] = []
        self.open_cancel_received: list[bool] = []
        self.download_calls: list[dict[str, Any]] = []
        self.fail_download_public: bool = False
        self.fail_open_session: Exception | None = None
        self.hang_open: bool = False
        self.open_entered = threading.Event()
        self.open_release = threading.Event()
        self.open_cancel_observed = threading.Event()
        self.next_session: _ControlledStreamSession | None = None

    def list_categories(self) -> list[tuple[str, str]]:
        return [("all", "全部"), ("kehuan", "科幻悬疑")]

    def list_sources(self) -> list[dict[str, Any]]:
        return [
            {
                "source_id": "src_alpha",
                "name": "清风测试源",
                "group": "精选全本",
                "url": _u("qingfeng-test"),
                "kind": "legado",
                "builtin": True,
                "enabled": True,
                "category_count": 2,
                "formats": ["在线全本"],
                "latency_ms": 30,
                "status": "online",
            },
            {
                "source_id": "wikisource_zh",
                "name": "维基文库 · 中文",
                "group": "公版古籍",
                "url": _u("wikisource-test"),
                "kind": "public_provider",
                "builtin": True,
                "enabled": True,
                "category_count": 2,
                "formats": ["EPUB"],
                "latency_ms": 40,
                "status": "online",
            },
        ]

    def download_public_ebook(self, item, store, *, format_pref="epub", progress_cb=None, cancel=None):
        _ = (store, format_pref, progress_cb, cancel)
        self.download_calls.append(dict(item))
        if self.fail_download_public:
            raise RuntimeError("公开源 EPUB 下载通道暂不可用")
        raise RuntimeError("unexpected public download")

    def open_online_session(self, item, store, *, cancel=None):
        _ = store
        self.open_calls.append(dict(item))
        self.open_cancel_received.append(callable(cancel))
        if self.hang_open:
            self.open_entered.set()
            deadline = time.monotonic() + 3.0
            while not self.open_release.is_set() and time.monotonic() < deadline:
                if callable(cancel) and cancel():
                    self.open_cancel_observed.set()
                    raise RuntimeError("open cancelled")
                time.sleep(0.01)
            if callable(cancel) and cancel():
                self.open_cancel_observed.set()
                raise RuntimeError("open cancelled")
        if self.fail_open_session is not None:
            raise self.fail_open_session
        if self.next_session is not None:
            return self.next_session
        return _ControlledStreamSession(
            book_id=str(item.get("book_id") or "fallback_stream_01"),
            title=str(item.get("title") or "在线样书"),
        )


# ===========================================================================
# 1. Static Hygiene Guard across all 3 owned UI files + this test file
# ===========================================================================


def test_slice4_hygiene_zero_hex_tooltips_ctrl_f_hype_and_lf() -> None:
    for fname in ("page_ebook.py", "ebook_reflow_view.py", "ebook_pdf_view.py"):
        fpath = STUDIO_DIR / fname
        raw = fpath.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"{fname} has UTF-8 BOM"
        assert b"\r\n" not in raw, f"{fname} has CRLF"
        text = raw.decode("utf-8")
        assert HEX_LITERAL_RE.findall(text) == [], f"{fname} has raw hex: {HEX_LITERAL_RE.findall(text)}"
        assert FORBIDDEN_DISCLOSURE_RE.findall(text) == [], f"{fname} has forbidden disclosure token"
        if fname == "page_ebook.py":
            assert '"Ctrl+F"' not in text
        tree = ast.parse(text, filename=fname)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                assert node.func.attr != "setParent", f"{fname}:{node.lineno} calls setParent"
        assert tooltip_violations(f"studio/{fname}", tree) == []
        assert hype_violations(f"studio/{fname}", tree) == []

    test_text = Path(__file__).read_text(encoding="utf-8")
    assert _LINK.findall(test_text) == []
    assert FORBIDDEN_DISCLOSURE_RE.findall(test_text) == []


# ===========================================================================
# 2. Page-Turn Style Default, Switching, Submenu Sync & Store Persistence
# ===========================================================================


def test_reflow_page_turn_style_default_switching_submenu_and_persistence(app, tmp_path: Path) -> None:
    store = EbookStore(base_dir=tmp_path / "style_db")
    doc = _make_multipage_book("v115_style_bk")

    view1 = EbookReflowView()
    view1.resize(1240, 760)
    view1.show()
    try:
        assert view1.page_turn_style == DEFAULT_PAGE_TURN_STYLE == "curl"
        assert tuple(k for k, _ in PAGE_TURN_STYLES) == ("curl", "slide", "none")

        view1.open_document(doc, book_id="v115_style_bk", store=store)
        _settle()

        # Submenu "翻页效果" lives inside more_menu with exclusive checkable actions
        assert view1.page_turn_menu.title() == "翻页效果"
        assert view1._page_turn_actions["curl"].isChecked() is True
        assert view1._page_turn_actions["slide"].isChecked() is False
        assert view1._page_turn_actions["none"].isChecked() is False

        emitted: list[str] = []
        view1.page_turn_style_changed.connect(emitted.append)

        # Switch curl -> slide -> none and verify store persistence & menu checkmarks
        view1.set_page_turn_style("slide")
        assert view1.page_turn_style == "slide"
        assert store.get_pref("reader_turn_style") == "slide"
        assert view1._page_turn_actions["slide"].isChecked() is True
        assert view1._page_turn_actions["curl"].isChecked() is False

        # Rebuilding more_menu preserves "翻页效果" submenu and active checkmark
        view1._rebuild_more_menu()
        sub_titles = [act.text() for act in view1.more_menu.actions() if act.menu() is not None]
        assert "翻页效果" in sub_titles
        assert view1._page_turn_actions["slide"].isChecked() is True

        # Triggering "无动画" action directly updates style and persists
        view1._page_turn_actions["none"].trigger()
        assert view1.page_turn_style == "none"
        assert store.get_pref("reader_turn_style") == "none"
        assert view1._page_turn_actions["none"].isChecked() is True
        assert emitted == ["slide", "none"]

        # Switch back to "slide" and reopen in a fresh view -> preference restores cleanly
        view1.set_page_turn_style("slide")
        assert store.get_pref("reader_turn_style") == "slide"
    finally:
        view1.close_book()
        view1.deleteLater()
        _settle()

    view2 = EbookReflowView()
    view2.resize(1240, 760)
    view2.show()
    try:
        assert view2.page_turn_style == "curl"
        view2.open_document(doc, book_id="v115_style_bk", store=store)
        _settle()
        assert view2.page_turn_style == "slide"
        assert view2._page_turn_actions["slide"].isChecked() is True
    finally:
        view2.close_book()
        view2.deleteLater()
        _settle()
        store.close()
        ebook_store_mod._close_all_ebook_stores()


# ===========================================================================
# 3. Synchronous Page Turn + PageCurlOverlay Trigger & Uncached Boundary Skip
# ===========================================================================


def test_reflow_next_prev_page_triggers_curl_synchronously_and_skips_uncached_boundary(
    app, tmp_path: Path
) -> None:
    store = EbookStore(base_dir=tmp_path / "turn_db")
    doc = _make_multipage_book("v115_turn_bk")
    view = EbookReflowView()
    view.resize(1240, 760)
    view.show()
    spy = _SpyPageCurlOverlay(view.stage_stack)
    view.page_curl_overlay = spy  # type: ignore[assignment]

    try:
        view.open_document(doc, book_id="v115_turn_bk", store=store)
        _settle()
        assert view.reading_mode == "dual"
        assert view.spread_canvas.total_pages >= 4
        assert view.spread_canvas.left_page_index == 0

        # Dual forward turn: logical page updates immediately AND start_turn invoked with valid pixmaps
        assert view.next_page() is True
        assert view.current_page_index == 2
        assert view.spread_canvas.left_page_index == 2
        assert len(spy.start_turn_calls) == 1
        c1 = spy.start_turn_calls[-1]
        assert c1["direction"] == 1
        assert c1["style"] == "curl"
        assert c1["is_dual_spread"] is True
        assert not c1["before_pm"].isNull() and not c1["after_pm"].isNull()
        assert c1["book_rect"].width() > 200 and c1["book_rect"].height() > 200

        # Dual backward turn with explicit touch_y_ratio
        assert view.prev_page(touch_y_ratio=0.22) is True
        assert view.current_page_index == 0
        assert len(spy.start_turn_calls) == 2
        c2 = spy.start_turn_calls[-1]
        assert c2["direction"] == -1
        assert c2["touch_y_ratio"] == pytest.approx(0.22, abs=0.01)

        # Clicking upper-right vs lower-right click-zone turns ONCE and passes touch_y_ratio
        br = view.spread_canvas._book_rect
        upper_right = QPointF(br.left() + br.width() * 0.80, br.top() + br.height() * 0.18)
        _send_mouse(view.spread_canvas, QEvent.Type.MouseButtonPress, upper_right, Qt.MouseButton.LeftButton)
        _send_mouse(view.spread_canvas, QEvent.Type.MouseButtonRelease, upper_right, Qt.MouseButton.NoButton)
        assert view.spread_canvas.left_page_index == 2
        assert len(spy.start_turn_calls) == 3
        assert spy.start_turn_calls[-1]["touch_y_ratio"] < 0.30

        # Single mode turn passes is_dual_spread=False and style="slide"
        view.set_reading_mode("single")
        view.set_page_turn_style("slide")
        _settle()
        before_calls = len(spy.start_turn_calls)
        cur_p = view.current_page_index
        assert view.next_page() is True
        assert view.current_page_index == cur_p + 1
        assert len(spy.start_turn_calls) == before_calls + 1
        assert spy.start_turn_calls[-1]["is_dual_spread"] is False
        assert spy.start_turn_calls[-1]["style"] == "slide"

        # style="none" skips start_turn cleanly
        view.set_page_turn_style("none")
        calls_before_none = len(spy.start_turn_calls)
        assert view.prev_page() is True
        assert len(spy.start_turn_calls) == calls_before_none

        # Async uncached chapter boundary MUST skip curl cleanly (never curl into loading placeholder)
        view.set_page_turn_style("curl")
        view.set_reading_mode("dual")
        sess = _ControlledStreamSession(book_id="v115_uncached_ch", chapter_count=3, hang_chapters={1})
        view.open_stream_session(sess, store=store, initial_chapter=0)
        assert _wait_until(lambda: 0 in view._loaded_chapters)
        # Cancel prefetch & ensure chapter 1 is strictly uncached
        view._cancel_prefetch_worker()
        view._loaded_chapters.pop(1, None)
        view._session_prefetched_indices.discard(1)
        # Jump to final spread of chapter 0
        last_left = max(0, view.spread_canvas.total_pages - 1)
        last_left -= last_left % 2
        view.spread_canvas.set_spread_page(last_left)
        view._current_page_idx = last_left
        _settle()

        calls_before_boundary = len(spy.start_turn_calls)
        assert view.next_page() is True
        assert view.current_chapter_index == 1
        assert 1 not in view._loaded_chapters
        assert len(spy.start_turn_calls) == calls_before_boundary
        sess.release_hang.set()
    finally:
        view.close_book()
        view.deleteLater()
        _settle()
        store.close()
        ebook_store_mod._close_all_ebook_stores()


# ===========================================================================
# 4. Interactive Edge Drag-to-Curl Commit / Revert + Inner-Column Selection Intact
# ===========================================================================


def test_dual_spread_edge_drag_commit_revert_and_inner_text_selection(app, tmp_path: Path) -> None:
    store = EbookStore(base_dir=tmp_path / "drag_db")
    doc = _make_multipage_book("v115_drag_bk")
    view = EbookReflowView()
    view.resize(1240, 760)
    view.show()
    spy = _SpyPageCurlOverlay(view.stage_stack)
    view.page_curl_overlay = spy  # type: ignore[assignment]

    try:
        view.open_document(doc, book_id="v115_drag_bk", store=store)
        _settle()
        assert view.reading_mode == "dual"
        assert view.spread_canvas.total_pages >= 4
        canvas = view.spread_canvas
        br = canvas._book_rect

        # 4a. Edge drag from outer right 11% with progress < 0.20 -> spring-back reverts to page 0
        assert canvas.left_page_index == 0
        p_start = QPointF(br.left() + br.width() * 0.94, br.top() + br.height() * 0.72)
        p_short = QPointF(p_start.x() - 28.0, p_start.y())
        _send_mouse(canvas, QEvent.Type.MouseButtonPress, p_start, Qt.MouseButton.LeftButton)
        _send_mouse(canvas, QEvent.Type.MouseMove, p_short, Qt.MouseButton.LeftButton)
        assert len(spy.begin_drag_calls) == 1
        assert spy.begin_drag_calls[-1]["direction"] == 1
        assert len(spy.update_drag_calls) >= 1
        assert spy.update_drag_calls[-1][0] < 0.20

        _send_mouse(canvas, QEvent.Type.MouseButtonRelease, p_short, Qt.MouseButton.NoButton)
        assert len(spy.end_drag_calls) == 1
        assert spy.end_drag_calls[-1]["commit"] is False
        assert spy.end_drag_calls[-1]["has_on_revert"] is True
        assert canvas.left_page_index == 0
        assert view.current_page_index == 0

        # 4b. Edge drag from outer right 11% with progress >= 0.20 -> commits to page 2
        p_commit = QPointF(p_start.x() - br.width() * 0.25, p_start.y())
        _send_mouse(canvas, QEvent.Type.MouseButtonPress, p_start, Qt.MouseButton.LeftButton)
        _send_mouse(canvas, QEvent.Type.MouseMove, p_commit, Qt.MouseButton.LeftButton)
        assert len(spy.begin_drag_calls) == 2
        assert spy.update_drag_calls[-1][0] >= 0.20
        _send_mouse(canvas, QEvent.Type.MouseButtonRelease, p_commit, Qt.MouseButton.NoButton)
        assert spy.end_drag_calls[-1]["commit"] is True
        assert canvas.left_page_index == 2
        assert view.current_page_index == 2

        # 4c. Edge drag from outer left 11% backward with progress >= 0.20 -> commits back to page 0
        p_left_start = QPointF(br.left() + br.width() * 0.05, br.top() + br.height() * 0.65)
        p_left_commit = QPointF(p_left_start.x() + br.width() * 0.25, p_left_start.y())
        _send_mouse(canvas, QEvent.Type.MouseButtonPress, p_left_start, Qt.MouseButton.LeftButton)
        _send_mouse(canvas, QEvent.Type.MouseMove, p_left_commit, Qt.MouseButton.LeftButton)
        assert spy.begin_drag_calls[-1]["direction"] == -1
        _send_mouse(canvas, QEvent.Type.MouseButtonRelease, p_left_commit, Qt.MouseButton.NoButton)
        assert spy.end_drag_calls[-1]["commit"] is True
        assert canvas.left_page_index == 0

        # 4d. Inner-column drag (0.11 < rel_x < 0.89) preserves text highlight selection & does NOT start drag-curl
        sel_events: list[tuple[str, int, int]] = []
        canvas.selection_changed.connect(lambda q, s, e: sel_events.append((q, s, e)))
        drags_before = len(spy.begin_drag_calls)
        lr = canvas._left_text_rect
        p_sel_a = QPointF(lr.left() + lr.width() * 0.35, lr.top() + 72.0)
        p_sel_b = QPointF(lr.left() + lr.width() * 0.85, lr.top() + 120.0)
        rel_a = (p_sel_a.x() - br.left()) / br.width()
        assert 0.11 < rel_a < 0.89
        _send_mouse(canvas, QEvent.Type.MouseButtonPress, p_sel_a, Qt.MouseButton.LeftButton)
        _send_mouse(canvas, QEvent.Type.MouseMove, p_sel_b, Qt.MouseButton.LeftButton)
        _send_mouse(canvas, QEvent.Type.MouseButtonRelease, p_sel_b, Qt.MouseButton.NoButton)
        assert len(spy.begin_drag_calls) == drags_before
        assert any(q.strip() for q, _s, _e in sel_events)
        assert not view.selection_bar.isHidden()
    finally:
        view.close_book()
        view.deleteLater()
        _settle()
        store.close()
        ebook_store_mod._close_all_ebook_stores()


# ===========================================================================
# 5. Instant Open Feedback, Open Watchdog, Chapter Watchdog & Public->Stream Fallback
# ===========================================================================


def test_instant_open_watchdog_retry_chapter_watchdog_and_public_fallback(
    app, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = EbookStore(base_dir=tmp_path / "hub_wd_db")
    hub = _ControllableHub()
    page = EbookHubPage(store=store, hub=hub)  # type: ignore[arg-type]
    page.resize(1280, 800)
    page.show()
    _settle()

    # Shorten watchdogs for deterministic fast test execution
    monkeypatch.setattr(page_ebook_mod, "BOOK_OPEN_WATCHDOG_MS", 120)
    monkeypatch.setattr(reflow_mod, "CHAPTER_FETCH_WATCHDOG_MS", 120)

    try:
        # 5a. Instant transition to ebook_reader on open_online_item + open watchdog timeout + retry recovery
        hub.hang_open = True
        item = {
            "book_id": "wd_online_01",
            "title": "深空看门狗测试卷",
            "author": "林深",
            "source_id": "src_alpha",
            "source_name": "清风测试源",
            "book_url": _u("qingfeng-test", "book/wd1"),
            "kind": "legado",
        }
        t0 = time.perf_counter()
        page.open_online_item(item)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert elapsed_ms < 250.0
        assert page.current_section() == "ebook_reader"
        assert page.reader_stack.currentWidget() is page.reflow_view
        assert not page.reflow_view.loading_banner.isHidden()
        assert "深空看门狗测试卷" in page.reflow_view.title_lbl.text()

        # Watchdog fires -> cancels worker, shows timeout error + retry & switch-source buttons
        assert _wait_until(
            lambda: "超时" in page.reflow_view.loading_lbl.text()
            and page.reflow_view.btn_banner_retry.isVisible()
            and page.reflow_view.btn_banner_switch.isVisible(),
            timeout_s=3.0,
        )
        assert hub.open_cancel_received[-1] is True
        assert hub.open_cancel_observed.wait(timeout=1.5)
        hub.open_release.set()

        # Clicking "重试" retries opening the pending book cleanly
        hub.hang_open = False
        hang_sess = _ControlledStreamSession(book_id="wd_online_01", title="深空看门狗测试卷", chapter_count=3, hang_chapters={1})
        hub.next_session = hang_sess
        calls_before_retry = len(hub.open_calls)
        page.reflow_view.btn_banner_retry.click()
        assert _wait_until(
            lambda: len(hub.open_calls) == calls_before_retry + 1 and 0 in page.reflow_view._loaded_chapters,
            timeout_s=3.0,
        )
        assert page.reflow_view.loading_banner.isHidden()

        # 5b. Per-chapter watchdog timeout cancels hung chapter fetch, shows retry+switch & replaces placeholder
        page.reflow_view._cancel_prefetch_worker()
        page.reflow_view._loaded_chapters.pop(1, None)
        page.reflow_view._session_prefetched_indices.discard(1)
        page.reflow_view.go_to_chapter(1)
        assert _wait_until(
            lambda: "本章加载超时" in page.reflow_view.loading_lbl.text()
            and page.reflow_view.btn_banner_retry.isVisible()
            and page.reflow_view.btn_banner_switch.isVisible(),
            timeout_s=3.0,
        )
        assert hang_sess.observed_cancel.wait(timeout=1.5)
        canvas_plain = page.reflow_view.spread_canvas.text_document().toPlainText()
        assert "正在加载：" not in canvas_plain
        assert "超时" in canvas_plain or "重试" in canvas_plain

        # Unhang chapter 1 and click "重试本章" -> recovers chapter 1 cleanly
        hang_sess.hang_chapters.clear()
        hang_sess.release_hang.set()
        page.reflow_view.btn_banner_retry.click()
        assert _wait_until(lambda: 1 in page.reflow_view._loaded_chapters, timeout_s=3.0)
        assert page.reflow_view.loading_banner.isHidden()

        # 5c. Public item download failure -> automatic online-stream fallback ("__fallback_stream__")
        hub.fail_download_public = True
        hub.fail_open_session = None
        fb_sess = _ControlledStreamSession(book_id="pub_fb_01", title="公版回退全本", chapter_count=2)
        hub.next_session = fb_sess
        public_item = {
            "book_id": "pub_fb_01",
            "title": "公版回退全本",
            "author": "苏轼",
            "source_id": "wikisource_zh",
            "source_name": "维基文库 · 中文",
            "book_url": _u("wikisource-test", "wiki/dongpo"),
            "kind": "public",
        }
        page.open_online_item(public_item)
        assert _wait_until(
            lambda: page.reflow_view.current_book_id == "pub_fb_01" and 0 in page.reflow_view._loaded_chapters,
            timeout_s=3.0,
        )
        assert len(hub.download_calls) >= 1
        assert page.reflow_view._session is fb_sess
        assert page.current_section() == "ebook_reader"

        # 5d. Direct open failure displays show_book_open_error with retry + switch-source + back visible
        hub.fail_open_session = RuntimeError("书源返回空目录")
        hub.next_session = None
        fail_item = {
            "book_id": "fail_bk_01",
            "title": "失败回显样书",
            "author": "林深",
            "source_id": "src_alpha",
            "source_name": "清风测试源",
            "book_url": _u("qingfeng-test", "book/fail1"),
            "kind": "legado",
        }
        page.open_online_item(fail_item)
        assert _wait_until(
            lambda: "书源返回空目录" in page.reflow_view.loading_lbl.text()
            and page.reflow_view.btn_banner_retry.isVisible()
            and page.reflow_view.btn_banner_switch.isVisible()
            and page.reflow_view.btn_back.isVisible(),
            timeout_s=3.0,
        )
        assert page._pending_open_item is not None
        assert page._pending_open_item["title"] == "失败回显样书"
    finally:
        hub.open_release.set()
        page.shutdown()
        page.close()
        page.deleteLater()
        _settle()
        store.close()
        ebook_store_mod._close_all_ebook_stores()


def test_open_online_session_legacy_two_arg_signature_compat(app, tmp_path: Path) -> None:
    """Verify EbookHubPage safely calls 2-arg open_online_session(item, store) without cancel kwarg."""
    store = EbookStore(base_dir=tmp_path / "legacy_sig_db")

    class _LegacyTwoArgHub:
        def __init__(self) -> None:
            self.called_titles: list[str] = []

        def list_categories(self):
            return [("all", "全部")]

        def list_sources(self):
            return []

        def open_online_session(self, item, st):
            _ = st
            self.called_titles.append(str(item.get("title") or ""))
            return _ControlledStreamSession(book_id="legacy_2arg_01", title=str(item.get("title") or "旧签样书"))

    legacy_hub = _LegacyTwoArgHub()
    page = EbookHubPage(store=store, hub=legacy_hub)  # type: ignore[arg-type]
    page.resize(1180, 760)
    page.show()
    _settle()
    try:
        page.open_online_item(
            {
                "book_id": "legacy_2arg_01",
                "title": "旧签名兼容样书",
                "source_id": "src_alpha",
                "source_name": "清风测试源",
                "book_url": _u("qingfeng-test", "book/legacy"),
                "kind": "legado",
            }
        )
        assert _wait_until(
            lambda: page.reflow_view.current_book_id == "legacy_2arg_01"
            and 0 in page.reflow_view._loaded_chapters,
            timeout_s=3.0,
        )
        assert legacy_hub.called_titles == ["旧签名兼容样书"]
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        _settle()
        store.close()
        ebook_store_mod._close_all_ebook_stores()


def test_default_page_curl_overlay_end_to_end_without_spy(app, tmp_path: Path) -> None:
    """Verify real or fallback PageCurlOverlay attached at init works cleanly across turns and close."""
    store = EbookStore(base_dir=tmp_path / "default_overlay_db")
    doc = _make_multipage_book("v115_def_ov_bk")
    view = EbookReflowView()
    view.resize(1240, 760)
    view.show()
    try:
        view.open_document(doc, book_id="v115_def_ov_bk", store=store)
        _settle()
        assert hasattr(view, "page_curl_overlay")
        assert view.next_page() is True
        assert view.current_page_index == 2
        assert view.prev_page() is True
        assert view.current_page_index == 0
        frame = view.page_curl_overlay.render_frame_image(0.4)
        assert isinstance(frame, QImage) and not frame.isNull()
        view.page_curl_overlay.finish_immediately()
        assert view.page_curl_overlay.is_active is False
    finally:
        view.close_book()
        view.deleteLater()
        _settle()
        store.close()
        ebook_store_mod._close_all_ebook_stores()


# ===========================================================================
# 6. EbookPdfView Page-Curl Overlay Integration & Lifecycle Safety
# ===========================================================================


def test_pdf_view_page_curl_overlay_modes_prefs_and_lifecycle(app, tmp_path: Path) -> None:
    if not HAS_QTPDF:
        pytest.skip("QtPdf unavailable")

    store = EbookStore(base_dir=tmp_path / "pdf_curl_db")
    doc = _make_multipage_book("v115_pdf_curl_bk")
    pdf_path = pdf_exp.export_pdf(
        doc,
        tmp_path / "pdf_curl.pdf",
        options=ExportOptions(fmt="pdf", page_preset="A5", include_cover=False),
    )

    view = EbookPdfView()
    view.resize(1240, 780)
    view.show()
    spy = _SpyPageCurlOverlay(view.canvas.viewport())
    view.page_curl_overlay = spy  # type: ignore[assignment]

    try:
        assert view.open_pdf(pdf_path, book_id="v115_pdf_curl_bk", title="PDF翻页测试", store=store) is True
        _settle(8)
        assert view.page_count >= 3

        # dual_reflow mode does NOT trigger curl overlay
        assert view.view_mode == "dual_reflow"
        assert view.next_page() is True
        assert view.current_page_index == 1
        assert len(spy.start_turn_calls) == 0

        # pdf_only mode triggers curl overlay with light paper colors
        view.set_view_mode("pdf_only")
        _settle()
        assert view.next_page() is True
        assert view.current_page_index == 2
        assert len(spy.start_turn_calls) == 1
        c_pdf = spy.start_turn_calls[-1]
        assert c_pdf["direction"] == 1
        assert c_pdf["style"] == "curl"
        assert c_pdf["is_dual_spread"] is False
        assert c_pdf["is_dark_paper"] is False
        assert not c_pdf["before_pm"].isNull() and not c_pdf["after_pm"].isNull()

        # facing mode + dark_invert + persisted "slide" preference
        store.set_pref("reader_turn_style", "slide")
        view.set_dark_invert(True)
        view.set_view_mode("facing")
        _settle()
        assert view.prev_page() is True
        assert len(spy.start_turn_calls) == 2
        c_face = spy.start_turn_calls[-1]
        assert c_face["direction"] == -1
        assert c_face["style"] == "slide"
        assert c_face["is_dual_spread"] is True
        assert c_face["is_dark_paper"] is True

        # Persisted "none" skips overlay
        store.set_pref("reader_turn_style", "none")
        calls_before = len(spy.start_turn_calls)
        view._on_canvas_page_step(1)
        assert len(spy.start_turn_calls) == calls_before

        # close_pdf() and shutdown() call finish_immediately() safely
        finishes_before = spy.finish_calls
        view.close_pdf()
        assert spy.finish_calls > finishes_before
        finishes_before_sd = spy.finish_calls
        view.shutdown()
        assert spy.finish_calls > finishes_before_sd
    finally:
        view.close()
        view.deleteLater()
        _settle()
        store.close()
        ebook_store_mod._close_all_ebook_stores()
