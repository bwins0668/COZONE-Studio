"""Publication-grade offline PDF exporter for ebooks and reading annotations.

Renders ``BookDocument`` chapters, cover pages, tables of contents, and reading
annotations via ``PySide6.QtGui`` (``QPdfWriter``, ``QPainter``, ``QTextDocument``)
at 300 DPI, then injects a clickable UTF-16BE ``/Outlines`` bookmark tree using a
pure-Python incremental PDF update with safe fallback.
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable
from datetime import datetime
import errno
import html
import os
from pathlib import Path
import posixpath
import re
import sys
import tempfile
import threading

from PySide6.QtCore import QBuffer, QIODevice, QMarginsF, QPointF, QRectF, QSizeF, Qt, QUrl
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontDatabase,
    QFontMetricsF,
    QGuiApplication,
    QImage,
    QPageLayout,
    QPageSize,
    QPainter,
    QPen,
    QPdfWriter,
    QPolygonF,
    QTextBlockFormat,
    QTextCursor,
    QTextDocument,
)

from . import durable
from .ebook_ast import (
    ANNOTATION_COLORS,
    AnnotationItem,
    BlockNode,
    BookDocument,
    BookMetadata,
    CATEGORY_LABELS,
    ChapterNode,
    ExportOptions,
    MediaResource,
)
from .ebook_validation import validate_ebook_file

PAGE_PRESETS: dict[str, tuple[float, float, str]] = {
    "A4": (210.0, 297.0, "A4 标准文档 (210×297 mm)"),
    "A5": (148.0, 210.0, "A5 出版图书 (148×210 mm)"),
    "B5": (176.0, 250.0, "B5 教材专著 (176×250 mm)"),
    "Kindle6": (90.0, 122.0, "6寸墨水屏阅读器 (90×122 mm)"),
    "Mobile": (75.0, 155.0, "手机竖屏长卷 (75×155 mm)"),
}

_PRESET_MARGINS_MM: dict[str, tuple[float, float, float, float]] = {
    "A4": (18.0, 18.0, 18.0, 18.0),
    "A5": (13.5, 14.5, 13.5, 14.5),
    "B5": (15.5, 16.5, 15.5, 16.5),
    "Kindle6": (6.2, 7.5, 6.2, 7.5),
    "Mobile": (5.2, 7.5, 5.2, 7.5),
}

_FONT_ALIASES: dict[str, tuple[str, ...]] = {
    "微软雅黑": ("Microsoft YaHei", "PingFang SC", "Noto Sans CJK SC"),
    "microsoft yahei": ("Microsoft YaHei", "PingFang SC", "Noto Sans CJK SC"),
    "宋体": ("SimSun", "Songti SC", "Noto Serif CJK SC"),
    "simsun": ("SimSun", "Songti SC", "Noto Serif CJK SC"),
    "楷体": ("KaiTi", "STKaiti", "Kaiti SC"),
    "kaiti": ("KaiTi", "STKaiti", "Kaiti SC"),
    "黑体": ("SimHei", "Heiti SC", "Microsoft YaHei"),
    "simhei": ("SimHei", "Heiti SC", "Microsoft YaHei"),
}

_CJK_FALLBACK_FAMILIES: tuple[str, ...] = (
    "Microsoft YaHei",
    "SimSun",
    "PingFang SC",
    "Songti SC",
    "Heiti SC",
    "Noto Serif CJK SC",
    "Noto Sans CJK SC",
    "WenQuanYi Micro Hei",
    "KaiTi",
)

_PDF_DPI = 300
_APP_LOCK = threading.Lock()
_OWNED_QT_APP: QGuiApplication | None = None
_FONTS_BOOTSTRAPPED = False

_STRIP_UNSAFE_BLOCKS_RE = re.compile(
    r"<(script|style|head|noscript|iframe|object|embed)\b[^>]*>.*?</\1\s*>",
    re.IGNORECASE | re.DOTALL,
)
_LEADING_HEADING_RE = re.compile(
    r"^\s*<h[1-3]\b[^>]*>(.*?)</h[1-3]\s*>",
    re.IGNORECASE | re.DOTALL,
)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_FULLWIDTH_INDENT_RE = re.compile(r"^[\s\u3000]+")


def _check_cancel(cancel: Callable[[], bool] | object | None) -> None:
    if cancel is None:
        return
    if callable(cancel):
        if cancel():
            raise ValueError("PDF 导出已取消")
        return
    is_set = getattr(cancel, "is_set", None)
    if callable(is_set) and is_set():
        raise ValueError("PDF 导出已取消")


def _notify_progress(
    progress_cb: Callable[..., None] | None,
    done: int,
    total: int,
    label: str = "",
) -> None:
    if progress_cb is None:
        return
    try:
        progress_cb(done, total, label)
    except TypeError:
        try:
            progress_cb(done, total)
        except TypeError:
            pct = int(round((done / max(1, total)) * 100))
            progress_cb(pct)


def _bootstrap_system_fonts_if_needed() -> None:
    """Register system CJK/Latin font files when Qt's offscreen QPA starts with an empty font DB."""
    global _FONTS_BOOTSTRAPPED
    if _FONTS_BOOTSTRAPPED:
        return
    _FONTS_BOOTSTRAPPED = True

    cjk_families = QFontDatabase.families(QFontDatabase.WritingSystem.SimplifiedChinese)
    if cjk_families:
        return

    candidates: list[Path] = []
    if sys.platform == "win32":
        win_fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
        for name in (
            "msyh.ttc",
            "msyh.ttf",
            "simsun.ttc",
            "simkai.ttf",
            "simhei.ttf",
            "segoeui.ttf",
            "arial.ttf",
        ):
            candidates.append(win_fonts / name)
    elif sys.platform == "darwin":
        for raw_path in (
            "/System/Library/Fonts/PingFang.ttc",
            "/System/Library/Fonts/STHeiti Light.ttc",
            "/System/Library/Fonts/Supplemental/Songti.ttc",
            "/System/Library/Fonts/Helvetica.ttc",
        ):
            candidates.append(Path(raw_path))
    else:
        for font_dir in (
            Path("/usr/share/fonts"),
            Path("/usr/local/share/fonts"),
            Path.home() / ".local/share/fonts",
        ):
            if not font_dir.is_dir():
                continue
            for pattern in ("*Noto*CJK*.ttc", "*wqy*.ttc", "*DroidSansFallback*.ttf", "*DejaVuSans.ttf"):
                for match in font_dir.rglob(pattern):
                    candidates.append(match)
                    if len(candidates) >= 10:
                        break

    for font_path in candidates:
        try:
            if font_path.is_file():
                QFontDatabase.addApplicationFont(str(font_path))
        except OSError:
            continue


def _ensure_qt_app() -> QGuiApplication:
    """Ensure a QGuiApplication instance exists, defaulting to headless offscreen in CLI/workers."""
    global _OWNED_QT_APP
    inst = QGuiApplication.instance()
    if inst is None:
        with _APP_LOCK:
            inst = QGuiApplication.instance()
            if inst is None:
                os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
                _OWNED_QT_APP = QGuiApplication([])
                inst = _OWNED_QT_APP
    with _APP_LOCK:
        _bootstrap_system_fonts_if_needed()
    return inst


def _resolve_page_preset(preset: str) -> tuple[str, float, float, str]:
    raw = (preset or "A5").strip()
    if raw in PAGE_PRESETS:
        w_mm, h_mm, label = PAGE_PRESETS[raw]
        return raw, w_mm, h_mm, label
    lowered = raw.lower()
    for key, (w_mm, h_mm, label) in PAGE_PRESETS.items():
        if lowered == key.lower() or lowered == label.lower():
            return key, w_mm, h_mm, label
    if "6寸" in raw or "墨水" in raw or "kindle" in lowered:
        w_mm, h_mm, label = PAGE_PRESETS["Kindle6"]
        return "Kindle6", w_mm, h_mm, label
    if "手机" in raw or "mobile" in lowered:
        w_mm, h_mm, label = PAGE_PRESETS["Mobile"]
        return "Mobile", w_mm, h_mm, label
    if "a4" in lowered:
        w_mm, h_mm, label = PAGE_PRESETS["A4"]
        return "A4", w_mm, h_mm, label
    if "b5" in lowered:
        w_mm, h_mm, label = PAGE_PRESETS["B5"]
        return "B5", w_mm, h_mm, label
    w_mm, h_mm, label = PAGE_PRESETS["A5"]
    return "A5", w_mm, h_mm, label


def _resolve_font_family(requested: str) -> str:
    available = set(QFontDatabase.families())
    cleaned = (requested or "").strip()
    if cleaned and cleaned in available:
        return cleaned
    lowered = cleaned.lower()
    for cand in _FONT_ALIASES.get(cleaned, ()) or _FONT_ALIASES.get(lowered, ()):
        if cand in available:
            return cand
    for cand in _CJK_FALLBACK_FAMILIES:
        if cand in available:
            return cand
    cjk_avail = QFontDatabase.families(QFontDatabase.WritingSystem.SimplifiedChinese)
    if cjk_avail:
        return cjk_avail[0]
    if available:
        return sorted(available)[0]
    return cleaned or "Microsoft YaHei"


def _pt_to_px(pt: float, dpi: int = _PDF_DPI) -> float:
    return float(pt) * float(dpi) / 72.0


