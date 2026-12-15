"""COZONE Studio v1.1.5 S19: Ebook Reader ergonomics, WCAG deduplication, ETA footer, eye-care preview, and PDF jump-back."""
from __future__ import annotations

import ast
import os
from pathlib import Path
import re

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QColor, QEnterEvent, QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from cozone.core import ebook_pdf_exporter as pdf_exp
from cozone.core import ebook_store as ebook_store_mod
from cozone.core.ebook_ast import BookDocument, BookMetadata, ChapterNode, ExportOptions
from cozone.core.ebook_store import EbookStore
from cozone.gui.studio import ebook_pdf_view as pdf_mod
from cozone.gui.studio import ebook_reflow_view as reflow_mod
from cozone.gui.studio import ebook_widgets as widgets_mod
from cozone.gui.studio import theme as theme_mod
from cozone.gui.studio.ebook_pdf_view import EbookPdfView, HAS_QTPDF, pdf_reader_palette
from cozone.gui.studio.ebook_reflow_view import (
    EXTRA_PAPER_PRESETS,
    PAPER_THEMES,
    READING_CHARS_PER_MIN,
    EbookReflowView,
    estimate_remaining_minutes,
    format_reader_footer_status,
)
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme
from tests.test_v014_pins import _LINK
from tests.test_v088_ui_polish import FORBIDDEN_DISCLOSURE_RE

ROOT = Path(__file__).resolve().parents[1]
REFLOW_SRC = ROOT / "cozone" / "gui" / "studio" / "ebook_reflow_view.py"
PDF_SRC = ROOT / "cozone" / "gui" / "studio" / "ebook_pdf_view.py"
WIDGETS_SRC = ROOT / "cozone" / "gui" / "studio" / "ebook_widgets.py"
HEX_LITERAL_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")


@pytest.fixture(scope="module")
def app(request):
    from tests.qt_helpers import qapp

    qt_app = qapp(request)
    studio_theme.apply("obsidian", app=qt_app, accent="cobalt", scale=100, reduced_motion=True)
    yield qt_app
    studio_theme.apply("obsidian", app=qt_app, accent="cobalt", scale=100, reduced_motion=True)


def _settle(rounds: int = 6) -> None:
    for _ in range(max(1, rounds)):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        QApplication.processEvents()


def _dominant_bg(widget, margin: int = 4) -> QColor:
    img = widget.grab().toImage()
    x0 = max(0, margin)
    y0 = max(0, margin)
    x1 = max(x0 + 1, img.width() - margin)
    y1 = max(y0 + 1, img.height() - margin)
    counts: dict[int, int] = {}
    for yy in range(y0, y1, 2):
        for xx in range(x0, x1, 2):
            rgb = img.pixel(xx, yy) & 0x00FFFFFF
            counts[rgb] = counts.get(rgb, 0) + 1
    dom = max(counts.items(), key=lambda kv: kv[1])[0]
    return QColor((dom >> 16) & 0xFF, (dom >> 8) & 0xFF, dom & 0xFF)


def _close_color(a: QColor, b: QColor, tol: int = 12) -> bool:
    return (
        abs(a.red() - b.red()) <= tol
        and abs(a.green() - b.green()) <= tol
        and abs(a.blue() - b.blue()) <= tol
    )


def _sample_rich_book(book_id: str = "s19_v115_book") -> BookDocument:
    ch1 = "\n\n".join(
        f"【观测第{i:03d}节】星舰穿过猎户座旋臂，记录航标参数与深空脉冲频率，确保每页排版舒展清晰。"
        for i in range(1, 75)
    )
    ch2 = "\n\n".join(
        f"【归航第{i:03d}节】白玉书页与护眼纸面平滑切换，所有批注、书签与阅读进度严格保持连贯。"
        for i in range(1, 60)
    )
    return BookDocument(
        metadata=BookMetadata(title="星海阅读手记", authors=("沈栖",), book_id=book_id),
        chapters=[
            ChapterNode(index=0, title="第一章 猎户旋臂", content_text=ch1),
            ChapterNode(index=1, title="第二章 归航灯塔", content_text=ch2),
        ],
    )


