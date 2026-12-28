"""双页仿真对开电子书阅读器（方案 03）：支持双页对开、单页分页与连续滚动三种模式，支持本地与流式阅读。"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import errno
import inspect
import logging
import math
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import threading
import time
import uuid

from PySide6.QtCore import QObject, QPoint, QPointF, QRectF, QSize, QSizeF, Qt, QTimer, SIGNAL, Signal
from PySide6.QtGui import (
    QAbstractTextDocumentLayout,
    QAction,
    QActionGroup,
    QColor,
    QFont,
    QFontMetrics,
    QImage,
    QKeyEvent,
    QLinearGradient,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPalette,
    QPen,
    QPixmap,
    QTextBlockFormat,
    QTextCharFormat,
    QTextCursor,
    QTextDocument,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QPushButton,
    QSizePolicy,
    QSlider,
    QStackedWidget,
    QTextBrowser,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)
import shiboken6

from ...core import settings as _settings
from ...core.ebook_ast import ANNOTATION_COLORS
from ..qthreads import FnWorker, disconnect_all, release
from .ebook_widgets import (
    _ensure_min_contrast,
    _srgb_luminance as _srgb_luminance,
    _wcag_contrast as _wcag_contrast,
    contrast_ratio,
    is_qt_valid,
)
from .theme import DARK_THEMES, STUDIO_THEMES, TOKENS, mono_font, resolved_tokens, studio_theme
from .widgets import EmptyState, PillSegment, StatusBadge, _bind_theme_changed

_log = logging.getLogger("cozone.ebook_reflow_view")
_STORE_ERRORS = (sqlite3.Error, OSError, RuntimeError, ValueError, TypeError, AttributeError, LookupError)
_SESSION_ERRORS = (OSError, RuntimeError, ValueError, TypeError, AttributeError, LookupError)
_CHAPTER_ERRORS = (AttributeError, TypeError, ValueError, RuntimeError)

try:
    from .ebook_page_curl import (
        DEFAULT_PAGE_TURN_STYLE,
        PAGE_TURN_STYLES,
        PageCurlOverlay,
        derive_page_curl_shading,
        normalize_page_turn_style,
    )
except ImportError:
    derive_page_curl_shading = None  # type: ignore[assignment]
    PAGE_TURN_STYLES: tuple[tuple[str, str], ...] = (
        ("curl", "仿真翻页"),
        ("slide", "平滑滑动"),
        ("none", "无动画"),
    )
    DEFAULT_PAGE_TURN_STYLE = "curl"

    def normalize_page_turn_style(raw: str | None) -> str:
        val = str(raw or "").strip().lower()
        if val in ("curl", "slide", "none"):
            return val
        return DEFAULT_PAGE_TURN_STYLE

    class PageCurlOverlay(QWidget):  # type: ignore[no-redef]
        """Minimal no-op fallback overlay used before ``ebook_page_curl`` is merged."""

        turn_finished = Signal()

        def __init__(self, parent: QWidget | None = None):
            super().__init__(parent)
            self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
            self._is_active: bool = False
            self._progress: float = 0.0
            self._style_mode: str = DEFAULT_PAGE_TURN_STYLE
            self._before_pm: QPixmap | None = None
            self._after_pm: QPixmap | None = None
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
            before_pm,
            after_pm,
            book_rect,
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
            _ = (
                before_pm,
                after_pm,
                book_rect,
                direction,
                is_dual_spread,
                touch_y_ratio,
                paper_bg,
                paper_border,
                is_dark_paper,
                duration_ms,
            )
            norm = normalize_page_turn_style(style)
            self._style_mode = norm
            if norm == "none":
                self.finish_immediately()
                return False
            self._progress = 1.0
            self._is_active = False
            self.hide()
            self.turn_finished.emit()
            return True

        def begin_drag(
            self,
            before_pm,
            after_pm,
            book_rect,
            *,
            direction: int = 1,
            is_dual_spread: bool = True,
            touch_y_ratio: float = 0.78,
            paper_bg: str = "",
            paper_border: str = "",
            is_dark_paper: bool = False,
        ) -> None:
            _ = (
                book_rect,
                direction,
                is_dual_spread,
                touch_y_ratio,
                paper_bg,
                paper_border,
                is_dark_paper,
            )
            self._before_pm = before_pm
            self._after_pm = after_pm
            self._is_active = True
            self._progress = 0.0

        def update_drag(self, progress: float, touch_y_ratio: float = 0.78) -> None:
            _ = touch_y_ratio
            self._progress = max(0.0, min(1.0, float(progress)))

        def end_drag(self, commit: bool, *, on_revert=None) -> None:
            self._is_active = False
            self._progress = 1.0 if commit else 0.0
            self._before_pm = None
            self._after_pm = None
            self.hide()
            if not commit and callable(on_revert):
                on_revert()
            self.turn_finished.emit()

        def finish_immediately(self) -> None:
            was_active = self._is_active
            self._is_active = False
            self._progress = 0.0
            self._before_pm = None
            self._after_pm = None
            self.hide()
            if was_active:
                self.turn_finished.emit()

        def render_frame_image(self, progress: float | None = None) -> QImage:
            _ = progress
            img = QImage(max(1, self.width()), max(1, self.height()), QImage.Format.Format_ARGB32_Premultiplied)
            img.fill(Qt.transparent)
            return img


def _rgb_hex(r: int, g: int, b: int) -> str:
    """Format RGB integers into a canonical color string via QColor."""
    return QColor(int(r), int(g), int(b)).name()


READING_CHARS_PER_MIN = 450


def estimate_remaining_minutes(
    remaining_chars: int | None,
    *,
    chars_per_min: int = READING_CHARS_PER_MIN,
) -> int | None:
    """Estimate remaining reading minutes from character count (~450 chars/min), or None if unknown."""
    if remaining_chars is None:
        return None
    chars = int(remaining_chars)
    if chars <= 0:
        return None
    speed = max(1, int(chars_per_min or READING_CHARS_PER_MIN))
    return max(1, int(math.ceil(float(chars) / float(speed))))


def format_reader_footer_status(
    page_num: int,
    page_total: int,
    book_pct: float,
    eta_minutes: int | None = None,
) -> str:
    """Format footer reading telemetry as '本章 X/Y · 全书 Z% · 约剩 N 分钟' (omitting ETA if unknown)."""
    p_total = max(1, int(page_total or 1))
    p_cur = max(1, min(int(page_num or 1), p_total))
    pct_clamped = max(0.0, min(100.0, float(book_pct or 0.0)))
    base = f"本章 {p_cur}/{p_total} · 全书 {pct_clamped:.0f}%"
    if eta_minutes is not None and int(eta_minutes) > 0:
        return f"{base} · 约剩 {int(eta_minutes)} 分钟"
    return base


PAPER_THEMES: dict[str, dict[str, str]] = {
    "obsidian": {
        "label": "暗夜黑",
        "bg": _rgb_hex(0x13, 0x13, 0x17),
        "fg": _rgb_hex(0xE4, 0xE4, 0xE7),
        "muted": _rgb_hex(0x8E, 0x8E, 0x98),
        "border": _rgb_hex(0x26, 0x26, 0x2F),
    },
    "midnight": {
        "label": "深空灰",
        "bg": _rgb_hex(0x18, 0x19, 0x20),
        "fg": _rgb_hex(0xDC, 0xDF, 0xE4),
        "muted": _rgb_hex(0x8B, 0x90, 0x9A),
        "border": _rgb_hex(0x2A, 0x2C, 0x36),
    },
    "paper": {
        "label": "暖羊皮",
        "bg": _rgb_hex(0xF4, 0xEF, 0xE4),
        "fg": _rgb_hex(0x1C, 0x19, 0x17),
        "muted": _rgb_hex(0x6B, 0x63, 0x56),
        "border": _rgb_hex(0xD6, 0xCF, 0xC0),
    },
    "alabaster": {
        "label": "磨砂暖砂",
        "bg": _rgb_hex(0xF1, 0xEE, 0xE9),
        "fg": _rgb_hex(0x35, 0x32, 0x2E),
        "muted": _rgb_hex(0x5C, 0x57, 0x50),
        "border": _rgb_hex(0xCC, 0xC7, 0xBD),
    },
}

EXTRA_PAPER_PRESETS: dict[str, dict[str, str]] = {
    "eye_green": {
        "label": "护眼绿",
        "bg": _rgb_hex(0xE4, 0xF0, 0xE2),
        "fg": _rgb_hex(0x17, 0x25, 0x18),
        "muted": _rgb_hex(0x3A, 0x52, 0x3C),
        "border": _rgb_hex(0xB6, 0xCF, 0xB3),
    },
}

PAPER_PRESET_ALIASES: dict[str, str] = {
    "parchment": "paper",
    "warm": "paper",
    "warm_paper": "paper",
    "eye-green": "eye_green",
    "eye_green": "eye_green",
    "eyegreen": "eye_green",
    "ink-dark": "obsidian",
    "ink_dark": "obsidian",
    "ink": "obsidian",
}


def _normalize_paper_key(raw: str | None) -> str:
    key = str(raw or "").strip().lower()
    if not key:
        return ""
    if key in PAPER_THEMES or key in EXTRA_PAPER_PRESETS:
        return key
    return PAPER_PRESET_ALIASES.get(key, "")


def _paper_spec(theme_key: str) -> dict[str, str]:
    norm = _normalize_paper_key(theme_key)
    if norm in PAPER_THEMES:
        return PAPER_THEMES[norm]
    if norm in EXTRA_PAPER_PRESETS:
        return EXTRA_PAPER_PRESETS[norm]
    return PAPER_THEMES["obsidian"]


def _is_dark_paper(theme_key: str) -> bool:
    return _normalize_paper_key(theme_key) in DARK_THEMES


def _default_paper_for_studio_theme(theme_name: str | None) -> str:
    name = str(theme_name or "").strip().lower()
    if name in PAPER_THEMES and name in STUDIO_THEMES:
        return name
    return "obsidian"


def _shell_selection_hex(theme_name: str) -> str:
    base = TOKENS.get(theme_name, {})
    if theme_name == "midnight":
        return str(base.get("sel") or studio_theme.token("sel"))
    if theme_name in ("paper", "alabaster"):
        return str(base.get("pressed") or studio_theme.token("hover"))
    return str(base.get("sel") or studio_theme.token("sel"))


def reflow_shell_palette(theme_key: str | None = None, accent_key: str | None = None) -> dict[str, str]:
    """Resolve dynamic reflow reader shell chrome color tokens with WCAG >= 4.5:1 text contrast."""
    th = theme_key if theme_key in STUDIO_THEMES else studio_theme.name
    if th not in TOKENS:
        th = "obsidian"
    acc = accent_key if accent_key is not None else studio_theme.accent_key
    t = resolved_tokens(th, acc)
    is_dark = th in DARK_THEMES

    chrome_bg = t["surface"]
    chrome_text = _ensure_min_contrast(t["text"], chrome_bg, t["accent"])
    chrome_muted = _ensure_min_contrast(t["muted"], chrome_bg, chrome_text)

    banner_bg = t["card2"]
    banner_text = _ensure_min_contrast(t["text"], banner_bg, chrome_text)

    err_bg = t["err_bg"]
    err_cand = t["err"]
    if contrast_ratio(err_cand, err_bg) < 4.5:
        shifted = QColor(err_cand).lighter(130) if is_dark else QColor(err_cand).darker(135)
        err_cand = shifted.name()
    err_fg = _ensure_min_contrast(err_cand, err_bg, chrome_text)

    sel_bar_bg = t["card2"]
    sel_bar_text = _ensure_min_contrast(t["text"], sel_bar_bg, chrome_text)
    sel_bar_muted = _ensure_min_contrast(t["muted"], sel_bar_bg, sel_bar_text)

    drawer_bg = t["surface"]
    drawer_text = _ensure_min_contrast(t["text"], drawer_bg, chrome_text)
    drawer_muted = _ensure_min_contrast(t["muted"], drawer_bg, drawer_text)
    drawer_btn_bg = t["card2"]
    drawer_btn_text = _ensure_min_contrast(t["text"], drawer_btn_bg, drawer_text)

    list_bg = t["card"]
    list_text = _ensure_min_contrast(t["text"], list_bg, chrome_text)

    hover_bg = t["hover"]
    hover_text = _ensure_min_contrast(t["text"], hover_bg, chrome_text)

    sel_bg = _shell_selection_hex(th)
    sel_text = _ensure_min_contrast(t["text"], sel_bg, t["accent_fg"])

    input_bg = t["input"]
    input_text = _ensure_min_contrast(t["text"], input_bg, chrome_text)

    seg_bg = t["input"]
    seg_muted = _ensure_min_contrast(t["muted"], seg_bg, chrome_text)
    seg_active_bg = t["card2"] if is_dark else t["card"]
    seg_active_text = _ensure_min_contrast(t["text"], seg_active_bg, chrome_text)

    menu_bg = t["menu"]
    menu_text = _ensure_min_contrast(t["text"], menu_bg, chrome_text)

    pri_bg = t["text"]
    pri_fg = t["bg"] if contrast_ratio(t["bg"], pri_bg) >= 4.5 else t["accent_fg"]
    pri_hover = t["muted"] if is_dark else t["accent_hover"]
    if contrast_ratio(pri_fg, pri_hover) < 4.5:
        pri_hover = pri_bg

    return {
        "theme": th,
        "is_dark": "1" if is_dark else "0",
        "stage_bg": t["bg"],
        "chrome_bg": chrome_bg,
        "chrome_text": chrome_text,
        "chrome_muted": chrome_muted,
        "banner_bg": banner_bg,
        "banner_text": banner_text,
        "err_bg": err_bg,
        "err_fg": err_fg,
        "sel_bar_bg": sel_bar_bg,
        "sel_bar_text": sel_bar_text,
        "sel_bar_muted": sel_bar_muted,
        "drawer_bg": drawer_bg,
        "drawer_text": drawer_text,
        "drawer_muted": drawer_muted,
        "drawer_btn_bg": drawer_btn_bg,
        "drawer_btn_text": drawer_btn_text,
        "list_bg": list_bg,
        "list_text": list_text,
        "hover_bg": hover_bg,
        "hover_text": hover_text,
        "sel_bg": sel_bg,
        "sel_text": sel_text,
        "input_bg": input_bg,
        "input_text": input_text,
        "seg_bg": seg_bg,
        "seg_muted": seg_muted,
        "seg_active_bg": seg_active_bg,
        "seg_active_text": seg_active_text,
        "menu_bg": menu_bg,
        "menu_text": menu_text,
        "status_bg": chrome_bg,
        "pri_bg": pri_bg,
        "pri_fg": pri_fg,
        "pri_hover": pri_hover,
        "border": t["border"],
        "border_strong": t["border_strong"],
        "disabled_fg": t["disabled"],
    }


def _file_dev_ino(path: Path | str, *, follow_symlinks: bool = True) -> tuple[int, int] | None:
    try:
        st = os.stat(path, follow_symlinks=follow_symlinks)
    except OSError:
        return None
    if not st.st_ino:
        return None
    return (int(st.st_dev), int(st.st_ino))


def _canonical_norm_path(path: Path | str) -> str:
    raw = os.fspath(path)
    try:
        resolved = os.path.realpath(raw)
    except OSError:
        resolved = os.path.abspath(raw)
    return os.path.normcase(os.path.normpath(resolved))


def _matches_protected_source(target: Path, protected_paths: Sequence[Path]) -> Path | None:
    if not protected_paths:
        return None
    target_ident = _file_dev_ino(target, follow_symlinks=True)
    target_norm = _canonical_norm_path(target)
    for src in protected_paths:
        src_ident = _file_dev_ino(src, follow_symlinks=True)
        if target_ident is not None and src_ident is not None and target_ident == src_ident:
            return src
        try:
            if os.path.exists(target) and os.path.exists(src) and os.path.samefile(target, src):
                return src
        except OSError:
            pass
        if _canonical_norm_path(src) == target_norm:
            return src
    return None


def _unlink_owned_temp(path: Path, expected_ident: tuple[int, int] | None) -> None:
    try:
        st = os.stat(path, follow_symlinks=False)
    except OSError:
        return
    if expected_ident is not None and st.st_ino and (int(st.st_dev), int(st.st_ino)) != expected_ident:
        return
    try:
        os.unlink(path)
    except OSError:
        pass


def _atomic_write_text_safe(
    target: Path,
    text: str,
    *,
    protected_paths: Sequence[Path] = (),
    encoding: str = "utf-8",
) -> Path:
    """Write non-empty text via same-dir owned temp + flush + fsync + os.replace with source-file protection."""
    conflict = _matches_protected_source(target, protected_paths)
    if conflict is not None:
        raise PermissionError(
            errno.EPERM,
            f"目标与电子书原文件「{conflict.name}」相同，已阻止覆盖",
            os.fspath(target),
        )
    payload = text.encode(encoding)
    if not payload or not text.strip():
        raise ValueError("导出内容为空，已中止写入")

    target.parent.mkdir(parents=True, exist_ok=True)
    fd, raw_tmp = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    tmp_path = Path(raw_tmp)
    tmp_ident: tuple[int, int] | None = None
    committed = False
    try:
        try:
            st_fd = os.fstat(fd)
            if st_fd.st_ino:
                tmp_ident = (int(st_fd.st_dev), int(st_fd.st_ino))
        except OSError:
            tmp_ident = None

        with os.fdopen(fd, "wb") as fh:
            fd = -1
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())

        st_tmp = os.stat(tmp_path, follow_symlinks=False)
        if tmp_ident is not None and st_tmp.st_ino and (int(st_tmp.st_dev), int(st_tmp.st_ino)) != tmp_ident:
            raise OSError(errno.EEXIST, "导出临时文件已被外部替换", os.fspath(tmp_path))
        if st_tmp.st_size <= 0:
            raise ValueError("导出临时文件为空，已中止写入")

        conflict_commit = _matches_protected_source(target, protected_paths)
        if conflict_commit is not None:
            raise PermissionError(
                errno.EPERM,
                f"目标与电子书原文件「{conflict_commit.name}」相同，已阻止覆盖",
                os.fspath(target),
            )

        os.replace(tmp_path, target)
        committed = True
        return target
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if not committed:
            _unlink_owned_temp(tmp_path, tmp_ident)

HIGHLIGHT_PALETTE: dict[str, tuple[str, str]] = {
    "sand": (ANNOTATION_COLORS["sand"], "暖沙"),
    "sage": (ANNOTATION_COLORS["sage"], "雾苔"),
    "lavender": (ANNOTATION_COLORS["lavender"], "浅紫"),
    "clay": (ANNOTATION_COLORS["clay"], "陶红"),
}

FONT_CHOICES: tuple[tuple[str, str], ...] = (
    ("宋体", "SimSun"),
    ("楷体", "KaiTi"),
    ("微软雅黑", "Microsoft YaHei"),
)

DUAL_FALLBACK_WIDTH = 860
PROGRESS_DEBOUNCE_MS = 800
CHAPTER_FETCH_WATCHDOG_MS = 8000

_TAG_RE = re.compile(r"<[^>]+>")
_BR_BLOCK_RE = re.compile(r"(?i)<\s*(?:br\s*/?|/p|/div|/li|/h[1-6]|/blockquote)\s*>")


@dataclass
class _FallbackAnnotation:
    annotation_id: str
    book_id: str
    chapter_index: int
    chapter_title: str = ""
    page_index: int = 0
    start_offset: int = 0
    end_offset: int = 0
    quote_text: str = ""
    note_text: str = ""
    color_key: str = "sand"
    created_at: float = 0.0
    updated_at: float = 0.0


@dataclass
class _FallbackChapter:
    index: int
    title: str
    content_text: str = ""
    content_html: str = ""
    level: int = 1
    source_url: str = ""
    href: str = ""
    word_count: int = 0
    blocks: list = field(default_factory=list)


def _make_annotation_item(**kwargs):
    try:
        from ...core.ebook_ast import AnnotationItem

        return AnnotationItem(**kwargs)
    except (ImportError, TypeError, ValueError):
        return _FallbackAnnotation(**kwargs)


_HEADING_NORM_RE = re.compile(r"[\s\u3000·•:：—\-–_《》「」『』【】()（）.、，,]+")


def _strip_duplicate_leading_title(lines: list[str], chapter_title: str) -> list[str]:
    if not lines:
        return lines
    raw_title = str(chapter_title or "").strip()
    if not raw_title:
        return lines
    first = lines[0].strip()
    if first == raw_title:
        return lines[1:]
    norm_t = _HEADING_NORM_RE.sub("", raw_title).lower()
    norm_f = _HEADING_NORM_RE.sub("", first).lower()
    if norm_t and norm_f == norm_t:
        return lines[1:]
    return lines


def _extract_paragraphs(chapter) -> list[str]:
    """Extract clean normalized paragraphs from a ChapterNode, dropping a duplicate leading heading."""
    if chapter is None:
        return []
    ch_title = str(getattr(chapter, "title", "") or "").strip()
    plain_fn = getattr(chapter, "plain_paragraphs", None)
    if callable(plain_fn):
        try:
            paras = [str(p).strip() for p in plain_fn() if str(p).strip()]
            if paras:
                return _strip_duplicate_leading_title(paras, ch_title)
        except _CHAPTER_ERRORS as exc:
            _log.debug("plain_paragraphs extraction fallback: %s", exc)
    raw_text = str(getattr(chapter, "content_text", "") or "")
    if not raw_text.strip():
        raw_html = str(getattr(chapter, "content_html", "") or "")
        if raw_html.strip():
            step = _BR_BLOCK_RE.sub("\n", raw_html)
            raw_text = _TAG_RE.sub("", step)
    lines: list[str] = []
    for line in raw_text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        cleaned = line.replace("\u3000", " ").strip()
        if cleaned:
            lines.append(cleaned)
    return _strip_duplicate_leading_title(lines, ch_title)


def _highlight_qcolor(color_key: str, is_dark_paper: bool) -> QColor:
    hex_col = HIGHLIGHT_PALETTE.get(color_key, HIGHLIGHT_PALETTE["sand"])[0]
    col = QColor(hex_col)
    col.setAlpha(78 if is_dark_paper else 128)
    return col


def _populate_chapter_text_document(
    doc: QTextDocument,
    *,
    chapter_title: str,
    paragraphs: list[str],
    font_family: str,
    font_px: int,
    fg_hex: str,
    muted_hex: str,
    is_dark_paper: bool,
    annotations: list,
    include_heading: bool = True,
    first_para_is_continuation: bool = False,
    base_offset: int = 0,
) -> tuple[int, str]:
    """Populate ``doc`` using QTextCursor blocks with 2-em CJK paragraph indentation and highlight ranges.

    Returns ``(body_char_start_offset, full_plain_text)``.
    """
    doc.clear()
    doc.setDocumentMargin(0.0)
    base_font = QFont(font_family)
    base_font.setPixelSize(max(12, int(font_px)))
    doc.setDefaultFont(base_font)

    cursor = QTextCursor(doc)
    cursor.beginEditBlock()

    fg_color = QColor(fg_hex)
    body_start = 0

    if include_heading and chapter_title.strip():
        h_block = QTextBlockFormat()
        h_block.setTopMargin(4.0)
        h_block.setBottomMargin(float(max(14, int(font_px * 0.95))))
        h_block.setLineHeight(135.0, QTextBlockFormat.LineHeightTypes.ProportionalHeight.value)
        h_char = QTextCharFormat()
        h_font = QFont(font_family)
        h_font.setPixelSize(max(16, int(round(font_px * 1.32))))
        h_font.setWeight(QFont.Weight.DemiBold)
        h_char.setFont(h_font)
        h_char.setForeground(fg_color)
        cursor.setBlockFormat(h_block)
        cursor.setCharFormat(h_char)
        cursor.insertText(chapter_title.strip())
        if paragraphs:
            cursor.insertBlock()
        body_start = cursor.position()

    p_block = QTextBlockFormat()
    p_block.setTextIndent(float(font_px * 2.0))
    p_block.setTopMargin(0.0)
    p_block.setBottomMargin(float(max(8, int(round(font_px * 0.58)))))
    p_block.setLineHeight(178.0, QTextBlockFormat.LineHeightTypes.ProportionalHeight.value)

    cont_block = QTextBlockFormat(p_block)
    cont_block.setTextIndent(0.0)

    p_char = QTextCharFormat()
    p_char.setFont(base_font)
    p_char.setForeground(fg_color)

    if not paragraphs:
        empty_block = QTextBlockFormat()
        empty_block.setTopMargin(12.0)
        empty_char = QTextCharFormat()
        empty_char.setFont(base_font)
        empty_char.setForeground(QColor(muted_hex))
        cursor.setBlockFormat(empty_block)
        cursor.setCharFormat(empty_char)
        cursor.insertText("本章暂无正文内容。")
    else:
        for idx, para in enumerate(paragraphs):
            if idx > 0:
                cursor.insertBlock()
            cursor.setBlockFormat(cont_block if (idx == 0 and first_para_is_continuation) else p_block)
            cursor.setCharFormat(p_char)
            cursor.insertText(para)

    full_plain = doc.toPlainText()
    doc_len = len(full_plain)

    for ann in annotations or ():
        color_key = str(getattr(ann, "color_key", "sand") or "sand")
        bg = _highlight_qcolor(color_key, is_dark_paper)
        start = int(getattr(ann, "start_offset", -1) or -1)
        end = int(getattr(ann, "end_offset", -1) or -1)
        quote = str(getattr(ann, "quote_text", "") or "").strip()

        matched_s = -1
        matched_e = -1
        if 0 <= start < end:
            adj_s = max(0, start - int(base_offset))
            adj_e = min(doc_len, end - int(base_offset))
            if 0 <= adj_s < adj_e <= doc_len:
                if base_offset > 0 or not quote or full_plain[adj_s:adj_e] == quote:
                    matched_s, matched_e = adj_s, adj_e
        if matched_s < 0 and quote:
            pos = full_plain.find(quote)
            if pos >= 0:
                matched_s, matched_e = pos, pos + len(quote)
        if 0 <= matched_s < matched_e <= doc_len:
            hl_cur = QTextCursor(doc)
            hl_cur.setPosition(matched_s)
            hl_cur.setPosition(matched_e, QTextCursor.MoveMode.KeepAnchor)
            hl_fmt = QTextCharFormat()
            hl_fmt.setBackground(bg)
            hl_cur.mergeCharFormat(hl_fmt)

    cursor.endEditBlock()
    return body_start, full_plain


def _recolor_document_foreground(
    doc: QTextDocument,
    fg_hex: str,
    muted_hex: str,
    *,
    empty_placeholder: str = "本章暂无正文内容。",
) -> None:
    """Update text foreground ink in-place for instant paper preview without reflowing or altering highlights."""
    plain = doc.toPlainText()
    if not plain:
        return
    ink = QColor(muted_hex if plain.strip() == empty_placeholder else fg_hex)
    cur = QTextCursor(doc)
    cur.beginEditBlock()
    cur.select(QTextCursor.SelectionType.Document)
    fmt = QTextCharFormat()
    fmt.setForeground(ink)
    cur.mergeCharFormat(fmt)
    cur.endEditBlock()


class _PaperSwatchButton(QPushButton):
    """Clickable paper theme pill swatch for the bottom reader bar with non-blocking hover preview."""

    preview_entered = Signal(str)
    preview_left = Signal(str)

    def __init__(self, theme_key: str, label: str, parent: QWidget | None = None):
        super().__init__(label, parent)
        self.theme_key = theme_key
        self.setCheckable(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.setToolTip(f"{label}纸张"[:18])
        _bind_theme_changed(self, "_sync_metrics")
        self._sync_metrics()

    def _swatch_font(self) -> QFont:
        f = QFont(self.font())
        scale = max(90, min(120, int(getattr(studio_theme, "scale_pct", 100) or 100)))
        f.setPointSizeF(round(8.5 * scale / 100.0, 2))
        f.setWeight(QFont.Weight.DemiBold if self.isChecked() else QFont.Weight.Normal)
        return f

    def _sync_metrics(self) -> None:
        self.updateGeometry()
        self.update()

    def enterEvent(self, event) -> None:  # noqa: N802
        self.preview_entered.emit(self.theme_key)
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self.preview_left.emit(self.theme_key)
        super().leaveEvent(event)

    def sizeHint(self) -> QSize:  # noqa: N802
        fm = QFontMetrics(self._swatch_font())
        text_w = max(fm.horizontalAdvance(self.text()), self.fontMetrics().horizontalAdvance(self.text()))
        w = max(60, int(text_w) + 26)
        h = max(26, int(fm.height()) + 10)
        return QSize(w, h)

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return self.sizeHint()

    def paintEvent(self, _event) -> None:  # noqa: N802
        spec = _paper_spec(self.theme_key)
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        r = QRectF(self.rect()).adjusted(1.0, 1.0, -1.0, -1.0)
        p.setBrush(QColor(spec["bg"]))
        edge = QColor(studio_theme.token("text") if self.isChecked() else spec["border"])
        p.setPen(QPen(edge, 1.8 if self.isChecked() else 1.0))
        p.drawRoundedRect(r, 7.0, 7.0)

        dot_r = QRectF(r.left() + 7.0, r.center().y() - 4.0, 8.0, 8.0)
        p.setPen(QPen(QColor(spec["border"]), 0.8))
        p.setBrush(QColor(spec["fg"]))
        p.drawEllipse(dot_r)

        p.setFont(self._swatch_font())
        p.setPen(QColor(spec["fg"]))
        text_rect = QRectF(dot_r.right() + 4.0, r.top(), max(16.0, r.right() - dot_r.right() - 8.0), r.height())
        p.drawText(text_rect, Qt.AlignVCenter | Qt.AlignLeft, self.text())
        p.end()


class _ColorDotButton(QPushButton):
    """Low-saturation annotation highlight color dot."""

    def __init__(self, color_key: str, hex_color: str, label: str, parent: QWidget | None = None):
        super().__init__(parent)
        self.color_key = color_key
        self._hex = hex_color
        self.setCheckable(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedSize(22, 22)
        self.setToolTip(f"{label}高亮"[:18])

    def paintEvent(self, _event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        cx, cy = self.width() / 2.0, self.height() / 2.0
        col = QColor(self._hex)
        if self.isChecked():
            p.setPen(QPen(QColor(studio_theme.token("text")), 1.6))
            p.setBrush(Qt.NoBrush)
            p.drawEllipse(QRectF(cx - 9.5, cy - 9.5, 19.0, 19.0))
        p.setPen(QPen(QColor(0, 0, 0, 55), 0.8))
        p.setBrush(col)
        p.drawEllipse(QRectF(cx - 6.5, cy - 6.5, 13.0, 13.0))
        p.end()


class DualSpreadCanvas(QWidget):
    """Two-page open-book spread stage with vertical center spine gradient, headers, footers, and text selection."""

    page_turn_requested = Signal(int)  # -1 backward, +1 forward
    page_turn_instant_requested = Signal(int)  # auto-repeat rapid turn without animation jitter
    page_turn_at_requested = Signal(int, float)  # (direction, touch_y_ratio)
    drag_curl_started = Signal(int, float)  # (direction, touch_y_ratio)
    drag_curl_moved = Signal(float, float)  # (progress, touch_y_ratio)
    drag_curl_finished = Signal(bool)  # commit
    selection_changed = Signal(str, int, int)  # (quote_text, start_offset, end_offset)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setMouseTracking(True)
        self.setAccessibleName("双页对开阅读画布")

        self._doc = QTextDocument(self)
        self._book_title: str = ""
        self._chapter_title: str = ""
        self._paragraphs: list[str] = []
        self._annotations: list = []
        self._theme_key: str = _default_paper_for_studio_theme(studio_theme.name)
        self._preview_theme_key: str | None = None
        self._font_family: str = "Microsoft YaHei"
        self._font_px: int = 17
        self._spread_left_page: int = 0
        self._total_pages: int = 1
        self._bookmarked_pages: set[int] = set()

        self._sel_anchor: int = -1
        self._sel_pos: int = -1
        self._dragging: bool = False
        self._press_pt = QPointF()
        self._edge_curl_candidate_dir: int = 0
        self._edge_curl_active: bool = False
        self._edge_curl_progress: float = 0.0
        self._edge_curl_touch_y: float = 0.78
        self._wheel_accum: int = 0

        self._book_rect = QRectF()
        self._left_text_rect = QRectF()
        self._right_text_rect = QRectF()
        self._page_inner_size = QSizeF(320.0, 440.0)
        self._defer_resize_to_parent: bool = False
        self._resize_paginate_timer = QTimer(self)
        self._resize_paginate_timer.setSingleShot(True)
        self._resize_paginate_timer.setInterval(60)
        self._resize_paginate_timer.timeout.connect(self._apply_deferred_resize_pagination)

    @property
    def total_pages(self) -> int:
        return max(1, self._total_pages)

    @property
    def left_page_index(self) -> int:
        return self._spread_left_page

    @property
    def active_paper_theme(self) -> str:
        return self._preview_theme_key or self._theme_key

    def set_preview_theme(self, theme_key: str | None) -> None:
        """Apply an instant paper color preview without repaginating or altering the reading offset."""
        norm = _normalize_paper_key(theme_key) if theme_key else ""
        target = norm or None
        if target == self._preview_theme_key:
            return
        self._preview_theme_key = target
        spec = _paper_spec(self.active_paper_theme)
        _recolor_document_foreground(self._doc, spec["fg"], spec["muted"])
        self.update()

    def text_document(self) -> QTextDocument:
        return self._doc

    def selected_range(self) -> tuple[str, int, int]:
        if self._sel_anchor < 0 or self._sel_pos < 0 or self._sel_anchor == self._sel_pos:
            return "", 0, 0
        s = min(self._sel_anchor, self._sel_pos)
        e = max(self._sel_anchor, self._sel_pos)
        plain = self._doc.toPlainText()
        s = max(0, min(s, len(plain)))
        e = max(s, min(e, len(plain)))
        return plain[s:e].strip(), s, e

    def clear_selection(self) -> None:
        if self._sel_anchor != -1 or self._sel_pos != -1:
            self._sel_anchor = -1
            self._sel_pos = -1
            self.selection_changed.emit("", 0, 0)
            self.update()

    def set_bookmarked_pages(self, pages: set[int]) -> None:
        self._bookmarked_pages = set(pages or ())
        self.update()

    def set_spread_page(self, page_index: int) -> int:
        total = max(1, self._total_pages)
        clamped = max(0, min(int(page_index), total - 1))
        even_left = clamped - (clamped % 2)
        if even_left != self._spread_left_page:
            self._spread_left_page = even_left
            self.clear_selection()
            self.update()
        return self._spread_left_page

    def page_for_offset(self, char_offset: int) -> int:
        if char_offset <= 0 or self._total_pages <= 1:
            return 0
        lay = self._doc.documentLayout()
        _ = lay.documentSize()
        plain_len = max(1, len(self._doc.toPlainText()))
        clamped = max(0, min(int(char_offset), plain_len - 1))
        block = self._doc.findBlock(clamped)
        if block.isValid():
            rect = lay.blockBoundingRect(block)
            ph = max(1.0, self._page_inner_size.height())
            blay = block.layout()
            line_y = rect.top()
            if blay is not None and blay.lineCount() > 0:
                line = blay.lineForTextPosition(max(0, clamped - block.position()))
                if line.isValid():
                    line_y = rect.top() + line.y()
            return max(0, min(int((line_y + 1.0) // ph), self._total_pages - 1))
        ratio = max(0.0, min(1.0, float(char_offset) / float(plain_len)))
        return max(0, min(int(ratio * self._total_pages), self._total_pages - 1))

    def spread_char_span(self, left_page: int | None = None) -> tuple[int, int]:
        """Return ``(start_char_offset, end_char_offset)`` covered by the 2-page spread starting at ``left_page``."""
        lay = self._doc.documentLayout()
        _ = lay.documentSize()
        plain = self._doc.toPlainText()
        plain_len = len(plain)
        if plain_len <= 0:
            return 0, 0
        lp = self._spread_left_page if left_page is None else max(0, int(left_page))
        ph = max(1.0, self._page_inner_size.height())
        y_min = lp * ph - 1.0
        y_max = min(self._total_pages, lp + 2) * ph - 1.0
        first_off = -1
        last_off = 0
        block = self._doc.begin()
        while block.isValid():
            rect = lay.blockBoundingRect(block)
            blay = block.layout()
            bpos = block.position()
            if blay is not None:
                for i in range(blay.lineCount()):
                    line = blay.lineAt(i)
                    ly = rect.top() + line.y()
                    if y_min <= ly < y_max:
                        s = bpos + line.textStart()
                        e = s + line.textLength()
                        if first_off < 0:
                            first_off = s
                        last_off = max(last_off, e)
            block = block.next()
        if first_off < 0:
            return 0, plain_len
        return first_off, max(first_off + 1, min(plain_len, last_off))

    def offset_for_page(self, page_idx: int) -> int:
        s, _ = self.spread_char_span(page_idx)
        return s

    def set_chapter_content(
        self,
        *,
        book_title: str,
        chapter_title: str,
        paragraphs: list[str],
        annotations: list,
        theme_key: str,
        font_family: str,
        font_px: int,
        target_page: int = 0,
        start_at_end: bool = False,
    ) -> None:
        self._book_title = str(book_title or "")
        self._chapter_title = str(chapter_title or "")
        self._paragraphs = list(paragraphs or [])
        self._annotations = list(annotations or [])
        self._theme_key = _normalize_paper_key(theme_key) or "obsidian"
        self._preview_theme_key = None
        self._font_family = str(font_family or "Microsoft YaHei")
        self._font_px = max(12, min(32, int(font_px)))
        self._sel_anchor = -1
        self._sel_pos = -1
        self._rebuild_and_paginate()
        if start_at_end:
            last_idx = max(0, self._total_pages - 1)
            self._spread_left_page = last_idx - (last_idx % 2)
        else:
            clamped = max(0, min(int(target_page), max(0, self._total_pages - 1)))
            self._spread_left_page = clamped - (clamped % 2)
        self.update()

    def update_style(self, *, theme_key: str, font_family: str, font_px: int, annotations: list | None = None) -> None:
        plain_len = max(1, len(self._doc.toPlainText()))
        approx_ratio = float(self._spread_left_page) / float(max(1, self._total_pages))
        approx_char = int(approx_ratio * plain_len)
        norm_key = _normalize_paper_key(theme_key)
        if norm_key:
            self._theme_key = norm_key
        self._preview_theme_key = None
        self._font_family = str(font_family or self._font_family)
        self._font_px = max(12, min(32, int(font_px)))
        if annotations is not None:
            self._annotations = list(annotations)
        self._rebuild_and_paginate()
        new_page = self.page_for_offset(approx_char)
        self._spread_left_page = new_page - (new_page % 2)
        self.update()

    def _compute_geometry(self) -> None:
        w = max(320.0, float(self.width()))
        h = max(240.0, float(self.height()))
        margin_x = max(18.0, min(44.0, w * 0.03))
        margin_y = max(12.0, min(28.0, h * 0.025))
        avail_w = max(280.0, w - margin_x * 2.0)
        avail_h = max(210.0, h - margin_y * 2.0)
        book_w = min(avail_w, max(640.0, avail_h * 1.48))
        book_w = min(book_w, avail_w)
        book_h = avail_h
        bx = (w - book_w) * 0.5
        by = (h - book_h) * 0.5
        self._book_rect = QRectF(bx, by, book_w, book_h)

        half_w = book_w * 0.5
        pad_outer = max(24.0, min(46.0, half_w * 0.085))
        pad_spine = max(26.0, min(48.0, half_w * 0.092))
        header_h = 42.0
        footer_h = 38.0
        inner_w = max(120.0, half_w - pad_outer - pad_spine)
        inner_h = max(120.0, book_h - header_h - footer_h)

        self._left_text_rect = QRectF(bx + pad_outer, by + header_h, inner_w, inner_h)
        self._right_text_rect = QRectF(bx + half_w + pad_spine, by + header_h, inner_w, inner_h)
        self._page_inner_size = QSizeF(inner_w, inner_h)

    def _rebuild_and_paginate(self) -> None:
        if hasattr(self, "_resize_paginate_timer") and is_qt_valid(self._resize_paginate_timer):
            self._resize_paginate_timer.stop()
        self._compute_geometry()
        spec = _paper_spec(self._theme_key)
        is_dark = _is_dark_paper(self._theme_key)
        _populate_chapter_text_document(
            self._doc,
            chapter_title=self._chapter_title,
            paragraphs=self._paragraphs,
            font_family=self._font_family,
            font_px=self._font_px,
            fg_hex=spec["fg"],
            muted_hex=spec["muted"],
            is_dark_paper=is_dark,
            annotations=self._annotations,
            include_heading=(self._spread_left_page == 0 or True),
        )
        self._doc.setPageSize(self._page_inner_size)
        self._total_pages = max(1, int(self._doc.pageCount()))
        if self._spread_left_page >= self._total_pages:
            last_idx = max(0, self._total_pages - 1)
            self._spread_left_page = last_idx - (last_idx % 2)

    def _apply_deferred_resize_pagination(self) -> None:
        if not is_qt_valid(self) or not self._paragraphs or self.isHidden():
            return
        self._doc.setPageSize(self._page_inner_size)
        self._total_pages = max(1, int(self._doc.pageCount()))
        if self._spread_left_page >= self._total_pages:
            last_idx = max(0, self._total_pages - 1)
            self._spread_left_page = last_idx - (last_idx % 2)
        self.update()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if event is not None and event.size() == event.oldSize():
            return
        old_size = QSizeF(self._page_inner_size)
        self._compute_geometry()
        if not self._paragraphs or self.isHidden() or self._defer_resize_to_parent:
            return
        if (
            abs(old_size.width() - self._page_inner_size.width()) >= 1.5
            or abs(old_size.height() - self._page_inner_size.height()) >= 1.5
        ):
            self._resize_paginate_timer.start(60)

    def _hit_test_doc_pos(self, pos: QPointF) -> int:
        ph = self._page_inner_size.height()
        if self._left_text_rect.adjusted(-12, -8, 12, 8).contains(pos):
            page_idx = self._spread_left_page
            local_x = pos.x() - self._left_text_rect.left()
            local_y = (pos.y() - self._left_text_rect.top()) + page_idx * ph
            return self._doc.documentLayout().hitTest(QPointF(local_x, local_y), Qt.FuzzyHit)
        right_page = self._spread_left_page + 1
        if right_page < self._total_pages and self._right_text_rect.adjusted(-12, -8, 12, 8).contains(pos):
            local_x = pos.x() - self._right_text_rect.left()
            local_y = (pos.y() - self._right_text_rect.top()) + right_page * ph
            return self._doc.documentLayout().hitTest(QPointF(local_x, local_y), Qt.FuzzyHit)
        return -1

    def _touch_y_ratio_for(self, pt: QPointF) -> float:
        if self._book_rect.height() <= 1.0:
            return 0.78
        raw = (pt.y() - self._book_rect.top()) / self._book_rect.height()
        return max(0.08, min(0.92, float(raw)))

    def _emit_click_turn(self, direction: int, touch_y_ratio: float) -> None:
        self.page_turn_at_requested.emit(int(direction), float(touch_y_ratio))
        self.page_turn_requested.emit(int(direction))

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            self.setFocus()
            pt = event.position()
            self._press_pt = pt
            self._edge_curl_candidate_dir = 0
            self._edge_curl_active = False
            self._edge_curl_progress = 0.0
            self._edge_curl_touch_y = self._touch_y_ratio_for(pt)

            if self._book_rect.contains(pt):
                rel_x = (pt.x() - self._book_rect.left()) / max(1.0, self._book_rect.width())
                if rel_x <= 0.11:
                    self.clear_selection()
                    self._dragging = False
                    self._edge_curl_candidate_dir = -1
                    super().mousePressEvent(event)
                    return
                if rel_x >= 0.89:
                    self.clear_selection()
                    self._dragging = False
                    self._edge_curl_candidate_dir = 1
                    super().mousePressEvent(event)
                    return

            hit = self._hit_test_doc_pos(pt)
            if hit >= 0:
                self._sel_anchor = hit
                self._sel_pos = hit
                self._dragging = True
                self.update()
            else:
                self.clear_selection()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.buttons() & Qt.LeftButton:
            pt = event.position()
            if self._edge_curl_candidate_dir != 0:
                dx_inward = (
                    (self._press_pt.x() - pt.x())
                    if self._edge_curl_candidate_dir > 0
                    else (pt.x() - self._press_pt.x())
                )
                ty = self._touch_y_ratio_for(pt)
                self._edge_curl_touch_y = ty
                span = max(80.0, self._book_rect.width() * 0.65)
                if not self._edge_curl_active:
                    if dx_inward >= 8.0:
                        self._edge_curl_active = True
                        self.drag_curl_started.emit(self._edge_curl_candidate_dir, ty)
                        prog = max(0.0, min(1.0, dx_inward / span))
                        self._edge_curl_progress = prog
                        self.drag_curl_moved.emit(prog, ty)
                else:
                    prog = max(0.0, min(1.0, dx_inward / span))
                    self._edge_curl_progress = prog
                    self.drag_curl_moved.emit(prog, ty)
                super().mouseMoveEvent(event)
                return
            if self._dragging:
                hit = self._hit_test_doc_pos(pt)
                if hit >= 0 and hit != self._sel_pos:
                    self._sel_pos = hit
                    self.update()
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            pt = event.position()
            if self._edge_curl_candidate_dir != 0:
                cand_dir = self._edge_curl_candidate_dir
                was_active = self._edge_curl_active
                prog = self._edge_curl_progress
                ty = self._touch_y_ratio_for(pt)
                self._edge_curl_candidate_dir = 0
                self._edge_curl_active = False
                self._edge_curl_progress = 0.0
                if was_active:
                    self.drag_curl_finished.emit(prog >= 0.20)
                else:
                    self._emit_click_turn(cand_dir, ty)
                super().mouseReleaseEvent(event)
                return

            was_dragging = self._dragging
            self._dragging = False
            moved = (pt - self._press_pt).manhattanLength()
            quote, s, e = self.selected_range()
            if was_dragging and moved >= 5.0 and quote:
                self.selection_changed.emit(quote, s, e)
                super().mouseReleaseEvent(event)
                return
            self.clear_selection()
            if self._book_rect.contains(pt):
                rel_x = (pt.x() - self._book_rect.left()) / max(1.0, self._book_rect.width())
                ty = self._touch_y_ratio_for(pt)
                if rel_x <= 0.26:
                    self._emit_click_turn(-1, ty)
                elif rel_x >= 0.74:
                    self._emit_click_turn(1, ty)
        super().mouseReleaseEvent(event)

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802
        delta = event.angleDelta().y() or event.angleDelta().x()
        phase = event.phase()
        if phase == Qt.ScrollEnd:
            self._wheel_accum = 0
            event.accept()
            return
        if delta == 0:
            super().wheelEvent(event)
            return
        if phase != Qt.NoScrollPhase:
            if (self._wheel_accum > 0 > delta) or (self._wheel_accum < 0 < delta):
                self._wheel_accum = 0
            self._wheel_accum += delta
            if abs(self._wheel_accum) < 120:
                event.accept()
                return
            direction = 1 if self._wheel_accum < 0 else -1
            self._wheel_accum = 0
            self.page_turn_requested.emit(direction)
            event.accept()
            return
        self._wheel_accum = 0
        self.page_turn_requested.emit(1 if delta < 0 else -1)
        event.accept()

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        key = event.key()
        is_fwd_space = key == Qt.Key_Space and not (event.modifiers() & Qt.ShiftModifier)
        if key in (Qt.Key_Right, Qt.Key_PageDown) or is_fwd_space:
            if event.isAutoRepeat():
                self.page_turn_instant_requested.emit(1)
            else:
                self.page_turn_requested.emit(1)
            event.accept()
            return
        if key in (Qt.Key_Left, Qt.Key_PageUp) or (key == Qt.Key_Space and (event.modifiers() & Qt.ShiftModifier)):
            if event.isAutoRepeat():
                self.page_turn_instant_requested.emit(-1)
            else:
                self.page_turn_requested.emit(-1)
            event.accept()
            return
        super().keyPressEvent(event)

    def _draw_single_page_slice(
        self,
        painter: QPainter,
        target_rect: QRectF,
        page_idx: int,
        spec: dict[str, str],
    ) -> None:
        if page_idx < 0 or page_idx >= self._total_pages:
            return
        ph = self._page_inner_size.height()
        pw = self._page_inner_size.width()
        clip_doc_rect = QRectF(0.0, page_idx * ph, pw, ph)

        painter.save()
        painter.translate(target_rect.left(), target_rect.top() - page_idx * ph)
        painter.setClipRect(clip_doc_rect)

        ctx = QAbstractTextDocumentLayout.PaintContext()
        ctx.clip = clip_doc_rect
        pal = QPalette()
        pal.setColor(QPalette.ColorRole.Text, QColor(spec["fg"]))
        ctx.palette = pal

        if self._sel_anchor >= 0 and self._sel_pos >= 0 and self._sel_anchor != self._sel_pos:
            sel = QAbstractTextDocumentLayout.Selection()
            cur = QTextCursor(self._doc)
            cur.setPosition(min(self._sel_anchor, self._sel_pos))
            cur.setPosition(max(self._sel_anchor, self._sel_pos), QTextCursor.MoveMode.KeepAnchor)
            sel.cursor = cur
            fmt = QTextCharFormat()
            is_dark = _is_dark_paper(self.active_paper_theme)
            sel_bg = QColor(spec["fg"])
            sel_bg.setAlpha(65 if is_dark else 42)
            fmt.setBackground(sel_bg)
            sel.format = fmt
            ctx.selections = [sel]

        self._doc.documentLayout().draw(painter, ctx)
        painter.restore()

    def paintEvent(self, _event) -> None:  # noqa: N802
        if self._book_rect.isEmpty():
            self._compute_geometry()
        active_key = self.active_paper_theme
        spec = _paper_spec(active_key)
        is_dark = _is_dark_paper(active_key)
        shell_is_dark = bool(studio_theme.is_dark)

        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.TextAntialiasing, True)

        # Stage ambient backdrop follows active shell theme independently of locked paper preset
        stage_bg = QColor(studio_theme.token("bg"))
        p.fillRect(self.rect(), stage_bg)

        shading = (
            derive_page_curl_shading(spec["bg"], spec["border"], is_dark_paper=is_dark)
            if callable(derive_page_curl_shading)
            else None
        )
        sh_col = shading.shadow_color if shading is not None else QColor(0, 0, 0)
        hi_col = shading.highlight_color if shading is not None else QColor(spec["bg"]).lighter(106)

        br = self._book_rect
        # Subtle layered book block edge / outer drop rim synced to active theme
        shadow_r = br.adjusted(-2.0, 2.0, 2.0, 5.0)
        p.setPen(Qt.NoPen)
        rim_alpha = 92 if shell_is_dark else 32
        p.setBrush(QColor(sh_col.red(), sh_col.green(), sh_col.blue(), rim_alpha))
        p.drawRoundedRect(shadow_r, 12.0, 12.0)

        # Stacked page-edge thickness cue
        stack_r = br.adjusted(2.0, 2.0, 2.0, 2.5)
        p.setBrush(QColor(spec["border"]))
        p.drawRoundedRect(stack_r, 10.5, 10.5)

        # Open book spread paper card
        p.setBrush(QColor(spec["bg"]))
        p.setPen(QPen(QColor(spec["border"]), 1.1))
        p.drawRoundedRect(br, 10.0, 10.0)

        clip_path = QPainterPath()
        clip_path.addRoundedRect(br, 10.0, 10.0)
        p.save()
        p.setClipPath(clip_path)

        # Vertical center book-spine crease & realistic 3D page curvature gradient synced with PageCurlOverlay
        cx = br.center().x()
        spine_half = max(24.0, min(42.0, br.width() * 0.036))
        grad = QLinearGradient(cx - spine_half, br.top(), cx + spine_half, br.top())
        sa = float(shading.spine_shadow_alpha) if shading is not None else (136.0 if is_dark else 72.0)
        ha = float(shading.spine_highlight_alpha) if shading is not None else (20.0 if is_dark else 76.0)
        grad.setColorAt(0.0, QColor(sh_col.red(), sh_col.green(), sh_col.blue(), 0))
        grad.setColorAt(0.35, QColor(sh_col.red(), sh_col.green(), sh_col.blue(), int(round(sa * 0.34))))
        grad.setColorAt(0.488, QColor(sh_col.red(), sh_col.green(), sh_col.blue(), int(round(sa))))
        grad.setColorAt(0.50, QColor(hi_col.red(), hi_col.green(), hi_col.blue(), int(round(ha))))
        grad.setColorAt(0.512, QColor(sh_col.red(), sh_col.green(), sh_col.blue(), int(round(sa * 0.90))))
        grad.setColorAt(0.65, QColor(sh_col.red(), sh_col.green(), sh_col.blue(), int(round(sa * 0.29))))
        grad.setColorAt(1.0, QColor(sh_col.red(), sh_col.green(), sh_col.blue(), 0))
        p.setPen(Qt.NoPen)
        p.setBrush(grad)
        p.drawRect(QRectF(cx - spine_half, br.top(), spine_half * 2.0, br.height()))

        # Center binding seam hairline
        seam_col = QColor(spec["border"])
        seam_col.setAlpha(210)
        p.setPen(QPen(seam_col, 1.0))
        p.drawLine(QPointF(cx, br.top() + 6.0), QPointF(cx, br.bottom() - 6.0))
        p.restore()

        # Running headers & hairline dividers
        meta_font = QFont(self._font_family)
        meta_font.setPixelSize(11)
        p.setFont(meta_font)
        muted_col = QColor(spec["muted"])
        rule_col = QColor(spec["border"])
        rule_col.setAlpha(120)
        fm = p.fontMetrics()

        lr = self._left_text_rect
        rr = self._right_text_rect
        left_page = self._spread_left_page
        right_page = left_page + 1

        # Left header (Book Title) & Right header (Chapter Title)
        p.setPen(muted_col)
        left_hdr = fm.elidedText(self._book_title or "阅读视图", Qt.ElideRight, int(lr.width()))
        right_hdr = fm.elidedText(self._chapter_title or "正文", Qt.ElideRight, int(rr.width()))
        p.drawText(QRectF(lr.left(), br.top() + 14.0, lr.width(), 18.0), Qt.AlignLeft | Qt.AlignVCenter, left_hdr)
        p.drawText(QRectF(rr.left(), br.top() + 14.0, rr.width(), 18.0), Qt.AlignRight | Qt.AlignVCenter, right_hdr)

        p.setPen(QPen(rule_col, 0.8))
        p.drawLine(QPointF(lr.left(), lr.top() - 7.0), QPointF(lr.right(), lr.top() - 7.0))
        p.drawLine(QPointF(rr.left(), rr.top() - 7.0), QPointF(rr.right(), rr.top() - 7.0))

        # Bookmark ribbon indicator if page in spread is bookmarked
        if left_page in self._bookmarked_pages or right_page in self._bookmarked_pages:
            rib_x = rr.right() - 14.0 if right_page in self._bookmarked_pages else lr.left() + 4.0
            rib = QPainterPath()
            rib.moveTo(rib_x, br.top() + 1.0)
            rib.lineTo(rib_x + 12.0, br.top() + 1.0)
            rib.lineTo(rib_x + 12.0, br.top() + 24.0)
            rib.lineTo(rib_x + 6.0, br.top() + 18.5)
            rib.lineTo(rib_x, br.top() + 24.0)
            rib.closeSubpath()
            p.setPen(Qt.NoPen)
            ribbon_col = HIGHLIGHT_PALETTE["clay"][0] if is_dark else TOKENS["alabaster"]["warn"]
            p.setBrush(QColor(ribbon_col))
            p.drawPath(rib)

        # Render Left & Right page slices from QTextDocument
        self._draw_single_page_slice(p, lr, left_page, spec)
        if right_page < self._total_pages:
            self._draw_single_page_slice(p, rr, right_page, spec)
        else:
            p.setPen(muted_col)
            end_note = "— 本章完 · 翻页进入下一章 —"
            p.drawText(rr, Qt.AlignCenter, end_note)

        # Page footers: 第 X 页 / Y 页
        foot_font = mono_font(8.5)
        p.setFont(foot_font)
        p.setPen(muted_col)
        left_footer = f"第 {left_page + 1} 页 / {self._total_pages} 页"
        p.drawText(
            QRectF(lr.left(), lr.bottom() + 10.0, lr.width(), 20.0),
            Qt.AlignLeft | Qt.AlignVCenter,
            left_footer,
        )
        if right_page < self._total_pages:
            right_footer = f"第 {right_page + 1} 页 / {self._total_pages} 页"
            p.drawText(
                QRectF(rr.left(), rr.bottom() + 10.0, rr.width(), 20.0),
                Qt.AlignRight | Qt.AlignVCenter,
                right_footer,
            )

        p.end()


class _ReaderTextBrowser(QTextBrowser):
    """Read-only single-column QTextBrowser supporting both paginated 'single' mode and continuous 'scroll' mode."""

    page_turn_requested = Signal(int)
    page_turn_instant_requested = Signal(int)
    user_scrolled = Signal(float)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setReadOnly(True)
        self.setOpenExternalLinks(False)
        self.setFrameShape(QFrame.NoFrame)
        self.setAccessibleName("单栏阅读正文")
        self._paginated_single: bool = False
        self._wheel_accum: int = 0
        self.verticalScrollBar().valueChanged.connect(self._on_scroll)

    def set_paginated_single(self, enabled: bool) -> None:
        self._paginated_single = bool(enabled)
        policy = Qt.ScrollBarAlwaysOff if self._paginated_single else Qt.ScrollBarAsNeeded
        self.setVerticalScrollBarPolicy(policy)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)

    def scroll_ratio(self) -> float:
        sb = self.verticalScrollBar()
        mx = sb.maximum()
        return 0.0 if mx <= 0 else max(0.0, min(1.0, float(sb.value()) / float(mx)))

    def _on_scroll(self, _val: int) -> None:
        if not self._paginated_single:
            self.user_scrolled.emit(self.scroll_ratio())

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802
        if self._paginated_single:
            delta = event.angleDelta().y() or event.angleDelta().x()
            phase = event.phase()
            if phase == Qt.ScrollEnd:
                self._wheel_accum = 0
                event.accept()
                return
            if delta != 0:
                if phase != Qt.NoScrollPhase:
                    if (self._wheel_accum > 0 > delta) or (self._wheel_accum < 0 < delta):
                        self._wheel_accum = 0
                    self._wheel_accum += delta
                    if abs(self._wheel_accum) < 120:
                        event.accept()
                        return
                    direction = 1 if self._wheel_accum < 0 else -1
                    self._wheel_accum = 0
                    self.page_turn_requested.emit(direction)
                    event.accept()
                    return
                self._wheel_accum = 0
                self.page_turn_requested.emit(1 if delta < 0 else -1)
                event.accept()
                return
        super().wheelEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        key = event.key()
        if self._paginated_single:
            if key in (Qt.Key_Right, Qt.Key_PageDown) or (
                key == Qt.Key_Space and not (event.modifiers() & Qt.ShiftModifier)
            ):
                if event.isAutoRepeat():
                    self.page_turn_instant_requested.emit(1)
                else:
                    self.page_turn_requested.emit(1)
                event.accept()
                return
            if key in (Qt.Key_Left, Qt.Key_PageUp) or (
                key == Qt.Key_Space and (event.modifiers() & Qt.ShiftModifier)
            ):
                if event.isAutoRepeat():
                    self.page_turn_instant_requested.emit(-1)
                else:
                    self.page_turn_requested.emit(-1)
                event.accept()
                return
        super().keyPressEvent(event)


class EbookReflowView(QWidget):
    """方案 03 · 双页仿真对开阅读器 + 单页/连续滚动切换视图。"""

    back_requested = Signal()
    go_shelf_requested = Signal()
    go_discover_requested = Signal()
    switch_source_requested = Signal()
    cache_full_requested = Signal()
    export_requested = Signal()
    chapter_changed = Signal(int)
    progress_changed = Signal(float)
    annotation_added = Signal(object)
    export_error = Signal(str)
    paper_preview_changed = Signal(str)
    retry_open_requested = Signal()
    page_turn_style_changed = Signal(str)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("ebookReflowView")
        self.setFocusPolicy(Qt.StrongFocus)

        self._doc = None
        self._session = None
        self._store = None
        self._book_id: str = ""
        self._book_title: str = "未打开书籍"
        self._is_online_book: bool = False
        self._chapter_titles: list[str] = []
        self._loaded_chapters: dict[int, object] = {}
        self._current_chapter_idx: int = 0
        self._current_page_idx: int = 0
        self._single_pages: list[list[str]] = [[]]
        self._single_page_offsets: list[int] = [0]
        self._single_page_continuations: list[bool] = [False]
        self._single_page_spans: list[tuple[int, int]] = [(0, 0)]
        self._scroll_ratio: float = 0.0
        self._anchor_char_offset: int = 0
        self._restoring_view: int = 0
        self._render_generation: int = 0
        self._folded_toolbar_groups: set[str] = set()

        self._preferred_mode: str = "dual"
        self._effective_mode: str = "dual"
        self._paper_locked: bool = False
        self._paper_theme: str = _default_paper_for_studio_theme(studio_theme.name)
        self._preview_paper_theme: str | None = None
        self._banner_level: str = "info"
        self._last_export_error: str = ""
        self._font_label: str = "微软雅黑"
        self._font_family: str = "Microsoft YaHei"
        self._font_px: int = 17
        self._active_highlight_color: str = "sand"

        self._pending_quote: str = ""
        self._pending_start: int = 0
        self._pending_end: int = 0

        self._chapter_worker: FnWorker | None = None
        self._prefetch_worker: FnWorker | None = None
        self._prefetch_cancel_event: threading.Event | None = None
        self._cache_worker: FnWorker | None = None
        self._live_workers: set[FnWorker] = set()
        self._live_cancel_events: set[threading.Event] = set()

        live_workers_ref = self._live_workers
        live_cancels_ref = self._live_cancel_events

        def _cleanup_workers_on_destroy(
            *_args,
            _workers=live_workers_ref,
            _cancels=live_cancels_ref,
        ) -> None:
            for ev in list(_cancels):
                ev.set()
            _cancels.clear()
            for w in list(_workers):
                w.cancel()
                disconnect_all(w.done)
                release(w)
            _workers.clear()

        self.destroyed.connect(_cleanup_workers_on_destroy)
        self._book_generation: int = 0
        self._load_generation: int = 0
        self._prefetch_generation: int = 0
        self._session_prefetched_indices: set[int] = set()
        self._last_chapter_turn_cached: bool = False
        self._last_chapter_turn_ms: float = 0.0
        self._shell_palette: dict[str, str] = reflow_shell_palette(studio_theme.name)
        self._last_flush_ts: float = time.monotonic()
        self._syncing_ui: bool = False
        self._page_turn_style: str = DEFAULT_PAGE_TURN_STYLE
        self._drag_curl_active: bool = False
        self._drag_revert_state: tuple[int, int, int] | None = None
        self._suppress_next_spread_delta: bool = False
        self._opening_book_failed: bool = False
        self._chapter_watchdog_key: tuple[int, int, int] | None = None
        self._default_chapter_watchdog_ms: int = CHAPTER_FETCH_WATCHDOG_MS
        self._cached_book_annotations: list | None = None
        self._cached_book_bookmarks: list[dict] | None = None
        self._resize_reflow_ms: int = 60
        self._resize_reflow_anchor: int | None = None

        self._resize_reflow_timer = QTimer(self)
        self._resize_reflow_timer.setSingleShot(True)
        self._resize_reflow_timer.setInterval(self._resize_reflow_ms)
        self._resize_reflow_timer.timeout.connect(self._on_resize_reflow_timeout)

        self._chapter_watchdog_timer = QTimer(self)
        self._chapter_watchdog_timer.setSingleShot(True)
        self._chapter_watchdog_timer.setInterval(CHAPTER_FETCH_WATCHDOG_MS)
        self._chapter_watchdog_timer.timeout.connect(self._on_chapter_fetch_timeout)

        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(PROGRESS_DEBOUNCE_MS)
        self._save_timer.timeout.connect(self.flush_progress)

        self._build_ui()
        _bind_theme_changed(self, "apply_theme")
        self.apply_theme()
        self._enter_empty_state_ui()

    # ------------------------------------------------------------------ UI Construction
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # 1. Top toolbar (theme-synced reader shell bar)
        self.toolbar_card = QFrame(self)
        self.toolbar_card.setObjectName("ebookReflowToolbar")
        self.toolbar_card.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        tb = QHBoxLayout(self.toolbar_card)
        tb.setContentsMargins(10, 7, 10, 7)
        tb.setSpacing(6)

        self.btn_back = QPushButton("< 返回书架", self.toolbar_card)
        self.btn_back.setProperty("pill", True)
        self.btn_back.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Preferred)
        self.btn_back.setCursor(Qt.PointingHandCursor)
        self.btn_back.setToolTip("返回书架")
        self.btn_back.clicked.connect(self._on_back_clicked)
        tb.addWidget(self.btn_back)

        self.title_lbl = QLabel("未打开书籍", self.toolbar_card)
        self.title_lbl.setTextFormat(Qt.PlainText)
        tf = QFont(self.title_lbl.font())
        tf.setWeight(QFont.Weight.DemiBold)
        self.title_lbl.setFont(tf)
        self.title_lbl.setMinimumWidth(40)
        self.title_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        tb.addWidget(self.title_lbl, 1)

        self.status_badge = StatusBadge("未加载", "muted", self.toolbar_card)
        self.status_badge.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Preferred)
        tb.addWidget(self.status_badge)

        self.mode_segment = PillSegment(
            [("dual", "双页对开"), ("single", "单页"), ("scroll", "连续滚动")],
            self.toolbar_card,
        )
        self.mode_segment.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Preferred)
        self.mode_segment.changed.connect(self._on_mode_segment_changed)
        tb.addWidget(self.mode_segment)

        # Font & size controls: A-, size label, A+, font combo
        self.btn_font_dec = QPushButton("A-", self.toolbar_card)
        self.btn_font_dec.setProperty("pill", True)
        self.btn_font_dec.setMinimumWidth(36)
        self.btn_font_dec.setCursor(Qt.PointingHandCursor)
        self.btn_font_dec.setToolTip("减小字号 (Ctrl+-)")
        self.btn_font_dec.clicked.connect(lambda: self.set_font_size(self._font_px - 1))
        tb.addWidget(self.btn_font_dec)

        self.font_size_lbl = QLabel(f"{self._font_px}px", self.toolbar_card)
        self.font_size_lbl.setFont(mono_font(9.0, bold=True))
        self.font_size_lbl.setAlignment(Qt.AlignCenter)
        self.font_size_lbl.setFixedWidth(40)
        self.font_size_lbl.setToolTip("正文字号")
        tb.addWidget(self.font_size_lbl)

        self.btn_font_inc = QPushButton("A+", self.toolbar_card)
        self.btn_font_inc.setProperty("pill", True)
        self.btn_font_inc.setMinimumWidth(36)
        self.btn_font_inc.setCursor(Qt.PointingHandCursor)
        self.btn_font_inc.setToolTip("增大字号 (Ctrl+=)")
        self.btn_font_inc.clicked.connect(lambda: self.set_font_size(self._font_px + 1))
        tb.addWidget(self.btn_font_inc)
        self._sync_font_control_bounds()

        self.font_combo = QComboBox(self.toolbar_card)
        self.font_combo.setAccessibleName("正文字体")
        self.font_combo.setToolTip("选择字体")
        for label, fam in FONT_CHOICES:
            self.font_combo.addItem(label, fam)
        self.font_combo.setCurrentIndex(2)  # 微软雅黑
        self.font_combo.currentIndexChanged.connect(self._on_font_combo_changed)
        tb.addWidget(self.font_combo)

        self.btn_toc = QPushButton("目录", self.toolbar_card)
        self.btn_toc.setProperty("pill", True)
        self.btn_toc.setCheckable(True)
        self.btn_toc.setCursor(Qt.PointingHandCursor)
        self.btn_toc.setToolTip("目录与批注")
        self.btn_toc.toggled.connect(self._on_drawer_toggled)
        tb.addWidget(self.btn_toc)

        self.btn_bookmark = QPushButton("书签", self.toolbar_card)
        self.btn_bookmark.setProperty("pill", True)
        self.btn_bookmark.setCheckable(True)
        self.btn_bookmark.setCursor(Qt.PointingHandCursor)
        self.btn_bookmark.setToolTip("添加或移除书签")
        self.btn_bookmark.clicked.connect(self.toggle_bookmark)
        tb.addWidget(self.btn_bookmark)

        self.btn_switch_source = QPushButton("换源", self.toolbar_card)
        self.btn_switch_source.setProperty("pill", True)
        self.btn_switch_source.setCursor(Qt.PointingHandCursor)
        self.btn_switch_source.setToolTip("切换书源")
        self.btn_switch_source.clicked.connect(self.switch_source_requested.emit)
        tb.addWidget(self.btn_switch_source)

        self.btn_cache_full = QPushButton("离线全本", self.toolbar_card)
        self.btn_cache_full.setProperty("pill", True)
        self.btn_cache_full.setCursor(Qt.PointingHandCursor)
        self.btn_cache_full.setToolTip("缓存全本章节")
        self.btn_cache_full.clicked.connect(self._on_cache_full_clicked)
        tb.addWidget(self.btn_cache_full)

        self.btn_export = QPushButton("导出格式", self.toolbar_card)
        self.btn_export.setProperty("tier", "primary")
        self.btn_export.setCursor(Qt.PointingHandCursor)
        self.btn_export.setToolTip("导出其他格式")
        self.btn_export.clicked.connect(self.export_requested.emit)
        tb.addWidget(self.btn_export)

        self.more_menu = QMenu(self)
        self.more_menu.setAccessibleName("更多阅读工具菜单")
        self.page_turn_menu = QMenu("翻页效果", self)
        self.page_turn_menu.setAccessibleName("翻页效果菜单")
        self._page_turn_action_group = QActionGroup(self)
        self._page_turn_action_group.setExclusive(True)
        self._page_turn_actions: dict[str, QAction] = {}
        for style_key, style_label in PAGE_TURN_STYLES:
            act_style = QAction(style_label, self)
            act_style.setCheckable(True)
            act_style.setData(style_key)
            act_style.setChecked(style_key == self._page_turn_style)
            act_style.triggered.connect(lambda _c=False, k=style_key: self.set_page_turn_style(k))
            self._page_turn_action_group.addAction(act_style)
            self.page_turn_menu.addAction(act_style)
            self._page_turn_actions[style_key] = act_style
        self.more_menu.addMenu(self.page_turn_menu)
        self.btn_more = QPushButton("更多", self.toolbar_card)
        self.btn_more.setProperty("pill", True)
        self.btn_more.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Preferred)
        self.btn_more.setFocusPolicy(Qt.StrongFocus)
        self.btn_more.setAccessibleName("更多阅读工具")
        self.btn_more.setCursor(Qt.PointingHandCursor)
        self.btn_more.setToolTip("更多工具")
        self.btn_more.clicked.connect(self.open_more_menu)
        self.btn_more.hide()
        tb.addWidget(self.btn_more)

        root.addWidget(self.toolbar_card, 0)

        # Calm loading & export feedback strip (theme-synced)
        self.loading_banner = QFrame(self)
        self.loading_banner.setObjectName("ebookLoadingBanner")
        lb_lay = QHBoxLayout(self.loading_banner)
        lb_lay.setContentsMargins(16, 6, 16, 6)
        lb_lay.setSpacing(10)
        self.loading_lbl = QLabel("正在加载章节正文…", self.loading_banner)
        self.loading_lbl.setTextFormat(Qt.PlainText)
        self.loading_lbl.setWordWrap(True)
        lb_lay.addWidget(self.loading_lbl, 1)

        self.btn_banner_retry = QPushButton("重试本章", self.loading_banner)
        self.btn_banner_retry.setProperty("pill", True)
        self.btn_banner_retry.setCursor(Qt.PointingHandCursor)
        self.btn_banner_retry.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.btn_banner_retry.setToolTip("重新加载当前章节")
        self.btn_banner_retry.clicked.connect(self.retry_current_chapter)
        self.btn_banner_retry.hide()
        lb_lay.addWidget(self.btn_banner_retry, 0)

        self.btn_banner_switch = QPushButton("换源", self.loading_banner)
        self.btn_banner_switch.setProperty("pill", True)
        self.btn_banner_switch.setCursor(Qt.PointingHandCursor)
        self.btn_banner_switch.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.btn_banner_switch.setToolTip("切换备用书源")
        self.btn_banner_switch.clicked.connect(self.switch_source_requested.emit)
        self.btn_banner_switch.hide()
        lb_lay.addWidget(self.btn_banner_switch, 0)

        self.loading_banner.hide()
        root.addWidget(self.loading_banner, 0)

        # Text Selection Action Bar (persisting highlights & notes to EbookStore)
        self.selection_bar = QFrame(self)
        self.selection_bar.setObjectName("ebookSelectionBar")
        sb_lay = QHBoxLayout(self.selection_bar)
        sb_lay.setContentsMargins(14, 6, 14, 6)
        sb_lay.setSpacing(8)

        self.sel_preview_lbl = QLabel("已选文本", self.selection_bar)
        self.sel_preview_lbl.setTextFormat(Qt.PlainText)
        self.sel_preview_lbl.setMaximumWidth(180)
        self.sel_preview_lbl.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Preferred)
        sb_lay.addWidget(self.sel_preview_lbl)

        self.color_dots: dict[str, _ColorDotButton] = {}
        for idx, (ckey, (chex, clabel)) in enumerate(HIGHLIGHT_PALETTE.items()):
            dot = _ColorDotButton(ckey, chex, clabel, self.selection_bar)
            dot.setChecked(idx == 0)
            dot.clicked.connect(lambda _c=False, k=ckey: self._select_highlight_color(k))
            sb_lay.addWidget(dot)
            self.color_dots[ckey] = dot

        self.btn_add_highlight = QPushButton("添加高亮", self.selection_bar)
        self.btn_add_highlight.setProperty("pill", True)
        self.btn_add_highlight.setCursor(Qt.PointingHandCursor)
        self.btn_add_highlight.setToolTip("保存高亮标记")
        self.btn_add_highlight.clicked.connect(self._on_add_highlight_clicked)
        sb_lay.addWidget(self.btn_add_highlight)

        self.note_edit = QLineEdit(self.selection_bar)
        self.note_edit.setPlaceholderText("")
        self.note_edit.setAccessibleName("读书批注内容")
        self.note_edit.setMinimumWidth(110)
        self.note_edit.setMaximumWidth(180)
        self.note_edit.hide()
        self.note_edit.returnPressed.connect(self._on_commit_note)
        sb_lay.addWidget(self.note_edit)

        self.btn_add_note = QPushButton("写批注", self.selection_bar)
        self.btn_add_note.setProperty("pill", True)
        self.btn_add_note.setCursor(Qt.PointingHandCursor)
        self.btn_add_note.setToolTip("添加文字批注")
        self.btn_add_note.clicked.connect(self._on_write_note_clicked)
        sb_lay.addWidget(self.btn_add_note)

        self.btn_copy_sel = QPushButton("复制文本", self.selection_bar)
        self.btn_copy_sel.setProperty("pill", True)
        self.btn_copy_sel.setCursor(Qt.PointingHandCursor)
        self.btn_copy_sel.setToolTip("复制所选文本")
        self.btn_copy_sel.clicked.connect(self._on_copy_selected_text)
        sb_lay.addWidget(self.btn_copy_sel)

        self.btn_export_notes = QPushButton("导出笔记", self.selection_bar)
        self.btn_export_notes.setProperty("pill", True)
        self.btn_export_notes.setCursor(Qt.PointingHandCursor)
        self.btn_export_notes.setToolTip("导出全部批注")
        self.btn_export_notes.clicked.connect(lambda: self.export_notes())
        sb_lay.addWidget(self.btn_export_notes)

        sb_lay.addStretch(1)

        self.btn_dismiss_sel = QPushButton("关闭", self.selection_bar)
        self.btn_dismiss_sel.setProperty("tier", "ghost")
        self.btn_dismiss_sel.setCursor(Qt.PointingHandCursor)
        self.btn_dismiss_sel.setToolTip("收起工具条")
        self.btn_dismiss_sel.clicked.connect(self._hide_selection_bar)
        sb_lay.addWidget(self.btn_dismiss_sel)

        self.selection_bar.hide()
        root.addWidget(self.selection_bar, 0)

        # 2. Center body: Collapsible Drawer + Book Spread / Single-Column Stage
        center_row = QHBoxLayout()
        center_row.setContentsMargins(0, 0, 0, 0)
        center_row.setSpacing(0)

        # Collapsible Drawer (目录 / 书签 / 批注 / 全文搜索)
        self.drawer_panel = QFrame(self)
        self.drawer_panel.setObjectName("ebookReaderDrawer")
        self.drawer_panel.setFixedWidth(286)
        dr_lay = QVBoxLayout(self.drawer_panel)
        dr_lay.setContentsMargins(10, 10, 10, 10)
        dr_lay.setSpacing(8)

        self.drawer_tabs = PillSegment(
            [("toc", "目录"), ("bookmarks", "书签"), ("annotations", "批注"), ("search", "全文搜索")],
            self.drawer_panel,
        )
        self.drawer_tabs.changed.connect(self._on_drawer_tab_changed)
        dr_lay.addWidget(self.drawer_tabs)

        self.drawer_stack = QStackedWidget(self.drawer_panel)

        # Tab 0: 目录
        toc_page = QWidget(self.drawer_stack)
        toc_lay = QVBoxLayout(toc_page)
        toc_lay.setContentsMargins(0, 0, 0, 0)
        toc_lay.setSpacing(6)
        self.toc_list = QListWidget(toc_page)
        self.toc_list.setAccessibleName("章节目录列表")
        self.toc_list.itemActivated.connect(self._on_toc_item_activated)
        self.toc_list.itemClicked.connect(self._on_toc_item_activated)
        toc_lay.addWidget(self.toc_list, 1)
        self.drawer_stack.addWidget(toc_page)

        # Tab 1: 书签
        bm_page = QWidget(self.drawer_stack)
        bm_lay = QVBoxLayout(bm_page)
        bm_lay.setContentsMargins(0, 0, 0, 0)
        bm_lay.setSpacing(6)
        self.bookmark_list = QListWidget(bm_page)
        self.bookmark_list.setAccessibleName("书签列表")
        self.bookmark_list.setWordWrap(True)
        self.bookmark_list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.bookmark_list.itemClicked.connect(self._on_bookmark_item_clicked)
        bm_lay.addWidget(self.bookmark_list, 1)
        bm_btns = QHBoxLayout()
        bm_btns.setSpacing(6)
        self.btn_bm_add = QPushButton("添加书签", bm_page)
        self.btn_bm_add.setProperty("pill", True)
        self.btn_bm_add.setCursor(Qt.PointingHandCursor)
        self.btn_bm_add.clicked.connect(self.toggle_bookmark)
        self.btn_bm_del = QPushButton("删除选中", bm_page)
        self.btn_bm_del.setProperty("pill", True)
        self.btn_bm_del.setCursor(Qt.PointingHandCursor)
        self.btn_bm_del.clicked.connect(self._delete_selected_bookmark)
        bm_btns.addWidget(self.btn_bm_add)
        bm_btns.addWidget(self.btn_bm_del)
        bm_lay.addLayout(bm_btns)
        self.drawer_stack.addWidget(bm_page)

        # Tab 2: 批注
        ann_page = QWidget(self.drawer_stack)
        ann_lay = QVBoxLayout(ann_page)
        ann_lay.setContentsMargins(0, 0, 0, 0)
        ann_lay.setSpacing(6)
        self.annotation_list = QListWidget(ann_page)
        self.annotation_list.setAccessibleName("高亮与批注列表")
        self.annotation_list.setWordWrap(True)
        self.annotation_list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.annotation_list.itemClicked.connect(self._on_annotation_item_clicked)
        ann_lay.addWidget(self.annotation_list, 1)
        ann_btns = QHBoxLayout()
        ann_btns.setSpacing(6)
        self.btn_ann_export = QPushButton("导出笔记", ann_page)
        self.btn_ann_export.setProperty("pill", True)
        self.btn_ann_export.setCursor(Qt.PointingHandCursor)
        self.btn_ann_export.clicked.connect(lambda: self.export_notes())
        self.btn_ann_del = QPushButton("删除批注", ann_page)
        self.btn_ann_del.setProperty("pill", True)
        self.btn_ann_del.setCursor(Qt.PointingHandCursor)
        self.btn_ann_del.clicked.connect(self._delete_selected_annotation)
        ann_btns.addWidget(self.btn_ann_export)
        ann_btns.addWidget(self.btn_ann_del)
        ann_lay.addLayout(ann_btns)
        self.drawer_stack.addWidget(ann_page)

        # Tab 3: 全文搜索
        srch_page = QWidget(self.drawer_stack)
        srch_lay = QVBoxLayout(srch_page)
        srch_lay.setContentsMargins(0, 0, 0, 0)
        srch_lay.setSpacing(6)
        s_row = QHBoxLayout()
        s_row.setSpacing(6)
        self.search_edit = QLineEdit(srch_page)
        self.search_edit.setPlaceholderText("")
        self.search_edit.setAccessibleName("搜索全书正文")
        self.search_edit.returnPressed.connect(self._run_fulltext_search)
        self.btn_search_go = QPushButton("查找", srch_page)
        self.btn_search_go.setProperty("pill", True)
        self.btn_search_go.setCursor(Qt.PointingHandCursor)
        self.btn_search_go.setToolTip("搜索已缓存章节")
        self.btn_search_go.clicked.connect(self._run_fulltext_search)
        s_row.addWidget(self.search_edit, 1)
        s_row.addWidget(self.btn_search_go)
        srch_lay.addLayout(s_row)
        self.search_count_lbl = QLabel("输入关键词后按回车查找", srch_page)
        self.search_count_lbl.setProperty("role", "muted")
        srch_lay.addWidget(self.search_count_lbl)
        self.search_results_list = QListWidget(srch_page)
        self.search_results_list.setAccessibleName("全文搜索结果")
        self.search_results_list.setWordWrap(True)
        self.search_results_list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.search_results_list.itemClicked.connect(self._on_search_result_clicked)
        srch_lay.addWidget(self.search_results_list, 1)
        self.drawer_stack.addWidget(srch_page)

        dr_lay.addWidget(self.drawer_stack, 1)
        self.drawer_panel.hide()
        center_row.addWidget(self.drawer_panel, 0)

        # Stage Stack: index 0 = DualSpreadCanvas ("dual"), index 1 = single/scroll container
        self.stage_stack = QStackedWidget(self)

        self.spread_canvas = DualSpreadCanvas(self.stage_stack)
        self.spread_canvas._defer_resize_to_parent = True
        self.spread_canvas.page_turn_at_requested.connect(self._on_page_turn_at)
        self.spread_canvas.page_turn_requested.connect(self._on_spread_page_turn_delta)
        self.spread_canvas.page_turn_instant_requested.connect(self._on_page_turn_instant)
        self.spread_canvas.drag_curl_started.connect(self._on_drag_curl_started)
        self.spread_canvas.drag_curl_moved.connect(self._on_drag_curl_moved)
        self.spread_canvas.drag_curl_finished.connect(self._on_drag_curl_finished)
        self.spread_canvas.selection_changed.connect(self._on_dual_selection_changed)
        self.stage_stack.addWidget(self.spread_canvas)

        self.single_container = QFrame(self.stage_stack)
        self.single_container.setObjectName("ebookSingleStage")
        sc_outer = QVBoxLayout(self.single_container)
        sc_outer.setContentsMargins(0, 12, 0, 10)
        sc_outer.setSpacing(6)

        sc_center = QHBoxLayout()
        sc_center.setContentsMargins(16, 0, 16, 0)
        sc_center.addStretch(1)

        self.single_paper_card = QFrame(self.single_container)
        self.single_paper_card.setObjectName("ebookSinglePaperCard")
        self.single_paper_card.setMinimumWidth(320)
        self.single_paper_card.setMaximumWidth(780)
        sp_lay = QVBoxLayout(self.single_paper_card)
        sp_lay.setContentsMargins(34, 22, 34, 16)
        sp_lay.setSpacing(8)

        self.single_header_lbl = QLabel("", self.single_paper_card)
        self.single_header_lbl.setTextFormat(Qt.PlainText)
        sp_lay.addWidget(self.single_header_lbl, 0)

        self.single_browser = _ReaderTextBrowser(self.single_paper_card)
        self.single_browser.page_turn_requested.connect(self._on_page_turn_delta)
        self.single_browser.page_turn_instant_requested.connect(self._on_page_turn_instant)
        self.single_browser.user_scrolled.connect(self._on_scroll_ratio_changed)
        self.single_browser.selectionChanged.connect(self._on_browser_selection_changed)
        sp_lay.addWidget(self.single_browser, 1)

        self.single_footer_lbl = QLabel("", self.single_paper_card)
        self.single_footer_lbl.setFont(mono_font(8.5))
        self.single_footer_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        sp_lay.addWidget(self.single_footer_lbl, 0)

        sc_center.addWidget(self.single_paper_card, 6)
        sc_center.addStretch(1)
        sc_outer.addLayout(sc_center, 1)

        self.stage_stack.addWidget(self.single_container)

        self.empty_state = EmptyState(
            "尚未打开书籍",
            "可从本地书架选择已导入图书，或前往书城检索并添加读物",
            icon_name="book",
            action_text="去书架选书",
            on_action=self._on_empty_go_shelf,
            secondary_text="打开书城",
            on_secondary=self._on_empty_go_discover,
            parent=self.stage_stack,
        )
        self.btn_empty_go_shelf = self.empty_state.action_btn
        self.btn_empty_go_discover = self.empty_state.secondary_btn
        if self.btn_empty_go_shelf is not None:
            self.btn_empty_go_shelf.setFocusPolicy(Qt.StrongFocus)
            self.btn_empty_go_shelf.setToolTip("返回书架选书")
        if self.btn_empty_go_discover is not None:
            self.btn_empty_go_discover.setFocusPolicy(Qt.StrongFocus)
            self.btn_empty_go_discover.setToolTip("前往书城检索")
        self.stage_stack.addWidget(self.empty_state)
        self.page_curl_overlay = PageCurlOverlay(self.stage_stack)
        self._sync_page_curl_overlay_geometry()

        center_row.addWidget(self.stage_stack, 1)
        root.addLayout(center_row, 1)

        # 3. Bottom progress scrubber bar (theme-synced)
        self.bottom_bar = QFrame(self)
        self.bottom_bar.setObjectName("ebookReflowBottomBar")
        self.bottom_bar.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        bb = QHBoxLayout(self.bottom_bar)
        bb.setContentsMargins(12, 7, 12, 7)
        bb.setSpacing(6)

        self.btn_prev_chapter = QPushButton("上一章", self.bottom_bar)
        self.btn_prev_chapter.setProperty("pill", True)
        self.btn_prev_chapter.setCursor(Qt.PointingHandCursor)
        self.btn_prev_chapter.setToolTip("上一章")
        self.btn_prev_chapter.clicked.connect(self.prev_chapter)
        bb.addWidget(self.btn_prev_chapter)

        self.btn_next_chapter = QPushButton("下一章", self.bottom_bar)
        self.btn_next_chapter.setProperty("pill", True)
        self.btn_next_chapter.setCursor(Qt.PointingHandCursor)
        self.btn_next_chapter.setToolTip("下一章")
        self.btn_next_chapter.clicked.connect(self.next_chapter)
        bb.addWidget(self.btn_next_chapter)

        self.progress_slider = QSlider(Qt.Horizontal, self.bottom_bar)
        self.progress_slider.setAccessibleName("章节阅读进度")
        self.progress_slider.setMinimumWidth(44)
        self.progress_slider.setRange(0, 100)
        self.progress_slider.setValue(0)
        self.progress_slider.sliderReleased.connect(self._on_slider_released)
        self.progress_slider.valueChanged.connect(self._on_slider_value_changed)
        bb.addWidget(self.progress_slider, 1)

        self.progress_lbl = QLabel("未打开书籍", self.bottom_bar)
        pf = QFont(self.font())
        pf.setPointSizeF(8.8)
        self.progress_lbl.setFont(pf)
        self.progress_lbl.setMinimumWidth(108)
        bb.addWidget(self.progress_lbl)

        self.theme_swatches: dict[str, _PaperSwatchButton] = {}
        for tkey in ("obsidian", "midnight", "paper", "alabaster"):
            sw = _PaperSwatchButton(tkey, PAPER_THEMES[tkey]["label"], self.bottom_bar)
            sw.setChecked(tkey == self._paper_theme)
            sw.clicked.connect(lambda _c=False, k=tkey: self.set_paper_theme(k))
            sw.preview_entered.connect(self.preview_paper_theme)
            sw.preview_left.connect(lambda _k: self.clear_paper_preview())
            bb.addWidget(sw)
            self.theme_swatches[tkey] = sw

        self.btn_eyecare_preset = _PaperSwatchButton(
            "eye_green",
            EXTRA_PAPER_PRESETS["eye_green"]["label"],
            self.bottom_bar,
        )
        self.btn_eyecare_preset.setObjectName("ebookEyecarePresetBtn")
        self.btn_eyecare_preset.setToolTip("护眼绿预览")
        self.btn_eyecare_preset.setChecked(self._paper_theme == "eye_green")
        self.btn_eyecare_preset.clicked.connect(self._on_eyecare_preset_clicked)
        self.btn_eyecare_preset.preview_entered.connect(self.preview_paper_theme)
        self.btn_eyecare_preset.preview_left.connect(lambda _k: self.clear_paper_preview())
        bb.addWidget(self.btn_eyecare_preset)

        root.addWidget(self.bottom_bar, 0)

    # ------------------------------------------------------------------ Properties
    @property
    def current_book_id(self) -> str:
        return self._book_id

    @property
    def current_chapter_index(self) -> int:
        return self._current_chapter_idx

    @property
    def current_page_index(self) -> int:
        if self._effective_mode == "dual":
            return self.spread_canvas.left_page_index
        return self._current_page_idx

    @property
    def total_pages(self) -> int:
        if self._effective_mode == "dual":
            return self.spread_canvas.total_pages
        if self._effective_mode == "single":
            return max(1, len(self._single_pages))
        return 1

    @property
    def total_chapters(self) -> int:
        return len(self._chapter_titles)

    @property
    def reading_mode(self) -> str:
        return self._effective_mode

    @property
    def preferred_reading_mode(self) -> str:
        return self._preferred_mode

    @property
    def paper_theme(self) -> str:
        return self._paper_theme

    @property
    def paper_preset_locked(self) -> bool:
        return self._paper_locked

    @property
    def previewing_paper_theme(self) -> str | None:
        return self._preview_paper_theme

    @property
    def estimated_remaining_minutes(self) -> int | None:
        return estimate_remaining_minutes(self._estimate_remaining_chapter_chars())

    @property
    def last_export_error(self) -> str:
        return self._last_export_error

    @property
    def book_generation(self) -> int:
        return self._book_generation

    @property
    def prefetched_chapter_indices(self) -> set[int]:
        return set(self._loaded_chapters.keys()) | set(self._session_prefetched_indices)

    @property
    def is_prefetch_active(self) -> bool:
        return self._prefetch_worker is not None

    @property
    def last_chapter_turn_cached(self) -> bool:
        return self._last_chapter_turn_cached

    @property
    def last_chapter_turn_ms(self) -> float:
        return self._last_chapter_turn_ms

    @property
    def shell_palette(self) -> dict[str, str]:
        return dict(self._shell_palette)

    @property
    def page_turn_style(self) -> str:
        return self._page_turn_style

    def _sync_page_turn_menu_checks(self) -> None:
        if not hasattr(self, "_page_turn_actions"):
            return
        for key, act in self._page_turn_actions.items():
            act.setChecked(key == self._page_turn_style)

    def _sync_page_curl_overlay_geometry(self) -> None:
        if not shiboken6.isValid(self):
            return
        ov = getattr(self, "page_curl_overlay", None)
        st = getattr(self, "stage_stack", None)
        if ov is not None and st is not None and shiboken6.isValid(ov) and shiboken6.isValid(st):
            ov.setGeometry(st.rect())

    def _interrupt_active_page_turn(self) -> bool:
        """Cleanly settle any in-flight page curl or drag overlay to its final state without jitter."""
        was_drag = self._drag_curl_active
        self._drag_curl_active = False
        self._drag_revert_state = None
        ov = getattr(self, "page_curl_overlay", None)
        if ov is None or not shiboken6.isValid(ov):
            return was_drag
        was_active = bool(getattr(ov, "is_active", False))
        if was_active or was_drag:
            ov.finish_immediately()
            return True
        return False

    def set_page_turn_style(self, style: str, *, persist: bool = True) -> None:
        norm = normalize_page_turn_style(style)
        changed = norm != self._page_turn_style
        self._page_turn_style = norm
        if norm == "none":
            self._interrupt_active_page_turn()
        self._sync_page_turn_menu_checks()
        if persist and self._store is not None and hasattr(self._store, "set_pref"):
            try:
                self._store.set_pref("reader_turn_style", norm)
            except _STORE_ERRORS as exc:
                _log.debug("set_pref reader_turn_style skipped: %s", exc)
        if changed:
            self.page_turn_style_changed.emit(norm)

    def _set_banner_actions_visible(
        self,
        *,
        retry: bool = False,
        switch: bool = False,
        retry_label: str = "重试本章",
    ) -> None:
        if hasattr(self, "btn_banner_retry"):
            self.btn_banner_retry.setText(retry_label)
            self.btn_banner_retry.setToolTip(
                "重新加载当前章节" if retry_label == "重试本章" else "重试打开当前书籍"
            )
            self.btn_banner_retry.setVisible(bool(retry))
        if hasattr(self, "btn_banner_switch"):
            self.btn_banner_switch.setVisible(bool(switch))

    def _render_status_placeholder(self, heading: str, paragraphs: list[str]) -> None:
        """Render a transient loading or error message onto the stage without mutating saved progress."""
        spec = _paper_spec(self._preview_paper_theme or self._paper_theme)
        is_dark = _is_dark_paper(self._preview_paper_theme or self._paper_theme)
        self._restoring_view += 1
        try:
            self.spread_canvas.set_chapter_content(
                book_title=self._book_title,
                chapter_title=heading,
                paragraphs=paragraphs,
                annotations=[],
                theme_key=self._paper_theme,
                font_family=self._font_family,
                font_px=self._font_px,
                target_page=0,
                start_at_end=False,
            )
            self.single_header_lbl.setText(f"{self._book_title}  ·  {heading}")
            self.single_footer_lbl.hide()
            _populate_chapter_text_document(
                self.single_browser.document(),
                chapter_title=heading,
                paragraphs=paragraphs,
                font_family=self._font_family,
                font_px=self._font_px,
                fg_hex=spec["fg"],
                muted_hex=spec["muted"],
                is_dark_paper=is_dark,
                annotations=[],
                include_heading=True,
            )
            self.single_browser.verticalScrollBar().setValue(0)
        finally:
            self._restoring_view -= 1

    def show_book_opening_state(self, title: str, *, source_name: str = "") -> None:
        """Display immediate opening feedback on the reader stage while fetching book metadata or TOC."""
        self._interrupt_active_page_turn()
        self._cancel_chapter_worker()
        self._opening_book_failed = False

        clean_title = str(title or "在线书籍").strip() or "在线书籍"
        src = str(source_name or "").strip()
        self._book_title = clean_title
        self.title_lbl.setText(clean_title)
        self._banner_level = "info"
        self._apply_loading_banner_style()
        msg = f"正在从「{src}」获取《{clean_title}》…" if src else f"正在获取《{clean_title}》…"
        self.loading_lbl.setText(msg)
        self._set_banner_actions_visible(retry=False, switch=False)
        self.loading_banner.show()
        self.btn_back.show()
        self.stage_stack.setCurrentIndex(0 if self._effective_mode == "dual" else 1)
        self._render_status_placeholder(
            clean_title,
            [msg, "正在连接书源并获取目录与正文，请稍候…"],
        )

    def show_book_open_error(self, title: str, reason: str) -> None:
        """Display an actionable book-open failure state with retry, switch-source, and back controls."""
        self._interrupt_active_page_turn()
        self._cancel_chapter_worker()
        self._opening_book_failed = True

        clean_title = str(title or self._book_title or "在线书籍").strip() or "在线书籍"
        clean_reason = str(reason or "未能打开书籍").strip()
        self._book_title = clean_title
        self.title_lbl.setText(clean_title)
        self._banner_level = "error"
        self._apply_loading_banner_style()
        self.loading_lbl.setText(f"打开《{clean_title}》失败：{clean_reason}")
        self._set_banner_actions_visible(retry=True, switch=True, retry_label="重试")
        self.loading_banner.show()
        self.btn_back.show()
        self.stage_stack.setCurrentIndex(0 if self._effective_mode == "dual" else 1)
        self._render_status_placeholder(
            clean_title,
            [
                clean_reason,
                "可点击上方「重试」或「换源」切换备用书源，或点击左上角「< 返回书架」返回。",
            ],
        )

    def retry_current_chapter(self) -> None:
        """Retry loading the current chapter for an open stream session, or retry opening a failed book."""
        if self._session is not None and self._chapter_titles:
            idx = max(0, min(self._current_chapter_idx, len(self._chapter_titles) - 1))
            self._loaded_chapters.pop(idx, None)
            self._spawn_chapter_fetch(idx, emit_switched=False)
            return
        self.retry_open_requested.emit()

    def current_document(self):
        return self._doc

    def _apply_loading_banner_style(self) -> None:
        pal = reflow_shell_palette(studio_theme.name, studio_theme.accent_key)
        if self._banner_level == "error":
            err_fg = pal["err_fg"]
            self.loading_banner.setStyleSheet(
                f"QFrame#ebookLoadingBanner {{ background: {pal['err_bg']}; "
                f"border-bottom: 1px solid {err_fg}; }}"
                f" QFrame#ebookLoadingBanner QLabel {{ color: {err_fg}; background: transparent; font-weight: 600; }}"
                f" QFrame#ebookLoadingBanner QPushButton[pill=\"true\"] {{ background: {pal['chrome_bg']}; "
                f"color: {pal['chrome_text']}; border: 1px solid {err_fg}; border-radius: 12px; padding: 3px 10px; }}"
                f" QFrame#ebookLoadingBanner QPushButton[pill=\"true\"]:hover {{ background: {pal['hover_bg']}; "
                f"color: {pal['hover_text']}; }}"
            )
        else:
            self.loading_banner.setStyleSheet(
                f"QFrame#ebookLoadingBanner {{ background: {pal['banner_bg']}; "
                f"border-bottom: 1px solid {pal['border']}; }}"
                f" QFrame#ebookLoadingBanner QLabel {{ color: {pal['banner_text']}; background: transparent; }}"
                f" QFrame#ebookLoadingBanner QPushButton[pill=\"true\"] {{ background: {pal['chrome_bg']}; "
                f"color: {pal['chrome_text']}; border: 1px solid {pal['border_strong']}; border-radius: 12px; padding: 3px 10px; }}"
                f" QFrame#ebookLoadingBanner QPushButton[pill=\"true\"]:hover {{ background: {pal['hover_bg']}; "
                f"color: {pal['hover_text']}; }}"
            )

    def _sync_drawer_width(self) -> None:
        if not is_qt_valid(self) or not hasattr(self, "drawer_panel") or not hasattr(self, "drawer_tabs"):
            return
        if not is_qt_valid(self.drawer_panel) or not is_qt_valid(self.drawer_tabs):
            return
        tab_btns = [b for b in self.drawer_tabs.findChildren(QPushButton)]
        tabs_need = 12
        for btn in tab_btns:
            txt_w = btn.fontMetrics().horizontalAdvance(btn.text())
            tabs_need += max(btn.minimumSizeHint().width(), txt_w + 18) + 2
        desired = max(268, tabs_need + 24)
        avail_w = self.width()
        if avail_w > 400:
            max_w = max(desired, min(320, int(avail_w * 0.34)))
            width = min(desired, max_w)
        else:
            width = min(desired, 310)
        if self.drawer_panel.width() != width:
            self.drawer_panel.setFixedWidth(width)

    def apply_theme(self) -> None:
        """Sync reader shell chrome to active theme while preserving any locked user paper preset."""
        if not is_qt_valid(self):
            return
        theme_name = studio_theme.name
        pal = reflow_shell_palette(theme_name, studio_theme.accent_key)
        self._shell_palette = pal
        pri_bg = pal["pri_bg"]
        pri_fg = pal["pri_fg"]
        pri_hover = pal["pri_hover"]

        self.setStyleSheet(
            f"QWidget#ebookReflowView {{ background: {pal['stage_bg']}; color: {pal['chrome_text']}; }}"
        )
        self.toolbar_card.setStyleSheet(
            f"QFrame#ebookReflowToolbar {{ background: {pal['chrome_bg']}; border-bottom: 1px solid {pal['border']}; }}"
            f" QFrame#ebookReflowToolbar QLabel {{ color: {pal['chrome_text']}; background: transparent; }}"
            f" QFrame#ebookReflowToolbar QPushButton[pill=\"true\"] {{ background: transparent; color: {pal['chrome_text']}; "
            f"border: 1px solid {pal['border_strong']}; border-radius: 13px; }}"
            f" QFrame#ebookReflowToolbar QPushButton[pill=\"true\"]:hover {{ background: {pal['hover_bg']}; color: {pal['hover_text']}; }}"
            f" QFrame#ebookReflowToolbar QPushButton[pill=\"true\"]:checked {{ background: {pri_bg}; color: {pri_fg}; "
            f"border-color: {pri_bg}; }}"
            f" QFrame#ebookReflowToolbar QPushButton[pill=\"true\"]:disabled {{ color: {pal['disabled_fg']}; "
            f"border-color: {pal['border']}; }}"
            f" QFrame#ebookReflowToolbar QPushButton[tier=\"primary\"] {{ background: {pri_bg}; color: {pri_fg}; "
            f"border: 1px solid {pri_bg}; border-radius: 8px; font-weight: 600; }}"
            f" QFrame#ebookReflowToolbar QPushButton[tier=\"primary\"]:hover {{ background: {pri_hover}; }}"
            f" QFrame#ebookReflowToolbar QComboBox {{ background: {pal['input_bg']}; color: {pal['input_text']}; "
            f"border: 1px solid {pal['border_strong']}; border-radius: 8px; }}"
        )
        self._apply_loading_banner_style()

        self.selection_bar.setStyleSheet(
            f"QFrame#ebookSelectionBar {{ background: {pal['sel_bar_bg']}; border-bottom: 1px solid {pal['border']}; }}"
            f" QFrame#ebookSelectionBar QLabel {{ color: {pal['sel_bar_text']}; background: transparent; }}"
            f" QFrame#ebookSelectionBar QLineEdit {{ background: {pal['input_bg']}; color: {pal['input_text']}; "
            f"border: 1px solid {pal['border_strong']}; border-radius: 8px; padding: 4px 8px; }}"
            f" QFrame#ebookSelectionBar QPushButton[pill=\"true\"] {{ background: {pal['chrome_bg']}; color: {pal['chrome_text']}; "
            f"border: 1px solid {pal['border_strong']}; border-radius: 13px; }}"
            f" QFrame#ebookSelectionBar QPushButton[pill=\"true\"]:hover {{ background: {pal['hover_bg']}; color: {pal['hover_text']}; }}"
            f" QFrame#ebookSelectionBar QPushButton[tier=\"ghost\"] {{ background: transparent; color: {pal['sel_bar_muted']}; "
            f"border: 1px solid transparent; }}"
            f" QFrame#ebookSelectionBar QPushButton[tier=\"ghost\"]:hover {{ background: {pal['hover_bg']}; color: {pal['hover_text']}; }}"
        )
        for dot in self.color_dots.values():
            dot.update()

        self.drawer_panel.setStyleSheet(
            f"QFrame#ebookReaderDrawer {{ background: {pal['drawer_bg']}; border-right: 1px solid {pal['border']}; }}"
            f" QFrame#ebookReaderDrawer QLabel {{ color: {pal['drawer_muted']}; background: transparent; }}"
            f" QFrame#ebookReaderDrawer QLineEdit {{ background: {pal['input_bg']}; color: {pal['input_text']}; "
            f"border: 1px solid {pal['border_strong']}; border-radius: 8px; padding: 5px 8px; }}"
            f" QFrame#ebookReaderDrawer QPushButton[pill=\"true\"] {{ background: {pal['drawer_btn_bg']}; color: {pal['drawer_btn_text']}; "
            f"border: 1px solid {pal['border_strong']}; border-radius: 13px; }}"
            f" QFrame#ebookReaderDrawer QPushButton[pill=\"true\"]:hover {{ background: {pal['hover_bg']}; color: {pal['hover_text']}; }}"
            f" QFrame#ebookReaderDrawer QListWidget {{ background: {pal['list_bg']}; color: {pal['list_text']}; "
            f"border: 1px solid {pal['border']}; border-radius: 8px; outline: none; }}"
            f" QFrame#ebookReaderDrawer QListWidget::item {{ color: {pal['list_text']}; padding: 6px 8px; border: none; }}"
            f" QFrame#ebookReaderDrawer QListWidget::item:hover {{ background: {pal['hover_bg']}; color: {pal['hover_text']}; }}"
            f" QFrame#ebookReaderDrawer QListWidget::item:selected {{ background: {pal['sel_bg']}; color: {pal['sel_text']}; }}"
        )
        self.drawer_tabs.setStyleSheet(
            f"QFrame#studioSegmentBox {{ background: {pal['seg_bg']}; border: 1px solid {pal['border']}; border-radius: 8px; }}"
            f" QFrame#studioSegmentBox QPushButton {{ background: transparent; color: {pal['seg_muted']}; border: none; "
            f"border-radius: 6px; padding: 4px 8px; font-weight: 500; }}"
            f" QFrame#studioSegmentBox QPushButton:hover {{ color: {pal['chrome_text']}; }}"
            f" QFrame#studioSegmentBox QPushButton:checked {{ background: transparent; color: {pal['seg_active_text']}; font-weight: 600; }}"
        )
        self.search_count_lbl.setStyleSheet(f"color: {pal['drawer_muted']}; background: transparent;")

        self.bottom_bar.setStyleSheet(
            f"QFrame#ebookReflowBottomBar {{ background: {pal['status_bg']}; border-top: 1px solid {pal['border']}; }}"
            f" QFrame#ebookReflowBottomBar QLabel {{ color: {pal['chrome_text']}; background: transparent; }}"
            f" QFrame#ebookReflowBottomBar QPushButton[pill=\"true\"] {{ background: transparent; color: {pal['chrome_text']}; "
            f"border: 1px solid {pal['border_strong']}; border-radius: 13px; }}"
            f" QFrame#ebookReflowBottomBar QPushButton[pill=\"true\"]:hover {{ background: {pal['hover_bg']}; color: {pal['hover_text']}; }}"
            f" QFrame#ebookReflowBottomBar QPushButton[pill=\"true\"]:disabled {{ color: {pal['disabled_fg']}; "
            f"border-color: {pal['border']}; }}"
        )
        menu_qss = (
            f"QMenu {{ background: {pal['menu_bg']}; color: {pal['menu_text']}; "
            f"border: 1px solid {pal['border_strong']}; border-radius: 10px; padding: 4px; }}"
            f" QMenu::item {{ padding: 6px 14px; border-radius: 6px; color: {pal['menu_text']}; }}"
            f" QMenu::item:selected {{ background: {pal['sel_bg']}; color: {pal['sel_text']}; }}"
        )
        self.more_menu.setStyleSheet(menu_qss)
        if hasattr(self, "page_turn_menu") and is_qt_valid(self.page_turn_menu):
            self.page_turn_menu.setStyleSheet(menu_qss)
        self._interrupt_active_page_turn()

        # Keep HiDPI / scale-aware label widths unclipped
        scale = max(90, min(120, int(getattr(studio_theme, "scale_pct", 100) or 100)))
        self.font_size_lbl.setFont(mono_font(round(9.0 * scale / 100.0, 2), bold=True))
        self.font_size_lbl.setFixedWidth(max(40, self.font_size_lbl.fontMetrics().horizontalAdvance("30px") + 10))
        btn_font_w = max(36, self.btn_font_inc.fontMetrics().horizontalAdvance("A+") + 16)
        self.btn_font_dec.setMinimumWidth(btn_font_w)
        self.btn_font_inc.setMinimumWidth(btn_font_w)
        pf = QFont(self.font())
        pf.setPointSizeF(round(8.8 * scale / 100.0, 2))
        self.progress_lbl.setFont(pf)
        self._sync_progress_label_width(self.progress_lbl.text())
        for sw in self.theme_swatches.values():
            sw._sync_metrics()
        self.btn_eyecare_preset._sync_metrics()
        self._sync_drawer_width()
        self.drawer_tabs.update()
        self.mode_segment.update()
        self.status_badge.update()

        paper_changed = False
        if not self._paper_locked:
            followed = _default_paper_for_studio_theme(theme_name)
            if followed != self._paper_theme:
                self._paper_theme = followed
                paper_changed = True
                for k, sw in self.theme_swatches.items():
                    sw.setChecked(k == self._paper_theme)
                    sw.update()
                self.btn_eyecare_preset.setChecked(self._paper_theme == "eye_green")
                self.btn_eyecare_preset.update()

        self._apply_paper_chrome(self._preview_paper_theme or self._paper_theme)
        if paper_changed:
            anchor = self._current_char_offset() if self._has_open_book() else 0
            anns = self._chapter_annotations(self._current_chapter_idx)
            self.spread_canvas.update_style(
                theme_key=self._paper_theme,
                font_family=self._font_family,
                font_px=self._font_px,
                annotations=anns,
            )
            if anchor > 0:
                self.spread_canvas.set_spread_page(self.spread_canvas.page_for_offset(anchor))
                self._anchor_char_offset = anchor
            ch = self._loaded_chapters.get(self._current_chapter_idx)
            if ch is not None and self._has_open_book():
                self._render_single_or_scroll_browser(
                    str(getattr(ch, "title", "") or ""),
                    _extract_paragraphs(ch),
                    anns,
                )

        if hasattr(self, "toolbar_card"):
            self._sync_toolbar_overflow()
        self.update()

    def _has_open_book(self) -> bool:
        return bool(self._doc is not None or self._session is not None or self._chapter_titles)

    def _on_empty_go_shelf(self) -> None:
        self.go_shelf_requested.emit()
        self.back_requested.emit()

    def _on_empty_go_discover(self) -> None:
        self.go_discover_requested.emit()

    def _enter_empty_state_ui(self) -> None:
        self._is_online_book = False
        self._book_title = "未打开书籍"
        self.title_lbl.setText("未打开书籍")
        self.progress_lbl.setText("未打开书籍")
        self.more_menu.hide()
        self.btn_toc.blockSignals(True)
        self.btn_toc.setChecked(False)
        self.btn_toc.blockSignals(False)
        self.drawer_panel.hide()
        self.bottom_bar.hide()
        self.stage_stack.setCurrentWidget(self.empty_state)
        self._sync_toolbar_overflow()

    @staticmethod
    def _widget_width_need(widget: QWidget) -> int:
        return max(
            widget.sizeHint().width(),
            widget.minimumSizeHint().width(),
            widget.minimumWidth(),
        )

    def _update_elided_title(self) -> None:
        if not shiboken6.isValid(self) or not shiboken6.isValid(self.toolbar_card) or not shiboken6.isValid(self.title_lbl):
            return
        raw = self._book_title if self._has_open_book() else "未打开书籍"
        lay = self.toolbar_card.layout()
        if lay is not None:
            lay.activate()
        avail = max(48, self.title_lbl.width() - 4)
        fm = self.title_lbl.fontMetrics()
        self.title_lbl.setText(fm.elidedText(raw, Qt.ElideRight, avail))
        self.title_lbl.setToolTip(raw[:18] if len(raw) > 18 else "")

    def _sync_toolbar_overflow(self) -> None:
        if not shiboken6.isValid(self) or not shiboken6.isValid(self.toolbar_card):
            return
        all_book_widgets = (
            self.status_badge,
            self.mode_segment,
            self.btn_font_dec,
            self.font_size_lbl,
            self.btn_font_inc,
            self.font_combo,
            self.btn_toc,
            self.btn_bookmark,
            self.btn_switch_source,
            self.btn_cache_full,
            self.btn_export,
            self.btn_more,
        )
        if not self._has_open_book():
            self._folded_toolbar_groups = set()
            for w in all_book_widgets:
                w.setVisible(False)
            self._update_elided_title()
            return

        self.mode_segment.setVisible(True)
        tb_w = self.toolbar_card.width() if self.toolbar_card.width() > 100 else self.width()
        if tb_w <= 100:
            tb_w = 940

        groups: list[tuple[str, list[QWidget]]] = [
            ("toc", [self.btn_toc]),
            ("bookmark", [self.btn_bookmark]),
            ("font_size", [self.btn_font_dec, self.font_size_lbl, self.btn_font_inc]),
            ("badge", [self.status_badge]),
            ("font_family", [self.font_combo]),
            ("export", [self.btn_export]),
        ]
        if self._is_online_book:
            groups.append(("switch_source", [self.btn_switch_source]))
            groups.append(("cache_full", [self.btn_cache_full]))
        else:
            self.btn_switch_source.setVisible(False)
            self.btn_cache_full.setVisible(False)

        spacing = 6
        margins = 20  # left 10 + right 10
        min_title_w = 96
        safety_pad = 12
        core_w = (
            margins
            + self._widget_width_need(self.btn_back)
            + spacing
            + min_title_w
            + spacing
            + self._widget_width_need(self.mode_segment)
            + safety_pad
        )

        def _grp_w(widgets: list[QWidget]) -> int:
            return sum(self._widget_width_need(w) + spacing for w in widgets)

        total_without_more = core_w + sum(_grp_w(ws) for _, ws in groups)
        folded: set[str] = set()
        if total_without_more <= tb_w and tb_w >= 760:
            for _, ws in groups:
                for w in ws:
                    w.setVisible(True)
            self.btn_more.setVisible(False)
        else:
            used = core_w + self._widget_width_need(self.btn_more) + spacing
            overflowing = False
            for key, ws in groups:
                need = _grp_w(ws)
                if not overflowing and used + need <= tb_w:
                    for w in ws:
                        w.setVisible(True)
                    used += need
                else:
                    overflowing = True
                    for w in ws:
                        w.setVisible(False)
                    folded.add(key)
            if tb_w < 760:
                folded.add("theme")
            self.btn_more.setVisible(bool(folded))

        show_swatches = "theme" not in folded
        if show_swatches and self._has_open_book():
            bb_base = (
                24
                + self._widget_width_need(self.btn_prev_chapter)
                + self._widget_width_need(self.btn_next_chapter)
                + self.progress_slider.minimumWidth()
                + self._widget_width_need(self.progress_lbl)
                + 6 * 8
            )
            sw_total = sum(self._widget_width_need(sw) for sw in self.theme_swatches.values())
            eye_need = self._widget_width_need(self.btn_eyecare_preset)
            if bb_base + sw_total + eye_need > tb_w:
                if bb_base + sw_total <= tb_w:
                    for sw in self.theme_swatches.values():
                        sw.setVisible(True)
                    self.btn_eyecare_preset.setVisible(False)
                    folded.add("theme")
                    self.btn_more.setVisible(True)
                else:
                    show_swatches = False
                    folded.add("theme")
                    self.btn_more.setVisible(True)
                    for sw in self.theme_swatches.values():
                        sw.setVisible(False)
                    self.btn_eyecare_preset.setVisible(False)
            else:
                for sw in self.theme_swatches.values():
                    sw.setVisible(True)
                self.btn_eyecare_preset.setVisible(True)
        else:
            for sw in self.theme_swatches.values():
                sw.setVisible(show_swatches)
            self.btn_eyecare_preset.setVisible(show_swatches)

        self._folded_toolbar_groups = folded
        self._update_elided_title()

    def _rebuild_more_menu(self) -> None:
        self.more_menu.clear()
        folded = self._folded_toolbar_groups
        if "toc" in folded:
            act_toc = QAction("目录与批注", self.more_menu)
            act_toc.setCheckable(True)
            act_toc.setChecked(self.btn_toc.isChecked())
            act_toc.triggered.connect(lambda checked: self.btn_toc.setChecked(bool(checked)))
            self.more_menu.addAction(act_toc)
        if "bookmark" in folded:
            act_bm = QAction("书签", self.more_menu)
            act_bm.setCheckable(True)
            act_bm.setChecked(self.btn_bookmark.isChecked())
            act_bm.triggered.connect(lambda _c=False: self.toggle_bookmark())
            self.more_menu.addAction(act_bm)
        if "font_size" in folded:
            act_inc = QAction(f"增大字号 A+ ({self._font_px}px)", self.more_menu)
            act_inc.triggered.connect(lambda _c=False: self.set_font_size(self._font_px + 1))
            act_dec = QAction(f"减小字号 A- ({self._font_px}px)", self.more_menu)
            act_dec.triggered.connect(lambda _c=False: self.set_font_size(self._font_px - 1))
            self.more_menu.addAction(act_inc)
            self.more_menu.addAction(act_dec)
        if "font_family" in folded:
            if self.more_menu.actions():
                self.more_menu.addSeparator()
            for idx, (label, _fam) in enumerate(FONT_CHOICES):
                act_f = QAction(f"字体：{label}", self.more_menu)
                act_f.setCheckable(True)
                act_f.setChecked(self.font_combo.currentIndex() == idx)
                act_f.triggered.connect(lambda _c=False, i=idx: self.font_combo.setCurrentIndex(i))
                self.more_menu.addAction(act_f)
        if "theme" in folded:
            if self.more_menu.actions():
                self.more_menu.addSeparator()
            act_follow = QAction("纸张：跟随主题", self.more_menu)
            act_follow.setCheckable(True)
            act_follow.setChecked(not self._paper_locked)
            act_follow.triggered.connect(lambda _c=False: self.set_paper_follow_theme(True))
            self.more_menu.addAction(act_follow)
            for tkey, spec in PAPER_THEMES.items():
                act_t = QAction(f"纸张：{spec['label']}", self.more_menu)
                act_t.setCheckable(True)
                act_t.setChecked(self._paper_locked and self._paper_theme == tkey)
                act_t.triggered.connect(lambda _c=False, k=tkey: self.set_paper_theme(k))
                self.more_menu.addAction(act_t)
            for tkey, spec in EXTRA_PAPER_PRESETS.items():
                act_ex_t = QAction(f"纸张：{spec['label']}", self.more_menu)
                act_ex_t.setCheckable(True)
                act_ex_t.setChecked(self._paper_locked and self._paper_theme == tkey)
                act_ex_t.triggered.connect(lambda _c=False, k=tkey: self.set_paper_theme(k))
                self.more_menu.addAction(act_ex_t)
        if self._is_online_book and ("switch_source" in folded or "cache_full" in folded):
            if self.more_menu.actions():
                self.more_menu.addSeparator()
            if "switch_source" in folded:
                act_sw = QAction("换源", self.more_menu)
                act_sw.triggered.connect(lambda _c=False: self.switch_source_requested.emit())
                self.more_menu.addAction(act_sw)
            if "cache_full" in folded:
                act_cf = QAction("离线全本", self.more_menu)
                act_cf.setEnabled(self.btn_cache_full.isEnabled())
                act_cf.triggered.connect(lambda _c=False: self._on_cache_full_clicked())
                self.more_menu.addAction(act_cf)
        if "export" in folded:
            if self.more_menu.actions():
                self.more_menu.addSeparator()
            act_ex = QAction("导出格式", self.more_menu)
            act_ex.triggered.connect(lambda _c=False: self.export_requested.emit())
            self.more_menu.addAction(act_ex)
        if hasattr(self, "page_turn_menu"):
            if self.more_menu.actions():
                self.more_menu.addSeparator()
            self._sync_page_turn_menu_checks()
            self.more_menu.addMenu(self.page_turn_menu)

    def open_more_menu(self) -> None:
        self._rebuild_more_menu()
        visible_actions = [a for a in self.more_menu.actions() if not a.isSeparator() and a.isVisible()]
        if not visible_actions:
            return
        pos = self.btn_more.mapToGlobal(QPoint(0, self.btn_more.height()))
        self.more_menu.popup(pos)
        self.more_menu.setActiveAction(visible_actions[0])
        self.more_menu.setFocus(Qt.PopupFocusReason)

    # ------------------------------------------------------------------ Opening Books (Document & Stream)
    def open_document(
        self,
        doc,
        *,
        book_id: str = "",
        store=None,
        initial_chapter: int | None = None,
        initial_page: int | None = None,
    ) -> None:
        """Open a complete local or offline-cached ``BookDocument``."""
        self.close_book()
        self._doc = doc
        self._is_online_book = False
        self._store = store
        meta = getattr(doc, "metadata", None)
        resolved_id = str(book_id or getattr(meta, "book_id", "") or "").strip()
        if not resolved_id and meta is not None and hasattr(meta, "stable_book_id"):
            resolved_id = str(meta.stable_book_id())
        self._book_id = resolved_id
        self._book_title = str(getattr(meta, "title", "") or "未命名图书").strip()

        chapters = list(getattr(doc, "chapters", None) or [])
        if not chapters:
            chapters = [_FallbackChapter(index=0, title="正文", content_text="本书暂无章节内容。")]
        self._chapter_titles = [str(getattr(ch, "title", "") or f"第 {i + 1} 章") for i, ch in enumerate(chapters)]
        self._loaded_chapters = {i: ch for i, ch in enumerate(chapters)}

        self.bottom_bar.show()
        self._restore_preferences_from_store()
        self._refresh_offline_badge(is_online=False)
        self._sync_toolbar_overflow()
        self._populate_toc_widget()
        self._refresh_bookmarks_list()
        self._refresh_annotations_list()

        start_ch, start_pg, start_off, saved_mode = self._resolve_initial_position(initial_chapter, initial_page)
        if saved_mode in ("dual", "single", "scroll"):
            self._preferred_mode = saved_mode
        self._sync_responsive_mode()
        self._last_flush_ts = time.monotonic()
        self.go_to_chapter(start_ch, target_page=start_pg, char_offset=start_off)

    def open_stream_session(
        self,
        session,
        *,
        store=None,
        initial_chapter: int | None = None,
        initial_page: int | None = None,
    ) -> None:
        """Open an online streaming ``EbookStreamSession`` asynchronously via FnWorker + Qt.QueuedConnection."""
        self.close_book()
        self._session = session
        self._is_online_book = True
        self._store = store if store is not None else getattr(session, "store", None)

        reg_fn = getattr(session, "ensure_registered", None)
        if callable(reg_fn):
            try:
                self._book_id = str(reg_fn() or "")
            except _SESSION_ERRORS as exc:
                _log.debug("session ensure_registered fallback: %s", exc)
                self._book_id = str(getattr(session, "book_id", "") or "")
        else:
            self._book_id = str(getattr(session, "book_id", "") or "")

        meta = getattr(session, "metadata", None) or getattr(session, "meta", None)
        self._book_title = str(getattr(meta, "title", "") or "在线书籍").strip()

        toc = (
            getattr(session, "toc", None)
            or getattr(session, "chapter_refs", None)
            or getattr(session, "chapters", None)
            or []
        )
        self._chapter_titles = [str(getattr(item, "title", "") or f"第 {i + 1} 章") for i, item in enumerate(toc)]
        if not self._chapter_titles:
            self._chapter_titles = ["第 1 章"]

        self.bottom_bar.show()
        self._restore_preferences_from_store()
        self._refresh_offline_badge(is_online=True)
        self._sync_toolbar_overflow()
        self._populate_toc_widget()
        self._refresh_bookmarks_list()
        self._refresh_annotations_list()

        start_ch, start_pg, start_off, saved_mode = self._resolve_initial_position(initial_chapter, initial_page)
        if saved_mode in ("dual", "single", "scroll"):
            self._preferred_mode = saved_mode
        self._sync_responsive_mode()
        self._last_flush_ts = time.monotonic()
        self.go_to_chapter(start_ch, target_page=start_pg, char_offset=start_off)

    def _restore_preferences_from_store(self) -> None:
        if self._store is None:
            return
        get_pref = getattr(self._store, "get_pref", None)
        if not callable(get_pref):
            return
        try:
            saved_theme = _normalize_paper_key(str(get_pref("paper_theme", "") or "").strip())
            if saved_theme:
                self._paper_theme = saved_theme
                self._paper_locked = True
            elif not self._paper_locked:
                self._paper_theme = _default_paper_for_studio_theme(studio_theme.name)
            saved_font_px = str(get_pref("reader_font_px", "") or "").strip()
            if saved_font_px.isdigit():
                self._font_px = max(12, min(30, int(saved_font_px)))
            saved_font_lbl = str(get_pref("reader_font_label", "") or "").strip()
            for idx, (lbl, fam) in enumerate(FONT_CHOICES):
                if lbl == saved_font_lbl:
                    self._font_label = lbl
                    self._font_family = fam
                    self._syncing_ui = True
                    self.font_combo.setCurrentIndex(idx)
                    self._syncing_ui = False
                    break
            saved_turn_style = str(get_pref("reader_turn_style", "") or "").strip()
            if saved_turn_style:
                self._page_turn_style = normalize_page_turn_style(saved_turn_style)
        except _STORE_ERRORS as exc:
            _log.debug("restore preferences skipped: %s", exc)
        finally:
            self._syncing_ui = False
        self._sync_page_turn_menu_checks()
        for k, sw in self.theme_swatches.items():
            sw.setChecked(k == self._paper_theme)
            sw.update()
        self.btn_eyecare_preset.setChecked(self._paper_theme == "eye_green")
        self.btn_eyecare_preset.update()
        self.font_size_lbl.setText(f"{self._font_px}px")
        self._sync_font_control_bounds()
        self._apply_paper_chrome()

    def _resolve_initial_position(
        self,
        initial_chapter: int | None,
        initial_page: int | None,
    ) -> tuple[int, int, int, str]:
        ch = 0 if initial_chapter is None else int(initial_chapter)
        pg = 0 if initial_page is None else int(initial_page)
        char_off = 0
        saved_mode = ""
        self._scroll_ratio = 0.0
        self._anchor_char_offset = 0
        if initial_chapter is None and self._store is not None and self._book_id:
            get_prog = getattr(self._store, "get_progress", None)
            if callable(get_prog):
                try:
                    row = get_prog(self._book_id)
                    if isinstance(row, dict):
                        ch = int(row.get("chapter_index", 0) or 0)
                        if initial_page is None:
                            pg = int(row.get("page_index", 0) or 0)
                            char_off = max(0, int(row.get("char_offset", 0) or 0))
                            self._scroll_ratio = max(0.0, min(1.0, float(row.get("scroll_ratio", 0.0) or 0.0)))
                            self._anchor_char_offset = char_off
                        saved_mode = str(row.get("layout_mode", "") or "")
                except _STORE_ERRORS as exc:
                    _log.debug("get_progress skipped: %s", exc)
        total = max(1, len(self._chapter_titles))
        return max(0, min(ch, total - 1)), max(0, pg), max(0, char_off), saved_mode

    def _refresh_offline_badge(self, *, is_online: bool) -> None:
        if not is_online:
            self.status_badge.set_badge("已离线", "ok")
            return
        status_txt = "在线连载"
        role = "accent"
        cached_set: set[int] = set(self._loaded_chapters.keys()) | set(self._session_prefetched_indices)
        if self._store is not None and self._book_id:
            try:
                bk = self._store.get_book(self._book_id)
                if isinstance(bk, dict) and str(bk.get("status", "")) == "offline":
                    self.status_badge.set_badge("已离线", "ok")
                    return
                if hasattr(self._store, "cached_chapter_indices"):
                    cached_set |= set(self._store.cached_chapter_indices(self._book_id) or set())
            except _STORE_ERRORS as exc:
                _log.debug("offline badge store check skipped: %s", exc)
        cached_n = len([i for i in cached_set if 0 <= i < len(self._chapter_titles)])
        if cached_n >= len(self._chapter_titles) > 0:
            status_txt, role = "已离线", "ok"
        elif cached_n > 0:
            status_txt = f"已缓存 {cached_n}/{len(self._chapter_titles)}"
        self.status_badge.set_badge(status_txt, role)

    # ------------------------------------------------------------------ Chapter Navigation & Async Streaming
    @staticmethod
    def _chapter_has_body(chapter_obj) -> bool:
        if chapter_obj is None:
            return False
        if isinstance(chapter_obj, str):
            return bool(chapter_obj.strip())
        if isinstance(chapter_obj, Mapping):
            return bool(
                str(chapter_obj.get("content_text") or chapter_obj.get("content") or chapter_obj.get("text") or "").strip()
                or str(chapter_obj.get("content_html") or chapter_obj.get("html") or "").strip()
            )
        if str(getattr(chapter_obj, "content_text", "") or "").strip():
            return True
        if str(getattr(chapter_obj, "content_html", "") or "").strip():
            return True
        plain_fn = getattr(chapter_obj, "plain_paragraphs", None)
        if callable(plain_fn):
            try:
                return any(str(p).strip() for p in (plain_fn() or ()))
            except _CHAPTER_ERRORS:
                return False
        return False

    @classmethod
    def _coerce_chapter_node(cls, raw_obj, chapter_idx: int, fallback_title: str):
        if not cls._chapter_has_body(raw_obj):
            return None
        if isinstance(raw_obj, str):
            return _FallbackChapter(index=chapter_idx, title=fallback_title, content_text=raw_obj)
        if isinstance(raw_obj, Mapping):
            txt = str(raw_obj.get("content_text") or raw_obj.get("content") or raw_obj.get("text") or "")
            htm = str(raw_obj.get("content_html") or raw_obj.get("html") or "")
            title = str(raw_obj.get("title") or fallback_title)
            return _FallbackChapter(index=chapter_idx, title=title, content_text=txt, content_html=htm)
        return raw_obj

    @staticmethod
    def _call_with_supported_kwargs(fn, *args, **kwargs):
        try:
            sig = inspect.signature(fn)
            params = sig.parameters
            accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            filtered = kwargs if accepts_var_kw else {k: v for k, v in kwargs.items() if k in params}
        except (TypeError, ValueError):
            filtered = {}
        return fn(*args, **filtered)

    @classmethod
    def _read_session_chapter(
        cls,
        session,
        chapter_idx: int,
        fallback_title: str,
        *,
        prefetch_ahead: int = 0,
        cancel=None,
    ):
        get_ch = getattr(session, "get_chapter", None)
        if callable(get_ch):
            raw = cls._call_with_supported_kwargs(
                get_ch,
                chapter_idx,
                prefetch_ahead=prefetch_ahead,
                cancel=cancel,
            )
            return cls._coerce_chapter_node(raw, chapter_idx, fallback_title)
        get_body = getattr(session, "get_chapter_content", None)
        if callable(get_body):
            raw = cls._call_with_supported_kwargs(
                get_body,
                chapter_idx,
                cancel=cancel,
            )
            return cls._coerce_chapter_node(raw, chapter_idx, fallback_title)
        return None

    @classmethod
    def _probe_session_cached_chapter(cls, session, chapter_idx: int, fallback_title: str):
        if session is None:
            return None
        for getter_name in ("get_cached_chapter", "peek_cached_chapter"):
            getter = getattr(session, getter_name, None)
            if callable(getter):
                try:
                    hit = cls._coerce_chapter_node(getter(chapter_idx), chapter_idx, fallback_title)
                    if hit is not None:
                        return hit
                except _SESSION_ERRORS as exc:
                    _log.debug("probe cached chapter %d skipped: %s", chapter_idx, exc)
        for dict_attr in ("chapter_cache", "_chapter_cache", "cached_chapters", "_cached_chapters", "cache", "_cache"):
            mapping = getattr(session, dict_attr, None)
            if isinstance(mapping, Mapping) and chapter_idx in mapping:
                hit = cls._coerce_chapter_node(mapping.get(chapter_idx), chapter_idx, fallback_title)
                if hit is not None:
                    return hit
        return None

    def _chapter_title_at(self, idx: int) -> str:
        if 0 <= idx < len(self._chapter_titles):
            return self._chapter_titles[idx]
        return f"第 {idx + 1} 章"

    def go_to_chapter(
        self,
        index: int,
        *,
        start_at_end: bool = False,
        target_page: int = 0,
        char_offset: int = 0,
    ) -> None:
        if not self._chapter_titles:
            return
        t0 = time.perf_counter()
        idx = max(0, min(int(index), len(self._chapter_titles) - 1))
        chapter_switched = idx != self._current_chapter_idx
        self._current_chapter_idx = idx
        self._hide_selection_bar()
        if not self._drag_curl_active:
            self._interrupt_active_page_turn()
        self._sync_toc_selection()
        ch_title = self._chapter_title_at(idx)

        # 1. Check in-memory loaded/prefetched chapters first (0ms synchronous turn)
        if idx in self._loaded_chapters:
            self._last_chapter_turn_cached = True
            self._set_banner_actions_visible(retry=False, switch=False)
            self.loading_banner.hide()
            self._render_active_chapter(
                self._loaded_chapters[idx],
                start_at_end=start_at_end,
                target_page=target_page,
                char_offset=char_offset,
            )
            self._last_chapter_turn_ms = (time.perf_counter() - t0) * 1000.0
            if chapter_switched:
                self.chapter_changed.emit(idx)
            if self._is_online_book and self._session is not None:
                self._schedule_upcoming_prefetch(idx)
            return

        # 2. Check session in-memory cache or session-warmed prefetch token (0ms synchronous turn)
        if self._session is not None:
            sess_cached = self._probe_session_cached_chapter(self._session, idx, ch_title)
            if sess_cached is None and idx in self._session_prefetched_indices:
                try:
                    sess_cached = self._read_session_chapter(
                        self._session,
                        idx,
                        ch_title,
                        prefetch_ahead=0,
                    )
                except _SESSION_ERRORS as exc:
                    _log.debug("read prefetched session chapter %d failed: %s", idx, exc)
                    sess_cached = None
            if sess_cached is not None:
                self._loaded_chapters[idx] = sess_cached
                self._last_chapter_turn_cached = True
                self._set_banner_actions_visible(retry=False, switch=False)
                self.loading_banner.hide()
                self._render_active_chapter(
                    sess_cached,
                    start_at_end=start_at_end,
                    target_page=target_page,
                    char_offset=char_offset,
                )
                self._last_chapter_turn_ms = (time.perf_counter() - t0) * 1000.0
                if chapter_switched:
                    self.chapter_changed.emit(idx)
                self._schedule_upcoming_prefetch(idx)
                return

        # 3. Check EbookStore local chapter cache before spawning network worker
        if self._store is not None and self._book_id and hasattr(self._store, "get_chapter"):
            cached_ch = None
            try:
                cached_ch = self._store.get_chapter(self._book_id, idx)
            except _STORE_ERRORS as exc:
                _log.debug("store get_chapter %d skipped: %s", idx, exc)
            if self._chapter_has_body(cached_ch):
                self._loaded_chapters[idx] = cached_ch
                self._last_chapter_turn_cached = True
                self._set_banner_actions_visible(retry=False, switch=False)
                self.loading_banner.hide()
                self._render_active_chapter(
                    cached_ch,
                    start_at_end=start_at_end,
                    target_page=target_page,
                    char_offset=char_offset,
                )
                self._last_chapter_turn_ms = (time.perf_counter() - t0) * 1000.0
                if chapter_switched:
                    self.chapter_changed.emit(idx)
                if self._session is not None:
                    self._schedule_upcoming_prefetch(idx)
                return

        self._last_chapter_turn_cached = False
        if self._session is None:
            fallback = _FallbackChapter(
                index=idx,
                title=ch_title,
                content_text="该章节尚未缓存。",
            )
            self._render_active_chapter(fallback, start_at_end=start_at_end, target_page=target_page)
            self._last_chapter_turn_ms = (time.perf_counter() - t0) * 1000.0
            return

        self._spawn_chapter_fetch(
            idx,
            start_at_end=start_at_end,
            target_page=target_page,
            char_offset=char_offset,
            emit_switched=chapter_switched,
        )

    def _cancel_chapter_worker(self) -> None:
        if hasattr(self, "_chapter_watchdog_timer"):
            self._chapter_watchdog_timer.stop()
        self._chapter_watchdog_key = None
        if self._chapter_worker is not None:
            self._live_workers.discard(self._chapter_worker)
            self._chapter_worker.cancel()
            disconnect_all(self._chapter_worker.done)
            release(self._chapter_worker)
            self._chapter_worker = None

    def _on_chapter_fetch_timeout(self) -> None:
        if not is_qt_valid(self):
            return
        key = self._chapter_watchdog_key
        if key is None:
            return
        w_book_gen, w_load_gen, w_ch_idx = key
        if (
            w_book_gen != self._book_generation
            or w_load_gen != self._load_generation
            or w_ch_idx != self._current_chapter_idx
        ):
            return
        self._load_generation += 1
        self._cancel_chapter_worker()
        self._banner_level = "error"
        self._apply_loading_banner_style()
        self.loading_lbl.setText("本章加载超时，可点击「换源」或「重试本章」")
        self._set_banner_actions_visible(retry=True, switch=True, retry_label="重试本章")
        self.loading_banner.show()
        ch_title = self._chapter_title_at(w_ch_idx)
        placeholder = _FallbackChapter(
            index=w_ch_idx,
            title=ch_title,
            content_text="本章加载超时，请点击上方「重试本章」重新获取，或点击「换源」切换备用书源。",
        )
        self._render_active_chapter(placeholder, start_at_end=False, target_page=0)

    def _cancel_prefetch_worker(self) -> None:
        self._prefetch_generation += 1
        if self._prefetch_cancel_event is not None:
            self._prefetch_cancel_event.set()
            self._live_cancel_events.discard(self._prefetch_cancel_event)
            self._prefetch_cancel_event = None
        if self._prefetch_worker is not None:
            self._live_workers.discard(self._prefetch_worker)
            self._prefetch_worker.cancel()
            disconnect_all(self._prefetch_worker.done)
            release(self._prefetch_worker)
            self._prefetch_worker = None

    def _schedule_upcoming_prefetch(self, active_idx: int) -> None:
        """Silently warm chapters ``active_idx + 1`` and ``active_idx + 2`` in background for 0ms next-chapter turn."""
        session = self._session
        if not self._is_online_book or session is None:
            return
        total = len(self._chapter_titles)
        upcoming = [i for i in (active_idx + 1, active_idx + 2) if 0 <= i < total]
        if not upcoming:
            return

        custom_prefetch = getattr(session, "prefetch_upcoming_chapters", None)
        has_custom_prefetch = callable(custom_prefetch)
        has_chapter_reader = callable(getattr(session, "get_chapter", None)) or callable(
            getattr(session, "get_chapter_content", None)
        )
        if not has_custom_prefetch and not has_chapter_reader:
            return

        missing = [
            i
            for i in upcoming
            if i not in self._loaded_chapters and i not in self._session_prefetched_indices
        ]
        if not missing and not (has_custom_prefetch and any(i not in self._loaded_chapters for i in upcoming)):
            return

        self._cancel_prefetch_worker()
        cancel_ev = threading.Event()
        self._prefetch_cancel_event = cancel_ev
        self._live_cancel_events.add(cancel_ev)
        book_gen = self._book_generation
        pf_gen = self._prefetch_generation
        book_id = self._book_id
        store = self._store
        titles_snap = list(self._chapter_titles)
        loaded_snap = set(self._loaded_chapters.keys())

        def _title_for(c_idx: int) -> str:
            return titles_snap[c_idx] if 0 <= c_idx < len(titles_snap) else f"第 {c_idx + 1} 章"

        def _is_cancelled(stop_fn) -> bool:
            return bool(
                cancel_ev.is_set()
                or (callable(stop_fn) and stop_fn())
                or book_gen != self._book_generation
                or self._session is not session
            )

        def _prefetch_job(stop):
            warmed: dict[int, object] = {}
            marked_indices: set[int] = set()
            if _is_cancelled(stop):
                return warmed, marked_indices

            if has_custom_prefetch:
                first_arg: object = active_idx
                try:
                    sig = inspect.signature(custom_prefetch)
                    pos_params = [
                        p
                        for p in sig.parameters.values()
                        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
                    ]
                    if pos_params and pos_params[0].name in (
                        "indices",
                        "chapter_indices",
                        "chapters",
                        "targets",
                        "upcoming",
                    ):
                        first_arg = list(upcoming)
                except (TypeError, ValueError):
                    pass

                raw_pf = self._call_with_supported_kwargs(
                    custom_prefetch,
                    first_arg,
                    ahead=2,
                    count=2,
                    prefetch_ahead=2,
                    upcoming=list(upcoming),
                    cancel=lambda: _is_cancelled(stop),
                    generation=book_gen,
                )
                if _is_cancelled(stop):
                    return {}, set()
                if isinstance(raw_pf, Mapping):
                    for k, v in raw_pf.items():
                        try:
                            c_i = int(k)
                        except (TypeError, ValueError):
                            continue
                        coerced = self._coerce_chapter_node(v, c_i, _title_for(c_i))
                        if coerced is not None:
                            warmed[c_i] = coerced
                elif isinstance(raw_pf, Sequence) and not isinstance(raw_pf, (str, bytes, bytearray)):
                    for pos, item in enumerate(raw_pf):
                        raw_idx = getattr(item, "index", None)
                        c_i = int(raw_idx) if isinstance(raw_idx, int) else (upcoming[pos] if pos < len(upcoming) else -1)
                        if c_i >= 0:
                            coerced = self._coerce_chapter_node(item, c_i, _title_for(c_i))
                            if coerced is not None:
                                warmed[c_i] = coerced

                for u_idx in upcoming:
                    if _is_cancelled(stop):
                        return {}, set()
                    marked_indices.add(u_idx)
                    if u_idx in warmed or u_idx in loaded_snap:
                        continue
                    sess_hit = self._probe_session_cached_chapter(session, u_idx, _title_for(u_idx))
                    if sess_hit is not None:
                        warmed[u_idx] = sess_hit
                        continue
                    if store is not None and book_id and hasattr(store, "get_chapter"):
                        try:
                            st_ch = store.get_chapter(book_id, u_idx)
                            if self._chapter_has_body(st_ch):
                                warmed[u_idx] = st_ch
                        except _STORE_ERRORS as exc:
                            _log.debug("prefetch store lookup %d skipped: %s", u_idx, exc)
                return warmed, marked_indices

            for u_idx in upcoming:
                if _is_cancelled(stop):
                    break
                if u_idx in loaded_snap or u_idx in warmed:
                    continue
                sess_hit = self._probe_session_cached_chapter(session, u_idx, _title_for(u_idx))
                if sess_hit is not None:
                    warmed[u_idx] = sess_hit
                    continue
                if store is not None and book_id and hasattr(store, "get_chapter"):
                    try:
                        st_ch = store.get_chapter(book_id, u_idx)
                        if self._chapter_has_body(st_ch):
                            warmed[u_idx] = st_ch
                            continue
                    except _STORE_ERRORS as exc:
                        _log.debug("prefetch store lookup %d skipped: %s", u_idx, exc)
                fetched = self._read_session_chapter(
                    session,
                    u_idx,
                    _title_for(u_idx),
                    prefetch_ahead=0,
                    cancel=lambda: _is_cancelled(stop),
                )
                if _is_cancelled(stop):
                    break
                if fetched is not None:
                    warmed[u_idx] = fetched
                    marked_indices.add(u_idx)
            return warmed, marked_indices

        worker = FnWorker(_prefetch_job, parent=None, abandon=True)
        self._live_workers.add(worker)

        def _on_prefetch_done(payload, _error, w: FnWorker = worker) -> None:
            release(w)
            if not is_qt_valid(self):
                return
            self._live_workers.discard(w)
            if self._prefetch_worker is w:
                self._prefetch_worker = None
                if self._prefetch_cancel_event is not None:
                    self._live_cancel_events.discard(self._prefetch_cancel_event)
                    self._prefetch_cancel_event = None
            if book_gen != self._book_generation or pf_gen != self._prefetch_generation or self._session is not session:
                return
            if not isinstance(payload, tuple) or len(payload) != 2:
                return
            warmed_map, marked = payload
            updated = False
            if isinstance(marked, set) and marked:
                self._session_prefetched_indices.update(
                    i for i in marked if 0 <= i < len(self._chapter_titles)
                )
                updated = True
            if isinstance(warmed_map, dict):
                for c_idx, ch_node in warmed_map.items():
                    if 0 <= c_idx < len(self._chapter_titles) and c_idx not in self._loaded_chapters:
                        self._loaded_chapters[c_idx] = ch_node
                        updated = True
            if updated:
                self._refresh_offline_badge(is_online=True)
                self._populate_toc_widget()

        QObject.connect(
            worker,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            _on_prefetch_done,
            Qt.QueuedConnection,
        )
        self._prefetch_worker = worker
        worker.start()

    def _spawn_chapter_fetch(
        self,
        chapter_idx: int,
        *,
        start_at_end: bool = False,
        target_page: int = 0,
        char_offset: int = 0,
        emit_switched: bool = False,
        silent_prefetch_only: bool = False,
    ) -> None:
        session = self._session
        if session is None:
            return
        if silent_prefetch_only:
            self._schedule_upcoming_prefetch(chapter_idx)
            return
        self._cancel_chapter_worker()
        self._load_generation += 1
        gen = self._load_generation
        book_gen = self._book_generation
        ch_title = self._chapter_title_at(chapter_idx)

        self._banner_level = "info"
        self._apply_loading_banner_style()
        self.loading_lbl.setText(f"正在加载：{ch_title} …")
        self._set_banner_actions_visible(retry=False, switch=False)
        self.loading_banner.show()
        self._render_status_placeholder(ch_title, [f"正在加载：{ch_title} …"])

        self._chapter_watchdog_key = (book_gen, gen, chapter_idx)
        cur_iv = self._chapter_watchdog_timer.interval()
        timeout_ms = cur_iv if cur_iv != self._default_chapter_watchdog_ms else CHAPTER_FETCH_WATCHDOG_MS
        self._chapter_watchdog_timer.start(max(10, int(timeout_ms)))

        def _fetch_job(stop):
            def _is_aborted() -> bool:
                return bool(
                    (callable(stop) and stop())
                    or book_gen != self._book_generation
                    or self._session is not session
                )

            return self._read_session_chapter(
                session,
                chapter_idx,
                ch_title,
                prefetch_ahead=0,
                cancel=_is_aborted,
            )

        worker = FnWorker(_fetch_job, parent=None, abandon=True)
        self._live_workers.add(worker)

        def _on_fetched(result, error, w: FnWorker = worker) -> None:
            release(w)
            if not is_qt_valid(self):
                return
            self._live_workers.discard(w)
            if self._chapter_worker is w:
                self._chapter_worker = None
            if book_gen != self._book_generation or gen != self._load_generation or self._session is not session:
                return
            self._chapter_watchdog_timer.stop()
            self._chapter_watchdog_key = None
            if error or result is None:
                err_msg = str(error or "网络请求未返回正文")
                self._banner_level = "error"
                self._apply_loading_banner_style()
                self.loading_lbl.setText(f"章节加载失败（{err_msg[:48]}），可点击上方「换源」重试")
                self._set_banner_actions_visible(retry=True, switch=True, retry_label="重试本章")
                self.loading_banner.show()
                placeholder = _FallbackChapter(
                    index=chapter_idx,
                    title=ch_title,
                    content_text="当前书源未能返回本章内容，可点击工具栏「换源」切换备用书源。",
                )
                self._render_active_chapter(placeholder, start_at_end=False, target_page=0)
                return
            self._set_banner_actions_visible(retry=False, switch=False)
            self.loading_banner.hide()
            self._loaded_chapters[chapter_idx] = result
            self._refresh_offline_badge(is_online=True)
            self._populate_toc_widget()
            self._render_active_chapter(
                result,
                start_at_end=start_at_end,
                target_page=target_page,
                char_offset=char_offset,
            )
            if emit_switched:
                self.chapter_changed.emit(chapter_idx)
            self._schedule_upcoming_prefetch(chapter_idx)

        QObject.connect(
            worker,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            _on_fetched,
            Qt.QueuedConnection,
        )
        self._chapter_worker = worker
        worker.start()

    # ------------------------------------------------------------------ Rendering & Pagination
    def _invalidate_annotation_cache(self) -> None:
        self._cached_book_annotations = None

    def _invalidate_bookmark_cache(self) -> None:
        self._cached_book_bookmarks = None

    def _all_book_annotations(self, *, force_refresh: bool = False) -> list:
        if not force_refresh and self._cached_book_annotations is not None:
            return self._cached_book_annotations
        if self._store is None or not self._book_id or not hasattr(self._store, "list_annotations"):
            self._cached_book_annotations = []
            return []
        try:
            items = list(self._store.list_annotations(self._book_id) or [])
        except _STORE_ERRORS as exc:
            _log.debug("list_annotations skipped: %s", exc)
            items = []
        self._cached_book_annotations = items
        return items

    def _all_book_bookmarks(self, *, force_refresh: bool = False) -> list[dict]:
        if not force_refresh and self._cached_book_bookmarks is not None:
            return self._cached_book_bookmarks
        if self._store is None or not self._book_id or not hasattr(self._store, "list_bookmarks"):
            self._cached_book_bookmarks = []
            return []
        try:
            rows = list(self._store.list_bookmarks(self._book_id) or [])
        except _STORE_ERRORS as exc:
            _log.debug("list_bookmarks for pages skipped: %s", exc)
            rows = []
        self._cached_book_bookmarks = rows
        return rows

    def _chapter_annotations(self, chapter_idx: int, *, use_cache: bool = True) -> list:
        items = self._all_book_annotations(force_refresh=not use_cache)
        return [a for a in items if int(getattr(a, "chapter_index", -1)) == int(chapter_idx)]

    def _chapter_bookmarked_pages(self, chapter_idx: int, *, use_cache: bool = True) -> set[int]:
        pages: set[int] = set()
        rows = self._all_book_bookmarks(force_refresh=not use_cache)
        for row in rows:
            if int(row.get("chapter_index", -1)) == int(chapter_idx):
                r_off = int(row.get("char_offset", 0) or 0)
                if r_off > 0 and chapter_idx == self._current_chapter_idx and is_qt_valid(self.spread_canvas):
                    pages.add(self.spread_canvas.page_for_offset(r_off))
                else:
                    pages.add(int(row.get("page_index", 0) or 0))
        return pages

    def _measure_single_browser_viewport(self) -> tuple[int, int]:
        if self._effective_mode == "single" and self._has_open_book():
            self.single_browser.set_paginated_single(True)
            if not self.single_footer_lbl.text():
                self.single_footer_lbl.setText("第 1 页 / 1 页")
            self.single_footer_lbl.show()
            for w in (self, self.stage_stack, self.single_container, self.single_paper_card):
                lay = w.layout()
                if lay is not None:
                    lay.activate()
            vp = self.single_browser.viewport()
            if vp.width() >= 100 and vp.height() >= 80:
                return int(vp.width()), int(vp.height())

        st_w = self.stage_stack.width() if self.stage_stack.width() > 100 else max(360, self.width())
        st_h = self.stage_stack.height() if self.stage_stack.height() > 100 else max(300, self.height() - 92)
        card_w = max(320, min(780, int((st_w - 32) * 6 / 8)))
        vp_w = max(160, card_w - 68)
        vp_h = max(120, st_h - 116)
        return vp_w, vp_h

    def _paginate_single_paragraphs(
        self,
        chapter_title: str,
        paragraphs: list[str],
    ) -> tuple[list[list[str]], list[int], list[bool], list[tuple[int, int]]]:
        """Paginate paragraphs by exact laid-out QTextLine boundaries and character offsets."""
        clean_title = chapter_title.strip()
        if not paragraphs:
            placeholder = "本章暂无正文内容。"
            end_off = (len(clean_title) + 1 if clean_title else 0) + len(placeholder)
            return [[placeholder]], [0], [False], [(0, end_off)]

        vp_w, vp_h = self._measure_single_browser_viewport()
        spec = _paper_spec(self._paper_theme)
        is_dark = _is_dark_paper(self._paper_theme)

        measure_doc = QTextDocument()
        _populate_chapter_text_document(
            measure_doc,
            chapter_title=clean_title,
            paragraphs=paragraphs,
            font_family=self._font_family,
            font_px=self._font_px,
            fg_hex=spec["fg"],
            muted_hex=spec["muted"],
            is_dark_paper=is_dark,
            annotations=[],
            include_heading=bool(clean_title),
        )
        measure_doc.setTextWidth(float(vp_w))
        lay = measure_doc.documentLayout()
        _ = lay.documentSize()

        blk = measure_doc.begin()
        first_body_top = 0.0
        if clean_title and blk.isValid():
            blk = blk.next()
            if blk.isValid():
                first_body_top = float(lay.blockBoundingRect(blk).top())

        para_records: list[tuple[int, str, list[tuple[int, int, float, float]]]] = []
        while blk.isValid():
            b_pos = blk.position()
            b_txt = blk.text()
            blay = blk.layout()
            lines_info: list[tuple[int, int, float, float]] = []
            if blay is not None and blay.lineCount() > 0:
                lcnt = blay.lineCount()
                for i in range(lcnt):
                    ln = blay.lineAt(i)
                    ts = ln.textStart()
                    te = len(b_txt) if (i == lcnt - 1) else (ts + ln.textLength())
                    lines_info.append((ts, te, float(ln.y()), float(ln.height())))
            if not lines_info:
                lines_info.append((0, len(b_txt), 0.0, float(max(18.0, self._font_px * 1.78))))
            para_records.append((b_pos, b_txt, lines_info))
            blk = blk.next()

        if not para_records:
            placeholder = "本章暂无正文内容。"
            end_off = (len(clean_title) + 1 if clean_title else 0) + len(placeholder)
            return [[placeholder]], [0], [False], [(0, end_off)]

        verify_doc = QTextDocument()
        p_bottom_margin = float(max(8, int(round(self._font_px * 0.58))))

        def _fits_viewport(is_first_page: bool, slices: list[str], first_cont: bool) -> bool:
            _populate_chapter_text_document(
                verify_doc,
                chapter_title=clean_title if is_first_page else "",
                paragraphs=slices,
                font_family=self._font_family,
                font_px=self._font_px,
                fg_hex=spec["fg"],
                muted_hex=spec["muted"],
                is_dark_paper=is_dark,
                annotations=[],
                include_heading=(is_first_page and bool(clean_title)),
                first_para_is_continuation=first_cont,
            )
            verify_doc.setTextWidth(float(vp_w))
            doc_h = float(verify_doc.documentLayout().documentSize().height())
            return math.ceil(doc_h - 0.05) <= vp_h

        pages: list[list[str]] = []
        continuations: list[bool] = []
        spans: list[tuple[int, int]] = []
        p_idx = 0
        line_idx = 0
        total_paras = len(para_records)

        while p_idx < total_paras:
            is_first_page = len(pages) == 0
            first_cont = line_idx > 0
            page_slices: list[str] = []
            if is_first_page and clean_title:
                page_span_start = 0
            else:
                page_span_start = para_records[p_idx][0] + para_records[p_idx][2][line_idx][0]
            page_span_end = page_span_start
            used_h = first_body_top if (is_first_page and clean_title) else 0.0

            while p_idx < total_paras:
                b_pos, b_txt, lines_info = para_records[p_idx]
                n_lines = len(lines_info)
                start_y = lines_info[line_idx][2]
                lj = line_idx - 1
                for cand in range(line_idx, n_lines):
                    slice_h = (lines_info[cand][2] + lines_info[cand][3]) - start_y
                    if used_h + slice_h + p_bottom_margin <= float(vp_h):
                        lj = cand
                    else:
                        break

                if lj < line_idx:
                    if page_slices:
                        break
                    lj = line_idx

                cand_seg = b_txt[lines_info[line_idx][0] : lines_info[lj][1]]
                while not _fits_viewport(is_first_page, page_slices + [cand_seg], first_cont):
                    if lj > line_idx:
                        lj -= 1
                        cand_seg = b_txt[lines_info[line_idx][0] : lines_info[lj][1]]
                    else:
                        if page_slices:
                            lj = -1
                        break

                if lj < line_idx:
                    break

                while lj + 1 < n_lines:
                    nxt_seg = b_txt[lines_info[line_idx][0] : lines_info[lj + 1][1]]
                    if _fits_viewport(is_first_page, page_slices + [nxt_seg], first_cont):
                        lj += 1
                        cand_seg = nxt_seg
                    else:
                        break

                page_slices.append(cand_seg)
                page_span_end = b_pos + lines_info[lj][1]
                slice_h = (lines_info[lj][2] + lines_info[lj][3]) - start_y
                used_h += slice_h + p_bottom_margin

                if lj >= n_lines - 1:
                    p_idx += 1
                    line_idx = 0
                else:
                    line_idx = lj + 1
                    break

            pages.append(page_slices or [""])
            continuations.append(first_cont)
            spans.append((page_span_start, page_span_end))

        # Widow/orphan guard: avoid leaving a tiny (< 16 chars) continuation fragment alone on the final page
        if (
            len(pages) >= 2
            and continuations[-1]
            and len(pages[-1]) == 1
            and 0 < len(pages[-1][0]) < 16
            and pages[-2]
            and len(pages[-2][-1]) > 32
        ):
            shift = min(16 - len(pages[-1][0]), len(pages[-2][-1]) // 3)
            if shift > 0:
                cand_last = [pages[-2][-1][-shift:] + pages[-1][0]]
                if _fits_viewport(False, cand_last, True):
                    pages[-2][-1] = pages[-2][-1][:-shift]
                    pages[-1] = cand_last
                    prev_s, prev_e = spans[-2]
                    last_s, last_e = spans[-1]
                    spans[-2] = (prev_s, prev_e - shift)
                    spans[-1] = (last_s - shift, last_e)

        offsets = [s for s, _ in spans]
        return pages or [[]], offsets or [0], continuations or [False], spans or [(0, 0)]

    def _single_page_for_offset(self, char_offset: int) -> int:
        if char_offset <= 0 or not self._single_page_spans:
            return 0
        chosen = 0
        for idx, (s_off, e_off) in enumerate(self._single_page_spans):
            if s_off <= char_offset < max(s_off + 1, e_off):
                return idx
            if s_off <= char_offset:
                chosen = idx
        return chosen

    def _compute_scroll_top_char_offset(self) -> int:
        sb = self.single_browser.verticalScrollBar()
        val = sb.value()
        if val <= 0:
            return 0
        doc = self.single_browser.document()
        lay = doc.documentLayout()
        _ = lay.documentSize()
        plain = doc.toPlainText()
        if not plain:
            return 0
        y = float(val)
        block = doc.begin()
        best = 0
        while block.isValid():
            rect = lay.blockBoundingRect(block)
            blay = block.layout()
            if blay is not None:
                for i in range(blay.lineCount()):
                    line = blay.lineAt(i)
                    l_top = rect.top() + line.y()
                    l_h = max(16.0, line.height())
                    off = block.position() + line.textStart()
                    if l_top + l_h * 0.5 >= y:
                        return max(0, min(off, len(plain) - 1))
                    best = off
            block = block.next()
        return max(0, min(best, len(plain) - 1))

    def _current_char_offset(self) -> int:
        if not self._has_open_book():
            return 0
        if self._effective_mode == "scroll":
            if self._restoring_view > 0:
                return max(0, self._anchor_char_offset)
            sb = self.single_browser.verticalScrollBar()
            if self._anchor_char_offset <= 0 and sb.maximum() > 0 and sb.value() > 0:
                self._anchor_char_offset = self._compute_scroll_top_char_offset()
            return max(0, self._anchor_char_offset)
        if self._effective_mode == "single":
            idx = max(0, min(self._current_page_idx, len(self._single_page_spans) - 1))
            s_off, e_off = self._single_page_spans[idx]
            if s_off <= self._anchor_char_offset < max(s_off + 1, e_off):
                return self._anchor_char_offset
            return max(0, s_off)
        s_off, e_off = self.spread_canvas.spread_char_span(self.spread_canvas.left_page_index)
        if s_off <= self._anchor_char_offset < max(s_off + 1, e_off):
            return self._anchor_char_offset
        return max(0, s_off)

    def _apply_scroll_anchor_now(self) -> None:
        if self._effective_mode != "scroll":
            return
        self._restoring_view += 1
        try:
            for w in (self, self.stage_stack, self.single_container, self.single_paper_card):
                lay = w.layout()
                if lay is not None:
                    lay.activate()
            vp_w = self.single_browser.viewport().width()
            doc = self.single_browser.document()
            if vp_w > 60:
                doc.setTextWidth(float(vp_w))
            lay = doc.documentLayout()
            _ = lay.documentSize()
            sb = self.single_browser.verticalScrollBar()
            mx = sb.maximum()
            plain = doc.toPlainText()
            plain_len = len(plain)
            if mx <= 0 or plain_len <= 0:
                sb.setValue(0)
                return

            if self._anchor_char_offset > 0:
                clamped = max(0, min(self._anchor_char_offset, plain_len - 1))
                block = doc.findBlock(clamped)
                rect = lay.blockBoundingRect(block)
                blay = block.layout()
                target_y = rect.top()
                line_h = 24.0
                if blay is not None and blay.lineCount() > 0:
                    line = blay.lineForTextPosition(max(0, clamped - block.position()))
                    if line.isValid():
                        target_y = rect.top() + line.y()
                        line_h = max(16.0, line.height())
                if self._scroll_ratio >= 0.999 and target_y >= mx - line_h:
                    sb.setValue(mx)
                else:
                    sb.setValue(max(0, min(int(round(target_y)), mx)))
                self._scroll_ratio = 0.0 if mx <= 0 else max(0.0, min(1.0, float(sb.value()) / float(mx)))
            elif self._scroll_ratio > 0.0:
                sb.setValue(max(0, min(int(round(self._scroll_ratio * mx)), mx)))
                self._anchor_char_offset = self._compute_scroll_top_char_offset()
            else:
                sb.setValue(0)
        finally:
            self._restoring_view -= 1

    def _render_active_chapter(
        self,
        chapter,
        *,
        start_at_end: bool = False,
        target_page: int = 0,
        char_offset: int = 0,
        from_resize: bool = False,
    ) -> None:
        if not from_resize:
            if hasattr(self, "_resize_reflow_timer") and is_qt_valid(self._resize_reflow_timer):
                self._resize_reflow_timer.stop()
            self._resize_reflow_anchor = None

        self._restoring_view += 1
        try:
            self._render_generation += 1
            gen = self._render_generation
            cur_book_id = self._book_id
            cur_ch_idx = self._current_chapter_idx

            ch_title = str(
                getattr(chapter, "title", "")
                or (
                    self._chapter_titles[self._current_chapter_idx]
                    if self._current_chapter_idx < len(self._chapter_titles)
                    else "正文"
                )
            )
            paragraphs = _extract_paragraphs(chapter)
            anns = self._chapter_annotations(self._current_chapter_idx, use_cache=from_resize)

            if self._effective_mode == "dual":
                self.spread_canvas.set_chapter_content(
                    book_title=self._book_title,
                    chapter_title=ch_title,
                    paragraphs=paragraphs,
                    annotations=anns,
                    theme_key=self._paper_theme,
                    font_family=self._font_family,
                    font_px=self._font_px,
                    target_page=target_page,
                    start_at_end=start_at_end,
                )
                if char_offset > 0 and not start_at_end:
                    pg = self.spread_canvas.page_for_offset(char_offset)
                    self.spread_canvas.set_spread_page(pg)
                self.spread_canvas.set_bookmarked_pages(
                    self._chapter_bookmarked_pages(self._current_chapter_idx, use_cache=from_resize)
                )
                self._current_page_idx = self.spread_canvas.left_page_index
                full_plain_len = len(self.spread_canvas.text_document().toPlainText())
                if start_at_end:
                    self._scroll_ratio = 1.0
                    self._anchor_char_offset = self.spread_canvas.offset_for_page(self.spread_canvas.left_page_index)
                elif char_offset > 0:
                    self._anchor_char_offset = int(char_offset)
                    if full_plain_len > 0:
                        self._scroll_ratio = max(0.0, min(1.0, float(self._anchor_char_offset) / float(full_plain_len)))
                elif target_page > 0:
                    self._anchor_char_offset = self.spread_canvas.offset_for_page(self.spread_canvas.left_page_index)
                    if full_plain_len > 0:
                        self._scroll_ratio = max(0.0, min(1.0, float(self._anchor_char_offset) / float(full_plain_len)))
                else:
                    self._anchor_char_offset = 0
            else:
                (
                    self._single_pages,
                    self._single_page_offsets,
                    self._single_page_continuations,
                    self._single_page_spans,
                ) = self._paginate_single_paragraphs(ch_title, paragraphs)

                full_plain_len = self._single_page_spans[-1][1] if self._single_page_spans else 0

                if start_at_end:
                    self._current_page_idx = max(0, len(self._single_pages) - 1)
                    self._scroll_ratio = 1.0
                    if self._effective_mode == "single":
                        self._anchor_char_offset = self._single_page_offsets[self._current_page_idx]
                    else:
                        self._anchor_char_offset = max(0, full_plain_len - 1)
                elif char_offset > 0:
                    self._anchor_char_offset = int(char_offset)
                    self._current_page_idx = self._single_page_for_offset(self._anchor_char_offset)
                    if self._effective_mode != "scroll" and full_plain_len > 0:
                        self._scroll_ratio = max(0.0, min(1.0, float(self._anchor_char_offset) / float(full_plain_len)))
                else:
                    self._current_page_idx = max(0, min(int(target_page), max(0, len(self._single_pages) - 1)))
                    if target_page > 0:
                        self._anchor_char_offset = self._single_page_offsets[self._current_page_idx]
                        if full_plain_len > 0:
                            self._scroll_ratio = max(
                                0.0, min(1.0, float(self._anchor_char_offset) / float(full_plain_len))
                            )
                    elif self._effective_mode != "scroll" or self._scroll_ratio <= 0.0:
                        self._anchor_char_offset = 0

                self._render_single_or_scroll_browser(ch_title, paragraphs, anns)

                if self._effective_mode == "scroll" and (self._anchor_char_offset > 0 or self._scroll_ratio > 0.0):

                    def _deferred_sync(g=gen, bid=cur_book_id, cidx=cur_ch_idx) -> None:
                        if (
                            not is_qt_valid(self)
                            or not is_qt_valid(getattr(self, "single_browser", None))
                            or g != self._render_generation
                            or bid != self._book_id
                            or cidx != self._current_chapter_idx
                            or self._effective_mode != "scroll"
                            or not self._has_open_book()
                        ):
                            return
                        self._apply_scroll_anchor_now()

                    QTimer.singleShot(0, self, _deferred_sync)
        finally:
            self._restoring_view -= 1

        self._sync_bookmark_button_state(use_cache=from_resize)
        self._update_progress_ui()
        if not from_resize:
            self._schedule_progress_save()

    def _render_single_or_scroll_browser(self, ch_title: str, paragraphs: list[str], anns: list) -> None:
        self._restoring_view += 1
        try:
            spec = _paper_spec(self._paper_theme)
            is_dark = _is_dark_paper(self._paper_theme)
            self.single_header_lbl.setText(f"{self._book_title}  ·  {ch_title}")

            is_single = self._effective_mode == "single"
            self.single_browser.set_paginated_single(is_single)

            doc = self.single_browser.document()
            if is_single:
                page_idx = max(0, min(self._current_page_idx, len(self._single_pages) - 1))
                slice_paras = self._single_pages[page_idx]
                is_cont = (
                    self._single_page_continuations[page_idx]
                    if page_idx < len(self._single_page_continuations)
                    else False
                )
                base_off = self._single_page_offsets[page_idx] if page_idx < len(self._single_page_offsets) else 0
                self.single_footer_lbl.setText(f"第 {page_idx + 1} 页 / {len(self._single_pages)} 页")
                self.single_footer_lbl.show()
                _populate_chapter_text_document(
                    doc,
                    chapter_title=ch_title if page_idx == 0 else "",
                    paragraphs=slice_paras,
                    font_family=self._font_family,
                    font_px=self._font_px,
                    fg_hex=spec["fg"],
                    muted_hex=spec["muted"],
                    is_dark_paper=is_dark,
                    annotations=anns,
                    include_heading=(page_idx == 0),
                    first_para_is_continuation=is_cont,
                    base_offset=base_off,
                )
                for w in (self.single_container, self.single_paper_card):
                    lay = w.layout()
                    if lay is not None:
                        lay.activate()
                vp_w = self.single_browser.viewport().width()
                if vp_w > 60:
                    doc.setTextWidth(float(vp_w))
                _ = doc.documentLayout().documentSize()
                self.single_browser.verticalScrollBar().setValue(0)
            else:
                self.single_footer_lbl.hide()
                _populate_chapter_text_document(
                    doc,
                    chapter_title=ch_title,
                    paragraphs=paragraphs,
                    font_family=self._font_family,
                    font_px=self._font_px,
                    fg_hex=spec["fg"],
                    muted_hex=spec["muted"],
                    is_dark_paper=is_dark,
                    annotations=anns,
                    include_heading=True,
                )
                self._apply_scroll_anchor_now()

            # Also mirror annotations via ExtraSelections so selection highlights look crisp
            extra_sels: list[QTextEdit.ExtraSelection] = []
            plain = doc.toPlainText()
            for ann in anns:
                quote = str(getattr(ann, "quote_text", "") or "").strip()
                if not quote:
                    continue
                pos = plain.find(quote)
                if pos >= 0:
                    es = QTextEdit.ExtraSelection()
                    cur = QTextCursor(doc)
                    cur.setPosition(pos)
                    cur.setPosition(pos + len(quote), QTextCursor.MoveMode.KeepAnchor)
                    es.cursor = cur
                    fmt = QTextCharFormat()
                    fmt.setBackground(_highlight_qcolor(str(getattr(ann, "color_key", "sand")), is_dark))
                    es.format = fmt
                    extra_sels.append(es)
            self.single_browser.setExtraSelections(extra_sels)
        finally:
            self._restoring_view -= 1

    # ------------------------------------------------------------------ Page & Chapter Turning
    def _on_page_turn_delta(self, direction: int) -> None:
        if direction > 0:
            self.next_page()
        elif direction < 0:
            self.prev_page()

    def _on_page_turn_instant(self, direction: int) -> None:
        if direction > 0:
            self.next_page(animate=False)
        elif direction < 0:
            self.prev_page(animate=False)

    def _on_page_turn_at(self, direction: int, touch_y_ratio: float) -> None:
        self._suppress_next_spread_delta = True
        if direction > 0:
            self.next_page(touch_y_ratio=touch_y_ratio)
        elif direction < 0:
            self.prev_page(touch_y_ratio=touch_y_ratio)

    def _on_spread_page_turn_delta(self, direction: int) -> None:
        if self._suppress_next_spread_delta:
            self._suppress_next_spread_delta = False
            return
        self._on_page_turn_delta(direction)

    @staticmethod
    def _render_widget_offscreen(widget: QWidget) -> QPixmap:
        w = max(1, int(widget.width()))
        h = max(1, int(widget.height()))
        dpr = max(1.0, float(widget.devicePixelRatioF()))
        pm = QPixmap(max(1, int(round(w * dpr))), max(1, int(round(h * dpr))))
        pm.setDevicePixelRatio(dpr)
        pm.fill(Qt.transparent)
        widget.render(pm)
        return pm

    def _capture_stage_snapshot(self) -> tuple[QPixmap, QRectF, bool]:
        if self._effective_mode == "dual":
            if self.spread_canvas._book_rect.isEmpty():
                self.spread_canvas._compute_geometry()
            pm = self._render_widget_offscreen(self.spread_canvas)
            tl = self.spread_canvas.mapTo(self.stage_stack, QPoint(0, 0))
            br = QRectF(self.spread_canvas._book_rect).translated(float(tl.x()), float(tl.y()))
            if br.width() < 40.0 or br.height() < 40.0:
                br = QRectF(self.stage_stack.rect())
            return pm, br, True
        pm = self._render_widget_offscreen(self.single_container)
        card_tl = self.single_paper_card.mapTo(self.single_container, QPoint(0, 0))
        br = QRectF(
            float(card_tl.x()),
            float(card_tl.y()),
            float(self.single_paper_card.width()),
            float(self.single_paper_card.height()),
        )
        if br.width() < 40.0 or br.height() < 40.0:
            br = QRectF(self.single_container.rect())
        return pm, br, False

    def _is_chapter_sync_available(self, idx: int) -> bool:
        if idx < 0 or idx >= len(self._chapter_titles):
            return False
        if idx in self._loaded_chapters:
            return True
        if self._session is not None:
            if self._probe_session_cached_chapter(self._session, idx, self._chapter_title_at(idx)) is not None:
                return True
        if self._store is not None and self._book_id and hasattr(self._store, "get_chapter"):
            try:
                if self._chapter_has_body(self._store.get_chapter(self._book_id, idx)):
                    return True
            except _STORE_ERRORS as exc:
                _log.debug("chapter availability lookup %d skipped: %s", idx, exc)
        return False

    def _on_drag_curl_started(self, direction: int, touch_y_ratio: float) -> None:
        self._drag_curl_active = False
        self._drag_revert_state = None
        if (
            not self._has_open_book()
            or self._effective_mode != "dual"
            or self._page_turn_style == "none"
            or not self.isVisible()
            or self.stage_stack.width() < 120
        ):
            return
        if direction > 0:
            has_intra = (self.spread_canvas.left_page_index + 2) < self.spread_canvas.total_pages
            if not has_intra and not self._is_chapter_sync_available(self._current_chapter_idx + 1):
                return
        elif direction < 0:
            has_intra = (self.spread_canvas.left_page_index - 2) >= 0
            if not has_intra and not self._is_chapter_sync_available(self._current_chapter_idx - 1):
                return
        else:
            return

        self._interrupt_active_page_turn()
        old_ch = self._current_chapter_idx
        old_pg = self.spread_canvas.left_page_index
        old_off = self._anchor_char_offset
        before_pm, book_rect, is_dual = self._capture_stage_snapshot()

        turned = self.next_page(animate=False) if direction > 0 else self.prev_page(animate=False)
        if not turned:
            return
        if self._current_chapter_idx == old_ch and self.spread_canvas.left_page_index == old_pg:
            return
        if self._current_chapter_idx != old_ch and (
            self._current_chapter_idx not in self._loaded_chapters or self._chapter_worker is not None
        ):
            return

        after_pm, _, _ = self._capture_stage_snapshot()
        self._drag_revert_state = (old_ch, old_pg, old_off)
        self._drag_curl_active = True
        self._sync_page_curl_overlay_geometry()
        self.page_curl_overlay.raise_()

        active_paper = self._preview_paper_theme or self._paper_theme
        spec = _paper_spec(active_paper)
        self.page_curl_overlay.begin_drag(
            before_pm,
            after_pm,
            book_rect,
            direction=(1 if direction > 0 else -1),
            is_dual_spread=is_dual,
            touch_y_ratio=touch_y_ratio,
            paper_bg=spec["bg"],
            paper_border=spec["border"],
            is_dark_paper=_is_dark_paper(active_paper),
        )

    def _on_drag_curl_moved(self, progress: float, touch_y_ratio: float) -> None:
        if self._drag_curl_active:
            self.page_curl_overlay.update_drag(progress, touch_y_ratio)

    def _on_drag_curl_finished(self, commit: bool) -> None:
        if not self._drag_curl_active:
            return
        self._drag_curl_active = False
        revert_state = self._drag_revert_state
        self._drag_revert_state = None
        book_gen = self._book_generation

        def _revert_page() -> None:
            if revert_state is None or book_gen != self._book_generation or not self._has_open_book():
                return
            r_ch, r_pg, r_off = revert_state
            if r_ch != self._current_chapter_idx:
                self.go_to_chapter(r_ch, target_page=r_pg, char_offset=r_off)
            else:
                self._current_page_idx = self.spread_canvas.set_spread_page(r_pg)
                self._anchor_char_offset = r_off
                self._sync_bookmark_button_state()
                self._update_progress_ui()
                self._schedule_progress_save()

        self.page_curl_overlay.end_drag(bool(commit), on_revert=(None if commit else _revert_page))

    def _maybe_start_page_turn_overlay(
        self,
        *,
        before_pm: QPixmap | None,
        book_rect: QRectF,
        is_dual: bool,
        old_ch: int,
        old_pg: int,
        direction: int,
        touch_y_ratio: float,
        duration_ms: int = 280,
    ) -> None:
        if before_pm is None or not is_qt_valid(self):
            return
        ov = getattr(self, "page_curl_overlay", None)
        if not is_qt_valid(ov):
            return
        if self._current_chapter_idx == old_ch and self.current_page_index == old_pg:
            return
        if self._current_chapter_idx != old_ch:
            if (
                self._current_chapter_idx not in self._loaded_chapters
                or self._chapter_worker is not None
                or not self.loading_banner.isHidden()
            ):
                return
        after_pm, _, _ = self._capture_stage_snapshot()
        self._sync_page_curl_overlay_geometry()
        ov.raise_()
        active_paper = self._preview_paper_theme or self._paper_theme
        spec = _paper_spec(active_paper)
        ov.start_turn(
            before_pm,
            after_pm,
            book_rect,
            direction=(1 if direction >= 0 else -1),
            style=self._page_turn_style,
            is_dual_spread=is_dual,
            touch_y_ratio=touch_y_ratio,
            paper_bg=spec["bg"],
            paper_border=spec["border"],
            is_dark_paper=_is_dark_paper(active_paper),
            duration_ms=duration_ms,
        )

    def next_page(self, *, animate: bool = True, touch_y_ratio: float = 0.78) -> bool:
        """Advance forward by one spread (2 pages in dual mode, 1 page in single mode); advances chapter at end."""
        if not self._has_open_book():
            return False

        was_interrupted = self._interrupt_active_page_turn()
        can_animate = bool(
            animate
            and self._effective_mode in ("dual", "single")
            and self._page_turn_style != "none"
            and self.isVisible()
            and self.stage_stack.width() >= 120
        )
        old_ch = self._current_chapter_idx
        old_pg = self.current_page_index
        before_pm: QPixmap | None = None
        book_rect = QRectF()
        is_dual = self._effective_mode == "dual"
        if can_animate:
            before_pm, book_rect, is_dual = self._capture_stage_snapshot()

        turned = False
        if self._effective_mode == "dual":
            nxt = self.spread_canvas.left_page_index + 2
            if nxt < self.spread_canvas.total_pages:
                self._current_page_idx = self.spread_canvas.set_spread_page(nxt)
                self._anchor_char_offset = self.spread_canvas.offset_for_page(self._current_page_idx)
                self._sync_bookmark_button_state()
                self._update_progress_ui()
                self._schedule_progress_save()
                turned = True
            else:
                turned = self.next_chapter()
        elif self._effective_mode == "single":
            if self._current_page_idx + 1 < len(self._single_pages):
                self._current_page_idx += 1
                if self._current_page_idx < len(self._single_page_offsets):
                    self._anchor_char_offset = self._single_page_offsets[self._current_page_idx]
                ch = self._loaded_chapters.get(self._current_chapter_idx)
                if ch is not None:
                    self._render_single_or_scroll_browser(
                        str(getattr(ch, "title", "") or ""),
                        _extract_paragraphs(ch),
                        self._chapter_annotations(self._current_chapter_idx),
                    )
                self._sync_bookmark_button_state()
                self._update_progress_ui()
                self._schedule_progress_save()
                turned = True
            else:
                turned = self.next_chapter()
        else:
            sb = self.single_browser.verticalScrollBar()
            if sb.value() < sb.maximum():
                sb.setValue(min(sb.maximum(), sb.value() + max(120, self.single_browser.height() - 60)))
                return True
            return self.next_chapter()

        if turned and can_animate:
            self._maybe_start_page_turn_overlay(
                before_pm=before_pm,
                book_rect=book_rect,
                is_dual=is_dual,
                old_ch=old_ch,
                old_pg=old_pg,
                direction=1,
                touch_y_ratio=touch_y_ratio,
                duration_ms=(150 if was_interrupted else 280),
            )
        return turned

    def prev_page(self, *, animate: bool = True, touch_y_ratio: float = 0.78) -> bool:
        """Step backward by one spread/page; jumps to the final spread/page of previous chapter at start."""
        if not self._has_open_book():
            return False

        was_interrupted = self._interrupt_active_page_turn()
        can_animate = bool(
            animate
            and self._effective_mode in ("dual", "single")
            and self._page_turn_style != "none"
            and self.isVisible()
            and self.stage_stack.width() >= 120
        )
        old_ch = self._current_chapter_idx
        old_pg = self.current_page_index
        before_pm: QPixmap | None = None
        book_rect = QRectF()
        is_dual = self._effective_mode == "dual"
        if can_animate:
            before_pm, book_rect, is_dual = self._capture_stage_snapshot()

        turned = False
        if self._effective_mode == "dual":
            prv = self.spread_canvas.left_page_index - 2
            if prv >= 0:
                self._current_page_idx = self.spread_canvas.set_spread_page(prv)
                self._anchor_char_offset = self.spread_canvas.offset_for_page(self._current_page_idx)
                self._sync_bookmark_button_state()
                self._update_progress_ui()
                self._schedule_progress_save()
                turned = True
            elif self._current_chapter_idx > 0:
                self.go_to_chapter(self._current_chapter_idx - 1, start_at_end=True)
                turned = True
        elif self._effective_mode == "single":
            if self._current_page_idx > 0:
                self._current_page_idx -= 1
                if self._current_page_idx < len(self._single_page_offsets):
                    self._anchor_char_offset = self._single_page_offsets[self._current_page_idx]
                ch = self._loaded_chapters.get(self._current_chapter_idx)
                if ch is not None:
                    self._render_single_or_scroll_browser(
                        str(getattr(ch, "title", "") or ""),
                        _extract_paragraphs(ch),
                        self._chapter_annotations(self._current_chapter_idx),
                    )
                self._sync_bookmark_button_state()
                self._update_progress_ui()
                self._schedule_progress_save()
                turned = True
            elif self._current_chapter_idx > 0:
                self.go_to_chapter(self._current_chapter_idx - 1, start_at_end=True)
                turned = True
        else:
            sb = self.single_browser.verticalScrollBar()
            if sb.value() > 0:
                sb.setValue(max(0, sb.value() - max(120, self.single_browser.height() - 60)))
                return True
            if self._current_chapter_idx > 0:
                self._scroll_ratio = 0.0
                self._anchor_char_offset = 0
                self.go_to_chapter(self._current_chapter_idx - 1, start_at_end=False)
                return True
            return False

        if turned and can_animate:
            self._maybe_start_page_turn_overlay(
                before_pm=before_pm,
                book_rect=book_rect,
                is_dual=is_dual,
                old_ch=old_ch,
                old_pg=old_pg,
                direction=-1,
                touch_y_ratio=touch_y_ratio,
                duration_ms=(150 if was_interrupted else 280),
            )
        return turned

    def next_chapter(self) -> bool:
        if self._current_chapter_idx + 1 < len(self._chapter_titles):
            self._scroll_ratio = 0.0
            self._anchor_char_offset = 0
            self.go_to_chapter(self._current_chapter_idx + 1, target_page=0)
            return True
        return False

    def prev_chapter(self) -> bool:
        if self._current_chapter_idx > 0:
            self._scroll_ratio = 0.0
            self._anchor_char_offset = 0
            self.go_to_chapter(self._current_chapter_idx - 1, target_page=0)
            return True
        return False

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        key = event.key()
        mods = event.modifiers()
        if mods & Qt.ControlModifier:
            if key in (Qt.Key_Plus, Qt.Key_Equal):
                self.set_font_size(self._font_px + 1)
                event.accept()
                return
            if key == Qt.Key_Minus:
                self.set_font_size(self._font_px - 1)
                event.accept()
                return
            if key == Qt.Key_0:
                self.set_font_size(17)
                event.accept()
                return
        if key in (Qt.Key_Right, Qt.Key_PageDown) or (
            key == Qt.Key_Space and not (mods & Qt.ShiftModifier)
        ):
            self.next_page(animate=not event.isAutoRepeat())
            event.accept()
            return
        if key in (Qt.Key_Left, Qt.Key_PageUp) or (
            key == Qt.Key_Space and (mods & Qt.ShiftModifier)
        ):
            self.prev_page(animate=not event.isAutoRepeat())
            event.accept()
            return
        super().keyPressEvent(event)

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802
        if self._has_open_book() and self._effective_mode in ("dual", "single"):
            delta = event.angleDelta().y() or event.angleDelta().x()
            if delta < 0:
                self.next_page()
                event.accept()
                return
            if delta > 0:
                self.prev_page()
                event.accept()
                return
        super().wheelEvent(event)

    # ------------------------------------------------------------------ Modes, Responsive Fallback & Styling
    def _on_mode_segment_changed(self, mode: str) -> None:
        if self._syncing_ui:
            return
        self.set_reading_mode(mode)

    def set_reading_mode(self, mode: str) -> None:
        if mode not in ("dual", "single", "scroll"):
            return
        self._interrupt_active_page_turn()
        anchor = self._current_char_offset() if self._has_open_book() else 0
        self._preferred_mode = mode
        self._sync_responsive_mode()
        ch = self._loaded_chapters.get(self._current_chapter_idx)
        if ch is not None and self._has_open_book():
            self._render_active_chapter(ch, char_offset=anchor)
        self._schedule_progress_save()

    def _sync_responsive_mode(self) -> None:
        # Auto-fallback from "dual" to "single" when available stage width < 860px
        w = self.width()
        drawer_w = self.drawer_panel.width() if (hasattr(self, "drawer_panel") and self.drawer_panel.isVisible()) else 0
        avail_w = max(0, w - drawer_w) if w > 0 else 0
        # Only force narrow fallback when widget actually has a laid-out width > 0 and < 860
        narrow = 0 < avail_w < DUAL_FALLBACK_WIDTH
        if self._preferred_mode == "dual" and narrow:
            eff = "single"
        else:
            eff = self._preferred_mode
        self._effective_mode = eff
        self._syncing_ui = True
        self.mode_segment.set_current(eff, emit=False)
        self._syncing_ui = False
        if not self._has_open_book():
            self.stage_stack.setCurrentWidget(self.empty_state)
            return
        self._restoring_view += 1
        try:
            self.stage_stack.setCurrentIndex(0 if eff == "dual" else 1)
            self.single_browser.set_paginated_single(eff == "single")
        finally:
            self._restoring_view -= 1

    def _on_resize_reflow_timeout(self) -> None:
        if not is_qt_valid(self) or not self._has_open_book():
            self._resize_reflow_anchor = None
            return
        anchor = (
            self._resize_reflow_anchor
            if self._resize_reflow_anchor is not None
            else self._current_char_offset()
        )
        self._resize_reflow_anchor = None
        self._sync_responsive_mode()
        ch = self._loaded_chapters.get(self._current_chapter_idx)
        if ch is not None:
            self._render_active_chapter(ch, char_offset=anchor, from_resize=True)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if event is not None and event.size() == event.oldSize():
            return
        self._interrupt_active_page_turn()
        self._sync_page_curl_overlay_geometry()
        self._sync_drawer_width()
        self._sync_toolbar_overflow()
        if not self._has_open_book():
            return
        if self._resize_reflow_anchor is None:
            self._resize_reflow_anchor = self._current_char_offset()
        self._sync_responsive_mode()
        self._resize_reflow_timer.start(self._resize_reflow_ms)

    def set_paper_follow_theme(self, follow: bool = True) -> None:
        """Toggle whether the reading body paper tracks the active theme or stays locked."""
        if not follow:
            self._paper_locked = True
            return
        self._paper_locked = False
        if self._store is not None and hasattr(self._store, "set_pref"):
            try:
                self._store.set_pref("paper_theme", "")
            except _STORE_ERRORS as exc:
                _log.debug("clear paper_theme pref skipped: %s", exc)
        followed = _default_paper_for_studio_theme(studio_theme.name)
        self.set_paper_theme(followed, lock=False)

    def _on_eyecare_preset_clicked(self) -> None:
        if self._paper_theme == "eye_green" and self._paper_locked:
            self.set_paper_follow_theme(True)
        else:
            self.set_paper_theme("eye_green", lock=True)

    def _apply_live_paper_preview(self, target_key: str) -> None:
        self._interrupt_active_page_turn()
        spec = _paper_spec(target_key)
        self._apply_paper_chrome(target_key)
        self.spread_canvas.set_preview_theme(target_key if target_key != self._paper_theme else None)
        sb = self.single_browser.verticalScrollBar()
        saved_scroll = sb.value()
        self._restoring_view += 1
        try:
            _recolor_document_foreground(self.single_browser.document(), spec["fg"], spec["muted"])
            sb.setValue(saved_scroll)
        finally:
            self._restoring_view -= 1

    def preview_paper_theme(self, theme_key: str) -> None:
        """Instantly preview a paper/eye-care preset without blocking text flow, reflowing, or persisting."""
        resolved = _normalize_paper_key(theme_key)
        if not resolved or resolved == self._preview_paper_theme:
            return
        self._preview_paper_theme = resolved
        self._apply_live_paper_preview(resolved)
        self.paper_preview_changed.emit(resolved)

    def clear_paper_preview(self) -> None:
        """Exit paper/eye-care instant preview and restore the committed paper theme without reflow."""
        if self._preview_paper_theme is None:
            return
        self._preview_paper_theme = None
        self._apply_live_paper_preview(self._paper_theme)
        self.paper_preview_changed.emit("")

    def set_paper_theme(self, theme_key: str, *, lock: bool = True) -> None:
        raw = str(theme_key or "").strip().lower()
        if raw in ("", "auto", "follow", "system"):
            self.set_paper_follow_theme(True)
            return
        resolved = _normalize_paper_key(raw)
        if not resolved:
            return
        self._interrupt_active_page_turn()
        anchor = self._current_char_offset() if self._has_open_book() else 0
        self._preview_paper_theme = None
        self._paper_theme = resolved
        self._paper_locked = bool(lock)
        for k, sw in self.theme_swatches.items():
            sw.setChecked(k == resolved)
            sw.update()
        self.btn_eyecare_preset.setChecked(resolved == "eye_green")
        self.btn_eyecare_preset.update()
        self._apply_paper_chrome()
        if self._paper_locked and self._store is not None and hasattr(self._store, "set_pref"):
            try:
                self._store.set_pref("paper_theme", resolved)
            except _STORE_ERRORS as exc:
                _log.debug("save paper_theme pref skipped: %s", exc)
        anns = self._chapter_annotations(self._current_chapter_idx)
        if self._effective_mode == "dual" or not self._has_open_book():
            self.spread_canvas.update_style(
                theme_key=self._paper_theme,
                font_family=self._font_family,
                font_px=self._font_px,
                annotations=anns,
            )
            if anchor > 0 and self._has_open_book():
                self.spread_canvas.set_spread_page(self.spread_canvas.page_for_offset(anchor))
                self._anchor_char_offset = anchor
        else:
            self.spread_canvas._theme_key = self._paper_theme
            self.spread_canvas._preview_theme_key = None
            ch = self._loaded_chapters.get(self._current_chapter_idx)
            if ch is not None:
                self._render_single_or_scroll_browser(
                    str(getattr(ch, "title", "") or ""),
                    _extract_paragraphs(ch),
                    anns,
                )

    def _apply_paper_chrome(self, theme_key: str | None = None) -> None:
        spec = _paper_spec(theme_key or self._paper_theme)
        stage_bg = studio_theme.token("bg")
        self.single_container.setStyleSheet(f"QFrame#ebookSingleStage {{ background: {stage_bg}; }}")
        self.single_paper_card.setStyleSheet(
            f"QFrame#ebookSinglePaperCard {{ background: {spec['bg']}; "
            f"border: 1px solid {spec['border']}; border-radius: 10px; }}"
        )
        self.single_header_lbl.setStyleSheet(f"color: {spec['muted']}; font-size: 12px;")
        self.single_footer_lbl.setStyleSheet(f"color: {spec['muted']};")
        self.single_browser.setStyleSheet(
            f"QTextBrowser {{ background: {spec['bg']}; color: {spec['fg']}; border: none; }}"
        )
        self.spread_canvas.update()

    def _sync_font_control_bounds(self) -> None:
        if hasattr(self, "btn_font_dec"):
            self.btn_font_dec.setEnabled(self._font_px > 12)
        if hasattr(self, "btn_font_inc"):
            self.btn_font_inc.setEnabled(self._font_px < 30)

    def set_font_size(self, size_px: int) -> None:
        clamped = max(12, min(30, int(size_px)))
        pending_resize = self._resize_reflow_timer.isActive()
        if pending_resize:
            self._resize_reflow_timer.stop()
        if clamped == self._font_px:
            self._sync_font_control_bounds()
            if pending_resize:
                self._on_resize_reflow_timeout()
            return
        self._interrupt_active_page_turn()
        anchor = self._current_char_offset() if self._has_open_book() else 0
        self._font_px = clamped
        self.font_size_lbl.setText(f"{self._font_px}px")
        self._sync_font_control_bounds()
        if self._store is not None and hasattr(self._store, "set_pref"):
            try:
                self._store.set_pref("reader_font_px", str(self._font_px))
            except _STORE_ERRORS as exc:
                _log.debug("save reader_font_px pref skipped: %s", exc)
        ch = self._loaded_chapters.get(self._current_chapter_idx)
        if ch is not None and self._has_open_book():
            self._render_active_chapter(ch, char_offset=anchor)
        else:
            self.spread_canvas.update_style(
                theme_key=self._paper_theme,
                font_family=self._font_family,
                font_px=self._font_px,
            )

    def _on_font_combo_changed(self, idx: int) -> None:
        if self._syncing_ui or idx < 0 or idx >= len(FONT_CHOICES):
            return
        anchor = self._current_char_offset() if self._has_open_book() else 0
        lbl, fam = FONT_CHOICES[idx]
        self._font_label = lbl
        self._font_family = fam
        if self._store is not None and hasattr(self._store, "set_pref"):
            try:
                self._store.set_pref("reader_font_label", lbl)
            except _STORE_ERRORS as exc:
                _log.debug("save reader_font_label pref skipped: %s", exc)
        ch = self._loaded_chapters.get(self._current_chapter_idx)
        if ch is not None and self._has_open_book():
            self._render_active_chapter(ch, char_offset=anchor)

    # ------------------------------------------------------------------ Highlights, Annotations & Bookmarks
    def _select_highlight_color(self, color_key: str) -> None:
        if color_key not in HIGHLIGHT_PALETTE:
            return
        self._active_highlight_color = color_key
        for k, dot in self.color_dots.items():
            dot.setChecked(k == color_key)
            dot.update()

    def _on_dual_selection_changed(self, quote: str, start: int, end: int) -> None:
        if not quote.strip():
            self._hide_selection_bar()
            return
        self._show_selection_bar(quote.strip(), start, end)

    def _on_browser_selection_changed(self) -> None:
        cur = self.single_browser.textCursor()
        if not cur.hasSelection():
            return
        quote = cur.selectedText().replace("\u2029", "\n").strip()
        if not quote:
            return
        start = min(cur.selectionStart(), cur.selectionEnd())
        end = max(cur.selectionStart(), cur.selectionEnd())
        if self._effective_mode == "single" and self._current_page_idx < len(self._single_page_offsets):
            base_off = self._single_page_offsets[self._current_page_idx]
            start += base_off
            end += base_off
        self._show_selection_bar(quote, start, end)

    def _show_selection_bar(self, quote: str, start: int, end: int) -> None:
        self._pending_quote = quote
        self._pending_start = max(0, int(start))
        self._pending_end = max(self._pending_start + len(quote), int(end))
        preview = quote.replace("\n", " ")
        if len(preview) > 22:
            preview = preview[:22] + "…"
        self.sel_preview_lbl.setText(f"「{preview}」")
        self.note_edit.clear()
        self.note_edit.hide()
        self.selection_bar.show()

    def _hide_selection_bar(self) -> None:
        self._pending_quote = ""
        self.note_edit.hide()
        self.selection_bar.hide()
        self.spread_canvas.clear_selection()

    def _on_add_highlight_clicked(self) -> None:
        self.add_highlight(self._active_highlight_color, note_text="")

    def _on_write_note_clicked(self) -> None:
        if self.note_edit.isHidden():
            self.note_edit.show()
            self.note_edit.setFocus()
            return
        self._on_commit_note()

    def _on_commit_note(self) -> None:
        note = self.note_edit.text().strip()
        self.add_highlight(self._active_highlight_color, note_text=note)

    def add_highlight(
        self,
        color_key: str | None = None,
        note_text: str = "",
        *,
        quote_text: str | None = None,
        start_offset: int | None = None,
        end_offset: int | None = None,
    ):
        """Create and persist a low-saturation highlight/annotation via ``EbookStore.add_annotation``."""
        chosen_color = color_key if color_key in HIGHLIGHT_PALETTE else self._active_highlight_color
        quote = (quote_text if quote_text is not None else self._pending_quote).strip()
        if not quote:
            return None
        s_off = self._pending_start if start_offset is None else int(start_offset)
        e_off = self._pending_end if end_offset is None else int(end_offset)
        if e_off <= s_off:
            e_off = s_off + len(quote)
        now = time.time()
        ch_title = (
            self._chapter_titles[self._current_chapter_idx]
            if self._current_chapter_idx < len(self._chapter_titles)
            else ""
        )
        item = _make_annotation_item(
            annotation_id=f"ann_{uuid.uuid4().hex[:16]}",
            book_id=self._book_id or "temp_book",
            chapter_index=self._current_chapter_idx,
            chapter_title=ch_title,
            page_index=self.current_page_index,
            start_offset=s_off,
            end_offset=e_off,
            quote_text=quote,
            note_text=str(note_text or "").strip(),
            color_key=chosen_color,
            created_at=now,
            updated_at=now,
        )
        if self._store is not None and self._book_id and hasattr(self._store, "add_annotation"):
            try:
                self._store.add_annotation(item)
            except _STORE_ERRORS as exc:
                _log.debug("persist annotation skipped: %s", exc)
        self._invalidate_annotation_cache()
        anchor = self._current_char_offset()
        self._hide_selection_bar()
        self._refresh_annotations_list()
        ch = self._loaded_chapters.get(self._current_chapter_idx)
        if ch is not None:
            self._render_active_chapter(ch, char_offset=anchor)
        self.annotation_added.emit(item)
        return item

    def _on_copy_selected_text(self) -> None:
        if self._pending_quote:
            cb = QApplication.clipboard()
            if cb is not None:
                cb.setText(self._pending_quote)
        self._hide_selection_bar()

    def _collect_protected_source_paths(self) -> list[Path]:
        candidates: list[Path] = []
        seen: set[str] = set()

        def _add_raw(raw: object) -> None:
            val = str(raw or "").strip()
            if not val or val.lower().startswith(("http://", "https://")):
                return
            p = Path(val)
            key = _canonical_norm_path(p)
            if key not in seen:
                seen.add(key)
                candidates.append(p)

        for obj in (
            self._doc,
            getattr(self._doc, "metadata", None),
            self._session,
            getattr(self._session, "metadata", None),
        ):
            if obj is None:
                continue
            for attr in ("file_path", "source_path", "local_path"):
                _add_raw(getattr(obj, attr, ""))

        if self._store is not None:
            if self._book_id and hasattr(self._store, "get_book"):
                try:
                    row = self._store.get_book(self._book_id)
                    if isinstance(row, dict):
                        for k in ("file_path", "source_path", "local_path"):
                            _add_raw(row.get(k))
                except _STORE_ERRORS as exc:
                    _log.debug("protected path get_book skipped: %s", exc)
            if hasattr(self._store, "list_books"):
                try:
                    for row in self._store.list_books() or ():
                        if isinstance(row, dict):
                            _add_raw(row.get("file_path"))
                except _STORE_ERRORS as exc:
                    _log.debug("protected path list_books skipped: %s", exc)

        return candidates

    def _report_export_error(self, message: str) -> None:
        clean = str(message or "笔记导出失败").strip()
        self._last_export_error = clean
        self._banner_level = "error"
        self._apply_loading_banner_style()
        self.loading_lbl.setText(clean)
        self._set_banner_actions_visible(retry=False, switch=False)
        self.loading_banner.show()
        self.export_error.emit(clean)

    def _clear_export_error_banner(self) -> None:
        self._last_export_error = ""
        if self._banner_level == "error":
            self._banner_level = "info"
            self._apply_loading_banner_style()
            self._set_banner_actions_visible(retry=False, switch=False)
            self.loading_banner.hide()

    @staticmethod
    def _format_export_os_error(exc: OSError) -> str:
        if exc.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", -1)):
            return "笔记导出失败：磁盘空间不足，原文件未受影响"
        if exc.errno in (errno.EACCES, errno.EPERM, getattr(errno, "EROFS", -1)):
            detail = str(exc.strerror or exc).strip()
            if "原文件" in detail:
                return f"笔记导出已阻止：{detail}"
            return "笔记导出失败：目标位置无写入权限，原文件未受影响"
        detail = str(exc.strerror or exc).strip()[:56]
        return f"笔记导出失败（{detail}），原文件未受影响"

    def export_notes(self, out_path: Path | str | None = None, *, fmt: str = "md") -> Path | None:
        """Export current book highlights & reading notes atomically to Markdown / TXT / PDF."""
        self._last_export_error = ""
        anns = []
        if self._store is not None and self._book_id and hasattr(self._store, "list_annotations"):
            try:
                anns = list(self._store.list_annotations(self._book_id) or [])
            except _STORE_ERRORS as exc:
                _log.debug("export list_annotations skipped: %s", exc)
                anns = []
        target: Path
        if out_path is not None:
            target = Path(out_path)
        else:
            default_dir = _settings.default_download_dir() / "Ebooks"
            default_dir.mkdir(parents=True, exist_ok=True)
            safe_name = re.sub(r'[<>:"/\\|?*]+', "_", self._book_title).strip() or "读书笔记"
            chosen, _ = QFileDialog.getSaveFileName(
                self,
                "导出读书笔记",
                str(default_dir / f"{safe_name}-笔记.md"),
                "Markdown (*.md);;纯文本 (*.txt);;PDF (*.pdf)",
            )
            if not chosen:
                return None
            target = Path(chosen)
            ext = target.suffix.lstrip(".").lower()
            if ext in ("md", "txt", "pdf"):
                fmt = ext

        protected_paths = self._collect_protected_source_paths()
        conflict = _matches_protected_source(target, protected_paths)
        if conflict is not None:
            self._report_export_error(
                f"笔记导出已阻止：目标与原文件「{conflict.name}」相同，未覆盖原文件"
            )
            return None

        try:
            from ...core.ebook_ast import BookMetadata
            from ...core.ebook_exporter import export_annotations

            meta = getattr(self._doc, "metadata", None) or getattr(self._session, "metadata", None)
            if meta is None:
                meta = BookMetadata(title=self._book_title, book_id=self._book_id)
            saved = export_annotations(
                meta,
                anns,
                target,
                fmt=fmt,
                protected_paths=protected_paths,
            )
            self._clear_export_error_banner()
            return saved
        except OSError as exc:
            self._report_export_error(self._format_export_os_error(exc))
            return None
        except (ImportError, RuntimeError, ValueError, TypeError, AttributeError, LookupError) as primary_exc:
            norm_fmt = str(fmt or "md").strip().lower().lstrip(".") or "md"
            if norm_fmt not in ("md", "markdown", "txt"):
                self._report_export_error(f"笔记导出失败：{str(primary_exc)[:56]}")
                return None
            lines = [f"# {self._book_title} · 读书笔记", ""]
            for a in anns:
                ch_t = getattr(a, "chapter_title", "") or f"第 {int(getattr(a, 'chapter_index', 0)) + 1} 章"
                lines.append(f"## {ch_t}")
                lines.append(f"> {getattr(a, 'quote_text', '')}")
                nt = str(getattr(a, "note_text", "") or "").strip()
                if nt:
                    lines.append(f"\n批注：{nt}")
                lines.append("")
            fallback_text = "\n".join(lines).rstrip() + "\n"
            try:
                saved = _atomic_write_text_safe(
                    target,
                    fallback_text,
                    protected_paths=protected_paths,
                )
                self._clear_export_error_banner()
                return saved
            except OSError as exc:
                self._report_export_error(self._format_export_os_error(exc))
                return None
            except (ValueError, TypeError, RuntimeError) as exc:
                self._report_export_error(f"笔记导出失败：{str(exc)[:56]}")
                return None

    def _chapter_full_plain_text(self, chapter_idx: int) -> str:
        ch_title = (
            self._chapter_titles[chapter_idx].strip()
            if 0 <= chapter_idx < len(self._chapter_titles)
            else ""
        )
        ch_obj = self._loaded_chapters.get(chapter_idx)
        paras = _extract_paragraphs(ch_obj)
        body = "\n".join(paras)
        if ch_title and body:
            return f"{ch_title}\n{body}"
        return ch_title or body

    def _find_matching_bookmark_id(
        self, cur_ch: int, cur_pg: int, cur_off: int, *, use_cache: bool = True
    ) -> str:
        rows = self._all_book_bookmarks(force_refresh=not use_cache)
        for row in rows:
            r_ch = int(row.get("chapter_index", -1))
            if r_ch != cur_ch:
                continue
            r_pg = int(row.get("page_index", -1))
            r_off = int(row.get("char_offset", 0) or 0)
            bm_id = str(row.get("bookmark_id") or row.get("id") or "")
            if not bm_id:
                continue
            if self._effective_mode == "scroll":
                if abs(r_off - cur_off) <= 36:
                    return bm_id
            elif self._effective_mode == "single":
                idx = max(0, min(cur_pg, len(self._single_page_spans) - 1))
                s_off, e_off = self._single_page_spans[idx]
                if r_off > 0:
                    if s_off <= r_off < max(s_off + 1, e_off):
                        return bm_id
                elif r_pg == cur_pg:
                    return bm_id
            else:
                left_pg = self.spread_canvas.left_page_index
                bm_pg = self.spread_canvas.page_for_offset(r_off) if r_off > 0 else r_pg
                if bm_pg in (left_pg, left_pg + 1):
                    return bm_id
        return ""

    def toggle_bookmark(self) -> bool:
        """Toggle a bookmark at the current reading anchor ``(chapter_index, char_offset, page_index)``."""
        if self._store is None or not self._book_id or not self._has_open_book():
            self.btn_bookmark.setChecked(False)
            return False
        cur_ch = self._current_chapter_idx
        cur_off = self._current_char_offset()
        if self._effective_mode == "dual":
            cur_pg = self.spread_canvas.page_for_offset(cur_off)
        elif self._effective_mode == "single":
            cur_pg = self._current_page_idx
        else:
            cur_pg = self._single_page_for_offset(cur_off)

        existing_id = self._find_matching_bookmark_id(cur_ch, cur_pg, cur_off)
        try:
            if existing_id and hasattr(self._store, "delete_bookmark"):
                self._store.delete_bookmark(existing_id)
                added = False
            else:
                ch_title = self._chapter_titles[cur_ch] if cur_ch < len(self._chapter_titles) else f"第 {cur_ch + 1} 章"
                full_plain = self._chapter_full_plain_text(cur_ch)
                if full_plain and 0 <= cur_off < len(full_plain):
                    excerpt = full_plain[cur_off : cur_off + 48].replace("\n", " ").strip()
                else:
                    excerpt = ch_title
                if self._effective_mode == "scroll":
                    pct_mark = int(round(self._scroll_ratio * 100.0))
                    bm_title = f"{ch_title} · {pct_mark}%"
                else:
                    bm_title = f"{ch_title} · 第 {cur_pg + 1} 页"
                self._store.add_bookmark(
                    self._book_id,
                    chapter_index=cur_ch,
                    page_index=cur_pg,
                    char_offset=cur_off,
                    title=bm_title,
                    excerpt=excerpt or ch_title,
                )
                added = True
        except _STORE_ERRORS as exc:
            _log.debug("toggle_bookmark store update skipped: %s", exc)
            added = False

        self._invalidate_bookmark_cache()
        if self._effective_mode == "dual":
            self.spread_canvas.set_bookmarked_pages(self._chapter_bookmarked_pages(cur_ch, use_cache=False))
        self._sync_bookmark_button_state(use_cache=True)
        self._refresh_bookmarks_list()
        return added

    def _sync_bookmark_button_state(self, *, use_cache: bool = True) -> None:
        if not self._has_open_book():
            self.btn_bookmark.setChecked(False)
            return
        cur_ch = self._current_chapter_idx
        cur_off = self._current_char_offset()
        cur_pg = self.current_page_index
        active = bool(self._find_matching_bookmark_id(cur_ch, cur_pg, cur_off, use_cache=use_cache))
        self.btn_bookmark.setChecked(active)

    # ------------------------------------------------------------------ Drawer Lists & Full-Text Search
    def _on_drawer_toggled(self, visible: bool) -> None:
        self._interrupt_active_page_turn()
        anchor = self._current_char_offset() if self._has_open_book() else 0
        self.drawer_panel.setVisible(bool(visible))
        self._sync_drawer_width()
        if visible:
            self._refresh_bookmarks_list()
            self._refresh_annotations_list()
        if self._has_open_book():
            self._sync_responsive_mode()
            ch = self._loaded_chapters.get(self._current_chapter_idx)
            if ch is not None:
                self._render_active_chapter(ch, char_offset=anchor)

    def _on_drawer_tab_changed(self, key: str) -> None:
        mapping = {"toc": 0, "bookmarks": 1, "annotations": 2, "search": 3}
        self.drawer_stack.setCurrentIndex(mapping.get(key, 0))
        if key == "search":
            self.search_edit.setFocus()

    def _populate_toc_widget(self) -> None:
        self.toc_list.clear()
        cached_set: set[int] = set(self._loaded_chapters.keys()) | set(self._session_prefetched_indices)
        if self._store is not None and self._book_id and hasattr(self._store, "cached_chapter_indices"):
            try:
                cached_set |= set(self._store.cached_chapter_indices(self._book_id) or set())
            except _STORE_ERRORS as exc:
                _log.debug("toc cached_chapter_indices skipped: %s", exc)
        is_online = self._session is not None and self._doc is None
        for idx, title in enumerate(self._chapter_titles):
            prefix = f"{idx + 1}. " if not title.startswith("第") else ""
            suffix = "  [已缓存]" if (is_online and idx in cached_set) else ""
            item = QListWidgetItem(f"{prefix}{title}{suffix}")
            item.setData(Qt.UserRole, idx)
            self.toc_list.addItem(item)
        self._sync_toc_selection()

    def _sync_toc_selection(self) -> None:
        if 0 <= self._current_chapter_idx < self.toc_list.count():
            self.toc_list.setCurrentRow(self._current_chapter_idx)

    def _on_toc_item_activated(self, item: QListWidgetItem) -> None:
        idx = item.data(Qt.UserRole)
        if isinstance(idx, int):
            self._scroll_ratio = 0.0
            self._anchor_char_offset = 0
            self.go_to_chapter(idx, target_page=0)

    def _refresh_bookmarks_list(self) -> None:
        self.bookmark_list.clear()
        if self._store is None or not self._book_id or not hasattr(self._store, "list_bookmarks"):
            self._cached_book_bookmarks = []
            return
        rows = self._all_book_bookmarks(force_refresh=True)
        for row in rows:
            bm_id = str(row.get("bookmark_id") or row.get("id") or "")
            ch_idx = int(row.get("chapter_index", 0) or 0)
            pg_idx = int(row.get("page_index", 0) or 0)
            char_off = int(row.get("char_offset", 0) or 0)
            title = str(row.get("title") or f"第 {ch_idx + 1} 章 · 第 {pg_idx + 1} 页")
            excerpt = str(row.get("excerpt") or "").strip()
            label = f"{title}\n{excerpt}" if excerpt else title
            item = QListWidgetItem(label)
            item.setData(Qt.UserRole, (bm_id, ch_idx, pg_idx, char_off))
            self.bookmark_list.addItem(item)

    def _on_bookmark_item_clicked(self, item: QListWidgetItem) -> None:
        data = item.data(Qt.UserRole)
        if isinstance(data, tuple) and len(data) >= 4:
            _bm_id, ch_idx, pg_idx, char_off = data[:4]
            self.go_to_chapter(int(ch_idx), target_page=int(pg_idx), char_offset=int(char_off))
        elif isinstance(data, tuple) and len(data) == 3:
            _bm_id, ch_idx, pg_idx = data
            self.go_to_chapter(int(ch_idx), target_page=int(pg_idx))

    def _delete_selected_bookmark(self) -> None:
        item = self.bookmark_list.currentItem()
        if item is None or self._store is None:
            return
        data = item.data(Qt.UserRole)
        if isinstance(data, tuple) and data[0] and hasattr(self._store, "delete_bookmark"):
            try:
                self._store.delete_bookmark(str(data[0]))
            except _STORE_ERRORS as exc:
                _log.debug("delete_bookmark skipped: %s", exc)
            self._invalidate_bookmark_cache()
            self._refresh_bookmarks_list()
            if self._effective_mode == "dual":
                self.spread_canvas.set_bookmarked_pages(
                    self._chapter_bookmarked_pages(self._current_chapter_idx, use_cache=True)
                )
            self._sync_bookmark_button_state(use_cache=True)

    def _refresh_annotations_list(self) -> None:
        self.annotation_list.clear()
        if self._store is None or not self._book_id or not hasattr(self._store, "list_annotations"):
            self._cached_book_annotations = []
            return
        items = self._all_book_annotations(force_refresh=True)
        for ann in items:
            ann_id = str(getattr(ann, "annotation_id", "") or "")
            ch_idx = int(getattr(ann, "chapter_index", 0) or 0)
            s_off = int(getattr(ann, "start_offset", 0) or 0)
            ckey = str(getattr(ann, "color_key", "sand") or "sand")
            cname = HIGHLIGHT_PALETTE.get(ckey, HIGHLIGHT_PALETTE["sand"])[1]
            ch_t = str(getattr(ann, "chapter_title", "") or f"第 {ch_idx + 1} 章")
            quote = str(getattr(ann, "quote_text", "") or "").replace("\n", " ")[:46]
            note = str(getattr(ann, "note_text", "") or "").strip()
            txt = f"[{cname}] {ch_t}\n「{quote}」" + (f"\n批注：{note}" if note else "")
            lw_item = QListWidgetItem(txt)
            lw_item.setData(Qt.UserRole, (ann_id, ch_idx, s_off))
            self.annotation_list.addItem(lw_item)

    def _on_annotation_item_clicked(self, item: QListWidgetItem) -> None:
        data = item.data(Qt.UserRole)
        if isinstance(data, tuple) and len(data) == 3:
            _ann_id, ch_idx, s_off = data
            self.go_to_chapter(int(ch_idx), char_offset=int(s_off))

    def _delete_selected_annotation(self) -> None:
        item = self.annotation_list.currentItem()
        if item is None or self._store is None:
            return
        data = item.data(Qt.UserRole)
        if isinstance(data, tuple) and data[0] and hasattr(self._store, "delete_annotation"):
            anchor = self._current_char_offset()
            try:
                self._store.delete_annotation(str(data[0]))
            except _STORE_ERRORS as exc:
                _log.debug("delete_annotation skipped: %s", exc)
            self._invalidate_annotation_cache()
            self._refresh_annotations_list()
            ch = self._loaded_chapters.get(self._current_chapter_idx)
            if ch is not None:
                self._render_active_chapter(ch, char_offset=anchor)

    def _run_fulltext_search(self) -> int:
        kw = self.search_edit.text().strip()
        self.search_results_list.clear()
        if not kw:
            self.search_count_lbl.setText("请输入搜索关键词")
            return 0

        chapters_pool: dict[int, object] = dict(self._loaded_chapters)
        if self._store is not None and self._book_id and hasattr(self._store, "list_chapters"):
            try:
                for ch in self._store.list_chapters(self._book_id, include_content=True) or []:
                    c_idx = int(getattr(ch, "index", 0) or 0)
                    if c_idx not in chapters_pool:
                        chapters_pool[c_idx] = ch
            except _STORE_ERRORS as exc:
                _log.debug("search list_chapters skipped: %s", exc)

        kw_lower = kw.lower()
        hits = 0
        for c_idx in sorted(chapters_pool.keys()):
            ch = chapters_pool[c_idx]
            title = str(
                getattr(ch, "title", "")
                or (self._chapter_titles[c_idx] if c_idx < len(self._chapter_titles) else f"第 {c_idx + 1} 章")
            )
            heading_pad = (len(title.strip()) + 1) if title.strip() else 0
            body = "\n".join(_extract_paragraphs(ch))
            pos = body.lower().find(kw_lower)
            while pos >= 0 and hits < 200:
                hits += 1
                s_ctx = max(0, pos - 14)
                e_ctx = min(len(body), pos + len(kw) + 22)
                snippet = body[s_ctx:e_ctx].replace("\n", " ")
                item = QListWidgetItem(f"{title}\n…{snippet}…")
                item.setData(Qt.UserRole, (c_idx, heading_pad + pos))
                self.search_results_list.addItem(item)
                pos = body.lower().find(kw_lower, pos + max(1, len(kw)))

        self.search_count_lbl.setText(f"找到 {hits} 处匹配")
        return hits

    def _on_search_result_clicked(self, item: QListWidgetItem) -> None:
        data = item.data(Qt.UserRole)
        if isinstance(data, tuple) and len(data) == 2:
            c_idx, char_off = data
            self.go_to_chapter(int(c_idx), char_offset=int(char_off))

    # ------------------------------------------------------------------ Offline Full-Book Cache & Scrubber
    def _on_cache_full_clicked(self) -> None:
        self.cache_full_requested.emit()
        if self._session is not None and self._cache_worker is None:
            self.start_offline_cache()

    def start_offline_cache(self) -> None:
        """Download remaining online chapters off the GUI thread via ``FnWorker`` + ``Qt.QueuedConnection``."""
        session = self._session
        if session is None or self._cache_worker is not None:
            return
        dl_fn = getattr(session, "download_full_book", None)
        if not callable(dl_fn):
            return

        book_gen = self._book_generation
        self.btn_cache_full.setEnabled(False)
        self._banner_level = "info"
        self._apply_loading_banner_style()
        self.loading_lbl.setText("正在后台离线缓存全本章节…")
        self._set_banner_actions_visible(retry=False, switch=False)
        self.loading_banner.show()

        def _job(stop):
            def _is_aborted() -> bool:
                return bool(
                    (callable(stop) and stop())
                    or book_gen != self._book_generation
                    or self._session is not session
                )

            return dl_fn(max_workers=6, cancel=_is_aborted)

        worker = FnWorker(_job, parent=None, abandon=True)
        self._live_workers.add(worker)

        def _on_done(result, error, w: FnWorker = worker) -> None:
            release(w)
            if not is_qt_valid(self):
                return
            self._live_workers.discard(w)
            if self._cache_worker is w:
                self._cache_worker = None
            if book_gen != self._book_generation or self._session is not session:
                return
            self.btn_cache_full.setEnabled(True)
            if error:
                self._banner_level = "error"
                self._apply_loading_banner_style()
                self.loading_lbl.setText(f"全本离线缓存未完成：{str(error)[:48]}")
                return
            self.loading_banner.hide()
            if result is not None:
                self._doc = result
                for i, ch in enumerate(getattr(result, "chapters", None) or []):
                    self._loaded_chapters[i] = ch
            self._refresh_offline_badge(is_online=True)
            self._populate_toc_widget()

        QObject.connect(
            worker,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            _on_done,
            Qt.QueuedConnection,
        )
        self._cache_worker = worker
        worker.start()

    def _is_at_chapter_end(self) -> bool:
        if self._effective_mode == "scroll":
            sb = self.single_browser.verticalScrollBar()
            mx = sb.maximum()
            if mx > 0:
                return sb.value() >= mx - 1
            return self._scroll_ratio >= 0.999
        if self._effective_mode == "dual":
            tp = max(1, self.spread_canvas.total_pages)
            return (self.spread_canvas.left_page_index + 2) >= tp
        tp = max(1, len(self._single_pages))
        return (self._current_page_idx + 1) >= tp

    def _compute_progress_pct(self) -> float:
        total_ch = len(self._chapter_titles)
        if total_ch <= 0 or not self._has_open_book():
            return 0.0
        at_last_ch = self._current_chapter_idx >= total_ch - 1
        if at_last_ch and self._is_at_chapter_end():
            return 100.0
        if self._effective_mode == "scroll":
            within = max(0.0, min(1.0, self._scroll_ratio))
        elif self._effective_mode == "dual":
            tp = max(1, self.spread_canvas.total_pages)
            within = min(1.0, float(self.spread_canvas.left_page_index + 2) / float(tp))
        else:
            tp = max(1, len(self._single_pages))
            within = min(1.0, float(self._current_page_idx + 1) / float(tp))
        pct = ((float(self._current_chapter_idx) + within) / float(total_ch)) * 100.0
        return round(max(0.0, min(99.4, pct)), 1)

    def _current_chapter_page_position(self) -> tuple[int, int]:
        if self._effective_mode == "dual":
            total = max(1, self.spread_canvas.total_pages)
            cur = max(1, min(self.spread_canvas.left_page_index + 1, total))
            return cur, total
        if self._effective_mode == "single":
            total = max(1, len(self._single_pages))
            cur = max(1, min(self._current_page_idx + 1, total))
            return cur, total
        total = max(1, len(self._single_pages))
        if self._is_at_chapter_end():
            return total, total
        cur = max(1, min(self._single_page_for_offset(self._current_char_offset()) + 1, total))
        return cur, total

    def _current_chapter_total_chars(self) -> int | None:
        ch = self._loaded_chapters.get(self._current_chapter_idx)
        if ch is None:
            return None
        paras = _extract_paragraphs(ch)
        if paras:
            chars = sum(len(re.sub(r"\s+", "", p)) for p in paras)
            if chars > 0:
                return chars
        wc = int(getattr(ch, "word_count", 0) or 0)
        return wc if wc > 0 else None

    def _estimate_remaining_chapter_chars(self) -> int | None:
        total_chars = self._current_chapter_total_chars()
        if total_chars is None or total_chars <= 0:
            return None
        if self._effective_mode == "dual":
            full_len = len(self.spread_canvas.text_document().toPlainText())
            cur_off = self.spread_canvas.offset_for_page(self.spread_canvas.left_page_index)
        elif self._effective_mode == "single":
            full_len = self._single_page_spans[-1][1] if self._single_page_spans else 0
            idx = max(0, min(self._current_page_idx, len(self._single_page_offsets) - 1))
            cur_off = self._single_page_offsets[idx] if self._single_page_offsets else 0
        else:
            full_len = len(self.single_browser.document().toPlainText())
            cur_off = self._current_char_offset()
            if cur_off <= 0 and self._scroll_ratio > 0.0 and full_len > 0:
                cur_off = int(round(self._scroll_ratio * full_len))
        frac = max(0.0, min(1.0, float(cur_off) / float(full_len))) if full_len > 0 else 0.0
        return max(1, int(round(float(total_chars) * (1.0 - frac))))

    def _sync_progress_label_width(self, text: str) -> None:
        if not hasattr(self, "progress_lbl"):
            return
        need = max(108, self.progress_lbl.fontMetrics().horizontalAdvance(str(text or "")) + 8)
        prev = self.progress_lbl.minimumWidth()
        if need != prev:
            self.progress_lbl.setMinimumWidth(need)
            if need > prev and self.width() > 0 and self._has_open_book():
                self._sync_toolbar_overflow()

    def _update_progress_ui(self) -> None:
        total_ch = len(self._chapter_titles)
        if total_ch <= 0 or not self._has_open_book():
            self.progress_lbl.setText("未打开书籍")
            self.progress_lbl.setToolTip("")
            self._sync_progress_label_width("未打开书籍")
            return
        pct = self._compute_progress_pct()
        self._syncing_ui = True
        self.progress_slider.setRange(0, max(1, total_ch - 1))
        self.progress_slider.setValue(self._current_chapter_idx)
        self._syncing_ui = False
        page_cur, page_total = self._current_chapter_page_position()
        eta_min = estimate_remaining_minutes(self._estimate_remaining_chapter_chars())
        status_text = format_reader_footer_status(page_cur, page_total, pct, eta_min)
        self.progress_lbl.setText(status_text)
        self.progress_lbl.setToolTip(f"第 {self._current_chapter_idx + 1}/{total_ch} 章")
        self._sync_progress_label_width(status_text)
        self.btn_prev_chapter.setEnabled(self._current_chapter_idx > 0)
        self.btn_next_chapter.setEnabled(self._current_chapter_idx + 1 < total_ch)
        self.progress_changed.emit(pct)

    def _on_slider_value_changed(self, val: int) -> None:
        if self._syncing_ui or not self._chapter_titles:
            return
        total_ch = len(self._chapter_titles)
        idx = max(0, min(int(val), total_ch - 1))
        pct = min(99.4, ((idx + 1) / max(1, total_ch)) * 100.0) if idx + 1 < total_ch else 100.0
        if idx == self._current_chapter_idx:
            page_cur, page_total = self._current_chapter_page_position()
            eta_min = estimate_remaining_minutes(self._estimate_remaining_chapter_chars())
            txt = format_reader_footer_status(page_cur, page_total, pct, eta_min)
        else:
            txt = f"第 {idx + 1}/{total_ch} 章 · 全书 {pct:.0f}%"
        self.progress_lbl.setText(txt)
        self._sync_progress_label_width(txt)

    def _on_slider_released(self) -> None:
        if not self._chapter_titles:
            return
        target_ch = max(0, min(self.progress_slider.value(), len(self._chapter_titles) - 1))
        if target_ch != self._current_chapter_idx:
            self._scroll_ratio = 0.0
            self._anchor_char_offset = 0
            self.go_to_chapter(target_ch, target_page=0)

    def _on_scroll_ratio_changed(self, ratio: float) -> None:
        if self._restoring_view > 0 or not self._has_open_book() or self._effective_mode != "scroll":
            return
        self._scroll_ratio = max(0.0, min(1.0, float(ratio)))
        self._anchor_char_offset = self._compute_scroll_top_char_offset()
        self._update_progress_ui()
        self._schedule_progress_save()

    # ------------------------------------------------------------------ Debounced Progress Persistence & Cleanup
    def _schedule_progress_save(self) -> None:
        if self._store is not None and self._book_id and self._has_open_book():
            self._save_timer.start(PROGRESS_DEBOUNCE_MS)

    def flush_progress(self) -> None:
        """Immediately persist buffered reading progress and elapsed reading seconds to ``EbookStore``."""
        if not is_qt_valid(self):
            return
        if is_qt_valid(self._save_timer):
            self._save_timer.stop()
        if self._store is None or not self._book_id or not self._has_open_book():
            return
        save_fn = getattr(self._store, "save_progress", None)
        if not callable(save_fn):
            return
        now = time.monotonic()
        elapsed = max(0, min(300, int(now - self._last_flush_ts)))
        self._last_flush_ts = now
        cur_off = self._current_char_offset()
        if self._effective_mode == "scroll":
            pg_idx = self._single_page_for_offset(cur_off)
            s_ratio = self._scroll_ratio
        else:
            pg_idx = self.current_page_index
            if self._effective_mode == "dual":
                full_len = len(self.spread_canvas.text_document().toPlainText())
            else:
                full_len = self._single_page_spans[-1][1] if self._single_page_spans else 0
            s_ratio = max(0.0, min(1.0, float(cur_off) / float(full_len))) if full_len > 0 else 0.0
        try:
            save_fn(
                self._book_id,
                chapter_index=self._current_chapter_idx,
                page_index=pg_idx,
                total_pages=self.total_pages,
                char_offset=cur_off,
                scroll_ratio=s_ratio,
                progress_pct=self._compute_progress_pct(),
                layout_mode=self._preferred_mode,
                zoom_factor=1.0,
                add_reading_seconds=elapsed,
            )
        except _STORE_ERRORS as exc:
            _log.debug("flush_progress skipped: %s", exc)

    def _on_back_clicked(self) -> None:
        self.flush_progress()
        self.back_requested.emit()

    def close_book(self) -> None:
        """Flush reading progress, cancel async chapter/prefetch/cache workers, and close active stream session."""
        if not is_qt_valid(self):
            return
        self.flush_progress()
        self._suppress_next_spread_delta = False
        self._opening_book_failed = False
        self._interrupt_active_page_turn()
        self._book_generation += 1
        self._load_generation += 1
        self._render_generation += 1
        if hasattr(self, "_resize_reflow_timer") and is_qt_valid(self._resize_reflow_timer):
            self._resize_reflow_timer.stop()
        self._resize_reflow_anchor = None
        if hasattr(self, "spread_canvas") and is_qt_valid(self.spread_canvas):
            if is_qt_valid(self.spread_canvas._resize_paginate_timer):
                self.spread_canvas._resize_paginate_timer.stop()
        self._invalidate_annotation_cache()
        self._invalidate_bookmark_cache()
        self._cancel_prefetch_worker()
        self._cancel_chapter_worker()
        if self._cache_worker is not None:
            self._live_workers.discard(self._cache_worker)
            self._cache_worker.cancel()
            disconnect_all(self._cache_worker.done)
            release(self._cache_worker)
            self._cache_worker = None
        if hasattr(self, "btn_cache_full") and is_qt_valid(self.btn_cache_full):
            self.btn_cache_full.setEnabled(True)
        if self._session is not None:
            close_fn = getattr(self._session, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except _SESSION_ERRORS as exc:
                    _log.debug("session close skipped: %s", exc)
            self._session = None
        self._restoring_view += 1
        try:
            self._doc = None
            self._loaded_chapters.clear()
            self._session_prefetched_indices.clear()
            self._chapter_titles.clear()
            self._book_id = ""
            self._current_chapter_idx = 0
            self._current_page_idx = 0
            self._scroll_ratio = 0.0
            self._anchor_char_offset = 0
            self._preview_paper_theme = None
            self.spread_canvas.set_preview_theme(None)
            self._last_chapter_turn_cached = False
            self._last_chapter_turn_ms = 0.0
            self._single_pages = [[]]
            self._single_page_offsets = [0]
            self._single_page_continuations = [False]
            self._single_page_spans = [(0, 0)]
            self._set_banner_actions_visible(retry=False, switch=False)
            self.loading_banner.hide()
            self._hide_selection_bar()
            self._enter_empty_state_ui()
        finally:
            self._restoring_view -= 1

    def shutdown(self) -> None:
        self.close_book()

    def closeEvent(self, event) -> None:  # noqa: N802
        self.close_book()
        super().closeEvent(event)


__all__ = [
    "CHAPTER_FETCH_WATCHDOG_MS",
    "DEFAULT_PAGE_TURN_STYLE",
    "EXTRA_PAPER_PRESETS",
    "PAGE_TURN_STYLES",
    "PAPER_THEMES",
    "HIGHLIGHT_PALETTE",
    "READING_CHARS_PER_MIN",
    "DualSpreadCanvas",
    "EbookReflowView",
    "PageCurlOverlay",
    "contrast_ratio",
    "estimate_remaining_minutes",
    "format_reader_footer_status",
    "normalize_page_turn_style",
    "reflow_shell_palette",
]