def _effective_typography(preset_key: str, options: ExportOptions) -> tuple[float, float]:
    base_pt = float(options.font_size_pt or 11.5)
    base_pt = max(7.5, min(28.0, base_pt))
    if preset_key in ("Kindle6", "Mobile") and abs(base_pt - 11.5) < 0.05:
        # Slightly tighter default point size on compact 75-90mm viewports keeps ~18-22 chars/line.
        base_pt = 9.8 if preset_key == "Mobile" else 10.2
    spacing = float(options.line_spacing or 1.75)
    spacing = max(1.15, min(3.0, spacing))
    return base_pt, spacing


def _compute_band_metrics(
    writer: QPdfWriter,
    preset_key: str,
    font_pt: float,
) -> tuple[float, float, float, float, float]:
    """Return ``(page_w, page_h, header_h, body_h, footer_h)`` in 300-DPI device pixels."""
    page_w = float(writer.width())
    page_h = float(writer.height())
    compact = preset_key in ("Kindle6", "Mobile")
    header_pt = max(7.0, font_pt * (0.76 if compact else 0.80))
    header_h = _pt_to_px(header_pt * (1.85 if compact else 2.25))
    footer_h = _pt_to_px(header_pt * (1.75 if compact else 2.15))
    body_h = max(_pt_to_px(font_pt * 6.0), page_h - header_h - footer_h)
    return page_w, page_h, header_h, body_h, footer_h


def _draw_running_chrome(
    painter: QPainter,
    *,
    page_w: float,
    page_h: float,
    header_h: float,
    footer_h: float,
    font_family: str,
    font_pt: float,
    preset_key: str,
    book_title: str,
    section_title: str,
    page_no: int,
) -> None:
    """Draw muted running header (book title / chapter title) and centered page footer."""
    painter.save()
    compact = preset_key in ("Kindle6", "Mobile")
    chrome_pt = max(6.8, font_pt * (0.74 if compact else 0.78))
    chrome_font = QFont(font_family)
    chrome_font.setPointSizeF(chrome_pt)
    painter.setFont(chrome_font)
    fm = QFontMetricsF(chrome_font, painter.device())

    muted_pen = QPen(QColor("#71717a"))
    rule_pen = QPen(QColor("#e4e4e7"))
    rule_pen.setWidthF(max(1.0, _pt_to_px(0.45)))

    left_text = (book_title or "").strip()
    right_text = (section_title or "").strip()
    header_text_rect = QRectF(0.0, 0.0, page_w, max(1.0, header_h * 0.72))

    if left_text and right_text and left_text != right_text:
        half_w = max(20.0, page_w * 0.47)
        elided_left = fm.elidedText(left_text, Qt.TextElideMode.ElideRight, half_w)
        elided_right = fm.elidedText(right_text, Qt.TextElideMode.ElideRight, half_w)
        painter.setPen(muted_pen)
        painter.drawText(
            QRectF(0.0, 0.0, half_w, header_text_rect.height()),
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            elided_left,
        )
        painter.drawText(
            QRectF(page_w - half_w, 0.0, half_w, header_text_rect.height()),
            int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
            elided_right,
        )
    else:
        single = right_text or left_text
        if single:
            elided = fm.elidedText(single, Qt.TextElideMode.ElideRight, page_w)
            painter.setPen(muted_pen)
            painter.drawText(
                header_text_rect,
                int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                elided,
            )

    rule_y = header_h * 0.78
    painter.setPen(rule_pen)
    painter.drawLine(QPointF(0.0, rule_y), QPointF(page_w, rule_y))

    footer_rect = QRectF(0.0, page_h - footer_h * 0.78, page_w, footer_h * 0.78)
    painter.setPen(muted_pen)
    painter.drawText(
        footer_rect,
        int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter),
        f"— {page_no} —",
    )
    painter.restore()


def _draw_cover_page(
    painter: QPainter,
    *,
    meta: BookMetadata,
    page_w: float,
    page_h: float,
    font_family: str,
    font_pt: float,
    preset_key: str,
    total_words: int = 0,
) -> None:
    """Draw cover image centered nicely, or a bespoke monochrome editorial cover page."""
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

    cover_img = QImage()
    if meta.cover_bytes:
        cover_img.loadFromData(meta.cover_bytes)

    compact = preset_key in ("Kindle6", "Mobile")
    title_text = (meta.title or "未命名书籍").strip()
    author_text = meta.authors_display

    if not cover_img.isNull() and cover_img.width() > 0 and cover_img.height() > 0:
        # Reserve subtle bottom caption band for title/author beneath the cover artwork.
        caption_h = page_h * (0.14 if compact else 0.13)
        box_w = page_w * (0.90 if compact else 0.84)
        box_h = (page_h - caption_h) * (0.92 if compact else 0.88)
        scaled = cover_img.scaled(
            int(round(box_w)),
            int(round(box_h)),
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        img_w = float(scaled.width())
        img_h = float(scaled.height())
        img_x = (page_w - img_w) * 0.5
        img_y = max(0.0, (page_h - caption_h - img_h) * 0.52)

        target_rect = QRectF(img_x, img_y, img_w, img_h)
        painter.drawImage(target_rect, scaled)

        border_pen = QPen(QColor("#d4d4d8"))
        border_pen.setWidthF(max(1.0, _pt_to_px(0.6)))
        painter.setPen(border_pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRect(target_rect)

        cap_top = img_y + img_h + _pt_to_px(8.0 if compact else 12.0)
        cap_avail = max(0.0, page_h - cap_top)
        if cap_avail >= _pt_to_px(font_pt * 1.8):
            t_font = QFont(font_family)
            t_font.setPointSizeF(font_pt * (1.12 if compact else 1.25))
            t_font.setBold(True)
            painter.setFont(t_font)
            fm_t = QFontMetricsF(t_font, painter.device())
            painter.setPen(QColor("#18181b"))
            t_line_h = fm_t.height() * 1.25
            painter.drawText(
                QRectF(0.0, cap_top, page_w, t_line_h),
                int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter),
                fm_t.elidedText(title_text, Qt.TextElideMode.ElideRight, page_w * 0.92),
            )

            a_font = QFont(font_family)
            a_font.setPointSizeF(font_pt * (0.86 if compact else 0.94))
            painter.setFont(a_font)
            fm_a = QFontMetricsF(a_font, painter.device())
            painter.setPen(QColor("#52525b"))
            painter.drawText(
                QRectF(0.0, cap_top + t_line_h, page_w, fm_a.height() * 1.25),
                int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter),
                fm_a.elidedText(author_text, Qt.TextElideMode.ElideRight, page_w * 0.88),
            )
        painter.restore()
        return

    # Editorial monochrome hardcover title page when cover_bytes is empty.
    outer_rect = QRectF(0.0, 0.0, page_w, page_h)
    inset = _pt_to_px(3.2 if compact else 4.8)
    inner_rect = outer_rect.adjusted(inset, inset, -inset, -inset)

    outer_pen = QPen(QColor("#27272a"))
    outer_pen.setWidthF(max(1.5, _pt_to_px(1.25)))
    painter.setPen(outer_pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.drawRect(outer_rect)

    inner_pen = QPen(QColor("#a1a1aa"))
    inner_pen.setWidthF(max(1.0, _pt_to_px(0.45)))
    painter.setPen(inner_pen)
    painter.drawRect(inner_rect)

    pad_x = page_w * 0.11
    content_w = max(40.0, page_w - 2.0 * pad_x)

    # Top category / publisher eyebrow
    cat_label = CATEGORY_LABELS.get(meta.category, meta.category) if meta.category else ""
    if cat_label == "全部精选":
        cat_label = ""
    eyebrow = " · ".join(part for part in (cat_label, (meta.publisher or "").strip()) if part)
    if eyebrow:
        eb_font = QFont(font_family)
        eb_font.setPointSizeF(max(7.5, font_pt * (0.82 if compact else 0.88)))
        painter.setFont(eb_font)
        painter.setPen(QColor("#71717a"))
        painter.drawText(
            QRectF(pad_x, page_h * 0.13, content_w, _pt_to_px(font_pt * 2.0)),
            int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter),
            eyebrow,
        )

    # Main book title
    title_scale = 1.75 if compact else 2.15
    if len(title_text) > 16:
        title_scale *= 0.84
    title_font = QFont(font_family)
    title_font.setPointSizeF(font_pt * title_scale)
    title_font.setBold(True)
    painter.setFont(title_font)
    painter.setPen(QColor("#18181b"))

    title_top = page_h * 0.24
    title_box = QRectF(pad_x, title_top, content_w, page_h * 0.24)
    flags = int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignBottom | Qt.TextFlag.TextWordWrap)
    measured_title = painter.boundingRect(title_box, flags, title_text)
    painter.drawText(title_box, flags, title_text)

    cursor_y = max(title_box.bottom(), measured_title.bottom()) + _pt_to_px(8.0 if compact else 13.0)

    # Optional subtitle
    subtitle = (meta.subtitle or "").strip()
    if subtitle:
        sub_font = QFont(font_family)
        sub_font.setPointSizeF(font_pt * (0.98 if compact else 1.08))
        painter.setFont(sub_font)
        painter.setPen(QColor("#52525b"))
        sub_rect = QRectF(pad_x, cursor_y, content_w, _pt_to_px(font_pt * 3.0))
        painter.drawText(
            sub_rect,
            int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop | Qt.TextFlag.TextWordWrap),
            subtitle,
        )
        cursor_y += _pt_to_px(font_pt * 2.4)

    # Editorial monochrome divider with center diamond ornament
    div_y = min(page_h * 0.58, cursor_y + _pt_to_px(8.0 if compact else 14.0))
    cx = page_w * 0.5
    arm = content_w * 0.26
    diamond_r = _pt_to_px(2.4 if compact else 3.2)
    gap = diamond_r * 2.4

    div_pen = QPen(QColor("#52525b"))
    div_pen.setWidthF(max(1.0, _pt_to_px(0.65)))
    painter.setPen(div_pen)
    painter.drawLine(QPointF(cx - arm, div_y), QPointF(cx - gap, div_y))
    painter.drawLine(QPointF(cx + gap, div_y), QPointF(cx + arm, div_y))

    diamond = QPolygonF([
        QPointF(cx, div_y - diamond_r),
        QPointF(cx + diamond_r, div_y),
        QPointF(cx, div_y + diamond_r),
        QPointF(cx - diamond_r, div_y),
    ])
    painter.setBrush(QColor("#3f3f46"))
    painter.drawPolygon(diamond)
    painter.setBrush(Qt.BrushStyle.NoBrush)

    # Author display
    auth_font = QFont(font_family)
    auth_font.setPointSizeF(font_pt * (1.02 if compact else 1.15))
    painter.setFont(auth_font)
    painter.setPen(QColor("#27272a"))
    author_line = f"{author_text}  著" if meta.authors else author_text
    auth_y = div_y + _pt_to_px(12.0 if compact else 18.0)
    painter.drawText(
        QRectF(pad_x, auth_y, content_w, _pt_to_px(font_pt * 2.8)),
        int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop | Qt.TextFlag.TextWordWrap),
        author_line,
    )

    # Bottom colophon metadata
    colophon_parts: list[str] = []
    if meta.pub_year:
        colophon_parts.append(str(meta.pub_year).strip())
    if meta.isbn:
        colophon_parts.append(f"ISBN {meta.isbn.strip()}")
    if total_words > 0:
        if total_words >= 10000:
            colophon_parts.append(f"约 {total_words / 10000:.1f} 万字")
        else:
            colophon_parts.append(f"{total_words} 字")
    if colophon_parts:
        col_font = QFont(font_family)
        col_font.setPointSizeF(max(7.0, font_pt * (0.76 if compact else 0.82)))
        painter.setFont(col_font)
        painter.setPen(QColor("#71717a"))
        painter.drawText(
            QRectF(pad_x, page_h * 0.84, content_w, _pt_to_px(font_pt * 2.4)),
            int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter),
            "  ·  ".join(colophon_parts),
        )

    painter.restore()