@pytest.fixture(scope="module")
def sample_pdf_path(app, tmp_path_factory) -> Path:
    chapters = [
        ChapterNode(
            index=i,
            title=f"第 {i + 1} 章 矢量测绘 {i + 1}",
            content_text="\n\n".join(
                f"第{i + 1}章第{p}段：矢量排版测试正文，记录星图坐标与航道灯塔校准参数。"
                for p in range(1, 12)
            ),
        )
        for i in range(10)
    ]
    doc = BookDocument(
        metadata=BookMetadata(title="矢量测绘年鉴", authors=("秦川",), book_id="s19_v115_pdf"),
        chapters=chapters,
    )
    out = tmp_path_factory.mktemp("s19_v115_pdf") / "atlas_v115.pdf"
    pdf_exp.export_pdf(
        doc,
        out,
        options=ExportOptions(fmt="pdf", page_preset="A5", include_cover=True, include_toc=True),
    )
    assert out.is_file() and out.read_bytes().startswith(b"%PDF-")
    return out


# ===========================================================================
# 1. Zero #hex, Tooltip <= 20 chars, Disclosure Clean & WCAG Deduplication
# ===========================================================================


def test_owned_sources_and_tests_zero_hex_tooltips_and_disclosure_clean() -> None:
    for path in (REFLOW_SRC, PDF_SRC, WIDGETS_SRC):
        src = path.read_text(encoding="utf-8")
        assert HEX_LITERAL_RE.findall(src) == [], f"hex literal found in {path.name}"
        assert FORBIDDEN_DISCLOSURE_RE.findall(src) == [], f"disclosure hit in {path.name}"
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "setToolTip"
                and node.args
            ):
                arg = node.args[-1]
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    assert len(re.sub(r"\s+", "", arg.value)) <= 20, f"{path.name}:{node.lineno} {arg.value!r}"
    test_src = Path(__file__).read_text(encoding="utf-8")
    assert _LINK.findall(test_src) == []
    assert FORBIDDEN_DISCLOSURE_RE.findall(test_src) == []


def test_wcag_contrast_deduplicated_with_safe_fallback_and_theme_delegation(monkeypatch) -> None:
    # 1. All module-level callable aliases strictly preserved across all 3 owned modules
    for mod in (widgets_mod, reflow_mod, pdf_mod):
        for attr in ("_srgb_luminance", "_wcag_contrast", "_ensure_min_contrast", "contrast_ratio"):
            fn = getattr(mod, attr, None)
            assert callable(fn), f"{mod.__name__}.{attr} must remain callable"

    # 2. reflow & pdf delegate directly to canonical ebook_widgets callables (zero duplicate definitions)
    assert reflow_mod._srgb_luminance is widgets_mod._srgb_luminance
    assert reflow_mod._wcag_contrast is widgets_mod._wcag_contrast
    assert reflow_mod._ensure_min_contrast is widgets_mod._ensure_min_contrast
    assert reflow_mod.contrast_ratio is widgets_mod.contrast_ratio

    assert pdf_mod._srgb_luminance is widgets_mod._srgb_luminance
    assert pdf_mod._wcag_contrast is widgets_mod._wcag_contrast
    assert pdf_mod._ensure_min_contrast is widgets_mod._ensure_min_contrast
    assert pdf_mod.contrast_ratio is widgets_mod.contrast_ratio

    for path in (REFLOW_SRC, PDF_SRC):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        top_defs = {n.name for n in tree.body if isinstance(n, ast.FunctionDef)}
        assert "contrast_ratio" not in top_defs, f"duplicate contrast_ratio def in {path.name}"
        assert "_ensure_min_contrast" not in top_defs, f"duplicate _ensure_min_contrast def in {path.name}"
        assert "_wcag_contrast" not in top_defs, f"duplicate _wcag_contrast def in {path.name}"
        assert "_srgb_luminance" not in top_defs, f"duplicate _srgb_luminance def in {path.name}"

    # 3. Safe fallback behavior (even when theme helpers are absent)
    monkeypatch.delattr(theme_mod, "relative_luminance", raising=False)
    monkeypatch.delattr(theme_mod, "wcag_contrast_ratio", raising=False)
    white = QColor(255, 255, 255)
    black = QColor(0, 0, 0)
    assert widgets_mod._srgb_luminance(white) == pytest.approx(1.0, abs=1e-6)
    assert widgets_mod._srgb_luminance(black) == pytest.approx(0.0, abs=1e-6)
    assert widgets_mod._wcag_contrast(white, black) == pytest.approx(21.0, abs=1e-4)
    assert reflow_mod.contrast_ratio(white.name(), black.name()) == pytest.approx(21.0, abs=1e-4)
    assert pdf_mod._ensure_min_contrast(white.name(), white.name(), black.name()) == black.name()
    assert pdf_mod._ensure_min_contrast(black.name(), white.name(), white.name()) == black.name()

    # 4. Live delegation when theme.py canonical WCAG helpers exist (post-s03 merge)
    calls: list[tuple[str, object]] = []

    def _fake_rel_lum(c):
        calls.append(("lum", c))
        return 0.42

    def _fake_wcag(a, b):
        calls.append(("wcag", (a, b)))
        return 7.77

    monkeypatch.setattr(theme_mod, "relative_luminance", _fake_rel_lum, raising=False)
    monkeypatch.setattr(theme_mod, "wcag_contrast_ratio", _fake_wcag, raising=False)
    assert widgets_mod._srgb_luminance(white) == pytest.approx(0.42)
    assert reflow_mod.contrast_ratio(white.name(), black.name()) == pytest.approx(7.77)
    assert pdf_mod._ensure_min_contrast(white.name(), white.name(), black.name(), min_ratio=4.5) == white.name()
    assert any(tag == "lum" for tag, _ in calls)
    assert any(tag == "wcag" for tag, _ in calls)