def _chapter_display_title(chapter: ChapterNode, ordinal: int) -> str:
    raw = (chapter.title or "").strip()
    if raw:
        return raw
    return f"第 {ordinal} 章"


def _inline_spans_to_html(block: BlockNode) -> str:
    if block.spans:
        parts: list[str] = []
        for span in block.spans:
            escaped = html.escape(span.text or "")
            if not escaped:
                continue
            if span.code:
                escaped = (
                    '<code style="background-color:#f4f4f5; padding:1px 4px; '
                    f'font-family:Consolas,monospace;">{escaped}</code>'
                )
            if span.bold:
                escaped = f"<b>{escaped}</b>"
            if span.italic:
                escaped = f"<i>{escaped}</i>"
            parts.append(escaped)
        if parts:
            return "".join(parts)
    return html.escape(block.text or "")


def _annotations_box_html(items: list[AnnotationItem], font_pt: float) -> str:
    if not items:
        return ""
    small_pt = max(7.5, round(font_pt * 0.88, 1))
    rows: list[str] = [
        '<div style="margin-top:18px; padding-top:10px; border-top:1px solid #d4d4d8;">',
        f'<p style="text-indent:0; margin:0 0 8px 0; font-size:{small_pt}pt; '
        f'font-weight:bold; color:#3f3f46;">本章批注与摘录（{len(items)}）</p>',
    ]
    for item in items:
        accent = ANNOTATION_COLORS.get(item.color_key, ANNOTATION_COLORS["sand"])
        quote = html.escape((item.quote_text or "").strip())
        note = html.escape((item.note_text or "").strip())
        if not quote and not note:
            continue
        cell_lines: list[str] = []
        if quote:
            cell_lines.append(
                f'<p style="text-indent:0; margin:0 0 4px 0; color:#27272a; '
                f'font-size:{small_pt}pt;">「{quote}」</p>'
            )
        if note:
            cell_lines.append(
                f'<p style="text-indent:0; margin:0; color:#52525b; '
                f'font-size:{small_pt}pt;">批注：{note}</p>'
            )
        rows.append(
            '<table width="100%" cellspacing="0" cellpadding="6" '
            'style="margin-top:6px; margin-bottom:6px; background-color:#fafafa;">'
            "<tr>"
            f'<td width="5" bgcolor="{accent}"></td>'
            f"<td>{''.join(cell_lines)}</td>"
            "</tr></table>"
        )
    rows.append("</div>")
    return "".join(rows)


def _build_chapter_html(
    chapter: ChapterNode,
    ordinal: int,
    *,
    options: ExportOptions,
    font_pt: float,
    chapter_annotations: list[AnnotationItem],
) -> str:
    heading = _chapter_display_title(chapter, ordinal)
    escaped_heading = html.escape(heading)
    h_pt = round(font_pt * 1.38, 1)
    indent_css = "2em" if options.indent_paragraphs else "0"
    p_style = f"text-indent:{indent_css}; margin-top:0; margin-bottom:8px; color:#18181b;"

    parts: list[str] = [
        f'<h2 style="text-indent:0; font-size:{h_pt}pt; font-weight:bold; color:#18181b; '
        f'margin-top:4px; margin-bottom:14px;">{escaped_heading}</h2>'
    ]

    if chapter.content_html and chapter.content_html.strip():
        cleaned = _STRIP_UNSAFE_BLOCKS_RE.sub("", chapter.content_html.strip())
        # Avoid repeating the chapter title if the raw HTML already opens with the same heading.
        m_head = _LEADING_HEADING_RE.match(cleaned)
        if m_head:
            inner_heading = html.unescape(_HTML_TAG_RE.sub("", m_head.group(1))).strip()
            if inner_heading == heading:
                cleaned = cleaned[m_head.end():].lstrip()
        parts.append(f'<div style="color:#18181b;">{cleaned}</div>')
    elif chapter.blocks:
        first_p_checked = False
        for blk in chapter.blocks:
            if blk.kind in ("h1", "h2", "h3"):
                sub_text = _inline_spans_to_html(blk).strip()
                if not first_p_checked and html.unescape(_HTML_TAG_RE.sub("", sub_text)).strip() == heading:
                    first_p_checked = True
                    continue
                first_p_checked = True
                sub_pt = round(font_pt * (1.22 if blk.kind == "h1" else 1.12), 1)
                parts.append(
                    f'<h3 style="text-indent:0; font-size:{sub_pt}pt; font-weight:bold; '
                    f'color:#27272a; margin-top:10px; margin-bottom:8px;">{sub_text}</h3>'
                )
            elif blk.kind == "quote":
                first_p_checked = True
                q_html = _inline_spans_to_html(blk)
                parts.append(
                    '<blockquote style="text-indent:0; margin:8px 14px; color:#3f3f46; '
                    f'font-style:italic;">{q_html}</blockquote>'
                )
            elif blk.kind == "code":
                first_p_checked = True
                code_text = html.escape(blk.text or "")
                code_pt = max(7.5, round(font_pt * 0.86, 1))
                parts.append(
                    f'<pre style="text-indent:0; background-color:#f4f4f5; padding:8px; '
                    f'font-family:Consolas,monospace; font-size:{code_pt}pt; '
                    f'margin-top:6px; margin-bottom:8px;">{code_text}</pre>'
                )
            elif blk.kind == "image" and blk.image_href:
                first_p_checked = True
                src = html.escape(blk.image_href, quote=True)
                parts.append(
                    f'<p align="center" style="text-indent:0; margin:10px 0;"><img src="{src}" /></p>'
                )
            elif blk.kind == "hr":
                first_p_checked = True
                parts.append('<hr style="border:none; border-top:1px solid #d4d4d8; margin:12px 0;" />')
            else:
                p_html = _inline_spans_to_html(blk).strip()
                if not p_html:
                    continue
                if not first_p_checked and html.unescape(_HTML_TAG_RE.sub("", p_html)).strip() == heading:
                    first_p_checked = True
                    continue
                first_p_checked = True
                parts.append(f'<p style="{p_style}">{p_html}</p>')
    else:
        paragraphs = chapter.plain_paragraphs()
        for idx, para in enumerate(paragraphs):
            cleaned_para = _FULLWIDTH_INDENT_RE.sub("", para).strip()
            if not cleaned_para:
                continue
            if idx == 0 and cleaned_para == heading:
                continue
            parts.append(f'<p style="{p_style}">{html.escape(cleaned_para)}</p>')

    if options.include_annotations and chapter_annotations:
        parts.append(_annotations_box_html(chapter_annotations, font_pt))

    return "".join(parts)


def _build_toc_html(
    entries: list[tuple[str, int, int]],
    *,
    font_pt: float,
) -> str:
    """Build Table of Contents HTML from ``(chapter_title, level, one_based_page_no)``."""
    h_pt = round(font_pt * 1.42, 1)
    row_pt = round(font_pt * 0.96, 1)
    rows: list[str] = [
        f'<h2 style="text-indent:0; font-size:{h_pt}pt; font-weight:bold; color:#18181b; '
        f'margin-top:4px; margin-bottom:14px;">目 录</h2>',
        '<table width="100%" cellspacing="0" cellpadding="4">',
    ]
    for title, level, page_no in entries:
        lvl = max(1, min(4, int(level or 1)))
        pad_em = (lvl - 1) * 1.2
        pad_prefix = "\u3000" * (lvl - 1) if pad_em > 0 else ""
        weight = "bold" if lvl == 1 and len(entries) <= 40 else "normal"
        color = "#18181b" if lvl == 1 else "#3f3f46"
        rows.append(
            "<tr>"
            f'<td width="84%" style="font-size:{row_pt}pt; font-weight:{weight}; color:{color}; '
            f'padding-top:3px; padding-bottom:3px;">{pad_prefix}{html.escape(title)}</td>'
            f'<td width="16%" align="right" style="font-size:{row_pt}pt; color:#71717a; '
            f'padding-top:3px; padding-bottom:3px;">{page_no}</td>'
            "</tr>"
        )
    rows.append("</table>")
    return "".join(rows)