# ===========================================================================
# 2. Reflow Footer Telemetry: "本章 X/Y · 全书 Z% · 约剩 N 分钟"
# ===========================================================================


def test_eta_and_footer_formatter_math_and_unknown_omission() -> None:
    assert READING_CHARS_PER_MIN == 450
    assert estimate_remaining_minutes(None) is None
    assert estimate_remaining_minutes(0) is None
    assert estimate_remaining_minutes(-10) is None
    assert estimate_remaining_minutes(120) == 1
    assert estimate_remaining_minutes(450) == 1
    assert estimate_remaining_minutes(451) == 2
    assert estimate_remaining_minutes(1350) == 3

    assert format_reader_footer_status(2, 8, 34.6, 5) == "本章 2/8 · 全书 35% · 约剩 5 分钟"
    assert format_reader_footer_status(1, 1, 10.0, None) == "本章 1/1 · 全书 10%"
    assert "约剩" not in format_reader_footer_status(1, 1, 10.0, None)


def test_reflow_footer_displays_chapter_pages_book_pct_and_eta_across_modes(app, tmp_path) -> None:
    store = EbookStore(base_dir=tmp_path / "eta_db")
    doc = _sample_rich_book("s19_eta_bk")
    view = EbookReflowView()
    view.resize(1220, 760)
    view.show()
    try:
        view.open_document(doc, book_id="s19_eta_bk", store=store)
        _settle()

        # Dual mode: "本章 X/Y · 全书 Z% · 约剩 N 分钟"
        assert view.reading_mode == "dual"
        m_dual = re.fullmatch(r"本章 (\d+)/(\d+) · 全书 (\d+)% · 约剩 (\d+) 分钟", view.progress_lbl.text())
        assert m_dual is not None, f"unexpected dual footer: {view.progress_lbl.text()!r}"
        x0, y0, pct0, eta0 = map(int, m_dual.groups())
        assert x0 == 1 and y0 >= 2 and eta0 >= 1

        # Turning forward in dual mode advances X and reduces or maintains ETA
        assert view.next_page() is True
        _settle()
        m_dual2 = re.fullmatch(r"本章 (\d+)/(\d+) · 全书 (\d+)% · 约剩 (\d+) 分钟", view.progress_lbl.text())
        assert m_dual2 is not None
        x1, y1, pct1, eta1 = map(int, m_dual2.groups())
        assert x1 > x0 and y1 == y0 and pct1 >= pct0 and eta1 <= eta0

        # Single mode: X/Y advances page-by-page and ETA decreases towards chapter end
        view.set_reading_mode("single")
        view.go_to_chapter(0, target_page=0)
        _settle()
        m_s0 = re.fullmatch(r"本章 (\d+)/(\d+) · 全书 (\d+)% · 约剩 (\d+) 分钟", view.progress_lbl.text())
        assert m_s0 is not None
        sx0, sy0, _, seta0 = map(int, m_s0.groups())
        assert sx0 == 1 and sy0 >= 3 and seta0 >= 2
        for _ in range(sy0 - 1):
            assert view.next_page() is True
        _settle()
        m_send = re.fullmatch(r"本章 (\d+)/(\d+) · 全书 (\d+)% · 约剩 (\d+) 分钟", view.progress_lbl.text())
        assert m_send is not None
        sx_end, sy_end, _, seta_end = map(int, m_send.groups())
        assert sx_end == sy_end and seta_end < seta0

        # Scroll mode: scrolling from top to 70% updates X/Y and reduces ETA
        view.set_reading_mode("scroll")
        _settle()
        sb = view.single_browser.verticalScrollBar()
        assert sb.maximum() > 400
        sb.setValue(0)
        _settle()
        eta_top = view.estimated_remaining_minutes
        assert eta_top is not None and eta_top >= 2
        sb.setValue(int(sb.maximum() * 0.7))
        _settle()
        m_scr = re.fullmatch(r"本章 (\d+)/(\d+) · 全书 (\d+)% · 约剩 (\d+) 分钟", view.progress_lbl.text())
        assert m_scr is not None
        assert int(m_scr.group(4)) < eta_top

        # Unknown chapter length (empty chapter): cleanly omits "约剩 N 分钟"
        empty_doc = BookDocument(
            metadata=BookMetadata(title="空白样书", book_id="s19_empty_ch"),
            chapters=[ChapterNode(index=0, title="第一章 空白", content_text="")],
        )
        view.open_document(empty_doc, book_id="s19_empty_ch", store=store)
        _settle()
        assert view.estimated_remaining_minutes is None
        assert re.fullmatch(r"本章 1/1 · 全书 \d+%", view.progress_lbl.text()) is not None
        assert "约剩" not in view.progress_lbl.text()
        assert "分钟" not in view.progress_lbl.text()
    finally:
        view.close_book()
        view.deleteLater()
        _settle()
        store.close()
        ebook_store_mod._close_all_ebook_stores()