def _prepare_image_resources(
    resources: dict[str, MediaResource],
    *,
    max_w_px: float,
    max_h_px: float,
) -> list[tuple[str, QImage]]:
    """Decode and bound embedded book images once per export so pages never overflow."""
    prepared: list[tuple[str, QImage]] = []
    if not resources:
        return prepared
    bound_w = max(64, int(round(max_w_px * 0.92)))
    bound_h = max(64, int(round(max_h_px * 0.72)))
    for key, res in resources.items():
        if not res.data:
            continue
        mime = (res.mime_type or "").lower()
        if mime and not mime.startswith("image/"):
            continue
        img = QImage()
        if not img.loadFromData(res.data) or img.isNull():
            continue
        if img.width() > bound_w or img.height() > bound_h:
            img = img.scaled(
                bound_w,
                bound_h,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        aliases = {
            key,
            res.media_id,
            res.href,
            posixpath.basename(res.href or ""),
        }
        for alias in aliases:
            cleaned = (alias or "").strip()
            if cleaned:
                prepared.append((cleaned, img))
    return prepared


def _create_paginated_document(
    html_body: str,
    *,
    writer: QPdfWriter,
    body_w: float,
    body_h: float,
    font_family: str,
    font_pt: float,
    line_spacing: float,
    indent_paragraphs: bool,
    apply_block_indent: bool,
    image_resources: list[tuple[str, QImage]] | None = None,
) -> QTextDocument:
    """Create and lay out a 300-DPI QTextDocument paginated to ``(body_w, body_h)``."""
    td = QTextDocument()
    td.documentLayout().setPaintDevice(writer)
    td.setDocumentMargin(0.0)

    base_font = QFont(font_family)
    base_font.setPointSizeF(font_pt)
    td.setDefaultFont(base_font)

    indent_px = _pt_to_px(font_pt * 2.0) if (indent_paragraphs and apply_block_indent) else 0.0
    para_gap_px = max(4.0, _pt_to_px(font_pt * 0.48))
    td.setDefaultStyleSheet(
        f"body {{ color: #18181b; font-family: '{font_family}'; font-size: {font_pt}pt; }}"
        f"p {{ margin-top: 0px; margin-bottom: {para_gap_px:.1f}px; }}"
        "blockquote { margin-left: 18px; margin-right: 12px; color: #3f3f46; }"
        "a { color: #27272a; text-decoration: none; }"
    )

    if image_resources:
        for alias, qimg in image_resources:
            td.addResource(QTextDocument.ResourceType.ImageResource, QUrl(alias), qimg)

    td.setHtml(html_body)

    spacing_pct = round(line_spacing * 100.0, 1)
    prop_mode = int(QTextBlockFormat.LineHeightTypes.ProportionalHeight.value)
    cursor = QTextCursor(td)
    cursor.beginEditBlock()
    blk = td.begin()
    while blk.isValid():
        cursor.setPosition(blk.position())
        in_table = cursor.currentTable() is not None
        bf = blk.blockFormat()
        is_heading = bf.headingLevel() > 0
        is_pre = bf.nonBreakableLines()
        if not is_pre:
            bf.setLineHeight(125.0 if is_heading else spacing_pct, prop_mode)
            if not in_table and not is_heading and apply_block_indent:
                if indent_paragraphs and bf.textIndent() == 0.0 and bf.leftMargin() == 0.0:
                    bf.setTextIndent(indent_px)
                if bf.bottomMargin() <= 0.0:
                    bf.setBottomMargin(para_gap_px)
            cursor.setBlockFormat(bf)
        blk = blk.next()
    cursor.endEditBlock()

    td.setPageSize(QSizeF(body_w, body_h))
    return td


def _render_paginated_document(
    td: QTextDocument,
    *,
    writer: QPdfWriter,
    painter: QPainter,
    page_w: float,
    page_h: float,
    header_h: float,
    body_h: float,
    footer_h: float,
    font_family: str,
    font_pt: float,
    preset_key: str,
    book_title: str,
    section_title: str,
    start_page_idx: int,
    need_new_page_first: bool,
    draw_chrome_on_first_page: bool = True,
    cancel: Callable[[], bool] | object | None = None,
) -> int:
    """Render all pages of ``td`` onto ``writer`` and return the updated total page count."""
    n_pages = max(1, td.pageCount())
    curr_idx = start_page_idx
    for local_idx in range(n_pages):
        _check_cancel(cancel)
        if local_idx > 0 or need_new_page_first:
            writer.newPage()
        one_based_page = curr_idx + 1
        if local_idx > 0 or draw_chrome_on_first_page:
            _draw_running_chrome(
                painter,
                page_w=page_w,
                page_h=page_h,
                header_h=header_h,
                footer_h=footer_h,
                font_family=font_family,
                font_pt=font_pt,
                preset_key=preset_key,
                book_title=book_title,
                section_title=section_title,
                page_no=one_based_page,
            )
        else:
            # First page without top header still gets the centered page number footer.
            _draw_running_chrome(
                painter,
                page_w=page_w,
                page_h=page_h,
                header_h=header_h,
                footer_h=footer_h,
                font_family=font_family,
                font_pt=font_pt,
                preset_key=preset_key,
                book_title="",
                section_title="",
                page_no=one_based_page,
            )

        top_offset = 0.5 if local_idx > 0 else 0.0
        clip_h = max(1.0, body_h - (1.0 if local_idx > 0 else 0.5))
        clip_rect = QRectF(0.0, local_idx * body_h + top_offset, page_w, clip_h)

        painter.save()
        painter.translate(0.0, header_h - local_idx * body_h)
        painter.setClipRect(clip_rect)
        td.drawContents(painter, clip_rect)
        painter.restore()

        curr_idx += 1
    return curr_idx


# ---------------------------------------------------------------------------
# Pure-Python PDF /Outlines Bookmark Tree Post-Processor
# ---------------------------------------------------------------------------

_STARTXREF_RE = re.compile(rb"startxref\s+(\d{1,20})\s+%%EOF\s*$")
_XREF_SUBSEC_RE = re.compile(rb"^\s*(\d+)\s+(\d+)\s*[\r\n]+")
_XREF_ENTRY_RE = re.compile(rb"^(\d{10}) (\d{5}) ([nf])[ \r\n]{1,2}")
_OBJ_REF_RE = re.compile(rb"(\d+)\s+(\d+)\s+R\b")


def _encode_pdf_utf16be_literal(text: str) -> bytes:
    """Encode ``text`` as an ISO 32000-1 UTF-16BE PDF literal string ``(\\xfe\\xff...)``."""
    raw = b"\xfe\xff" + (text or "").encode("utf-16-be", errors="replace")
    out = bytearray(b"(")
    for byte in raw:
        if byte == 0x5C:  # '\'
            out.extend(b"\\\\")
        elif byte == 0x28:  # '('
            out.extend(b"\\(")
        elif byte == 0x29:  # ')'
            out.extend(b"\\)")
        elif byte == 0x0D:  # '\r'
            out.extend(b"\\r")
        elif byte == 0x0A:  # '\n'
            out.extend(b"\\n")
        else:
            out.append(byte)
    out.append(0x29)  # ')'
    return bytes(out)


def _read_indirect_object_body(pdf_bytes: bytes, offset: int, obj_num: int, gen_num: int) -> bytes | None:
    if offset <= 0 or offset >= len(pdf_bytes):
        return None
    end_pos = pdf_bytes.find(b"endobj", offset)
    if end_pos < 0:
        return None
    chunk = pdf_bytes[offset:end_pos]
    header_pat = re.compile(rf"^\s*{obj_num}\s+{gen_num}\s+obj\b".encode("ascii"))
    m = header_pat.match(chunk)
    if m is None:
        return None
    return chunk[m.end():].strip()


def _extract_outer_dict_inner(obj_body: bytes) -> bytes | None:
    start = obj_body.find(b"<<")
    if start < 0:
        return None
    depth = 0
    idx = start
    n = len(obj_body)
    in_parens = 0
    while idx < n:
        ch = obj_body[idx]
        if in_parens > 0:
            if ch == 0x5C:  # backslash escape inside (...)
                idx += 2
                continue
            if ch == 0x28:
                in_parens += 1
            elif ch == 0x29:
                in_parens -= 1
            idx += 1
            continue
        if ch == 0x28:
            in_parens = 1
            idx += 1
            continue
        if idx + 1 < n and obj_body[idx:idx + 2] == b"<<":
            depth += 1
            idx += 2
            continue
        if idx + 1 < n and obj_body[idx:idx + 2] == b">>":
            depth -= 1
            if depth == 0:
                return obj_body[start + 2:idx]
            idx += 2
            continue
        idx += 1
    return None


def _collect_page_refs(
    pdf_bytes: bytes,
    xref: dict[int, tuple[int, int]],
    node_num: int,
    node_gen: int = 0,
    *,
    visited: set[int] | None = None,
) -> list[tuple[int, int]]:
    if visited is None:
        visited = set()
    if node_num in visited or len(visited) > 20000:
        return []
    visited.add(node_num)

    entry = xref.get(node_num)
    if entry is None:
        return []
    offset, gen = entry
    body = _read_indirect_object_body(pdf_bytes, offset, node_num, gen if node_gen == 0 else node_gen)
    if body is None:
        return []
    dict_inner = _extract_outer_dict_inner(body)
    if dict_inner is None:
        return []

    if re.search(rb"/Type\s*/Page(?![A-Za-z])", dict_inner):
        return [(node_num, gen)]

    if not re.search(rb"/Type\s*/Pages(?![A-Za-z])", dict_inner):
        return []

    kids_match = re.search(rb"/Kids\s*\[(.*?)\]", dict_inner, re.DOTALL)
    if kids_match is None:
        return []

    pages: list[tuple[int, int]] = []
    for m_ref in _OBJ_REF_RE.finditer(kids_match.group(1)):
        kid_num = int(m_ref.group(1))
        kid_gen = int(m_ref.group(2))
        pages.extend(_collect_page_refs(pdf_bytes, xref, kid_num, kid_gen, visited=visited))
    return pages


def _parse_classic_xref(
    pdf_bytes: bytes,
    xref_offset: int,
) -> tuple[dict[int, tuple[int, int]], bytes] | None:
    if xref_offset <= 0 or xref_offset >= len(pdf_bytes):
        return None
    if not pdf_bytes[xref_offset:xref_offset + 16].lstrip().startswith(b"xref"):
        return None

    pos = pdf_bytes.find(b"xref", xref_offset) + 4
    while pos < len(pdf_bytes) and pdf_bytes[pos] in b" \t\r\n":
        pos += 1

    xref: dict[int, tuple[int, int]] = {}
    while pos < len(pdf_bytes):
        if pdf_bytes[pos:pos + 7] == b"trailer":
            pos += 7
            break
        m_sub = _XREF_SUBSEC_RE.match(pdf_bytes[pos:pos + 64])
        if m_sub is None:
            return None
        first_id = int(m_sub.group(1))
        count = int(m_sub.group(2))
        if count < 0 or count > 200000:
            return None
        pos += m_sub.end()
        for idx in range(count):
            m_ent = _XREF_ENTRY_RE.match(pdf_bytes[pos:pos + 22])
            if m_ent is None:
                return None
            ent_off = int(m_ent.group(1))
            ent_gen = int(m_ent.group(2))
            ent_flag = m_ent.group(3)
            if ent_flag == b"n" and ent_off > 0:
                xref[first_id + idx] = (ent_off, ent_gen)
            pos += 20
        while pos < len(pdf_bytes) and pdf_bytes[pos] in b" \t\r\n":
            pos += 1

    sx_pos = pdf_bytes.find(b"startxref", pos)
    if sx_pos < 0:
        return None
    trailer_inner = _extract_outer_dict_inner(pdf_bytes[pos:sx_pos])
    if trailer_inner is None:
        return None
    return xref, trailer_inner


def _format_incremental_xref(entries: list[tuple[int, int, int]]) -> bytes:
    """Format sorted ``(obj_num, byte_offset, gen_num)`` tuples into PDF xref subsections."""
    sorted_entries = sorted(entries, key=lambda item: item[0])
    groups: list[list[tuple[int, int, int]]] = []
    for item in sorted_entries:
        if not groups or item[0] != groups[-1][-1][0] + 1:
            groups.append([item])
        else:
            groups[-1].append(item)

    lines: list[str] = ["xref\n"]
    for grp in groups:
        lines.append(f"{grp[0][0]} {len(grp)}\n")
        for _, byte_off, gen_num in grp:
            lines.append(f"{byte_off:010d} {gen_num:05d} n \n")
    return "".join(lines).encode("ascii")


def _inject_pdf_outlines(pdf_bytes: bytes, bookmarks: list[tuple[str, int]]) -> bytes:
    """Append an incremental PDF ``/Outlines`` bookmark update to ``pdf_bytes``.

    Each entry in ``bookmarks`` is ``(title, zero_based_page_index)``. If ``bookmarks``
    is empty or ``pdf_bytes`` uses an unexpected xref layout, returns ``pdf_bytes``
    untouched so the valid base PDF from ``QPdfWriter`` is always preserved.
    """
    if not pdf_bytes or not bookmarks or not pdf_bytes.startswith(b"%PDF-"):
        return pdf_bytes

    try:
        tail = pdf_bytes[-65536:]
        m_sx = _STARTXREF_RE.search(tail)
        if m_sx is None:
            return pdf_bytes
        old_xref_offset = int(m_sx.group(1))

        parsed = _parse_classic_xref(pdf_bytes, old_xref_offset)
        if parsed is None:
            return pdf_bytes
        xref, trailer_inner = parsed

        m_size = re.search(rb"/Size\s+(\d+)\b", trailer_inner)
        m_root = re.search(rb"/Root\s+(\d+)\s+(\d+)\s+R\b", trailer_inner)
        if m_size is None or m_root is None:
            return pdf_bytes

        orig_size = int(m_size.group(1))
        root_num = int(m_root.group(1))
        root_gen = int(m_root.group(2))
        if root_num not in xref:
            return pdf_bytes

        root_off, _ = xref[root_num]
        root_body = _read_indirect_object_body(pdf_bytes, root_off, root_num, root_gen)
        if root_body is None:
            return pdf_bytes
        catalog_inner = _extract_outer_dict_inner(root_body)
        if catalog_inner is None or not re.search(rb"/Type\s*/Catalog(?![A-Za-z])", catalog_inner):
            return pdf_bytes

        m_pages = re.search(rb"/Pages\s+(\d+)\s+(\d+)\s+R\b", catalog_inner)
        if m_pages is None:
            return pdf_bytes
        pages_num = int(m_pages.group(1))
        pages_gen = int(m_pages.group(2))

        page_refs = _collect_page_refs(pdf_bytes, xref, pages_num, pages_gen)
        if not page_refs:
            return pdf_bytes

        max_page_idx = len(page_refs) - 1
        clean_bookmarks: list[tuple[str, int]] = []
        for idx, (raw_title, raw_page) in enumerate(bookmarks):
            title = str(raw_title or "").strip() or f"第 {idx + 1} 章"
            clamped_page = max(0, min(int(raw_page), max_page_idx))
            clean_bookmarks.append((title, clamped_page))
        if not clean_bookmarks:
            return pdf_bytes

        outlines_num = max(orig_size, max(xref.keys(), default=0) + 1)
        first_bm_num = outlines_num + 1
        last_bm_num = outlines_num + len(clean_bookmarks)
        new_size = last_bm_num + 1

        out = bytearray(pdf_bytes)
        if not out.endswith((b"\n", b"\r")):
            out.extend(b"\n")

        new_xref_entries: list[tuple[int, int, int]] = []

        # 1. Updated /Catalog pointing to /Outlines + /PageMode /UseOutlines
        cleaned_cat = re.sub(rb"/Outlines\s+\d+\s+\d+\s+R\b", b"", catalog_inner)
        cleaned_cat = re.sub(rb"/PageMode\s*/[A-Za-z0-9_]+", b"", cleaned_cat).strip()
        new_root_off = len(out)
        out.extend(f"{root_num} {root_gen} obj\n<<\n".encode("ascii"))
        out.extend(cleaned_cat)
        out.extend(
            f"\n/Outlines {outlines_num} 0 R\n/PageMode /UseOutlines\n>>\nendobj\n".encode("ascii")
        )
        new_xref_entries.append((root_num, new_root_off, root_gen))

        # 2. /Outlines root dictionary
        outlines_off = len(out)
        out.extend(
            (
                f"{outlines_num} 0 obj\n<<\n"
                f"/Type /Outlines\n"
                f"/First {first_bm_num} 0 R\n"
                f"/Last {last_bm_num} 0 R\n"
                f"/Count {len(clean_bookmarks)}\n"
                f">>\nendobj\n"
            ).encode("ascii")
        )
        new_xref_entries.append((outlines_num, outlines_off, 0))

        # 3. Individual bookmark item dictionaries
        total_bm = len(clean_bookmarks)
        for idx, (bm_title, page_idx) in enumerate(clean_bookmarks):
            bm_num = first_bm_num + idx
            page_obj_num, page_obj_gen = page_refs[page_idx]
            bm_off = len(out)
            title_lit = _encode_pdf_utf16be_literal(bm_title)

            out.extend(f"{bm_num} 0 obj\n<<\n/Title ".encode("ascii"))
            out.extend(title_lit)
            out.extend(f"\n/Parent {outlines_num} 0 R\n".encode("ascii"))
            if idx > 0:
                out.extend(f"/Prev {bm_num - 1} 0 R\n".encode("ascii"))
            if idx + 1 < total_bm:
                out.extend(f"/Next {bm_num + 1} 0 R\n".encode("ascii"))
            out.extend(
                f"/Dest [{page_obj_num} {page_obj_gen} R /XYZ null null null]\n>>\nendobj\n".encode(
                    "ascii"
                )
            )
            new_xref_entries.append((bm_num, bm_off, 0))

        # 4. Incremental xref table + trailer
        new_xref_off = len(out)
        out.extend(_format_incremental_xref(new_xref_entries))

        trailer_lines: list[bytes] = [
            b"trailer\n<<\n",
            f"/Size {new_size}\n".encode("ascii"),
            f"/Root {root_num} {root_gen} R\n".encode("ascii"),
            f"/Prev {old_xref_offset}\n".encode("ascii"),
        ]
        m_info = re.search(rb"/Info\s+(\d+\s+\d+\s+R)\b", trailer_inner)
        if m_info is not None:
            trailer_lines.append(b"/Info " + m_info.group(1) + b"\n")
        m_id = re.search(rb"/ID\s*(\[\s*<[0-9A-Fa-f]+>\s*<[0-9A-Fa-f]+>\s*\])", trailer_inner)
        if m_id is not None:
            trailer_lines.append(b"/ID " + m_id.group(1) + b"\n")
        trailer_lines.append(f">>\nstartxref\n{new_xref_off}\n%%EOF\n".encode("ascii"))
        out.extend(b"".join(trailer_lines))

        result = bytes(out)
        if not result.startswith(b"%PDF-") or not result.rstrip().endswith(b"%%EOF"):
            return pdf_bytes
        return result
    except Exception:
        return pdf_bytes


# ---------------------------------------------------------------------------
# Atomic, source-protecting export writer (shared by the PDF reader view)
# ---------------------------------------------------------------------------

_NO_SPACE_ERRNOS = frozenset(
    code for code in (errno.ENOSPC, getattr(errno, "EDQUOT", None)) if code is not None
)
_MAX_RENAME_ATTEMPTS = 999


class ExportWriteError(OSError):
    """Raised when an export cannot be committed safely (protected target, disk full, ...)."""


def file_identity(path: Path | str, *, follow_symlinks: bool = True) -> tuple[int, int] | None:
    """Return ``(st_dev, st_ino)`` for ``path`` or ``None`` when it is missing / has no inode number."""
    try:
        st = os.stat(os.fspath(path), follow_symlinks=follow_symlinks)
    except (OSError, ValueError):
        return None
    if not st.st_ino:
        return None
    return (int(st.st_dev), int(st.st_ino))


def _canonical_path_key(path: Path | str) -> str:
    try:
        resolved = os.path.realpath(os.fspath(path))
    except (OSError, ValueError):
        resolved = os.path.abspath(os.fspath(path))
    return os.path.normcase(os.path.normpath(resolved))


def _protected_identities(
    protected_paths: Iterable[Path | str | None] | None,
) -> tuple[set[tuple[int, int]], set[str]]:
    idents: set[tuple[int, int]] = set()
    keys: set[str] = set()
    for item in protected_paths or ():
        if not item:
            continue
        for follow in (True, False):
            ident = file_identity(item, follow_symlinks=follow)
            if ident is not None:
                idents.add(ident)
        keys.add(_canonical_path_key(item))
        keys.add(os.path.normcase(os.path.normpath(os.path.abspath(os.fspath(item)))))
    return idents, keys


def _is_protected_target(
    candidate: Path,
    idents: set[tuple[int, int]],
    keys: set[str],
) -> bool:
    if not idents and not keys:
        return False
    if _canonical_path_key(candidate) in keys:
        return True
    for follow in (True, False):
        ident = file_identity(candidate, follow_symlinks=follow)
        if ident is not None and ident in idents:
            return True
    return False


def resolve_export_target(
    out_path: Path | str,
    *,
    protected_paths: Iterable[Path | str | None] | None = None,
    on_conflict: str = "rename",
) -> Path:
    """Return the path an export may replace without touching any protected (open source) file.

    The requested path is kept when it is not a protected file (an ordinary existing file is
    replaced atomically, as the save dialog already confirmed). When it resolves - directly, via a
    hardlink (same ``(st_dev, st_ino)``) or via a symlink - to a protected file, the export is
    redirected to the first free ``stem (N).ext`` sibling, or rejected when ``on_conflict='reject'``.
    """
    target = Path(os.fspath(out_path))
    idents, keys = _protected_identities(protected_paths)
    if not _is_protected_target(target, idents, keys):
        if target.is_dir():
            raise ExportWriteError(errno.EISDIR, "导出目标是一个文件夹", os.fspath(target))
        return target
    if on_conflict != "rename":
        raise ExportWriteError(
            errno.EEXIST,
            "导出目标指向正在阅读的源文件，已拒绝覆盖",
            os.fspath(target),
        )
    for counter in range(2, _MAX_RENAME_ATTEMPTS + 2):
        candidate = target.with_name(f"{target.stem} ({counter}){target.suffix}")
        if os.path.lexists(candidate):
            continue
        if _is_protected_target(candidate, idents, keys):
            continue
        return candidate
    raise ExportWriteError(errno.EEXIST, "无法分配不冲突的导出文件名", os.fspath(target))


def _unlink_owned_temp(path: Path, ident: tuple[int, int] | None) -> None:
    """Delete ``path`` only when it is still the temp file this writer created."""
    current = file_identity(path, follow_symlinks=False)
    if current is None:
        if not os.path.lexists(path):
            return
    elif ident is not None and current != ident:
        return
    try:
        os.unlink(path)
    except OSError:
        pass


def _fsync_directory(folder: Path) -> None:
    if os.name == "nt":
        return
    try:
        dfd = os.open(os.fspath(folder), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dfd)
    except OSError:
        pass
    finally:
        os.close(dfd)


def validate_utf8_text_file(path: Path | str) -> None:
    """Format check for Markdown / TXT exports: non-empty valid UTF-8."""
    raw = Path(os.fspath(path)).read_bytes()
    if not raw.strip():
        raise ValueError("导出文本为空，已中止写入")
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("导出文本不是有效的 UTF-8，已中止写入") from exc


def validate_pdf_file(path: Path | str) -> None:
    """Format check for PDF exports: header + structural validation."""
    p = Path(os.fspath(path))
    with open(p, "rb") as fh:
        head = fh.read(8)
    if not head.startswith(b"%PDF-"):
        raise ValueError("生成的 PDF 内容无效")
    validate_ebook_file(p, "pdf")


def atomic_write_export_bytes(
    payload: bytes,
    out_path: Path | str,
    *,
    protected_paths: Iterable[Path | str | None] | None = None,
    validator: Callable[[Path], None] | None = None,
    on_conflict: str = "rename",
    cancel: Callable[[], bool] | object | None = None,
) -> Path:
    """Atomically publish ``payload`` without ever overwriting a protected (open source) file.

    Writes into an owned ``mkstemp`` sibling, flushes + fsyncs it, verifies it is non-empty and
    passes ``validator``, then commits with ``os.replace``. On any failure only the owned temp file
    is removed; a full disk is reported as :class:`ExportWriteError` with ``errno.ENOSPC``.
    """
    _check_cancel(cancel)
    data = bytes(payload or b"")
    if not data:
        raise ValueError("导出内容为空，已中止写入")
    final = resolve_export_target(out_path, protected_paths=protected_paths, on_conflict=on_conflict)
    final.parent.mkdir(parents=True, exist_ok=True)

    tmp_path: Path | None = None
    tmp_ident: tuple[int, int] | None = None
    fd: int | None = None
    fd_owned = False
    try:
        fd, tmp_name = tempfile.mkstemp(
            dir=str(final.parent),
            prefix=f".{final.name}.",
            suffix=".tmp",
        )
        fd_owned = True
        tmp_path = Path(tmp_name)
        try:
            st = os.fstat(fd)
            tmp_ident = (int(st.st_dev), int(st.st_ino)) if st.st_ino else None
        except OSError:
            tmp_ident = None
        fp = os.fdopen(fd, "wb")
        fd_owned = False
        with fp:
            fp.write(data)
            fp.flush()
            durable._sync(fp.fileno())
        _check_cancel(cancel)
        size = os.stat(tmp_path, follow_symlinks=False).st_size
        if size != len(data) or size <= 0:
            raise ValueError("导出临时文件大小校验失败，已中止写入")
        if validator is not None:
            validator(tmp_path)
        _check_cancel(cancel)
        idents, keys = _protected_identities(protected_paths)
        if _is_protected_target(final, idents, keys):
            # The target turned into a protected file while we were writing: never replace it.
            final = resolve_export_target(final, protected_paths=protected_paths, on_conflict=on_conflict)
        if tmp_ident is not None and file_identity(tmp_path, follow_symlinks=False) != tmp_ident:
            raise ExportWriteError(errno.EEXIST, "导出临时文件在提交前已被外部替换", os.fspath(tmp_path))
        durable._replace(
            os.fspath(tmp_path),
            os.fspath(final),
            durable.BACKGROUND_RETRIES,
            durable.BACKGROUND_MAX_WAIT,
        )
    except BaseException as exc:
        if fd_owned and fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
            fd_owned = False
        if tmp_path is not None:
            _unlink_owned_temp(tmp_path, tmp_ident)
        if (
            isinstance(exc, OSError)
            and not isinstance(exc, ExportWriteError)
            and (exc.errno in _NO_SPACE_ERRNOS or durable.is_full(exc))
        ):
            raise ExportWriteError(
                errno.ENOSPC,
                "磁盘空间不足，导出未完成；已清理临时文件，原有文件未改动",
                os.fspath(final),
            ) from exc
        raise
    _fsync_directory(final.parent)
    return final


def _atomic_write_verified_pdf(
    pdf_bytes: bytes,
    out_path: Path | str,
    *,
    cancel: Callable[[], bool] | object | None = None,
    protected_paths: Iterable[Path | str | None] | None = None,
) -> Path:
    _check_cancel(cancel)
    if not pdf_bytes or not pdf_bytes.startswith(b"%PDF-"):
        raise ValueError("生成的 PDF 内容无效")

    def _validate(tmp: Path) -> None:
        validate_ebook_file(tmp, "pdf", cancel=cancel)

    return atomic_write_export_bytes(
        pdf_bytes,
        out_path,
        protected_paths=protected_paths,
        validator=_validate,
        cancel=cancel,
    )


# ---------------------------------------------------------------------------
# Public Exporters
# ---------------------------------------------------------------------------


def export_pdf(
    doc: BookDocument,
    out_path: Path | str,
    *,
    options: ExportOptions | None = None,
    annotations: list[AnnotationItem] | None = None,
    progress_cb: Callable[..., None] | None = None,
    cancel: Callable[[], bool] | object | None = None,
    protected_paths: Iterable[Path | str | None] | None = None,
) -> Path:
    """Export ``BookDocument`` into a publication-grade 300-DPI PDF with ``/Outlines`` bookmarks."""
    _check_cancel(cancel)
    _ensure_qt_app()

    opts = options if options is not None else ExportOptions(fmt="pdf")
    preset_key, w_mm, h_mm, _ = _resolve_page_preset(opts.page_preset)
    m_left, m_top, m_right, m_bottom = _PRESET_MARGINS_MM[preset_key]
    font_family = _resolve_font_family(opts.font_family)
    font_pt, line_spacing = _effective_typography(preset_key, opts)

    meta = doc.metadata
    book_title = (meta.title or "未命名书籍").strip()
    chapters = list(doc.chapters)
    if not chapters:
        chapters = [ChapterNode(index=0, title=book_title, content_text=meta.description or "")]

    annots_by_chapter: dict[int, list[AnnotationItem]] = defaultdict(list)
    if opts.include_annotations and annotations:
        for item in sorted(annotations, key=lambda a: (a.chapter_index, a.start_offset, a.created_at)):
            annots_by_chapter[item.chapter_index].append(item)

    qbuf = QBuffer()
    qbuf.open(QIODevice.OpenModeFlag.WriteOnly)
    writer = QPdfWriter(qbuf)
    writer.setResolution(_PDF_DPI)
    writer.setPageSize(QPageSize(QSizeF(w_mm, h_mm), QPageSize.Unit.Millimeter))
    writer.setPageMargins(
        QMarginsF(m_left, m_top, m_right, m_bottom),
        QPageLayout.Unit.Millimeter,
    )
    writer.setTitle(book_title)
    writer.setCreator("COZONE")

    page_w, page_h, header_h, body_h, footer_h = _compute_band_metrics(writer, preset_key, font_pt)
    image_resources = _prepare_image_resources(doc.resources, max_w_px=page_w, max_h_px=body_h)

    chapter_htmls: list[tuple[str, int, str]] = []
    for idx, ch in enumerate(chapters):
        _check_cancel(cancel)
        ch_title = _chapter_display_title(ch, idx + 1)
        ch_annots = annots_by_chapter.get(ch.index, [])
        if not ch_annots and ch.index != idx:
            ch_annots = annots_by_chapter.get(idx, [])
        ch_html = _build_chapter_html(
            ch,
            idx + 1,
            options=opts,
            font_pt=font_pt,
            chapter_annotations=ch_annots,
        )
        chapter_htmls.append((ch_title, max(1, int(ch.level or 1)), ch_html))

    # Measure chapter page counts upfront when TOC is requested so printed TOC page numbers are exact.
    toc_td: QTextDocument | None = None
    if opts.include_toc and chapter_htmls:
        measured_counts: list[int] = []
        for _ch_title, _lvl, ch_html in chapter_htmls:
            _check_cancel(cancel)
            tmp_td = _create_paginated_document(
                ch_html,
                writer=writer,
                body_w=page_w,
                body_h=body_h,
                font_family=font_family,
                font_pt=font_pt,
                line_spacing=line_spacing,
                indent_paragraphs=opts.indent_paragraphs,
                apply_block_indent=True,
                image_resources=image_resources,
            )
            measured_counts.append(max(1, tmp_td.pageCount()))

        cover_offset = 1 if opts.include_cover else 0
        placeholder_entries = [
            (ch_title, lvl, 1) for ch_title, lvl, _ in chapter_htmls
        ]
        probe_toc_td = _create_paginated_document(
            _build_toc_html(placeholder_entries, font_pt=font_pt),
            writer=writer,
            body_w=page_w,
            body_h=body_h,
            font_family=font_family,
            font_pt=font_pt,
            line_spacing=max(1.35, min(1.65, line_spacing)),
            indent_paragraphs=False,
            apply_block_indent=False,
        )
        toc_page_count = max(1, probe_toc_td.pageCount())

        # Build TOC with exact 1-based starting page numbers (re-check once if digit width alters count).
        for _ in range(2):
            running_page = cover_offset + toc_page_count + 1
            toc_entries: list[tuple[str, int, int]] = []
            for (ch_title, lvl, _), ch_pages in zip(chapter_htmls, measured_counts, strict=True):
                toc_entries.append((ch_title, lvl, running_page))
                running_page += ch_pages
            toc_td = _create_paginated_document(
                _build_toc_html(toc_entries, font_pt=font_pt),
                writer=writer,
                body_w=page_w,
                body_h=body_h,
                font_family=font_family,
                font_pt=font_pt,
                line_spacing=max(1.35, min(1.65, line_spacing)),
                indent_paragraphs=False,
                apply_block_indent=False,
            )
            actual_toc_pages = max(1, toc_td.pageCount())
            if actual_toc_pages == toc_page_count:
                break
            toc_page_count = actual_toc_pages

    total_steps = len(chapter_htmls) + (1 if opts.include_cover else 0) + (1 if toc_td is not None else 0)
    done_steps = 0
    _notify_progress(progress_cb, 0, max(1, total_steps), book_title)

    painter = QPainter()
    if not painter.begin(writer):
        qbuf.close()
        raise RuntimeError("无法初始化 PDF 绘图引擎")

    current_page_idx = 0
    started_any_page = False
    chapter_start_page_indices: list[int] = []
    bookmarks: list[tuple[str, int]] = []

    try:
        # 1. Optional Cover Page (Page 1, 0-based index 0)
        if opts.include_cover:
            _check_cancel(cancel)
            _draw_cover_page(
                painter,
                meta=meta,
                page_w=page_w,
                page_h=page_h,
                font_family=font_family,
                font_pt=font_pt,
                preset_key=preset_key,
                total_words=doc.total_words(),
            )
            current_page_idx = 1
            started_any_page = True
            done_steps += 1
            _notify_progress(progress_cb, done_steps, total_steps, "封面")

        # 2. Optional Table of Contents Page(s)
        if toc_td is not None:
            _check_cancel(cancel)
            current_page_idx = _render_paginated_document(
                toc_td,
                writer=writer,
                painter=painter,
                page_w=page_w,
                page_h=page_h,
                header_h=header_h,
                body_h=body_h,
                footer_h=footer_h,
                font_family=font_family,
                font_pt=font_pt,
                preset_key=preset_key,
                book_title=book_title,
                section_title="目录",
                start_page_idx=current_page_idx,
                need_new_page_first=started_any_page,
                draw_chrome_on_first_page=False,
                cancel=cancel,
            )
            started_any_page = True
            done_steps += 1
            _notify_progress(progress_cb, done_steps, total_steps, "目录")

        # 3. Chapters (each starting on a fresh page, recording 0-based chapter_start_page_indices)
        for ch_title, _lvl, ch_html in chapter_htmls:
            _check_cancel(cancel)
            ch_td = _create_paginated_document(
                ch_html,
                writer=writer,
                body_w=page_w,
                body_h=body_h,
                font_family=font_family,
                font_pt=font_pt,
                line_spacing=line_spacing,
                indent_paragraphs=opts.indent_paragraphs,
                apply_block_indent=True,
                image_resources=image_resources,
            )
            ch_start_idx = current_page_idx
            chapter_start_page_indices.append(ch_start_idx)
            bookmarks.append((ch_title, ch_start_idx))

            current_page_idx = _render_paginated_document(
                ch_td,
                writer=writer,
                painter=painter,
                page_w=page_w,
                page_h=page_h,
                header_h=header_h,
                body_h=body_h,
                footer_h=footer_h,
                font_family=font_family,
                font_pt=font_pt,
                preset_key=preset_key,
                book_title=book_title,
                section_title=ch_title,
                start_page_idx=current_page_idx,
                need_new_page_first=started_any_page,
                draw_chrome_on_first_page=True,
                cancel=cancel,
            )
            started_any_page = True
            done_steps += 1
            _notify_progress(progress_cb, done_steps, total_steps, ch_title)
    finally:
        painter.end()
        qbuf.close()

    if current_page_idx <= 0:
        raise ValueError("PDF 导出失败：未生成有效页面")

    base_pdf = bytes(qbuf.data())
    if not base_pdf.startswith(b"%PDF-"):
        raise ValueError("PDF 导出失败：文件头无效")

    final_pdf = _inject_pdf_outlines(base_pdf, bookmarks)
    return _atomic_write_verified_pdf(final_pdf, out_path, cancel=cancel, protected_paths=protected_paths)


def _format_annotation_timestamp(ts: float) -> str:
    if ts <= 0:
        return ""
    try:
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
    except (OSError, OverflowError, ValueError):
        return ""


def export_annotations_pdf(
    meta: BookMetadata,
    annotations: list[AnnotationItem],
    out_path: Path | str,
    *,
    options: ExportOptions | None = None,
    progress_cb: Callable[..., None] | None = None,
    cancel: Callable[[], bool] | object | None = None,
    protected_paths: Iterable[Path | str | None] | None = None,
) -> Path:
    """Export a formatted Reading Notes & Highlights PDF booklet for ``meta`` and ``annotations``."""
    _check_cancel(cancel)
    _ensure_qt_app()

    opts = options if options is not None else ExportOptions(fmt="pdf", page_preset="A5")
    preset_key, w_mm, h_mm, _ = _resolve_page_preset(opts.page_preset)
    m_left, m_top, m_right, m_bottom = _PRESET_MARGINS_MM[preset_key]
    font_family = _resolve_font_family(opts.font_family)
    font_pt, line_spacing = _effective_typography(preset_key, opts)

    book_title = (meta.title or "未命名书籍").strip()
    doc_title = f"{book_title} · 读书笔记与高亮摘录"

    qbuf = QBuffer()
    qbuf.open(QIODevice.OpenModeFlag.WriteOnly)
    writer = QPdfWriter(qbuf)
    writer.setResolution(_PDF_DPI)
    writer.setPageSize(QPageSize(QSizeF(w_mm, h_mm), QPageSize.Unit.Millimeter))
    writer.setPageMargins(
        QMarginsF(m_left, m_top, m_right, m_bottom),
        QPageLayout.Unit.Millimeter,
    )
    writer.setTitle(doc_title)
    writer.setCreator("COZONE")

    page_w, page_h, header_h, body_h, footer_h = _compute_band_metrics(writer, preset_key, font_pt)

    sorted_items = sorted(
        annotations or [],
        key=lambda a: (a.chapter_index, a.start_offset, a.created_at),
    )
    grouped: list[tuple[str, list[AnnotationItem]]] = []
    group_map: dict[int, tuple[str, list[AnnotationItem]]] = {}
    for item in sorted_items:
        ch_idx = int(item.chapter_index)
        if ch_idx not in group_map:
            ch_label = (item.chapter_title or "").strip() or f"第 {ch_idx + 1} 章"
            bucket: list[AnnotationItem] = []
            group_map[ch_idx] = (ch_label, bucket)
            grouped.append((ch_label, bucket))
        group_map[ch_idx][1].append(item)

    h1_pt = round(font_pt * 1.48, 1)
    h2_pt = round(font_pt * 1.18, 1)
    meta_pt = max(7.5, round(font_pt * 0.88, 1))
    body_pt = round(font_pt, 1)
    export_date = datetime.now().strftime("%Y-%m-%d")

    header_html = (
        '<div style="padding-bottom:12px; margin-bottom:14px; border-bottom:1px solid #27272a;">'
        f'<h1 style="text-indent:0; font-size:{h1_pt}pt; font-weight:bold; color:#18181b; '
        f'margin:0 0 6px 0;">{html.escape(book_title)}</h1>'
        f'<p style="text-indent:0; font-size:{meta_pt}pt; color:#52525b; margin:0;">'
        f"作者：{html.escape(meta.authors_display)}　·　读书笔记与摘录（共 {len(sorted_items)} 条）"
        f"　·　导出日期：{export_date}</p>"
        "</div>"
    )

    body_parts: list[str] = [header_html]
    if not grouped:
        body_parts.append(
            f'<p style="text-indent:0; font-size:{body_pt}pt; color:#71717a; margin-top:18px;">'
            "暂无高亮或批注记录。</p>"
        )
    else:
        for ch_label, items in grouped:
            body_parts.append(
                f'<h2 style="text-indent:0; font-size:{h2_pt}pt; font-weight:bold; color:#18181b; '
                f'margin-top:14px; margin-bottom:8px;">{html.escape(ch_label)} '
                f'<span style="font-size:{meta_pt}pt; font-weight:normal; color:#71717a;">'
                f"（{len(items)} 条）</span></h2>"
            )
            for item in items:
                accent = ANNOTATION_COLORS.get(item.color_key, ANNOTATION_COLORS["sand"])
                quote = html.escape((item.quote_text or "").strip())
                note = html.escape((item.note_text or "").strip())
                ts_str = _format_annotation_timestamp(item.updated_at or item.created_at)
                card_lines: list[str] = []
                if quote:
                    card_lines.append(
                        f'<p style="text-indent:0; margin:0 0 5px 0; font-size:{body_pt}pt; '
                        f'color:#18181b;">「{quote}」</p>'
                    )
                if note:
                    card_lines.append(
                        f'<p style="text-indent:0; margin:0 0 4px 0; font-size:{meta_pt}pt; '
                        f'color:#3f3f46;"><b>笔记：</b>{note}</p>'
                    )
                if ts_str:
                    card_lines.append(
                        f'<p style="text-indent:0; margin:0; font-size:{max(7.0, meta_pt - 0.8):.1f}pt; '
                        f'color:#71717a;">{ts_str}</p>'
                    )
                if not card_lines:
                    card_lines.append(
                        f'<p style="text-indent:0; margin:0; font-size:{meta_pt}pt; color:#71717a;">'
                        "（空白标记）</p>"
                    )
                body_parts.append(
                    '<table width="100%" cellspacing="0" cellpadding="8" '
                    'style="margin-top:6px; margin-bottom:8px; background-color:#fafafa;">'
                    "<tr>"
                    f'<td width="6" bgcolor="{accent}"></td>'
                    f"<td>{''.join(card_lines)}</td>"
                    "</tr></table>"
                )

    td = _create_paginated_document(
        "".join(body_parts),
        writer=writer,
        body_w=page_w,
        body_h=body_h,
        font_family=font_family,
        font_pt=font_pt,
        line_spacing=max(1.4, min(1.8, line_spacing)),
        indent_paragraphs=False,
        apply_block_indent=False,
    )

    # Locate the 0-based page index of each chapter heading block inside the booklet for bookmarks.
    bookmarks: list[tuple[str, int]] = []
    if grouped:
        layout = td.documentLayout()
        blk = td.begin()
        group_idx = 0
        while blk.isValid() and group_idx < len(grouped):
            if blk.blockFormat().headingLevel() == 2:
                rect = layout.blockBoundingRect(blk)
                p_idx = max(0, int(rect.y() // max(1.0, body_h)))
                bookmarks.append((grouped[group_idx][0], p_idx))
                group_idx += 1
            blk = blk.next()
    else:
        bookmarks.append((doc_title, 0))

    painter = QPainter()
    if not painter.begin(writer):
        qbuf.close()
        raise RuntimeError("无法初始化 PDF 绘图引擎")

    try:
        total_pages = _render_paginated_document(
            td,
            writer=writer,
            painter=painter,
            page_w=page_w,
            page_h=page_h,
            header_h=header_h,
            body_h=body_h,
            footer_h=footer_h,
            font_family=font_family,
            font_pt=font_pt,
            preset_key=preset_key,
            book_title=book_title,
            section_title="读书笔记",
            start_page_idx=0,
            need_new_page_first=False,
            draw_chrome_on_first_page=False,
            cancel=cancel,
        )
    finally:
        painter.end()
        qbuf.close()

    if total_pages <= 0:
        raise ValueError("读书笔记 PDF 导出失败：未生成有效页面")

    _notify_progress(progress_cb, 1, 1, doc_title)

    base_pdf = bytes(qbuf.data())
    final_pdf = _inject_pdf_outlines(base_pdf, bookmarks)
    return _atomic_write_verified_pdf(final_pdf, out_path, cancel=cancel, protected_paths=protected_paths)


__all__ = [
    "PAGE_PRESETS",
    "ExportWriteError",
    "_inject_pdf_outlines",
    "atomic_write_export_bytes",
    "export_annotations_pdf",
    "export_pdf",
    "file_identity",
    "resolve_export_target",
    "validate_pdf_file",
    "validate_utf8_text_file",
]