# ===========================================================================
# 3. Quick A-/A+ Font Controls & Non-Blocking Eye-Care Preset Instant Preview
# ===========================================================================


def test_quick_font_controls_and_eyecare_instant_preview_without_blocking_text(app, tmp_path) -> None:
    store = EbookStore(base_dir=tmp_path / "ux_db")
    doc = _sample_rich_book("s19_ux_bk")
    view = EbookReflowView()
    view.resize(1220, 760)
    view.show()
    try:
        view.open_document(doc, book_id="s19_ux_bk", store=store)
        _settle()

        # 1. Crisp quick A-/A+ controls: clicks, bounds disabling, and Ctrl+/- / Ctrl+0 shortcuts
        assert view.btn_font_dec.isVisible() and view.btn_font_inc.isVisible()
        assert view.btn_font_dec.isEnabled() and view.btn_font_inc.isEnabled()
        orig_px = view._font_px

        QTest.keyClick(view, Qt.Key_Equal, Qt.ControlModifier)
        _settle()
        assert view._font_px == orig_px + 1
        assert view.font_size_lbl.text() == f"{orig_px + 1}px"

        QTest.keyClick(view, Qt.Key_Minus, Qt.ControlModifier)
        _settle()
        assert view._font_px == orig_px

        view.set_font_size(12)
        assert view.btn_font_dec.isEnabled() is False
        assert view.btn_font_inc.isEnabled() is True
        view.set_font_size(30)
        assert view.btn_font_inc.isEnabled() is False
        assert view.btn_font_dec.isEnabled() is True

        QTest.keyClick(view, Qt.Key_0, Qt.ControlModifier)
        _settle()
        assert view._font_px == 17
        assert view.btn_font_dec.isEnabled() and view.btn_font_inc.isEnabled()

        # 2. Preserve 4-swatch contract while offering dedicated eye-care preset button
        assert tuple(PAPER_THEMES.keys()) == ("obsidian", "midnight", "paper", "alabaster")
        assert set(view.theme_swatches.keys()) == {"obsidian", "midnight", "paper", "alabaster"}
        assert view.btn_eyecare_preset.isVisible()
        assert view.btn_eyecare_preset.text() == EXTRA_PAPER_PRESETS["eye_green"]["label"]

        # 3. Eye-care instant hover preview in scroll mode: live pixels change without scroll jump or persistence
        studio_theme.apply("obsidian", app=app, accent="cobalt", scale=100, reduced_motion=True)
        view.set_reading_mode("scroll")
        _settle()
        sb = view.single_browser.verticalScrollBar()
        sb.setValue(int(sb.maximum() * 0.4))
        _settle()

        scroll_before = sb.value()
        anchor_before = view._current_char_offset()
        paper_before = view.paper_theme
        locked_before = view.paper_preset_locked
        pref_before = store.get_pref("paper_theme", "")
        orig_bg = _dominant_bg(view.single_browser.viewport(), margin=8)

        preview_events: list[str] = []
        view.paper_preview_changed.connect(preview_events.append)

        # Simulate hover enter on eye-care preset swatch
        enter_ev = QEnterEvent(QPointF(10.0, 10.0), QPointF(10.0, 10.0), QPointF(10.0, 10.0))
        QCoreApplication.sendEvent(view.btn_eyecare_preset, enter_ev)
        _settle()

        assert view.previewing_paper_theme == "eye_green"
        assert preview_events[-1] == "eye_green"
        assert view.paper_theme == paper_before
        assert view.paper_preset_locked == locked_before
        assert store.get_pref("paper_theme", "") == pref_before
        assert sb.value() == scroll_before
        assert view._current_char_offset() == anchor_before
        assert view.single_browser.isVisible()
        eye_bg = _dominant_bg(view.single_browser.viewport(), margin=8)
        assert _close_color(eye_bg, QColor(EXTRA_PAPER_PRESETS["eye_green"]["bg"])), eye_bg.name()

        # Simulate hover leave -> instantly reverts without shifting scroll or mutating state
        QCoreApplication.sendEvent(view.btn_eyecare_preset, QEvent(QEvent.Type.Leave))
        _settle()
        assert view.previewing_paper_theme is None
        assert preview_events[-1] == ""
        assert sb.value() == scroll_before
        reverted_bg = _dominant_bg(view.single_browser.viewport(), margin=8)
        assert _close_color(reverted_bg, orig_bg), reverted_bg.name()

        # 4. Dual mode instant preview also preserves exact page & total_pages without reflow
        view.set_reading_mode("dual")
        _settle()
        assert view.next_page() is True
        _settle()
        dual_page_before = view.spread_canvas.left_page_index
        dual_total_before = view.spread_canvas.total_pages

        view.preview_paper_theme("eye_green")
        _settle()
        assert view.spread_canvas.active_paper_theme == "eye_green"
        assert view.spread_canvas.left_page_index == dual_page_before
        assert view.spread_canvas.total_pages == dual_total_before
        view.clear_paper_preview()
        _settle()
        assert view.spread_canvas.active_paper_theme == view.paper_theme

        # 5. Clicking eye-care preset locks eye_green; clicking again returns to theme-following
        view.btn_eyecare_preset.click()
        _settle()
        assert view.paper_theme == "eye_green"
        assert view.paper_preset_locked is True
        assert view.btn_eyecare_preset.isChecked() is True
        assert store.get_pref("paper_theme", "") == "eye_green"

        view.btn_eyecare_preset.click()
        _settle()
        assert view.paper_preset_locked is False
        assert view.paper_theme == studio_theme.name
        assert view.btn_eyecare_preset.isChecked() is False

        # 6. Bottom bar zero clipping & zero overlap across widths and HiDPI scales
        for scale in (100, 120):
            studio_theme.apply("alabaster", app=app, scale=scale, reduced_motion=True)
            for width in (640, 940, 1180, 1280):
                view.resize(width, 620)
                _settle()
                bb_w = view.bottom_bar.width()
                vis = [
                    w
                    for w in (
                        view.btn_prev_chapter,
                        view.btn_next_chapter,
                        view.progress_slider,
                        view.progress_lbl,
                        *view.theme_swatches.values(),
                        view.btn_eyecare_preset,
                    )
                    if w.isVisible()
                ]
                for i, w in enumerate(vis):
                    g = w.geometry()
                    assert g.left() >= 0 and g.right() <= bb_w, f"scale={scale} w={width} clip {w}: {g}"
                    for other in vis[i + 1 :]:
                        assert not g.intersects(other.geometry()), (
                            f"scale={scale} w={width} overlap {w} vs {other}"
                        )
    finally:
        studio_theme.apply("obsidian", app=app, accent="cobalt", scale=100, reduced_motion=True)
        view.close_book()
        view.deleteLater()
        _settle()
        store.close()
        ebook_store_mod._close_all_ebook_stores()


# ===========================================================================
# 4. PDF Reader: "回到上次页码" Jump-Back Button & Action After TOC/Bookmark Jumps
# ===========================================================================


class _StubOutlineIndex:
    """Minimal QModelIndex-like stub for deterministic outline/bookmark click tests."""

    def __init__(self, target_page: int):
        self._page = target_page

    def isValid(self) -> bool:
        return True

    def data(self, _role=None):
        return self._page


def test_pdf_jump_back_button_action_multihop_and_four_theme_contrast(app, sample_pdf_path: Path) -> None:
    if not HAS_QTPDF:
        pytest.skip("QtPdf unavailable")

    view = EbookPdfView()
    view.resize(1240, 780)
    view.show()
    try:
        assert view.open_pdf(sample_pdf_path, title="矢量测绘年鉴") is True
        _settle(8)
        assert view.page_count >= 8

        # Initially hidden before any TOC/bookmark jump
        assert view.btn_jump_back.text() == "回到上次页码"
        assert view.btn_jump_back.isHidden() is True
        assert view.can_jump_back is False
        assert view.last_jump_origin_page is None
        assert view.act_jump_back.isEnabled() is False

        # Start reading at page 1 (2nd page), then jump via outline/TOC click to page 6
        view.go_to_page(1)
        _settle()
        assert view.btn_jump_back.isHidden() is True

        view._on_outline_index_clicked(_StubOutlineIndex(6))  # type: ignore[arg-type]
        _settle()
        assert view.current_page_index == 6
        assert view.can_jump_back is True
        assert view.last_jump_origin_page == 1
        assert view.btn_jump_back.isVisible() is True
        assert view.act_jump_back.isEnabled() is True
        assert len(re.sub(r"\s+", "", view.btn_jump_back.toolTip())) <= 20
        assert "2" in view.btn_jump_back.toolTip()

        # Stepping forward at destination keeps jump-back available so reader can still return to page 1
        assert view.next_page() is True
        _settle()
        assert view.current_page_index == 7
        assert view.btn_jump_back.isVisible() is True
        assert view.last_jump_origin_page == 1

        # Second bookmark jump (7 -> last page) stacks cleanly in LIFO order
        last_idx = view.page_count - 1
        view.jump_to_bookmark_page(last_idx)
        _settle()
        assert view.current_page_index == last_idx
        assert view.last_jump_origin_page == 7

        # Click "回到上次页码" returns to 7, keeping 1 on the stack
        view.btn_jump_back.click()
        _settle()
        assert view.current_page_index == 7
        assert view.btn_jump_back.isVisible() is True
        assert view.last_jump_origin_page == 1

        # Alt+Left shortcut returns to 1 and hides button once stack empties
        QTest.keyClick(view.canvas, Qt.Key_Left, Qt.AltModifier)
        _settle()
        assert view.current_page_index == 1
        assert view.can_jump_back is False
        assert view.btn_jump_back.isHidden() is True
        assert view.act_jump_back.isEnabled() is False

        # Verify all 4 themes render jump-back button with WCAG >= 4.5:1 and zero clipping at 940x620
        view.jump_to_toc_page(5)
        view.resize(940, 620)
        for theme_name in STUDIO_THEMES:
            studio_theme.apply(theme_name, app=app, accent="cobalt", reduced_motion=True)
            _settle()
            pal = pdf_reader_palette(theme_name, studio_theme.accent_key)
            assert pdf_mod.contrast_ratio(pal["hover_text"], pal["hover_bg"]) >= 4.5, theme_name
            assert view.btn_jump_back.isVisible()
            bb_w = view.bottom_bar.width()
            g = view.btn_jump_back.geometry()
            assert g.left() >= 0 and g.right() <= bb_w
            assert not g.intersects(view.btn_next_page.geometry())
            assert not g.intersects(view.page_slider.geometry())

        # Closing book clears jump-back history cleanly
        view.close_book()
        _settle()
        assert view.can_jump_back is False
        assert view.btn_jump_back.isHidden() is True
    finally:
        studio_theme.apply("obsidian", app=app, accent="cobalt", scale=100, reduced_motion=True)
        view.close_book()
        view.deleteLater()
        _settle()
