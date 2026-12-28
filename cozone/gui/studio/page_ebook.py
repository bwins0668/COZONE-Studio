"""电子书总控工作台：聚合书城（05）、离线书架（02）、双模阅读器（03/09）与书源健康及批量转码台。"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace
import importlib
import inspect
import logging
from pathlib import Path
import sqlite3
import threading
import time
import unicodedata
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from PySide6.QtCore import QEvent, QObject, QRect, QSize, Qt, QTimer, SIGNAL, Signal
from PySide6.QtGui import QAction, QColor, QFont, QPainter
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QPushButton,
    QSizePolicy,
    QSlider,
    QStackedWidget,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionSlider,
    QStyleOptionViewItem,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ...core import settings as _settings
from ...core.ebook_ast import BookDocument, BookMetadata, ChapterNode, normalize_category_key
from ...core.ebook_hub import EbookHubService, _fold_tc_to_sc, match_chapter_index
from ...core.ebook_store import (
    EbookStore,
    detach_live_ebook_stores_for_path,
    shared_ebook_store,
)
from ..qthreads import FnWorker, disconnect_all, release
from .ebook_discover_section import EbookDiscoverSection
from .ebook_widgets import (
    AsyncCoverPool,
    is_qt_valid,
    normalize_book_card_dict,
    retire_child_widget,
)
from .motion import FadeSlideStack
from .theme import TOKENS, mono_font, studio_theme
from .widgets import (
    EmptyState,
    PillSegment,
    StatusBadge,
    StudioCard,
    _bind_theme_changed,
    polish_studio_dialog,
    style_dialog_buttons,
)

if TYPE_CHECKING:
    from .ebook_export_dialog import EbookExportDialog
    from .ebook_pdf_view import EbookPdfView as _EbookPdfViewType
    from .ebook_reflow_view import EbookReflowView as _EbookReflowViewType
    from .ebook_shelf_section import EbookShelfSection as _EbookShelfSectionType

# Lazily imported on first switch_section/open; kept as module globals for test monkeypatching.
EbookPdfView: type[_EbookPdfViewType] | None = None
EbookReflowView: type[_EbookReflowViewType] | None = None
EbookShelfSection: type[_EbookShelfSectionType] | None = None

SUPPORTED_EBOOK_EXTS: frozenset[str] = frozenset(
    {".epub", ".pdf", ".txt", ".mobi", ".azw3", ".fb2", ".md", ".markdown", ".html", ".htm"}
)

_LAZY_EXPORTS: dict[str, tuple[str, str | None]] = {
    "EbookExportDialog": (".ebook_export_dialog", "EbookExportDialog"),
    "import_local_ebooks": ("...core.ebook_importer", "import_local_ebooks"),
    "download_whole_file_book": ("...core.ebook_stream_reader", "download_whole_file_book"),
    "is_invalid_chapter_content": ("...core.ebook_legado_engine", "is_invalid_chapter_content"),
    "is_trial_or_truncated_text": ("...core.ebook_legado_engine", "is_trial_or_truncated_text"),
}


def _resolve_lazy_export(name: str) -> Any:
    g = globals()
    if name in g and g[name] is not None:
        return g[name]
    mod_name, attr_name = _LAZY_EXPORTS[name]
    mod = importlib.import_module(mod_name, __package__)
    return getattr(mod, attr_name) if attr_name else mod


def __getattr__(name: str) -> Any:
    if name in _LAZY_EXPORTS:
        return _resolve_lazy_export(name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_LAZY_EXPORTS))

_log = logging.getLogger("cozone.page_ebook")
BOOK_OPEN_WATCHDOG_MS = 9500

_SECTION_KEYS: tuple[str, ...] = (
    "ebook_discover",
    "ebook_shelf",
    "ebook_reader",
    "ebook_sources",
)

_SECTION_ALIASES: dict[str, str] = {
    "discover": "ebook_discover",
    "ebook_discover": "ebook_discover",
    "shelf": "ebook_shelf",
    "ebook_shelf": "ebook_shelf",
    "reader": "ebook_reader",
    "ebook_reader": "ebook_reader",
    "sources": "ebook_sources",
    "ebook_sources": "ebook_sources",
}

_QUICK_EXPORT_FORMATS: tuple[tuple[str, str], ...] = (
    ("txt", "导出 TXT"),
    ("pdf", "导出 PDF"),
    ("epub", "导出 EPUB"),
    ("azw3", "导出 AZW3"),
    ("mobi", "导出 MOBI"),
    ("md", "导出 MD"),
    ("html", "导出 HTML"),
    ("fb2", "导出 FB2"),
)

_PUBLIC_PROVIDER_IDS: frozenset[str] = frozenset(
    {
        "wikisource",
        "wikisource_zh",
        "wikisource_en",
        "standard_ebooks",
        "gutenberg",
        "archive_books",
        "doab_books",
        "arxiv_books",
    }
)


def _norm_book_token(text: str) -> str:
    cleaned = _fold_tc_to_sc(unicodedata.normalize("NFC", str(text or "").strip())).casefold()
    for ch in "《》〈〉「」『』【】[]()（） \t\r\n·•:：-—_":
        cleaned = cleaned.replace(ch, "")
    return cleaned


def _norm_author_token(author: str) -> str:
    raw = unicodedata.normalize("NFC", str(author or "").strip())
    for prefix in ("作者:", "作者：", "著:", "著："):
        if raw.startswith(prefix):
            raw = raw[len(prefix) :].strip()
    for sep in ("、", ",", "，", ";", "；", "/", "&"):
        if sep in raw:
            raw = raw.split(sep, 1)[0].strip()
    low = _norm_book_token(raw)
    if low in {"", "佚名", "未知", "不详", "unknown", "anonymous"}:
        return ""
    return low


def _direct_url_extension(url: str) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        path = urlsplit(raw).path or ""
    except ValueError:
        return ""
    low_path = path.lower()
    if low_path.endswith(".kepub.epub"):
        return "epub"
    ext = Path(low_path).suffix.lower()
    if ext in SUPPORTED_EBOOK_EXTS:
        norm = ext.lstrip(".")
        if norm == "markdown":
            return "md"
        if norm == "htm":
            return "html"
        return norm
    return ""


def _infer_preferred_download_format(item: dict[str, Any]) -> str:
    for key in ("format_pref", "format", "format_name", "format_hint"):
        val = str(item.get(key) or "").strip().lower().lstrip(".")
        if val in {"epub", "pdf", "txt", "mobi", "azw3", "fb2", "md", "markdown", "html", "htm"}:
            if val == "markdown":
                return "md"
            if val == "htm":
                return "html"
            return val
    for url_key in ("download_url", "file_url", "url", "book_url", "source_url"):
        ext = _direct_url_extension(str(item.get(url_key) or ""))
        if ext:
            return ext
    fmts = item.get("formats")
    if isinstance(fmts, (list, tuple)):
        for entry in fmts:
            low = str(entry or "").strip().lower().lstrip(".")
            if low in {"epub", "pdf", "txt", "mobi", "azw3", "fb2", "md", "html"}:
                return low
    return "epub"


def _item_to_book_metadata(item: dict[str, Any]) -> BookMetadata:
    norm = normalize_book_card_dict(item)
    return BookMetadata(
        title=str(norm.get("title") or "未命名书籍"),
        authors=tuple(norm.get("authors") or ()),
        book_id=str(norm.get("book_id") or ""),
        isbn=str(norm.get("isbn") or ""),
        language=str(norm.get("language") or "zh"),
        publisher=str(norm.get("publisher") or ""),
        pub_year=str(norm.get("pub_year") or ""),
        category=normalize_category_key(str(norm.get("category_key") or norm.get("category") or "literature")),
        description=str(norm.get("intro") or norm.get("description") or ""),
        source_id=str(norm.get("source_id") or ""),
        source_name=str(norm.get("source_name") or ""),
        source_url=str(
            norm.get("book_url")
            or norm.get("source_url")
            or norm.get("download_url")
            or norm.get("file_url")
            or norm.get("url")
            or ""
        ),
        cover_url=str(norm.get("cover_url") or ""),
        cover_bytes=bytes(norm.get("cover_bytes") or b""),
        format_hint=_infer_preferred_download_format(norm),
    )


def _book_row_to_online_item(row: dict[str, Any]) -> dict[str, Any]:
    source_url = str(row.get("source_url") or row.get("book_url") or "").strip()
    source_id = str(row.get("provider_id") or row.get("source_id") or "").strip()
    fmt = str(row.get("format_name") or row.get("format") or "").strip().lower()
    is_public = source_id in _PUBLIC_PROVIDER_IDS or (
        fmt not in {"", "stream", "online"} and bool(_direct_url_extension(source_url))
    )
    return {
        "book_id": str(row.get("book_id") or ""),
        "title": str(row.get("title") or "未命名书籍"),
        "author": str(row.get("author") or "佚名"),
        "authors": list(row.get("authors") or ()),
        "category": str(row.get("category") or ""),
        "category_key": normalize_category_key(str(row.get("category") or "literature")),
        "intro": str(row.get("description") or row.get("intro") or ""),
        "cover_url": str(row.get("cover_url") or ""),
        "cover_path": str(row.get("cover_path") or ""),
        "book_url": source_url,
        "source_url": source_url,
        "source_id": source_id,
        "source_name": str(row.get("source_name") or source_id),
        "format": fmt,
        "kind": "public" if is_public else "legado",
    }


class _PublicDownloadSessionAdapter:
    """Adapts a direct-file / public-domain item to ``download_full_book`` for ``EbookExportDialog``."""

    def __init__(
        self,
        downloader_fn: Callable[[dict[str, Any], Callable[[], bool] | None, Any], tuple[str, Path]],
        item: dict[str, Any],
        store: EbookStore,
    ) -> None:
        self._downloader_fn = downloader_fn
        self._item = dict(item)
        self._store = store
        self.metadata = _item_to_book_metadata(self._item)
        self.book_id: str = str(self._item.get("book_id") or "")

    def download_full_book(
        self,
        *,
        max_workers: int = 1,
        progress_cb: Callable[..., Any] | None = None,
        cancel: Callable[[], bool] | None = None,
    ) -> BookDocument:
        _ = max_workers
        book_id, final_path = self._downloader_fn(self._item, cancel, progress_cb)
        self.book_id = book_id
        doc = self._store.load_book_document(book_id)
        if doc is not None and doc.chapters:
            return doc
        from ...core.ebook_parser import parse_ebook_file

        parsed = parse_ebook_file(final_path, cancel=cancel)
        parsed.metadata.book_id = book_id
        return parsed


class _AlternativeSourceDialog(QDialog):
    """Modal picker allowing the reader to switch to an alternative full-book source."""

    source_chosen = Signal(dict)

    def __init__(
        self,
        book_title: str,
        current_source_name: str,
        alternatives: Sequence[dict[str, Any]],
        parent: QWidget | None = None,
        *,
        target_chapter_title: str = "",
    ) -> None:
        super().__init__(parent)
        self.setObjectName("ebookAltSourceDialog")
        self.setWindowTitle("切换书源")
        self.setMinimumWidth(500)
        self._alternatives: list[dict[str, Any]] = [dict(a) for a in alternatives if isinstance(a, dict)]
        self._chosen: dict[str, Any] | None = None

        root = QVBoxLayout(self)
        sub_parts = [f"《{book_title or '当前书籍'}》"]
        if current_source_name:
            sub_parts.append(f"当前书源：{current_source_name}")
        if target_chapter_title:
            sub_parts.append(f"定位：{target_chapter_title[:24]}")
        sub_parts.append(f"找到 {len(self._alternatives)} 个备用书源")
        polish_studio_dialog(
            self,
            root,
            "切换书源",
            " · ".join(sub_parts),
            margins=(18, 16, 18, 16),
            spacing=10,
        )

        self.list_widget = QListWidget(self)
        self.list_widget.setObjectName("ebookAltSourceList")
        self.list_widget.setAccessibleName("备用书源列表")
        self.list_widget.setMinimumHeight(220)
        self.list_widget.setSpacing(2)
        self.list_widget.itemDoubleClicked.connect(lambda _it: self._confirm_current())

        for idx, alt in enumerate(self._alternatives):
            src_name = str(alt.get("source_name") or alt.get("source_id") or f"备用源 {idx + 1}").strip()
            author = str(alt.get("author") or "").strip()
            latest = str(alt.get("latest_chapter") or "").strip()
            matched_ch = str(alt.get("matched_chapter_title") or "").strip()
            raw_lat = alt.get("latency_ms")
            lat_tag = (
                f" · {int(raw_lat)}ms"
                if isinstance(raw_lat, (int, float)) and not isinstance(raw_lat, bool) and raw_lat >= 0
                else ""
            )
            raw_url = str(alt.get("book_url") or alt.get("source_url") or "").strip()
            host = (urlsplit(raw_url).hostname or "").strip()

            line1 = f"{src_name}{lat_tag}" + (f"  ({host})" if host else "")
            meta_bits: list[str] = []
            if author:
                meta_bits.append(f"作者：{author}")
            if matched_ch:
                meta_bits.append(f"对齐：{matched_ch}")
            elif latest:
                meta_bits.append(f"最新：{latest}")
            label = f"{line1}\n{' · '.join(meta_bits)}" if meta_bits else line1

            lw_item = QListWidgetItem(label)
            lw_item.setData(Qt.UserRole, idx)
            self.list_widget.addItem(lw_item)

        if self.list_widget.count() > 0:
            self.list_widget.setCurrentRow(0)
        root.addWidget(self.list_widget, 1)

        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 4, 0, 0)
        btn_row.setSpacing(8)
        btn_row.addStretch(1)

        self.cancel_btn = QPushButton("取消", self)
        self.cancel_btn.setToolTip("关闭窗口")
        self.cancel_btn.clicked.connect(self.reject)

        self.switch_btn = QPushButton("切换至此书源", self)
        self.switch_btn.setToolTip("切换到所选书源")
        self.switch_btn.setEnabled(bool(self._alternatives))
        self.switch_btn.setDefault(True)
        self.switch_btn.clicked.connect(self._confirm_current)

        style_dialog_buttons(primary=(self.switch_btn,), ghost=(self.cancel_btn,))
        btn_row.addWidget(self.cancel_btn)
        btn_row.addWidget(self.switch_btn)
        root.addLayout(btn_row)

        _bind_theme_changed(self, "apply_theme")
        self.apply_theme()

    def apply_theme(self) -> None:
        if not is_qt_valid(self) or not is_qt_valid(self.list_widget):
            return
        tok = studio_theme.token
        sel_hex = _sources_table_selection_hex()
        self.list_widget.setStyleSheet(
            f"""
            QListWidget#ebookAltSourceList {{
                background: {tok('card')};
                color: {tok('text')};
                border: 1px solid {tok('border')};
                border-radius: 8px;
                padding: 4px;
                outline: none;
            }}
            QListWidget#ebookAltSourceList::item {{
                color: {tok('text')};
                background: {tok('card')};
                border-radius: 6px;
                padding: 8px 10px;
            }}
            QListWidget#ebookAltSourceList::item:hover {{
                background: {tok('hover')};
                color: {tok('text')};
            }}
            QListWidget#ebookAltSourceList::item:selected,
            QListWidget#ebookAltSourceList::item:selected:active {{
                background: {sel_hex};
                color: {tok('text')};
            }}
            """
        )

    def chosen_source(self) -> dict[str, Any] | None:
        return dict(self._chosen) if self._chosen is not None else None

    def _confirm_current(self) -> None:
        row = self.list_widget.currentRow()
        if 0 <= row < len(self._alternatives):
            self._chosen = dict(self._alternatives[row])
            self.source_chosen.emit(dict(self._chosen))
            self.accept()

    def done(self, result: int) -> None:
        unbind = getattr(self, "_unbind_theme", None)
        if callable(unbind):
            unbind()
        super().done(result)

    def closeEvent(self, event) -> None:  # noqa: N802
        unbind = getattr(self, "_unbind_theme", None)
        if callable(unbind):
            unbind()
        super().closeEvent(event)


def _sources_table_selection_hex() -> str:
    """Return theme-native row selection color so Midnight stays navy and Paper stays warm sand."""
    theme_name = studio_theme.name
    base = TOKENS.get(theme_name, {})
    if theme_name == "midnight":
        return str(base.get("sel") or studio_theme.token("sel"))
    if theme_name == "paper":
        return str(base.get("pressed") or studio_theme.token("hover"))
    if theme_name == "alabaster":
        return str(base.get("pressed") or studio_theme.token("sel"))
    return studio_theme.token("sel")


class _SourcesTableDelegate(QStyledItemDelegate):
    """Paints full-row hover/selection backgrounds and theme-bound foregrounds (including muted disabled-source rows)."""

    def __init__(self, table: QTableWidget) -> None:
        super().__init__(table)
        self._table = table
        self.hovered_row: int = -1

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index) -> None:
        painter.save()
        rect: QRect = option.rect
        is_selected = bool(option.state & QStyle.State_Selected)
        is_hovered = (index.row() == self.hovered_row) and not is_selected
        is_enabled_widget = bool(option.state & QStyle.State_Enabled)
        is_disabled_source = bool(index.data(Qt.UserRole + 1))

        if is_selected:
            bg_col = QColor(_sources_table_selection_hex())
        elif is_hovered:
            bg_col = QColor(studio_theme.token("hover"))
        else:
            bg_col = QColor(studio_theme.token("card"))
        painter.fillRect(rect, bg_col)

        painter.setPen(QColor(studio_theme.token("divider")))
        painter.drawLine(rect.left(), rect.bottom(), rect.right(), rect.bottom())

        txt = str(index.data(Qt.DisplayRole) or "")
        if txt:
            if not is_enabled_widget:
                fg_col = QColor(studio_theme.token("disabled"))
            elif is_disabled_source:
                fg_col = QColor(studio_theme.token("muted"))
            else:
                fg_col = QColor(studio_theme.token("text"))
            painter.setPen(fg_col)
            raw_font = index.data(Qt.FontRole)
            painter.setFont(raw_font if isinstance(raw_font, QFont) else option.font)
            raw_align = index.data(Qt.TextAlignmentRole)
            align = Qt.AlignmentFlag(int(raw_align)) if raw_align is not None else (Qt.AlignLeft | Qt.AlignVCenter)
            text_rect = rect.adjusted(8, 0, -8, -1)
            elided = painter.fontMetrics().elidedText(txt, Qt.ElideRight, max(8, text_rect.width()))
            painter.drawText(text_rect, align, elided)
        painter.restore()


class _SourcesViewportHoverFilter(QObject):
    """Tracks cursor row over ``sources_table.viewport()`` so hover highlight spans all 7 columns uniformly."""

    def __init__(self, table: QTableWidget, delegate: _SourcesTableDelegate) -> None:
        super().__init__(table)
        self._table = table
        self._delegate = delegate

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802
        et = event.type()
        if et == QEvent.MouseMove:
            pos = event.position().toPoint() if hasattr(event, "position") else event.pos()
            new_row = self._table.rowAt(pos.y())
            if new_row != self._delegate.hovered_row:
                self._delegate.hovered_row = new_row
                self._table.viewport().update()
        elif et in (QEvent.Leave, QEvent.HoverLeave):
            if self._delegate.hovered_row != -1:
                self._delegate.hovered_row = -1
                self._table.viewport().update()
        return super().eventFilter(watched, event)


def _slider_value_for_x(slider: QSlider, x_pos: float) -> int:
    """Map horizontal pointer x-coordinate inside ``slider`` to its exact proportional value."""
    lo = int(slider.minimum())
    hi = int(slider.maximum())
    if hi <= lo:
        return lo
    opt = QStyleOptionSlider()
    slider.initStyleOption(opt)
    style = slider.style()
    groove = style.subControlRect(QStyle.CC_Slider, opt, QStyle.SC_SliderGroove, slider)
    handle = style.subControlRect(QStyle.CC_Slider, opt, QStyle.SC_SliderHandle, slider)
    handle_w = max(0, int(handle.width()))
    if groove.isValid() and groove.width() > handle_w:
        span_min = groove.x() + handle_w // 2
        span_len = max(1, groove.width() - handle_w)
    elif groove.isValid() and groove.width() > 0:
        span_min = groove.x()
        span_len = max(1, groove.width())
    else:
        span_min = 0
        span_len = max(1, slider.width())
    pos = max(0, min(span_len, int(round(float(x_pos))) - span_min))
    return int(QStyle.sliderValueFromPosition(lo, hi, pos, span_len, opt.upsideDown))


class _EbookClickJumpSliderFilter(QObject):
    """Upgrades any horizontal ``QSlider`` to direct click-to-jump, smooth drag & wheel fine-step."""

    def __init__(self, slider: QSlider, *, wheel_step: int | None = None) -> None:
        super().__init__(slider)
        self._slider = slider
        self._wheel_step = max(1, int(wheel_step)) if wheel_step is not None else None
        self._dragging = False

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802
        if watched is not self._slider or not is_qt_valid(self._slider):
            return super().eventFilter(watched, event)
        slider = self._slider
        if slider.orientation() != Qt.Horizontal:
            return super().eventFilter(watched, event)

        et = event.type()
        if et == QEvent.Type.MouseButtonPress:
            if not slider.isEnabled():
                return super().eventFilter(watched, event)
            if event.button() == Qt.LeftButton and slider.maximum() > slider.minimum():
                x = event.position().x() if hasattr(event, "position") else float(event.x())
                val = _slider_value_for_x(slider, x)
                self._dragging = True
                slider.setSliderDown(True)
                slider.sliderPressed.emit()
                slider.setSliderPosition(val)
                slider.setValue(val)
                slider.sliderMoved.emit(val)
                event.accept()
                return True
        elif et == QEvent.Type.MouseMove:
            if self._dragging:
                if not (event.buttons() & Qt.LeftButton) or not slider.isEnabled():
                    self._dragging = False
                    slider.setSliderDown(False)
                    return super().eventFilter(watched, event)
                if slider.maximum() > slider.minimum():
                    x = event.position().x() if hasattr(event, "position") else float(event.x())
                    val = _slider_value_for_x(slider, x)
                    slider.setSliderPosition(val)
                    slider.setValue(val)
                    slider.sliderMoved.emit(val)
                event.accept()
                return True
        elif et == QEvent.Type.MouseButtonRelease:
            if self._dragging and event.button() == Qt.LeftButton:
                self._dragging = False
                if slider.maximum() > slider.minimum():
                    x = event.position().x() if hasattr(event, "position") else float(event.x())
                    val = _slider_value_for_x(slider, x)
                    slider.setSliderPosition(val)
                    slider.setValue(val)
                slider.setSliderDown(False)
                slider.sliderReleased.emit()
                event.accept()
                return True
        elif et == QEvent.Type.Wheel:
            if not slider.isEnabled() or slider.maximum() <= slider.minimum():
                return super().eventFilter(watched, event)
            ad = event.angleDelta()
            delta = int(ad.y()) if ad.y() != 0 else int(ad.x())
            if delta == 0:
                pd = event.pixelDelta()
                delta = int(pd.y()) if pd.y() != 0 else int(pd.x())
            if delta == 0:
                return super().eventFilter(watched, event)
            step = self._wheel_step if self._wheel_step is not None else max(1, int(slider.singleStep() or 1))
            direction = 1 if delta > 0 else -1
            if slider.invertedControls():
                direction = -direction
            lo = int(slider.minimum())
            hi = int(slider.maximum())
            cur = int(slider.value())
            nxt = max(lo, min(hi, cur + direction * step))
            if nxt != cur:
                slider.setValue(nxt)
                slider.sliderMoved.emit(nxt)
                slider.sliderReleased.emit()
            event.accept()
            return True

        return super().eventFilter(watched, event)


def install_ebook_slider_click_jump(slider: QSlider, *, wheel_step: int | None = None) -> bool:
    """Install click-to-jump + wheel fine-step behavior on a horizontal ``QSlider`` idempotently."""
    if not isinstance(slider, QSlider) or not is_qt_valid(slider):
        return False
    if slider.orientation() != Qt.Horizontal:
        return False
    if bool(slider.property("_ebook_click_jump_installed")):
        return False
    filt = _EbookClickJumpSliderFilter(slider, wheel_step=wheel_step)
    slider.installEventFilter(filt)
    slider.setProperty("_ebook_click_jump_installed", True)
    slider._ebook_click_jump_filter = filt
    slider.setCursor(Qt.PointingHandCursor)
    if not str(slider.toolTip() or "").strip():
        acc = str(slider.accessibleName() or "")
        slider.setToolTip("点击或滚轮跳转页码" if ("页" in acc or "PDF" in acc) else "点击或滚轮跳转进度")
    return True


def audit_ebook_horizontal_sliders(root: QWidget) -> list[QSlider]:
    """Audit ``root`` and ensure every horizontal ``QSlider`` has click-to-jump + wheel fine-step."""
    if not is_qt_valid(root):
        return []
    found: list[QSlider] = []
    if isinstance(root, QSlider) and root.orientation() == Qt.Horizontal:
        install_ebook_slider_click_jump(root)
        found.append(root)
    for slider in root.findChildren(QSlider):
        if is_qt_valid(slider) and slider.orientation() == Qt.Horizontal:
            install_ebook_slider_click_jump(slider)
            found.append(slider)
    return found


class EbookHubPage(QWidget):
    """电子书工作区主页面：统合聚合书城、离线书架、双模阅读器与书源及批量转码台。"""

    section_changed = Signal(str)
    fullscreen_requested = Signal(bool)
    _status_message = Signal(str)

    def __init__(
        self,
        host_obj: Any = None,
        parent: QWidget | None = None,
        *,
        store: EbookStore | None = None,
        hub: EbookHubService | None = None,
        cover_pool: AsyncCoverPool | None = None,
    ) -> None:
        if isinstance(host_obj, QWidget) and parent is None:
            parent = host_obj
            host_obj = None
        super().__init__(parent)
        self.setObjectName("ebookHubPage")
        self._host = host_obj

        self._owns_custom_store: bool = store is not None
        self.store: EbookStore = store if store is not None else shared_ebook_store()
        self.hub: EbookHubService = hub if hub is not None else EbookHubService()
        self.cover_pool: AsyncCoverPool = cover_pool if cover_pool is not None else AsyncCoverPool(self)

        self._current_section: str = "ebook_discover"
        self._open_gen: int = 0
        self._switch_src_gen: int = 0
        self._probe_gen: int = 0
        self._shutting_down: bool = False

        self._open_worker: FnWorker | None = None
        self._probe_worker: FnWorker | None = None
        self._import_worker: FnWorker | None = None
        self._switch_src_worker: FnWorker | None = None
        self._active_workers: set[FnWorker] = set()
        self._bg_workers: set[FnWorker] = set()
        self._shutdown_event = threading.Event()
        self._caching_keys: set[str] = set()

        active_workers_ref = self._active_workers
        shutdown_ev_ref = self._shutdown_event

        def _cleanup_workers_on_destroy(
            *_args,
            _workers=active_workers_ref,
            _ev=shutdown_ev_ref,
        ) -> None:
            _ev.set()
            for w in list(_workers):
                w.cancel()
                disconnect_all(w.done)
                release(w)
            _workers.clear()

        self.destroyed.connect(_cleanup_workers_on_destroy)

        self._active_session: Any | None = None
        self._active_online_item: dict[str, Any] | None = None
        self._pending_open_item: dict[str, Any] | None = None
        self._sources_cache: list[dict[str, Any]] = []
        self._source_kind_filter: str = "all"

        self._open_watchdog_gen: int = 0
        self._open_watchdog_title: str = ""
        self._default_open_watchdog_ms: int = BOOK_OPEN_WATCHDOG_MS
        self._open_watchdog_timer = QTimer(self)
        self._open_watchdog_timer.setSingleShot(True)
        self._open_watchdog_timer.setInterval(BOOK_OPEN_WATCHDOG_MS)
        self._open_watchdog_timer.timeout.connect(self._on_open_watchdog_timeout)

        self._last_export_dialog: EbookExportDialog | None = None
        self._last_source_dialog: _AlternativeSourceDialog | None = None
        self._last_alternative_sources: list[dict[str, Any]] = []

        self._status_message.connect(self._on_background_status_message, Qt.QueuedConnection)

        self._build_ui()
        self._wire_signals()
        _bind_theme_changed(self, "_apply_sources_theme")
        self._sources_table_loaded: bool = False
        # Reuse discover_sec's already-loaded source snapshot; defer heavy sources_sec & sources_table
        # construction until the user opens the Sources section or explicitly accesses it.
        snap = getattr(self.discover_sec, "_last_sources_snapshot", None)
        if isinstance(snap, list) and snap:
            self._sources_cache = list(snap)

    _LAZY_SHELF_ATTRS = frozenset({"shelf_sec"})
    _LAZY_REFLOW_ATTRS = frozenset({"reflow_view"})
    _LAZY_PDF_ATTRS = frozenset({"pdf_view"})
    _LAZY_SOURCES_ATTRS = frozenset({
        "sources_sec",
        "sources_header_card",
        "sources_summary_badge",
        "sources_status_lbl",
        "source_filter_edit",
        "source_kind_segment",
        "btn_probe_sources",
        "btn_import_legado",
        "btn_open_exporter",
        "btn_sources_more",
        "sources_more_menu",
        "transcode_strip_card",
        "btn_export_format_menu",
        "export_format_menu",
        "quick_export_actions",
        "quick_export_buttons",
        "transcode_formats_lbl",
        "btn_pick_local_transcode",
        "sources_table_stack",
        "sources_table",
        "_sources_delegate",
        "_sources_hover_filter",
        "sources_empty_state",
    })

    def __getattr__(self, name: str):
        if name in self._LAZY_SHELF_ATTRS:
            return self._ensure_shelf_sec()
        if name in self._LAZY_REFLOW_ATTRS:
            return self._ensure_reflow_view()
        if name in self._LAZY_PDF_ATTRS:
            return self._ensure_pdf_view()
        if name in self._LAZY_SOURCES_ATTRS:
            self._ensure_sources_sec()
            if name in self.__dict__:
                return self.__dict__[name]
        raise AttributeError(f"{type(self).__name__!r} object has no attribute {name!r}")

    def _replace_section_placeholder(self, sec_key: str, real_widget: QWidget) -> None:
        slot = self._section_widgets.get(sec_key)
        self._section_widgets[sec_key] = real_widget
        if slot is not None and slot is not real_widget and is_qt_valid(slot):
            idx = self.stack.indexOf(slot)
            if idx >= 0:
                self.stack.insertWidget(idx, real_widget)
                self.stack.removeWidget(slot)
                slot.deleteLater()
                return
        if self.stack.indexOf(real_widget) < 0:
            self.stack.addWidget(real_widget)

    def _bind_child_sliders_once(self, view: QWidget) -> list[QSlider]:
        if not is_qt_valid(view):
            return []
        if bool(view.property("_ebook_sliders_bound")):
            return []
        found = audit_ebook_horizontal_sliders(view)
        view.setProperty("_ebook_sliders_bound", True)
        return found

    def _ensure_shelf_sec(self):
        shelf = self.__dict__.get("shelf_sec")
        if shelf is not None and is_qt_valid(shelf):
            return shelf
        cls = globals().get("EbookShelfSection")
        if cls is None:
            from .ebook_shelf_section import EbookShelfSection as cls
        shelf = cls(self.hub, self.store, self.cover_pool, self)
        self.__dict__["shelf_sec"] = shelf
        self._replace_section_placeholder("ebook_shelf", shelf)
        self._wire_shelf_signals(shelf)
        self._bind_child_sliders_once(shelf)
        return shelf

    def _ensure_reflow_view(self):
        view = self.__dict__.get("reflow_view")
        if view is not None and is_qt_valid(view):
            return view
        cls = globals().get("EbookReflowView")
        if cls is None:
            from .ebook_reflow_view import EbookReflowView as cls
        view = cls(self)
        self.__dict__["reflow_view"] = view
        self.reader_stack.addWidget(view)
        self._wire_reflow_signals(view)
        self._bind_child_sliders_once(view)
        return view

    def _ensure_pdf_view(self):
        view = self.__dict__.get("pdf_view")
        if view is not None and is_qt_valid(view):
            return view
        cls = globals().get("EbookPdfView")
        if cls is None:
            from .ebook_pdf_view import EbookPdfView as cls
        view = cls(self)
        self.__dict__["pdf_view"] = view
        self.reader_stack.addWidget(view)
        self._wire_pdf_signals(view)
        self._bind_child_sliders_once(view)
        return view

    def _ensure_sources_sec(self) -> QWidget:
        sec = self.__dict__.get("sources_sec")
        if sec is not None and is_qt_valid(sec):
            return sec
        sec = self._build_sources_section()
        self.__dict__["sources_sec"] = sec
        self._replace_section_placeholder("ebook_sources", sec)
        self._apply_sources_theme()
        self._sync_sources_responsive_layout()
        self._bind_child_sliders_once(sec)
        return sec

    # ------------------------------------------------------------------ UI Construction
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self.stack = FadeSlideStack(self)
        self.stack.setObjectName("ebookHubStack")
        root.addWidget(self.stack, 1)

        # 1) "ebook_discover" -> EbookDiscoverSection (default active section)
        self.discover_sec = EbookDiscoverSection(self.hub, self.store, self.cover_pool, self)
        self._bind_child_sliders_once(self.discover_sec)

        # 2) Lightweight placeholders for lazy sections (shelf, reader views, sources)
        self._shelf_placeholder = QWidget(self.stack)
        self.reader_stack = QStackedWidget(self)
        self.reader_stack.setObjectName("ebookReaderStack")
        self._sources_placeholder = QWidget(self.stack)

        self._section_widgets: dict[str, QWidget] = {
            "ebook_discover": self.discover_sec,
            "ebook_shelf": self._shelf_placeholder,
            "ebook_reader": self.reader_stack,
            "ebook_sources": self._sources_placeholder,
        }
        for sec_key in _SECTION_KEYS:
            self.stack.addWidget(self._section_widgets[sec_key])
        self.stack.setCurrentWidget(self.discover_sec)

    def audit_horizontal_sliders(self, *, materialize_readers: bool = True) -> list[QSlider]:
        """Audit horizontal ``QSlider`` widgets inside the ebook workspace and install click-to-jump idempotently."""
        if materialize_readers and not self._shutting_down:
            self._ensure_reflow_view()
            self._ensure_pdf_view()
            return audit_ebook_horizontal_sliders(self)
        found: list[QSlider] = []
        for attr in ("discover_sec", "shelf_sec", "reflow_view", "pdf_view", "sources_sec"):
            sub = self.__dict__.get(attr)
            if sub is not None and is_qt_valid(sub):
                found.extend(audit_ebook_horizontal_sliders(sub))
        return found

    def _build_sources_section(self) -> QWidget:
        sec = QWidget(self)
        sec.setObjectName("ebookSourcesSection")
        lay = QVBoxLayout(sec)
        lay.setContentsMargins(18, 14, 18, 14)
        lay.setSpacing(10)

        # Top header & action toolbar card
        self.sources_header_card = StudioCard(sec, padding=(16, 12, 16, 12), spacing=10)
        hl = self.sources_header_card.body_layout()

        title_row = QHBoxLayout()
        title_row.setContentsMargins(0, 0, 0, 0)
        title_row.setSpacing(10)

        title_lbl = QLabel("书源健康管理与批量转码台", self.sources_header_card)
        tf = QFont(title_lbl.font())
        tf.setPointSize(max(11, tf.pointSize() + 2))
        tf.setWeight(QFont.Weight.DemiBold)
        title_lbl.setFont(tf)
        title_row.addWidget(title_lbl)

        self.sources_summary_badge = StatusBadge("0 个书源", "muted", self.sources_header_card)
        title_row.addWidget(self.sources_summary_badge)

        self.sources_status_lbl = QLabel(
            "管理免登录全本章节书源、公版馆藏与离线多格式批量转换",
            self.sources_header_card,
        )
        self.sources_status_lbl.setProperty("role", "muted")
        self.sources_status_lbl.setTextFormat(Qt.PlainText)
        self.sources_status_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        title_row.addWidget(self.sources_status_lbl, 1)

        hl.addLayout(title_row)

        toolbar_row = QHBoxLayout()
        toolbar_row.setContentsMargins(0, 0, 0, 0)
        toolbar_row.setSpacing(8)

        filter_lbl = QLabel("筛选", self.sources_header_card)
        filter_lbl.setProperty("role", "muted")
        toolbar_row.addWidget(filter_lbl)

        self.source_filter_edit = QLineEdit(self.sources_header_card)
        self.source_filter_edit.setPlaceholderText("")
        self.source_filter_edit.setAccessibleName("筛选书源名称或地址")
        self.source_filter_edit.setClearButtonEnabled(True)
        self.source_filter_edit.setMinimumWidth(130)
        self.source_filter_edit.setMaximumWidth(290)
        self.source_filter_edit.textChanged.connect(self._on_source_filter_changed)
        toolbar_row.addWidget(self.source_filter_edit, 1)

        self.source_kind_segment = PillSegment(
            [
                ("all", "全部"),
                ("legado", "全本章节源"),
                ("public", "公版馆藏"),
                ("enabled", "已启用"),
            ],
            self.sources_header_card,
        )
        self.source_kind_segment.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.source_kind_segment.changed.connect(self._on_source_kind_changed)
        toolbar_row.addWidget(self.source_kind_segment)

        toolbar_row.addStretch(1)

        self.btn_probe_sources = QPushButton("并发测速探活", self.sources_header_card)
        self.btn_probe_sources.setProperty("pill", True)
        self.btn_probe_sources.setCursor(Qt.PointingHandCursor)
        self.btn_probe_sources.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.btn_probe_sources.setToolTip("并发检测书源延迟")
        self.btn_probe_sources.clicked.connect(lambda: self.probe_sources_health())
        toolbar_row.addWidget(self.btn_probe_sources)

        self.btn_import_legado = QPushButton("导入阅读3.0书源", self.sources_header_card)
        self.btn_import_legado.setProperty("pill", True)
        self.btn_import_legado.setCursor(Qt.PointingHandCursor)
        self.btn_import_legado.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.btn_import_legado.setToolTip("导入阅读3.0书源文件")
        self.btn_import_legado.clicked.connect(self._on_import_legado_clicked)
        toolbar_row.addWidget(self.btn_import_legado)

        self.btn_open_exporter = QPushButton("打开多格式导出弹窗", self.sources_header_card)
        self.btn_open_exporter.setProperty("tier", "primary")
        self.btn_open_exporter.setCursor(Qt.PointingHandCursor)
        self.btn_open_exporter.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.btn_open_exporter.setToolTip("打开多格式导出窗口")
        self.btn_open_exporter.clicked.connect(lambda: self._open_batch_export_dialog("epub"))
        toolbar_row.addWidget(self.btn_open_exporter)

        self.btn_sources_more = QPushButton("更多", self.sources_header_card)
        self.btn_sources_more.setObjectName("btnSourcesMore")
        self.btn_sources_more.setProperty("pill", True)
        self.btn_sources_more.setFocusPolicy(Qt.StrongFocus)
        self.btn_sources_more.setCursor(Qt.PointingHandCursor)
        self.btn_sources_more.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.btn_sources_more.setAccessibleName("更多书源工具")
        self.btn_sources_more.setToolTip("展开更多工具")
        self.sources_more_menu = QMenu(self.btn_sources_more)
        self.sources_more_menu.aboutToShow.connect(self._rebuild_sources_more_menu)
        self.btn_sources_more.setMenu(self.sources_more_menu)
        self.btn_sources_more.setVisible(False)
        toolbar_row.addWidget(self.btn_sources_more)

        hl.addLayout(toolbar_row)
        lay.addWidget(self.sources_header_card)

        # Quick 8-format batch transcode strip card (merged into keyboard-accessible dropdown menu)
        self.transcode_strip_card = StudioCard(sec, padding=(14, 9, 14, 9), spacing=8)
        tl = self.transcode_strip_card.body_layout()
        tr_row = QHBoxLayout()
        tr_row.setContentsMargins(0, 0, 0, 0)
        tr_row.setSpacing(8)

        tr_lbl = QLabel("批量离线转码", self.transcode_strip_card)
        tr_lbl.setProperty("role", "muted")
        tr_row.addWidget(tr_lbl)

        self.btn_export_format_menu = QPushButton("导出格式", self.transcode_strip_card)
        self.btn_export_format_menu.setObjectName("btnSourcesExportFormatMenu")
        self.btn_export_format_menu.setProperty("pill", True)
        self.btn_export_format_menu.setFocusPolicy(Qt.StrongFocus)
        self.btn_export_format_menu.setCursor(Qt.PointingHandCursor)
        self.btn_export_format_menu.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.btn_export_format_menu.setAccessibleName("选择批量导出格式")
        self.btn_export_format_menu.setToolTip("选择导出目标格式")
        self.export_format_menu = QMenu(self.btn_export_format_menu)
        self.quick_export_actions: dict[str, QAction] = {}
        self.quick_export_buttons: dict[str, QPushButton] = {}
        for fmt_key, fmt_label in _QUICK_EXPORT_FORMATS:
            act = self.export_format_menu.addAction(fmt_label)
            act.setData(fmt_key)
            act.triggered.connect(lambda _c=False, f=fmt_key: self._open_batch_export_dialog(f))
            self.quick_export_actions[fmt_key] = act

            proxy_btn = QPushButton(fmt_label, self.transcode_strip_card)
            proxy_btn.setProperty("pill", True)
            proxy_btn.setToolTip(f"批量{fmt_label}")
            proxy_btn.setVisible(False)
            proxy_btn.clicked.connect(lambda _c=False, f=fmt_key: self._open_batch_export_dialog(f))
            self.quick_export_buttons[fmt_key] = proxy_btn

        self.btn_export_format_menu.setMenu(self.export_format_menu)
        tr_row.addWidget(self.btn_export_format_menu)

        self.transcode_formats_lbl = QLabel(
            "支持 TXT / PDF / EPUB / AZW3 / MOBI / MD / HTML / FB2",
            self.transcode_strip_card,
        )
        self.transcode_formats_lbl.setProperty("role", "muted")
        self.transcode_formats_lbl.setTextFormat(Qt.PlainText)
        self.transcode_formats_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        tr_row.addWidget(self.transcode_formats_lbl, 1)

        self.btn_pick_local_transcode = QPushButton("选择本地书籍转码", self.transcode_strip_card)
        self.btn_pick_local_transcode.setProperty("pill", True)
        self.btn_pick_local_transcode.setCursor(Qt.PointingHandCursor)
        self.btn_pick_local_transcode.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.btn_pick_local_transcode.setToolTip("导入文件并转换格式")
        self.btn_pick_local_transcode.clicked.connect(self._on_pick_local_files_for_transcode)
        tr_row.addWidget(self.btn_pick_local_transcode)

        tl.addLayout(tr_row)
        lay.addWidget(self.transcode_strip_card)

        # Sources table container
        self.sources_table_stack = QStackedWidget(sec)

        self.sources_table = QTableWidget(0, 7, self.sources_table_stack)
        self.sources_table.setObjectName("ebookSourcesTable")
        self.sources_table.setAccessibleName("书源健康管理列表")
        self.sources_table.setHorizontalHeaderLabels(
            ["启用", "书源名称", "分组", "分类数", "支持格式", "延迟与状态", "操作"]
        )
        self.sources_table.verticalHeader().setVisible(False)
        self.sources_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.sources_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.sources_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.sources_table.setShowGrid(False)
        self.sources_table.setFocusPolicy(Qt.StrongFocus)
        self.sources_table.setMouseTracking(True)
        self.sources_table.viewport().setMouseTracking(True)
        self._sources_delegate = _SourcesTableDelegate(self.sources_table)
        self.sources_table.setItemDelegate(self._sources_delegate)
        self._sources_hover_filter = _SourcesViewportHoverFilter(self.sources_table, self._sources_delegate)
        self.sources_table.viewport().installEventFilter(self._sources_hover_filter)

        hdr = self.sources_table.horizontalHeader()
        hdr.setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        for center_col in (0, 3, 5, 6):
            h_it = self.sources_table.horizontalHeaderItem(center_col)
            if h_it is not None:
                h_it.setTextAlignment(Qt.AlignCenter)
        hdr.setMinimumSectionSize(54)
        hdr.setSectionResizeMode(0, QHeaderView.Fixed)
        self.sources_table.setColumnWidth(0, 58)
        hdr.setSectionResizeMode(1, QHeaderView.Stretch)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(4, QHeaderView.Stretch)
        hdr.setSectionResizeMode(5, QHeaderView.Fixed)
        self.sources_table.setColumnWidth(5, 136)
        hdr.setSectionResizeMode(6, QHeaderView.Fixed)
        self.sources_table.setColumnWidth(6, 136)

        self.sources_empty_state = EmptyState(
            "暂无匹配书源",
            "可清空筛选条件，或导入阅读 3.0 声明式 JSON 书源文件",
            icon_name="layers",
            action_text="导入阅读3.0书源",
            on_action=self._on_import_legado_clicked,
            secondary_text="清空筛选",
            on_secondary=lambda: self.source_filter_edit.setText(""),
            parent=self.sources_table_stack,
        )

        self.sources_table_stack.addWidget(self.sources_table)
        self.sources_table_stack.addWidget(self.sources_empty_state)
        lay.addWidget(self.sources_table_stack, 1)

        self._rebuild_sources_more_menu()
        return sec

    # ------------------------------------------------------------------ Signal Wiring
    def _wire_signals(self) -> None:
        # Discover section (方案 05)
        if hasattr(self.discover_sec, "open_book_requested"):
            self.discover_sec.open_book_requested.connect(self._on_discover_open_book)
        if hasattr(self.discover_sec, "cache_book_requested"):
            self.discover_sec.cache_book_requested.connect(self._on_discover_cache_book)
        if hasattr(self.discover_sec, "export_book_requested"):
            self.discover_sec.export_book_requested.connect(self._on_discover_export_book)
        if hasattr(self.discover_sec, "manage_sources_requested"):
            self.discover_sec.manage_sources_requested.connect(lambda: self.switch_section("ebook_sources"))

    def _wire_shelf_signals(self, shelf) -> None:
        if hasattr(shelf, "open_book_requested"):
            shelf.open_book_requested.connect(self._on_shelf_open_book)
        if hasattr(shelf, "cache_online_book_requested"):
            shelf.cache_online_book_requested.connect(self.cache_book_by_id)
        if hasattr(shelf, "export_book_requested"):
            shelf.export_book_requested.connect(self._on_shelf_export_books)
        if hasattr(shelf, "go_discover_requested"):
            shelf.go_discover_requested.connect(lambda: self.switch_section("ebook_discover"))

    def _wire_reflow_signals(self, reflow) -> None:
        reflow.back_requested.connect(lambda: self.switch_section("ebook_shelf"))
        if hasattr(reflow, "go_shelf_requested"):
            reflow.go_shelf_requested.connect(lambda: self.switch_section("ebook_shelf"))
        if hasattr(reflow, "go_discover_requested"):
            reflow.go_discover_requested.connect(lambda: self.switch_section("ebook_discover"))
        reflow.export_requested.connect(self._on_reflow_export_requested)
        reflow.cache_full_requested.connect(self._on_reflow_cache_full_requested)
        reflow.switch_source_requested.connect(self._on_reflow_switch_source_requested)
        if hasattr(reflow, "chapter_changed"):
            reflow.chapter_changed.connect(self._on_reflow_chapter_changed)
        if hasattr(reflow, "_chapter_watchdog_timer"):
            reflow._chapter_watchdog_timer.timeout.connect(self._on_reflow_chapter_stalled)
        if hasattr(reflow, "retry_open_requested"):
            reflow.retry_open_requested.connect(self._on_reflow_retry_open_requested)
        if hasattr(reflow, "page_turn_style_changed"):
            reflow.page_turn_style_changed.connect(self._on_reflow_turn_style_changed)

    def _on_reflow_turn_style_changed(self, style: str) -> None:
        pv = self.__dict__.get("pdf_view")
        if pv is not None and is_qt_valid(pv) and hasattr(pv, "set_page_turn_style"):
            pv.set_page_turn_style(style, persist=False)

    def _wire_pdf_signals(self, pdf) -> None:
        pdf.back_requested.connect(lambda: self.switch_section("ebook_shelf"))
        pdf.export_requested.connect(self._on_pdf_export_requested)
        if hasattr(pdf, "btn_export_txt"):
            disconnect_all(pdf.btn_export_txt.clicked)
            pdf.btn_export_txt.clicked.connect(lambda: self._on_pdf_export_requested("txt"))
        if hasattr(pdf, "btn_export_epub"):
            disconnect_all(pdf.btn_export_epub.clicked)
            pdf.btn_export_epub.clicked.connect(lambda: self._on_pdf_export_requested("epub"))
        if hasattr(pdf, "btn_export_page_md"):
            disconnect_all(pdf.btn_export_page_md.clicked)
            pdf.btn_export_page_md.clicked.connect(self._on_pdf_export_current_page_md)

    # ------------------------------------------------------------------ Toast & Helpers
    def _flash_toast(self, message: str, *, level: str | None = None, duration_ms: int = 2800) -> None:
        text = str(message or "").strip()
        if not text or self._shutting_down:
            return
        win = self.window()
        toast = getattr(win, "toast", None) if win is not None else None
        if toast is None and self._host is not None:
            toast = getattr(self._host, "toast", None)
        if toast is not None and hasattr(toast, "flash"):
            try:
                toast.flash(text, duration_ms=duration_ms, level=level)
            except (RuntimeError, AttributeError, TypeError) as exc:
                _log.debug("Toast 提示显示跳过: %s", exc)

    @staticmethod
    def _safe_close_session(sess: Any, *, context: str = "") -> None:
        if sess is None:
            return
        close_fn = getattr(sess, "close", None)
        if not callable(close_fn):
            return
        try:
            close_fn()
        except (RuntimeError, OSError, ValueError, AttributeError) as exc:
            _log.debug("关闭在线阅读会话跳过 (%s): %s", context or "cleanup", exc)

    @staticmethod
    def _safe_close_dialog(dlg: Any, *, hide_first: bool = False, label: str = "") -> None:
        if dlg is None:
            return
        try:
            if not is_qt_valid(dlg):
                return
            unbind = getattr(dlg, "_unbind_theme", None)
            if callable(unbind):
                unbind()
            shutdown_fn = getattr(dlg, "shutdown", None)
            if callable(shutdown_fn):
                shutdown_fn()
            if hide_first:
                dlg.hide()
                dlg.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
            dlg.close()
            dlg.deleteLater()
        except (RuntimeError, AttributeError) as exc:
            _log.debug("关闭电子书弹窗跳过 (%s): %s", label or "dialog", exc)

    def _retire_modal_dialog(self, attr_name: str, dlg: Any) -> None:
        if is_qt_valid(self) and getattr(self, attr_name, None) is dlg:
            setattr(self, attr_name, None)
        if dlg is not None and is_qt_valid(dlg):
            unbind = getattr(dlg, "_unbind_theme", None)
            if callable(unbind):
                unbind()
            shutdown_fn = getattr(dlg, "shutdown", None)
            if callable(shutdown_fn):
                try:
                    shutdown_fn()
                except (RuntimeError, OSError, ValueError, AttributeError) as exc:
                    _log.debug("释放弹窗资源跳过 (%s): %s", attr_name, exc)
            dlg.deleteLater()

    def _sync_discover_sources(self) -> None:
        refresh_fn = getattr(self.discover_sec, "refresh_sources", None)
        if not callable(refresh_fn):
            return
        try:
            refresh_fn()
        except (RuntimeError, AttributeError, OSError, ValueError) as exc:
            _log.debug("同步书城书源列表跳过: %s", exc)

    def _on_background_status_message(self, message: str) -> None:
        if self._shutting_down or not message:
            return
        status_lbl = self.__dict__.get("sources_status_lbl")
        if is_qt_valid(status_lbl):
            status_lbl.setText(message)
        rv = self.__dict__.get("reflow_view")
        if self._current_section == "ebook_reader" and rv is not None and is_qt_valid(rv) and self.reader_stack.currentWidget() is rv:
            if (
                not rv.loading_banner.isHidden()
                and getattr(rv, "_banner_level", "info") != "error"
            ):
                rv.loading_lbl.setText(message)

    def _refresh_shelf(self, *, select_book_id: str = "") -> None:
        if self._shutting_down:
            return
        shelf = self.__dict__.get("shelf_sec")
        if shelf is None or not is_qt_valid(shelf):
            return
        fn = getattr(shelf, "refresh_shelf", None)
        if not callable(fn):
            return
        try:
            fn(select_book_id=select_book_id)
        except TypeError:
            try:
                fn(select_book_id) if select_book_id else fn()
            except TypeError:
                fn()

    def _register_worker(self, worker: FnWorker) -> FnWorker:
        self._active_workers.add(worker)
        return worker

    def _retire_worker(self, worker: FnWorker | None, *, cancel: bool = False) -> None:
        if worker is None:
            return
        self._active_workers.discard(worker)
        self._bg_workers.discard(worker)
        if cancel:
            worker.cancel()
        disconnect_all(worker.done)
        release(worker)

    def _track_bg_worker(self, worker: FnWorker) -> None:
        self._active_workers.add(worker)
        self._bg_workers.add(worker)

    def _release_bg_worker(self, worker: FnWorker) -> None:
        self._retire_worker(worker, cancel=False)

    def _is_direct_or_public_item(self, item: dict[str, Any]) -> bool:
        kind = str(item.get("kind") or "").strip().lower()
        if kind in {"public", "public_provider", "opds", "direct", "file", "direct_file"}:
            return True
        if kind == "legado":
            return False
        if isinstance(item.get("catalog_item"), dict):
            return True
        sid = str(item.get("source_id") or item.get("provider_id") or "").strip().lower()
        if sid in _PUBLIC_PROVIDER_IDS:
            return True
        if sid:
            for src in self._sources_cache or self.hub.list_sources():
                if str(src.get("source_id") or "").strip().lower() == sid:
                    return str(src.get("kind") or "") in {"public_provider", "opds"}
        for url_key in ("download_url", "file_url", "url", "book_url", "source_url"):
            if _direct_url_extension(str(item.get(url_key) or "")):
                return True
        return False

    def _download_direct_or_public_item(
        self,
        item: dict[str, Any],
        stop: Callable[[], bool] | None,
        progress_cb: Callable[..., Any] | None = None,
    ) -> tuple[str, Path]:
        fmt_pref = _infer_preferred_download_format(item)
        direct_url = ""
        for key in ("download_url", "file_url", "url"):
            cand = str(item.get(key) or "").strip()
            if cand:
                direct_url = cand
                break
        book_url = str(item.get("book_url") or item.get("source_url") or "").strip()
        if not direct_url and _direct_url_extension(book_url):
            direct_url = book_url

        sid = str(item.get("source_id") or item.get("provider_id") or "").strip()
        can_use_public_hub = bool(
            not direct_url
            and (
                isinstance(item.get("catalog_item"), dict)
                or str(item.get("kind") or "").lower() in {"public", "public_provider", "opds"}
                or sid.lower() in _PUBLIC_PROVIDER_IDS
            )
        )
        if can_use_public_hub and hasattr(self.hub, "download_public_ebook"):
            try:
                return self.hub.download_public_ebook(
                    item,
                    self.store,
                    format_pref=fmt_pref,
                    progress_cb=progress_cb,
                    cancel=stop,
                )
            except Exception:
                if not book_url or not _direct_url_extension(book_url):
                    raise

        target_url = direct_url or book_url
        if not target_url:
            raise ValueError("缺少可下载的公开书籍文件地址")
        meta = _item_to_book_metadata(item)
        download_fn = _resolve_lazy_export("download_whole_file_book")
        return download_fn(
            target_url,
            meta,
            self.store,
            fmt=fmt_pref,
            referer=str(item.get("referer") or item.get("source_url") or target_url),
            proxy=getattr(self.hub, "_proxy", None),
            progress_cb=progress_cb,
            cancel=stop,
            fetch_fn=getattr(self.hub, "_fetch_fn", None),
        )

    def _export_stream_factory(self, payload: Any, store: Any) -> Any:
        eff_store = store if store is not None else self.store
        if isinstance(payload, dict) and self._is_direct_or_public_item(payload):
            return _PublicDownloadSessionAdapter(self._download_direct_or_public_item, payload, eff_store)
        return self.hub.open_online_session(payload, eff_store)

    # ------------------------------------------------------------------ Public API for StudioWindow
    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if "sources_sec" in self.__dict__:
            self._sync_sources_responsive_layout()
        if self._current_section == "ebook_discover" and hasattr(self.discover_sec, "ensure_initial_load"):
            self.discover_sec.ensure_initial_load()

    def hideEvent(self, event) -> None:  # noqa: N802
        rv = self.__dict__.get("reflow_view")
        if rv is not None and is_qt_valid(rv):
            rv.flush_progress()
        pv = self.__dict__.get("pdf_view")
        if pv is not None and is_qt_valid(pv):
            pv.flush_progress()
        super().hideEvent(event)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if "sources_sec" in self.__dict__:
            self._sync_sources_responsive_layout()

    def switch_section(self, key: str) -> None:
        norm = _SECTION_ALIASES.get(str(key or "").strip().lower(), "ebook_discover")
        if self._current_section == "ebook_reader" and norm != "ebook_reader":
            rv = self.__dict__.get("reflow_view")
            if rv is not None and is_qt_valid(rv):
                rv.flush_progress()
            pv = self.__dict__.get("pdf_view")
            if pv is not None and is_qt_valid(pv):
                pv.flush_progress()

        self._current_section = norm
        if norm == "ebook_shelf":
            target = self._ensure_shelf_sec()
        elif norm == "ebook_reader":
            if self.reader_stack.count() == 0:
                rv = self._ensure_reflow_view()
                self.reader_stack.setCurrentWidget(rv)
            target = self.reader_stack
        elif norm == "ebook_sources":
            target = self._ensure_sources_sec()
        else:
            target = self.discover_sec
        self.stack.setCurrentWidget(target)

        if norm == "ebook_discover":
            if hasattr(self.discover_sec, "ensure_initial_load"):
                self.discover_sec.ensure_initial_load()
        elif norm == "ebook_shelf":
            self._refresh_shelf()
        elif norm == "ebook_sources":
            self.refresh_sources()
            self._sync_sources_responsive_layout()

        self.section_changed.emit(norm)

    def current_section(self) -> str:
        return self._current_section

    def open_book_by_id(self, book_id: str, *, chapter_index: int = -1) -> None:
        bid = str(book_id or "").strip()
        if not bid or self._shutting_down:
            return
        row = self.store.get_book(bid)
        if not isinstance(row, dict):
            self._flash_toast("未在书架数据库中找到该书籍", level="warn")
            return

        self._cancel_open_worker()
        self._open_gen += 1
        title = str(row.get("title") or "未命名书籍")
        file_path_str = str(row.get("file_path") or "").strip()
        fmt = str(row.get("format_name") or row.get("format") or "").strip().lower().lstrip(".")
        file_path = Path(file_path_str) if file_path_str else None
        has_local_file = bool(file_path is not None and file_path.is_file())

        # 1. Native PDF reader (方案 09)
        if fmt == "pdf" or (has_local_file and file_path is not None and file_path.suffix.lower() == ".pdf"):
            if not has_local_file or file_path is None:
                self._flash_toast(f"PDF 文件不存在：《{title}》", level="err")
                return
            init_page = chapter_index if chapter_index >= 0 else None
            self.pdf_view.open_pdf(
                file_path,
                book_id=bid,
                title=title,
                store=self.store,
                initial_page=init_page,
            )
            self.reader_stack.setCurrentWidget(self.pdf_view)
            self.switch_section("ebook_reader")
            return

        # 2. Online streaming chapter book not yet 100% cached -> resume live EbookStreamSession with offline fallback
        source_url = str(row.get("source_url") or "").strip()
        total_ch = int(row.get("total_chapters") or 0)
        cached_ch = int(row.get("cached_chapter_count") or 0)
        status = str(row.get("status") or "").strip().lower()
        is_fully_offline = (status == "offline" and cached_ch > 0 and (total_ch <= 0 or cached_ch >= total_ch))

        if not has_local_file and source_url and not is_fully_offline:
            online_item = _book_row_to_online_item(row)
            self._open_online_item_internal(
                online_item,
                initial_chapter=(chapter_index if chapter_index >= 0 else None),
                fallback_book_id=bid,
            )
            return

        # 3. Local or offline-cached reflowable book (方案 03)
        self._active_online_item = _book_row_to_online_item(row) if source_url else None
        self._active_session = None
        init_ch = chapter_index if chapter_index >= 0 else None
        file_size = int(row.get("file_size") or 0)

        self.reader_stack.setCurrentWidget(self.reflow_view)
        self.switch_section("ebook_reader")

        if cached_ch > 0 or (has_local_file and file_size <= 8 * 1024 * 1024):
            try:
                doc = self.store.load_book_document(bid)
            except Exception as exc:
                self._flash_toast(f"打开《{title}》失败：{exc}", level="err")
                return
            if doc is None:
                self._flash_toast(f"无法读取《{title}》正文内容", level="err")
                return
            self.reflow_view.open_document(
                doc,
                book_id=bid,
                store=self.store,
                initial_chapter=init_ch,
            )
            if source_url:
                self.reflow_view.btn_switch_source.setVisible(True)
            return

        # Large uncached local file (> 8 MB) -> parse off the GUI thread
        self._open_gen += 1
        gen = self._open_gen
        self.reflow_view.title_lbl.setText(title)
        self.reflow_view.loading_lbl.setText(f"正在解析《{title}》章节结构…")
        self.reflow_view.loading_banner.show()

        store_ref = self.store

        def _parse_job(stop: Callable[[], bool]) -> BookDocument | None:
            if stop():
                return None
            return store_ref.load_book_document(bid)

        worker = self._register_worker(FnWorker(_parse_job, parent=None, abandon=True))
        self._open_worker = worker
        QObject.connect(
            worker,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda doc, err, g=gen, w=worker: self._on_local_doc_loaded(g, w, bid, title, init_ch, doc, err),
            Qt.QueuedConnection,
        )
        worker.start()

    def _on_local_doc_loaded(
        self,
        gen: int,
        worker: FnWorker,
        book_id: str,
        title: str,
        init_ch: int | None,
        doc: Any,
        error: Any,
    ) -> None:
        release(worker)
        if not is_qt_valid(self):
            return
        if self._open_worker is worker:
            self._open_worker = None
        self._retire_worker(worker, cancel=False)
        if self._shutting_down or gen != self._open_gen:
            return
        self.reflow_view.loading_banner.hide()
        if error is not None or doc is None:
            msg = str(error) if error is not None else "未能解析到有效章节"
            self._flash_toast(f"打开《{title}》失败：{msg}", level="err")
            return
        self.reflow_view.open_document(
            doc,
            book_id=book_id,
            store=self.store,
            initial_chapter=init_ch,
        )

    @staticmethod
    def _open_session_compat(
        hub_ref: Any,
        item: dict[str, Any],
        store_ref: Any,
        cancel: Callable[[], bool] | None = None,
    ) -> Any:
        fn = hub_ref.open_online_session
        try:
            sig = inspect.signature(fn)
            params = sig.parameters
            accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            if "cancel" in params or accepts_var_kw:
                return fn(item, store_ref, cancel=cancel)
        except (TypeError, ValueError):
            pass
        return fn(item, store_ref)

    def _stop_open_watchdog(self) -> None:
        if hasattr(self, "_open_watchdog_timer"):
            self._open_watchdog_timer.stop()
        self._open_watchdog_gen = 0
        self._open_watchdog_title = ""

    def _start_open_watchdog(self, gen: int, title: str) -> None:
        self._open_watchdog_gen = int(gen)
        self._open_watchdog_title = str(title or "在线书籍").strip() or "在线书籍"
        cur_iv = self._open_watchdog_timer.interval()
        timeout_ms = cur_iv if cur_iv != self._default_open_watchdog_ms else BOOK_OPEN_WATCHDOG_MS
        self._open_watchdog_timer.start(max(10, int(timeout_ms)))

    def _on_open_watchdog_timeout(self) -> None:
        if self._shutting_down:
            return
        gen = self._open_watchdog_gen
        title = self._open_watchdog_title or "在线书籍"
        if gen <= 0 or gen != self._open_gen:
            return
        self._open_gen += 1
        self._cancel_open_worker()
        reason = "书源连接超时，可点击换源或重试"
        self.reflow_view.show_book_open_error(title, reason)
        self._flash_toast(f"打开《{title}》超时：{reason}", level="warn")

    def _on_reflow_retry_open_requested(self) -> None:
        if self._shutting_down:
            return
        target = self._pending_open_item or self._active_online_item
        if isinstance(target, dict) and target:
            self.open_online_item(dict(target))

    def _activate_online_session(
        self,
        sess: Any,
        item: dict[str, Any],
        *,
        title: str,
        start_download: bool = False,
        initial_chapter: int | None = None,
    ) -> None:
        self._active_session = sess
        book_id = str(getattr(sess, "book_id", "") or "")
        enriched = dict(item)
        if book_id:
            enriched["book_id"] = book_id
        meta = getattr(sess, "metadata", None)
        if meta is not None:
            if getattr(meta, "source_id", ""):
                enriched["source_id"] = meta.source_id
            if getattr(meta, "source_name", ""):
                enriched["source_name"] = meta.source_name
            if getattr(meta, "source_url", ""):
                enriched["book_url"] = meta.source_url
        self._active_online_item = enriched

        self.reflow_view.open_stream_session(
            sess,
            store=self.store,
            initial_chapter=initial_chapter,
        )
        self.reader_stack.setCurrentWidget(self.reflow_view)
        self.switch_section("ebook_reader")
        self._refresh_shelf(select_book_id=book_id)

        if start_download:
            self.reflow_view.start_offline_cache()
            self._bind_reflow_cache_worker_watcher(book_id, title)

    def open_online_item(self, item: dict[str, Any], *, start_download: bool = False) -> None:
        if not isinstance(item, dict) or self._shutting_down:
            return
        self._open_online_item_internal(item, start_download=start_download)

    def _open_online_item_internal(
        self,
        item: dict[str, Any],
        *,
        start_download: bool = False,
        initial_chapter: int | None = None,
        fallback_book_id: str = "",
    ) -> None:
        self._cancel_open_worker()
        self._open_gen += 1
        gen = self._open_gen

        norm_item = dict(item)
        self._pending_open_item = dict(norm_item)
        title = str(norm_item.get("title") or "在线书籍").strip()
        source_name = str(norm_item.get("source_name") or "").strip()

        # Check if already downloaded as a valid local file in store
        existing_bid = str(norm_item.get("book_id") or "").strip()
        if existing_bid:
            existing_row = self.store.get_book(existing_bid)
            if isinstance(existing_row, dict):
                fp = str(existing_row.get("file_path") or "").strip()
                if fp and Path(fp).is_file():
                    self.open_book_by_id(
                        existing_bid,
                        chapter_index=(initial_chapter if initial_chapter is not None else -1),
                    )
                    return

        self.reader_stack.setCurrentWidget(self.reflow_view)
        self.switch_section("ebook_reader")
        self.reflow_view.show_book_opening_state(title, source_name=source_name)
        self._start_open_watchdog(gen, title)

        is_direct = self._is_direct_or_public_item(norm_item)
        item_kind = str(norm_item.get("kind") or "").strip().lower()

        if is_direct:
            last_emit = [0.0]
            shutdown_ev = self._shutdown_event
            hub_ref = self.hub
            store_ref = self.store

            def _direct_job(stop: Callable[[], bool]) -> tuple[Any, Any, Any]:
                def _on_dl_prog(done_b: int, total_b: int, _label: str = "") -> None:
                    if shutdown_ev.is_set() or stop():
                        return
                    now = time.monotonic()
                    if now - last_emit[0] < 0.18 and done_b < total_b:
                        return
                    last_emit[0] = now
                    try:
                        if total_b > 0:
                            pct = min(100, int((done_b * 100) / max(1, total_b)))
                            self._status_message.emit(f"正在下载并校验《{title}》 ({pct}%)…")
                        else:
                            kb = max(1, int(done_b // 1024))
                            self._status_message.emit(f"正在下载并校验《{title}》 ({kb} KB)…")
                    except RuntimeError:
                        pass

                try:
                    bid, fpath = self._download_direct_or_public_item(norm_item, stop, progress_cb=_on_dl_prog)
                except Exception as dl_exc:
                    if (
                        item_kind != "legado"
                        and not stop()
                        and str(norm_item.get("title") or "").strip()
                        and hasattr(hub_ref, "open_online_session")
                    ):
                        try:
                            sess = self._open_session_compat(hub_ref, norm_item, store_ref, cancel=stop)
                            if sess is not None:
                                return ("__fallback_stream__", sess, norm_item)
                        except (OSError, ValueError, RuntimeError, LookupError, TypeError, InterruptedError) as fb_exc:
                            _log.debug("公版直链回退在线章节流失败 (%s): %s", title, fb_exc)
                    raise dl_exc

                preloaded_doc: BookDocument | None = None
                if fpath.suffix.lower() != ".pdf" and not stop():
                    preloaded_doc = store_ref.load_book_document(bid)
                return bid, fpath, preloaded_doc

            worker = self._register_worker(FnWorker(_direct_job, parent=None, abandon=True))
            self._open_worker = worker
            QObject.connect(
                worker,
                SIGNAL("done(PyObject,PyObject)"),
                self,
                lambda res, err, g=gen, w=worker: self._on_direct_book_opened(
                    g, w, title, initial_chapter, res, err, start_download=start_download
                ),
                Qt.QueuedConnection,
            )
            worker.start()
            return

        # Legado chaptered full-book streaming session
        hub_ref = self.hub
        store_ref = self.store

        def _legado_job(stop: Callable[[], bool]) -> tuple[Any, BookDocument | None]:
            if stop():
                return None, None
            try:
                sess = self._open_session_compat(hub_ref, norm_item, store_ref, cancel=stop)
                return sess, None
            except Exception:
                if fallback_book_id:
                    cached_doc = store_ref.load_book_document(fallback_book_id)
                    if cached_doc is not None and cached_doc.chapters:
                        return None, cached_doc
                raise

        worker = self._register_worker(FnWorker(_legado_job, parent=None, abandon=True))
        self._open_worker = worker
        QObject.connect(
            worker,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, g=gen, w=worker: self._on_online_session_opened(
                g,
                w,
                norm_item,
                title,
                start_download,
                initial_chapter,
                fallback_book_id,
                res,
                err,
            ),
            Qt.QueuedConnection,
        )
        worker.start()

    def _on_direct_book_opened(
        self,
        gen: int,
        worker: FnWorker,
        title: str,
        initial_chapter: int | None,
        result: Any,
        error: Any,
        *,
        start_download: bool = False,
    ) -> None:
        release(worker)
        is_fallback_stream = (
            error is None
            and isinstance(result, tuple)
            and len(result) == 3
            and result[0] == "__fallback_stream__"
        )
        if not is_qt_valid(self):
            if is_fallback_stream:
                EbookHubPage._safe_close_session(result[1], context="stale_direct_fallback")
            return
        if self._open_watchdog_gen == gen:
            self._stop_open_watchdog()
        if self._open_worker is worker:
            self._open_worker = None
        self._retire_worker(worker, cancel=False)

        if self._shutting_down or gen != self._open_gen:
            if is_fallback_stream:
                self._safe_close_session(result[1], context="stale_direct_fallback")
            return

        if is_fallback_stream:
            sess = result[1]
            fb_item = result[2] if isinstance(result[2], dict) else (self._pending_open_item or {})
            if sess is not None:
                self._activate_online_session(
                    sess,
                    fb_item,
                    title=title,
                    start_download=start_download,
                    initial_chapter=initial_chapter,
                )
                self._flash_toast(f"已切换在线章节流打开《{title}》", level="ok")
                return

        if error is not None or not isinstance(result, tuple) or len(result) != 3:
            msg = str(error) if error is not None else "下载校验未通过"
            self.reflow_view.show_book_open_error(title, msg)
            self._flash_toast(f"打开《{title}》失败：{msg}", level="err")
            return

        self.reflow_view.loading_banner.hide()
        book_id, final_path, preloaded_doc = result
        self._refresh_shelf(select_book_id=book_id)

        if Path(final_path).suffix.lower() == ".pdf":
            self.pdf_view.open_pdf(
                final_path,
                book_id=book_id,
                title=title,
                store=self.store,
                initial_page=initial_chapter,
            )
            self.reader_stack.setCurrentWidget(self.pdf_view)
        else:
            doc = preloaded_doc if preloaded_doc is not None else self.store.load_book_document(book_id)
            if doc is None:
                self.reflow_view.show_book_open_error(title, "无法解析电子书正文内容")
                self._flash_toast(f"解析《{title}》失败", level="err")
                return
            self.reflow_view.open_document(
                doc,
                book_id=book_id,
                store=self.store,
                initial_chapter=initial_chapter,
            )
            self.reader_stack.setCurrentWidget(self.reflow_view)

        self.switch_section("ebook_reader")
        self._flash_toast(f"已下载并打开《{title}》", level="ok")

    def _on_online_session_opened(
        self,
        gen: int,
        worker: FnWorker,
        item: dict[str, Any],
        title: str,
        start_download: bool,
        initial_chapter: int | None,
        fallback_book_id: str,
        result: Any,
        error: Any,
    ) -> None:
        release(worker)
        sess = result[0] if isinstance(result, tuple) and len(result) == 2 else None
        fallback_doc = result[1] if isinstance(result, tuple) and len(result) == 2 else None
        if not is_qt_valid(self):
            EbookHubPage._safe_close_session(sess, context="stale_online_open")
            return
        if self._open_watchdog_gen == gen:
            self._stop_open_watchdog()
        if self._open_worker is worker:
            self._open_worker = None
        self._retire_worker(worker, cancel=False)

        if self._shutting_down or gen != self._open_gen:
            self._safe_close_session(sess, context="stale_online_open")
            return

        if error is not None or (sess is None and fallback_doc is None):
            msg = str(error) if error is not None else "未获取到可用章节目录"
            self.reflow_view.show_book_open_error(title, msg)
            self._flash_toast(f"打开《{title}》失败：{msg}", level="err")
            return

        if sess is None and fallback_doc is not None:
            self.reflow_view.loading_banner.hide()
            self._active_session = None
            self._active_online_item = dict(item)
            self.reflow_view.open_document(
                fallback_doc,
                book_id=fallback_book_id,
                store=self.store,
                initial_chapter=initial_chapter,
            )
            self.reflow_view.btn_switch_source.setVisible(True)
            self.reader_stack.setCurrentWidget(self.reflow_view)
            self.switch_section("ebook_reader")
            self._flash_toast("书源暂不可达，已打开本地已缓存章节", level="warn")
            return

        self._activate_online_session(
            sess,
            item,
            title=title,
            start_download=start_download,
            initial_chapter=initial_chapter,
        )

    def import_and_open_paths(self, paths: list[str | Path]) -> None:
        clean_paths = [Path(p) for p in (paths or ()) if p]
        if not clean_paths or self._shutting_down:
            return
        self._cancel_open_worker()
        self._open_gen += 1
        if self._import_worker is not None:
            self._retire_worker(self._import_worker, cancel=True)
            self._import_worker = None

        store_ref = self.store

        def _import_job(stop: Callable[[], bool]) -> list[str]:
            import_fn = _resolve_lazy_export("import_local_ebooks")
            return import_fn(clean_paths, store_ref, cancel=stop)

        worker = self._register_worker(FnWorker(_import_job, parent=None, abandon=True))
        self._import_worker = worker
        QObject.connect(
            worker,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda ids, err, w=worker: self._on_paths_imported_and_open(w, ids, err, open_after=True),
            Qt.QueuedConnection,
        )
        worker.start()

    def _on_paths_imported_and_open(
        self,
        worker: FnWorker,
        book_ids: Any,
        error: Any,
        *,
        open_after: bool = True,
        export_after: bool = False,
    ) -> None:
        release(worker)
        if not is_qt_valid(self):
            return
        if self._import_worker is worker:
            self._import_worker = None
        self._retire_worker(worker, cancel=False)
        if self._shutting_down:
            return
        if error is not None:
            self._flash_toast(f"导入本地电子书失败：{error}", level="err")
            return
        ids = [str(x) for x in (book_ids or ()) if x]
        if not ids:
            self._flash_toast("未找到受支持的电子书文件", level="warn")
            return

        self._refresh_shelf(select_book_id=ids[0])
        if len(ids) == 1:
            row = self.store.get_book(ids[0]) or {}
            self._flash_toast(f"已导入《{row.get('title') or '电子书'}》", level="ok")
        else:
            self._flash_toast(f"已导入 {len(ids)} 本电子书", level="ok")

        if export_after:
            rows = [r for r in (self.store.get_book(bid) for bid in ids) if isinstance(r, dict)]
            if rows:
                self.open_export_dialog(rows, initial_format="epub")
            return

        if open_after:
            self.open_book_by_id(ids[0])

    def search_books(self, query: str) -> None:
        kw = str(query or "").strip()
        self.switch_section("ebook_discover")
        if hasattr(self.discover_sec, "search_edit"):
            self.discover_sec.search_edit.setText(kw)
        if kw and hasattr(self.discover_sec, "run_search"):
            self.discover_sec.run_search(kw)

    def focus_search(self) -> None:
        sec = self._current_section
        if sec == "ebook_discover" and hasattr(self.discover_sec, "focus_search"):
            self.discover_sec.focus_search()
        elif sec == "ebook_shelf" and hasattr(self.shelf_sec, "focus_search"):
            self.shelf_sec.focus_search()
        elif sec == "ebook_sources":
            self.source_filter_edit.setFocus()
            self.source_filter_edit.selectAll()
        elif sec == "ebook_reader":
            if self.reader_stack.currentWidget() is self.pdf_view:
                self.pdf_view.search_edit.setFocus()
                self.pdf_view.search_edit.selectAll()
            else:
                self.reflow_view.btn_toc.setChecked(True)
                self.reflow_view.drawer_tabs.set_current("search", emit=True)
                self.reflow_view.search_edit.setFocus()
                self.reflow_view.search_edit.selectAll()

    def _cancel_open_worker(self) -> None:
        self._stop_open_watchdog()
        if self._open_worker is not None:
            self._retire_worker(self._open_worker, cancel=True)
            self._open_worker = None

    def shutdown(self) -> None:
        rv = self.__dict__.get("reflow_view")
        if rv is not None and is_qt_valid(rv):
            try:
                rv.flush_progress()
            except (RuntimeError, OSError, ValueError, AttributeError, sqlite3.Error) as exc:
                _log.debug("关闭前刷新重排阅读进度跳过: %s", exc)
        pv = self.__dict__.get("pdf_view")
        if pv is not None and is_qt_valid(pv):
            try:
                pv.flush_progress()
            except (RuntimeError, OSError, ValueError, AttributeError, sqlite3.Error) as exc:
                _log.debug("关闭前刷新 PDF 阅读进度跳过: %s", exc)

        self._shutting_down = True
        self._shutdown_event.set()
        self._stop_open_watchdog()
        self._open_gen += 1
        self._switch_src_gen += 1
        self._probe_gen += 1

        for attr in ("_open_worker", "_probe_worker", "_import_worker", "_switch_src_worker"):
            w = getattr(self, attr, None)
            if w is not None:
                self._retire_worker(w, cancel=True)
                setattr(self, attr, None)

        for bg_w in list(self._bg_workers):
            self._retire_worker(bg_w, cancel=True)
        self._bg_workers.clear()

        for active_w in list(self._active_workers):
            self._retire_worker(active_w, cancel=True)
        self._active_workers.clear()
        self._caching_keys.clear()

        for dlg_attr in ("_last_export_dialog", "_last_source_dialog"):
            dlg = getattr(self, dlg_attr, None)
            if dlg is not None:
                self._safe_close_dialog(dlg, hide_first=True, label=dlg_attr)
                setattr(self, dlg_attr, None)

        self._clear_sources_table_widgets()

        unbind = getattr(self, "_unbind_theme", None)
        if callable(unbind):
            unbind()

        for attr in ("reflow_view", "pdf_view", "discover_sec", "shelf_sec", "cover_pool"):
            sub = self.__dict__.get(attr)
            if sub is None:
                continue
            fn = getattr(sub, "shutdown", None)
            if callable(fn):
                try:
                    fn()
                except (RuntimeError, OSError, ValueError, AttributeError) as exc:
                    _log.debug("关闭电子书子模块跳过 (%s): %s", type(sub).__name__, exc)

        if self._active_session is not None:
            self._safe_close_session(self._active_session, context="shutdown")
            self._active_session = None

        if self.store is not None:
            try:
                if self._owns_custom_store:
                    close_fn = getattr(self.store, "close", None)
                    if callable(close_fn):
                        close_fn()
                else:
                    detach_live_ebook_stores_for_path(getattr(self.store, "db_path", None))
            except (sqlite3.Error, OSError, RuntimeError, AttributeError) as exc:
                _log.debug("释放电子书数据库句柄跳过: %s", exc)

    def closeEvent(self, event) -> None:  # noqa: N802
        rv = self.__dict__.get("reflow_view")
        if rv is not None and is_qt_valid(rv):
            rv.flush_progress()
        pv = self.__dict__.get("pdf_view")
        if pv is not None and is_qt_valid(pv):
            pv.flush_progress()
        super().closeEvent(event)

    # ------------------------------------------------------------------ End-to-End Sub-Page Signal Handlers
    def _on_discover_open_book(self, item: Any) -> None:
        if isinstance(item, dict):
            self.open_online_item(item, start_download=False)

    def _on_discover_cache_book(self, item: Any) -> None:
        if isinstance(item, dict):
            self.cache_online_item(item)

    def _on_discover_export_book(self, payload: Any, preset_fmt: str = "") -> None:
        fmt = str(preset_fmt or "").strip().lower()
        item = payload
        if isinstance(payload, tuple) and len(payload) == 2 and isinstance(payload[0], dict):
            item, fmt = payload[0], str(payload[1] or fmt).strip().lower()
        if isinstance(item, dict):
            self.open_export_dialog([item], initial_format=(fmt or "epub"))

    def _on_shelf_open_book(self, book_id: str, chapter_index: int = -1) -> None:
        self.open_book_by_id(book_id, chapter_index=int(chapter_index))

    def _on_shelf_export_books(self, book_ids: list[str], preset_fmt: str = "") -> None:
        entries: list[Any] = []
        pv = self.__dict__.get("pdf_view")
        for bid in book_ids or ():
            clean_id = str(bid or "").strip()
            if not clean_id:
                continue
            if (
                pv is not None
                and is_qt_valid(pv)
                and pv.current_book_id == clean_id
                and pv.page_count > 0
            ):
                entries.append(self._build_enriched_pdf_document(clean_id))
                continue
            row = self.store.get_book(clean_id)
            if isinstance(row, dict):
                entries.append(row)

        if not entries:
            sel_id = ""
            shelf = self.__dict__.get("shelf_sec")
            if shelf is not None and hasattr(shelf, "selected_book_id"):
                sel_id = str(shelf.selected_book_id() or "").strip()
            if sel_id:
                row = self.store.get_book(sel_id)
                if isinstance(row, dict):
                    entries.append(row)
        if not entries:
            entries = list(self.store.list_books())

        if not entries:
            self._flash_toast("书架暂无可导出的藏书", level="warn")
            return
        self.open_export_dialog(entries, initial_format=(str(preset_fmt or "").strip().lower() or "epub"))

    # ------------------------------------------------------------------ Background Full-Book Offline Caching
    def cache_online_item(self, item: dict[str, Any]) -> None:
        if not isinstance(item, dict) or self._shutting_down:
            return
        norm_item = dict(item)
        title = str(norm_item.get("title") or "在线书籍").strip()
        cache_key = "|".join(
            (
                str(norm_item.get("book_id") or ""),
                str(norm_item.get("source_id") or ""),
                str(norm_item.get("book_url") or norm_item.get("source_url") or title),
            )
        )
        if cache_key in self._caching_keys:
            self._flash_toast(f"《{title}》正在后台缓存中", level="info")
            return
        self._caching_keys.add(cache_key)
        self._flash_toast(f"开始后台离线缓存《{title}》…", level="info")

        is_direct = self._is_direct_or_public_item(norm_item)

        hub_ref = self.hub
        store_ref = self.store

        def _cache_job(stop: Callable[[], bool]) -> str:
            if is_direct:
                bid, _fpath = self._download_direct_or_public_item(norm_item, stop)
                store_ref.set_book_status(bid, "offline")
                return bid
            sess = hub_ref.open_online_session(norm_item, store_ref)
            try:
                doc = sess.download_full_book(max_workers=6, cancel=stop)
                bid = str(getattr(sess, "book_id", "") or doc.metadata.book_id or "")
                if bid:
                    store_ref.set_book_status(bid, "offline", total_chapters=len(doc.chapters))
                return bid
            finally:
                sess.close()

        worker = FnWorker(_cache_job, parent=None, abandon=True)
        self._track_bg_worker(worker)
        QObject.connect(
            worker,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda bid, err, k=cache_key, t=title, w=worker: self._on_background_cache_done(k, t, w, bid, err),
            Qt.QueuedConnection,
        )
        worker.start()

    def cache_book_by_id(self, book_id: str) -> None:
        bid = str(book_id or "").strip()
        if not bid or self._shutting_down:
            return
        # If currently active in reflow_view with a live stream session, delegate & watch completion
        rv = self.__dict__.get("reflow_view")
        if (
            rv is not None
            and is_qt_valid(rv)
            and rv.current_book_id == bid
            and getattr(rv, "_session", None) is not None
        ):
            row = self.store.get_book(bid) or {}
            title = str(row.get("title") or "当前书籍")
            if getattr(rv, "_cache_worker", None) is None:
                rv.start_offline_cache()
            self._bind_reflow_cache_worker_watcher(bid, title)
            return

        row = self.store.get_book(bid)
        if not isinstance(row, dict):
            return
        if str(row.get("status") or "").lower() == "offline":
            total_ch = int(row.get("total_chapters") or 0)
            cached_ch = int(row.get("cached_chapter_count") or 0)
            fp = str(row.get("file_path") or "").strip()
            if (fp and Path(fp).is_file()) or (total_ch > 0 and cached_ch >= total_ch):
                self._flash_toast(f"《{row.get('title') or '该书'}》已完成全本离线缓存", level="ok")
                self._refresh_shelf(select_book_id=bid)
                return

        online_item = _book_row_to_online_item(row)
        if not online_item.get("book_url"):
            self._flash_toast("该书籍未关联在线书源地址", level="warn")
            return
        self.cache_online_item(online_item)

    def _on_reflow_cache_full_requested(self) -> None:
        QTimer.singleShot(0, self, self._sync_reflow_cache_request)

    def _sync_reflow_cache_request(self) -> None:
        if self._shutting_down:
            return
        bid = self.reflow_view.current_book_id
        title = str(self.reflow_view.title_lbl.text() or "当前书籍")
        cw = getattr(self.reflow_view, "_cache_worker", None)
        if cw is not None:
            self._bind_reflow_cache_worker_watcher(bid, title)
            return
        if bid:
            self.cache_book_by_id(bid)

    def _bind_reflow_cache_worker_watcher(self, book_id: str, title: str) -> None:
        cw = getattr(self.reflow_view, "_cache_worker", None)
        if cw is None or getattr(cw, "_og_hub_watched", False):
            return
        cw._og_hub_watched = True
        QObject.connect(
            cw,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, bid=book_id, t=title, w=cw: self._on_reflow_internal_cache_finished(
                bid, t, res, err, worker=w
            ),
            Qt.QueuedConnection,
        )

    def _on_reflow_internal_cache_finished(
        self,
        book_id: str,
        title: str,
        result: Any,
        error: Any,
        *,
        worker: FnWorker | None = None,
    ) -> None:
        release(worker)
        if not is_qt_valid(self) or self._shutting_down:
            return
        if error is not None:
            self._flash_toast(f"离线缓存《{title}》未完成：{error}", level="err")
            return
        if book_id:
            total_ch = len(getattr(result, "chapters", ()) or ()) if result is not None else None
            self.store.set_book_status(book_id, "offline", total_chapters=total_ch)
        self._refresh_shelf(select_book_id=book_id)
        self._flash_toast(f"已完成《{title}》全本离线缓存", level="ok")

    def _on_background_cache_done(
        self,
        cache_key: str,
        title: str,
        worker: FnWorker,
        book_id: Any,
        error: Any,
    ) -> None:
        release(worker)
        if not is_qt_valid(self):
            return
        self._caching_keys.discard(cache_key)
        self._release_bg_worker(worker)
        if self._shutting_down:
            return
        if error is not None:
            self._flash_toast(f"离线缓存《{title}》失败：{error}", level="err")
            return
        bid = str(book_id or "")
        self._refresh_shelf(select_book_id=bid)
        self._flash_toast(f"已离线缓存《{title}》", level="ok")

    # ------------------------------------------------------------------ Multi-Format Export Wiring
    def open_export_dialog(
        self,
        books: Sequence[Any] | Any,
        *,
        initial_format: str = "epub",
        initial_mode: str = "full",
    ) -> EbookExportDialog:
        if self._last_export_dialog is not None:
            self._safe_close_dialog(self._last_export_dialog, label="export_dialog")
            self._last_export_dialog = None

        clean_fmt = str(initial_format or "epub").strip().lower().lstrip(".")
        if clean_fmt == "html5":
            clean_fmt = "html"
        if clean_fmt not in {"txt", "pdf", "epub", "azw3", "mobi", "md", "html", "fb2"}:
            clean_fmt = "epub"

        dlg_cls = _resolve_lazy_export("EbookExportDialog")
        dlg = dlg_cls(
            books,
            store=self.store,
            stream_factory=self._export_stream_factory,
            parent=self,
            initial_format=clean_fmt,
            initial_mode=initial_mode,
        )
        dlg.setModal(True)
        audit_ebook_horizontal_sliders(dlg)
        dlg.export_completed.connect(self._on_export_dialog_completed)
        self._last_export_dialog = dlg
        if hasattr(dlg, "finished"):
            dlg.finished.connect(
                lambda _res=0, d=dlg: self._retire_modal_dialog("_last_export_dialog", d)
            )
        dlg.open()
        return dlg

    def _on_export_dialog_completed(self, paths: list[str]) -> None:
        count = len(paths or ())
        if count == 1:
            self._flash_toast(f"导出完成：{Path(paths[0]).name}", level="ok")
        elif count > 1:
            self._flash_toast(f"批量导出完成：共生成 {count} 个文件", level="ok")
        self._refresh_shelf()

    def _on_reflow_export_requested(self) -> None:
        doc = self.reflow_view.current_document()
        if doc is not None:
            self.open_export_dialog([doc], initial_format="epub")
            return
        sess = getattr(self.reflow_view, "_session", None) or self._active_session
        bid = self.reflow_view.current_book_id
        if sess is not None:
            payload = dict(self._active_online_item or {})
            payload["book_id"] = bid or str(getattr(sess, "book_id", "") or "")
            payload["session"] = sess
            if not payload.get("title"):
                payload["title"] = str(self.reflow_view.title_lbl.text() or "在线书籍")
            self.open_export_dialog([payload], initial_format="epub")
            return
        if bid:
            row = self.store.get_book(bid)
            if isinstance(row, dict):
                self.open_export_dialog([row], initial_format="epub")
                return
        self._flash_toast("当前没有已打开的书籍可导出", level="warn")

    def _build_enriched_pdf_document(self, book_id: str = "") -> BookDocument:
        doc = self.pdf_view.build_reflow_book_document()
        bid = str(book_id or self.pdf_view.current_book_id or "").strip()
        if bid:
            row = self.store.get_book(bid)
            if isinstance(row, dict):
                meta = self.store._metadata_from_book_dict(row)
                doc.metadata = replace(
                    meta,
                    title=meta.title or doc.metadata.title,
                    book_id=bid,
                    format_hint="pdf",
                )
        return doc

    def _on_pdf_export_requested(self, fmt: str = "pdf") -> None:
        if self.pdf_view.page_count <= 0:
            self._flash_toast("请先打开 PDF 文档后再导出", level="warn")
            return
        doc = self._build_enriched_pdf_document()
        self.open_export_dialog([doc], initial_format=(str(fmt or "pdf").strip().lower() or "pdf"))

    def _on_pdf_export_current_page_md(self) -> None:
        if self.pdf_view.page_count <= 0:
            self._flash_toast("请先打开 PDF 文档后再导出", level="warn")
            return
        page_no = self.pdf_view.current_page_index + 1
        paras = self.pdf_view.current_page_reflow_paragraphs()
        body = "\n\n".join(paras) if paras else "当前页未提取到可重排文本。"
        base_doc = self._build_enriched_pdf_document()
        page_meta = replace(
            base_doc.metadata,
            title=f"{base_doc.metadata.title} - 第{page_no}页",
        )
        page_doc = BookDocument(
            metadata=page_meta,
            chapters=[
                ChapterNode(
                    index=0,
                    title=f"第 {page_no} 页",
                    content_text=body,
                )
            ],
        )
        self.open_export_dialog([page_doc], initial_format="md")

    def _open_batch_export_dialog(self, preset_fmt: str = "epub") -> None:
        books: list[Any] = list(self.store.list_books())
        rv = self.__dict__.get("reflow_view")
        pv = self.__dict__.get("pdf_view")
        if not books and rv is not None and is_qt_valid(rv) and rv.current_document() is not None:
            books = [rv.current_document()]
        elif not books and pv is not None and is_qt_valid(pv) and pv.page_count > 0:
            books = [self._build_enriched_pdf_document()]
        self.open_export_dialog(books, initial_format=preset_fmt)

    def _on_pick_local_files_for_transcode(self) -> None:
        exts = " ".join(f"*{e}" for e in sorted(SUPPORTED_EBOOK_EXTS))
        files, _ = QFileDialog.getOpenFileNames(
            self,
            "选择要转换格式的本地电子书",
            str(_settings.default_download_dir()),
            f"电子书文件 ({exts});;全部文件 (*.*)",
        )
        if not files:
            return
        if self._import_worker is not None:
            self._retire_worker(self._import_worker, cancel=True)
            self._import_worker = None

        clean_paths = [Path(f) for f in files if f]
        store_ref = self.store

        def _job(stop: Callable[[], bool]) -> list[str]:
            import_fn = _resolve_lazy_export("import_local_ebooks")
            return import_fn(clean_paths, store_ref, cancel=stop)

        worker = self._register_worker(FnWorker(_job, parent=None, abandon=True))
        self._import_worker = worker
        QObject.connect(
            worker,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda ids, err, w=worker: self._on_paths_imported_and_open(
                w, ids, err, open_after=False, export_after=True
            ),
            Qt.QueuedConnection,
        )
        worker.start()

    # ------------------------------------------------------------------ Alternative Source Switching (换源)
    match_chapter_index = staticmethod(match_chapter_index)

    def _has_online_switch_context(self) -> bool:
        sess = getattr(self.reflow_view, "_session", None) or self._active_session
        if sess is not None:
            return True
        active_item = self._active_online_item or self._pending_open_item
        return isinstance(active_item, dict) and bool(active_item.get("title") or active_item.get("book_url"))

    def inspect_current_chapter_health(self, chapter_index: int | None = None) -> tuple[bool, str]:
        """Inspect currently loaded chapter content for garbled, Cloudflare-shell, or empty bodies."""
        if not self._has_online_switch_context():
            return True, ""
        idx = self.reflow_view.current_chapter_index if chapter_index is None else int(chapter_index)
        loaded_map = getattr(self.reflow_view, "_loaded_chapters", None)
        ch_node = loaded_map.get(idx) if isinstance(loaded_map, dict) else None
        if ch_node is None:
            doc = self.reflow_view.current_document()
            chapters = getattr(doc, "chapters", None) if doc is not None else None
            if isinstance(chapters, Sequence) and 0 <= idx < len(chapters):
                ch_node = chapters[idx]
        if ch_node is None:
            return True, ""
        body_text = str(getattr(ch_node, "content_text", "") or "")
        body_html = str(getattr(ch_node, "content_html", "") or "")
        invalid_fn = _resolve_lazy_export("is_invalid_chapter_content")
        invalid, reason = invalid_fn(body_text, body_html)
        if invalid:
            return False, reason
        trial_fn = _resolve_lazy_export("is_trial_or_truncated_text")
        if trial_fn(body_text):
            return False, "当前章节存在乱码或试读截断"
        return True, ""

    def prompt_source_switch(self, reason: str = "") -> None:
        """Surface an actionable source-switch banner trigger in the reader when a chapter stalls or garbles."""
        if self._shutting_down or not is_qt_valid(self.reflow_view):
            return
        msg_reason = str(reason or "当前书源返回异常正文").strip()
        self.reflow_view._banner_level = "error"
        if hasattr(self.reflow_view, "_apply_loading_banner_style"):
            self.reflow_view._apply_loading_banner_style()
        self.reflow_view.loading_lbl.setText(f"{msg_reason}，可点击「换源」切换备用书源")
        if hasattr(self.reflow_view, "_set_banner_actions_visible"):
            self.reflow_view._set_banner_actions_visible(retry=True, switch=True, retry_label="重试本章")
        if hasattr(self.reflow_view, "btn_switch_source"):
            self.reflow_view.btn_switch_source.setVisible(True)
        self.reflow_view.loading_banner.show()

    def _on_reflow_chapter_changed(self, chapter_idx: int) -> None:
        if self._shutting_down or not self._has_online_switch_context():
            return
        healthy, reason = self.inspect_current_chapter_health(chapter_idx)
        if not healthy:
            self.prompt_source_switch(reason)

    def _on_reflow_chapter_stalled(self) -> None:
        if self._shutting_down or not self._has_online_switch_context():
            return
        if hasattr(self.reflow_view, "btn_switch_source"):
            self.reflow_view.btn_switch_source.setVisible(True)
        if hasattr(self.reflow_view, "btn_banner_switch"):
            self.reflow_view.btn_banner_switch.setVisible(True)

    @staticmethod
    def _query_alternative_sources(
        hub: EbookHubService,
        title: str,
        author: str,
        exclude_source_id: str,
        *,
        current_chapter_title: str = "",
        current_chapter_idx: int = 0,
        pre_attached: Sequence[dict[str, Any]] = (),
        cancel: Callable[[], bool] | None = None,
    ) -> list[dict[str, Any]]:
        clean_title = str(title or "").strip()
        clean_author = str(author or "").strip()
        clean_ch_title = str(current_chapter_title or "").strip()
        safe_ch_idx = max(0, int(current_chapter_idx or 0))
        excl_sid = str(exclude_source_id or "").strip()

        # 1. Prefer hub.find_alternate_book_sources(title, author, current_chapter_title, current_chapter_idx, exclude_source_id)
        alt_finder = getattr(hub, "find_alternate_book_sources", None)
        if callable(alt_finder):
            sig = inspect.signature(alt_finder)
            params = sig.parameters
            accepts_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            kw: dict[str, Any] = {}
            if "pre_attached" in params or accepts_kw:
                kw["pre_attached"] = pre_attached
            if "cancel" in params or accepts_kw:
                kw["cancel"] = cancel
            raw_res = alt_finder(
                clean_title,
                clean_author,
                clean_ch_title,
                safe_ch_idx,
                excl_sid,
                **kw,
            )
            return [
                dict(it)
                for it in (raw_res or ())
                if isinstance(it, dict) and str(it.get("source_id") or "") != excl_sid
            ]

        # 2. Compatibility fallback for hub.find_alternative_sources(title, author, exclude_source_id)
        finder = getattr(hub, "find_alternative_sources", None)
        if callable(finder):
            sig = inspect.signature(finder)
            params = sig.parameters
            accepts_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            kw2: dict[str, Any] = {}
            if "current_chapter_title" in params or accepts_kw:
                kw2["current_chapter_title"] = clean_ch_title
            if "current_chapter_idx" in params or accepts_kw:
                kw2["current_chapter_idx"] = safe_ch_idx
            if "cancel" in params or accepts_kw:
                kw2["cancel"] = cancel
            raw_res = finder(clean_title, clean_author, excl_sid, **kw2)
            return [
                dict(it)
                for it in (raw_res or ())
                if isinstance(it, dict) and str(it.get("source_id") or "") != excl_sid
            ]

        # 3. Federated cross-source search via hub.search_all
        target_t = _norm_book_token(clean_title)
        target_a = _norm_author_token(clean_author)
        seen: set[tuple[str, str]] = set()
        candidates: list[dict[str, Any]] = []

        def _consider(entry: dict[str, Any]) -> None:
            sid = str(entry.get("source_id") or "").strip()
            b_url = str(entry.get("book_url") or entry.get("source_url") or "").strip()
            kind = str(entry.get("kind") or "legado").strip().lower()
            if not sid or sid == excl_sid or not b_url or kind not in {"legado", ""}:
                return
            cand_t = _norm_book_token(str(entry.get("title") or ""))
            cand_a = _norm_author_token(str(entry.get("author") or ""))
            if target_t and cand_t and cand_t != target_t and target_t not in cand_t and cand_t not in target_t:
                return
            if target_a and cand_a and cand_a != target_a:
                return
            key = (sid, b_url)
            if key in seen:
                return
            seen.add(key)
            candidates.append(dict(entry))

        for pre in pre_attached or ():
            if isinstance(pre, dict):
                _consider(pre)

        if clean_title and hasattr(hub, "search_all"):
            query_q = _fold_tc_to_sc(clean_title) or clean_title
            res = hub.search_all(query_q, cancel=cancel)
            for item in (res.get("items") if isinstance(res, dict) else ()) or ():
                if not isinstance(item, dict):
                    continue
                _consider(item)
                for alt in item.get("alternative_hits") or ():
                    if isinstance(alt, dict):
                        _consider(alt)

        return candidates

    def _on_reflow_switch_source_requested(self) -> None:
        self.trigger_source_switch(auto_apply=False)

    def trigger_source_switch(self, *, reason: str = "", auto_apply: bool = False) -> bool:
        """Search active alternate sources for the active online book and open picker or apply top match."""
        if self._shutting_down:
            return False
        sess = getattr(self.reflow_view, "_session", None) or self._active_session
        meta = getattr(sess, "metadata", None) if sess is not None else None
        active_item = self._active_online_item or self._pending_open_item or {}

        bid = self.reflow_view.current_book_id
        db_row = self.store.get_book(bid) if bid else None

        title = (
            str(getattr(meta, "title", "") or "")
            or str(active_item.get("title") or "")
            or str((db_row or {}).get("title") or "")
            or str(self.reflow_view.title_lbl.text() or "")
        ).strip()
        author = (
            str(getattr(meta, "primary_author", "") or "")
            or str(active_item.get("author") or "")
            or str((db_row or {}).get("author") or "")
        ).strip()
        exclude_sid = (
            str(getattr(meta, "source_id", "") or "")
            or str(active_item.get("source_id") or "")
            or str((db_row or {}).get("provider_id") or "")
        ).strip()
        current_src_name = (
            str(getattr(meta, "source_name", "") or "")
            or str(active_item.get("source_name") or "")
            or str((db_row or {}).get("source_name") or exclude_sid)
        ).strip()

        if not title or title == "未打开书籍":
            self._flash_toast("请先打开在线书籍后再切换书源", level="warn")
            return False

        cur_ch_idx = max(0, int(self.reflow_view.current_chapter_index or 0))
        ch_titles = getattr(self.reflow_view, "_chapter_titles", []) or []
        cur_ch_title = ch_titles[cur_ch_idx] if 0 <= cur_ch_idx < len(ch_titles) else ""
        pre_alts = list(active_item.get("alternative_hits") or ())

        if self._switch_src_worker is not None:
            self._retire_worker(self._switch_src_worker, cancel=True)
            self._switch_src_worker = None

        self._switch_src_gen += 1
        gen = self._switch_src_gen
        prefix = f"{reason}，" if reason else ""
        self.reflow_view._banner_level = "info"
        if hasattr(self.reflow_view, "_apply_loading_banner_style"):
            self.reflow_view._apply_loading_banner_style()
        self.reflow_view.loading_lbl.setText(f"{prefix}正在检索《{title}》备用书源…")
        self.reflow_view.loading_banner.show()

        hub_ref = self.hub

        def _find_job(stop: Callable[[], bool]) -> list[dict[str, Any]]:
            return self._query_alternative_sources(
                hub_ref,
                title,
                author,
                exclude_sid,
                current_chapter_title=cur_ch_title,
                current_chapter_idx=cur_ch_idx,
                pre_attached=pre_alts,
                cancel=stop,
            )

        worker = self._register_worker(FnWorker(_find_job, parent=None, abandon=True))
        self._switch_src_worker = worker
        QObject.connect(
            worker,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda alts, err, g=gen, w=worker: self._on_alternative_sources_found(
                g,
                w,
                title,
                current_src_name,
                cur_ch_idx,
                cur_ch_title,
                alts,
                err,
                auto_apply=auto_apply,
            ),
            Qt.QueuedConnection,
        )
        worker.start()
        return True

    def _on_alternative_sources_found(
        self,
        gen: int,
        worker: FnWorker,
        title: str,
        current_src_name: str,
        cur_ch_idx: int,
        cur_ch_title: str,
        alternatives: Any,
        error: Any,
        *,
        auto_apply: bool = False,
    ) -> None:
        release(worker)
        if not is_qt_valid(self):
            return
        if self._switch_src_worker is worker:
            self._switch_src_worker = None
        self._retire_worker(worker, cancel=False)
        if self._shutting_down or gen != self._switch_src_gen:
            return
        self.reflow_view.loading_banner.hide()

        if error is not None:
            self._flash_toast(f"检索备用书源失败：{error}", level="err")
            return

        alts = [dict(a) for a in (alternatives or ()) if isinstance(a, dict)]
        self._last_alternative_sources = alts
        if not alts:
            self._flash_toast("暂未检索到其他可用备用书源", level="warn")
            return

        if auto_apply:
            self.apply_alternative_source(
                alts[0],
                target_chapter=cur_ch_idx,
                target_chapter_title=cur_ch_title,
            )
            return

        if self._last_source_dialog is not None:
            self._safe_close_dialog(self._last_source_dialog, label="source_dialog")
            self._last_source_dialog = None

        dlg = _AlternativeSourceDialog(
            title,
            current_src_name,
            alts,
            parent=self,
            target_chapter_title=cur_ch_title,
        )
        dlg.setModal(True)
        dlg.source_chosen.connect(
            lambda chosen, idx=cur_ch_idx, ct=cur_ch_title: self.apply_alternative_source(
                chosen,
                target_chapter=idx,
                target_chapter_title=ct,
            )
        )
        self._last_source_dialog = dlg
        if hasattr(dlg, "finished"):
            dlg.finished.connect(
                lambda _res=0, d=dlg: self._retire_modal_dialog("_last_source_dialog", d)
            )
        dlg.open()

    def apply_alternative_source(
        self,
        alt_item: dict[str, Any],
        *,
        target_chapter: int | None = None,
        target_chapter_title: str = "",
    ) -> None:
        if not isinstance(alt_item, dict) or self._shutting_down:
            return
        ch_idx = self.reflow_view.current_chapter_index if target_chapter is None else max(0, int(target_chapter))
        if not target_chapter_title:
            ch_titles = getattr(self.reflow_view, "_chapter_titles", []) or []
            if 0 <= ch_idx < len(ch_titles):
                target_chapter_title = ch_titles[ch_idx]

        self._cancel_open_worker()
        self._open_gen += 1
        gen = self._open_gen

        src_name = str(alt_item.get("source_name") or alt_item.get("source_id") or "新书源").strip()
        title = str(alt_item.get("title") or self.reflow_view.title_lbl.text() or "在线书籍").strip()
        merged_item = dict(alt_item)
        if self._last_alternative_sources and not merged_item.get("alternative_hits"):
            merged_item["alternative_hits"] = [
                a
                for a in self._last_alternative_sources
                if a.get("source_id") != merged_item.get("source_id")
            ]

        self.reflow_view.loading_lbl.setText(f"正在切换至书源「{src_name}」…")
        self.reflow_view.loading_banner.show()
        self._start_open_watchdog(gen, title)

        hub_ref = self.hub
        store_ref = self.store

        def _switch_job(stop: Callable[[], bool]) -> tuple[Any, int]:
            if stop():
                return None, ch_idx
            sess = self._open_session_compat(hub_ref, merged_item, store_ref, cancel=stop)
            toc = list(getattr(sess, "toc", ()) or ())
            resolved_idx = self._match_chapter_index_across_toc(toc, ch_idx, target_chapter_title)
            return sess, resolved_idx

        worker = self._register_worker(FnWorker(_switch_job, parent=None, abandon=True))
        self._open_worker = worker
        QObject.connect(
            worker,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, g=gen, w=worker: self._on_alternative_source_applied(
                g, w, merged_item, title, src_name, res, err
            ),
            Qt.QueuedConnection,
        )
        worker.start()

    @staticmethod
    def _match_chapter_index_across_toc(toc: Sequence[Any], fallback_idx: int, target_title: str) -> int:
        return match_chapter_index(toc, target_title, fallback_idx)

    def _on_alternative_source_applied(
        self,
        gen: int,
        worker: FnWorker,
        item: dict[str, Any],
        title: str,
        src_name: str,
        result: Any,
        error: Any,
    ) -> None:
        release(worker)
        sess = result[0] if isinstance(result, tuple) and len(result) == 2 else None
        resolved_idx = int(result[1]) if isinstance(result, tuple) and len(result) == 2 else 0
        if not is_qt_valid(self):
            EbookHubPage._safe_close_session(sess, context="stale_switch_source")
            return
        if self._open_watchdog_gen == gen:
            self._stop_open_watchdog()
        if self._open_worker is worker:
            self._open_worker = None
        self._retire_worker(worker, cancel=False)

        if self._shutting_down or gen != self._open_gen:
            self._safe_close_session(sess, context="stale_switch_source")
            return

        if error is not None or sess is None:
            msg = str(error) if error is not None else "备用书源目录为空"
            if not self.reflow_view._has_open_book():
                self.reflow_view.show_book_open_error(title, msg)
            else:
                self.reflow_view.loading_banner.hide()
            self._flash_toast(f"切换至「{src_name}」失败：{msg}", level="err")
            return

        self._active_session = sess
        self._active_online_item = dict(item)
        self.reflow_view.open_stream_session(
            sess,
            store=self.store,
            initial_chapter=resolved_idx,
        )
        self.reader_stack.setCurrentWidget(self.reflow_view)
        self.switch_section("ebook_reader")
        self._refresh_shelf(select_book_id=str(getattr(sess, "book_id", "") or ""))
        self._flash_toast(f"《{title}》已切换至书源：{src_name}", level="ok")

    # ------------------------------------------------------------------ Sources Health & Legado Import (ebook_sources)
    def refresh_sources(self) -> None:
        if self._shutting_down:
            return
        try:
            self._sources_cache = list(self.hub.list_sources() or [])
        except Exception as exc:
            _log.warning("加载电子书源列表异常: %s", exc)
            self._sources_cache = []
        self._sources_table_loaded = True
        self._populate_sources_table()

    def _on_source_filter_changed(self, _text: str = "") -> None:
        self._populate_sources_table()

    def _on_source_kind_changed(self, kind_key: str) -> None:
        self._source_kind_filter = str(kind_key or "all").strip().lower()
        self._populate_sources_table()

    def _clear_sources_table_widgets(self) -> None:
        tbl = self.__dict__.get("sources_table")
        if tbl is None or not is_qt_valid(tbl):
            return
        rows = tbl.rowCount()
        cols = tbl.columnCount()
        for r in range(rows):
            for c in range(cols):
                cw = tbl.cellWidget(r, c)
                if cw is not None:
                    tbl.removeCellWidget(r, c)
                    retire_child_widget(cw)
        tbl.setRowCount(0)

    def _populate_sources_table(self) -> None:
        all_rows = self._sources_cache
        total_cnt = len(all_rows)
        enabled_cnt = sum(1 for r in all_rows if r.get("enabled", True))
        online_cnt = sum(1 for r in all_rows if r.get("enabled", True) and r.get("status") == "online")
        untested_cnt = sum(1 for r in all_rows if r.get("enabled", True) and r.get("status") == "untested")

        badge_txt = f"共 {total_cnt} 源 · 启用 {enabled_cnt}"
        if online_cnt > 0:
            badge_txt += f" · 在线 {online_cnt}"
            badge_role = "ok"
        elif enabled_cnt > 0 and untested_cnt == enabled_cnt:
            badge_txt += " · 未测速"
            badge_role = "muted"
        else:
            badge_role = "accent"
        self.sources_summary_badge.set_badge(badge_txt, badge_role)

        kw = self.source_filter_edit.text().strip().lower()
        kind_f = self._source_kind_filter

        filtered: list[dict[str, Any]] = []
        for row in all_rows:
            r_kind = str(row.get("kind") or "").lower()
            if kind_f == "legado" and r_kind != "legado":
                continue
            if kind_f == "public" and r_kind not in {"public_provider", "opds"}:
                continue
            if kind_f == "enabled" and not row.get("enabled", True):
                continue
            if kw:
                haystack = " ".join(
                    (
                        str(row.get("name") or ""),
                        str(row.get("group") or ""),
                        str(row.get("url") or ""),
                        str(row.get("source_id") or ""),
                    )
                ).lower()
                if kw not in haystack:
                    continue
            filtered.append(row)

        self._clear_sources_table_widgets()
        if not filtered:
            self.sources_table_stack.setCurrentWidget(self.sources_empty_state)
            return

        self.sources_table_stack.setCurrentWidget(self.sources_table)
        self.sources_table.setRowCount(len(filtered))
        cell_parent = self.sources_table.viewport() or self.sources_table

        hdr_fm = self.sources_table.horizontalHeader().fontMetrics()
        max_col5_w = max(106, hdr_fm.horizontalAdvance("延迟与状态") + 28)
        max_col6_w = max(68, hdr_fm.horizontalAdvance("操作") + 28)

        for r_idx, row in enumerate(filtered):
            sid = str(row.get("source_id") or "")
            name = str(row.get("name") or row.get("source_name") or sid)
            group = str(row.get("group") or "内置书源")
            url_str = str(row.get("url") or "")
            enabled = bool(row.get("enabled", True))
            cat_count = int(row.get("category_count") or 0)
            formats = [str(f) for f in (row.get("formats") or ()) if f]
            latency = row.get("latency_ms")
            status = str(row.get("status") or ("untested" if enabled else "disabled")).lower()
            checked_at = row.get("checked_at")
            is_custom_legado = (not bool(row.get("builtin", True))) and str(row.get("kind") or "") == "legado"

            self.sources_table.setRowHeight(r_idx, 42)

            # Col 0: Enable checkbox + backing item so selection spans full row
            chk_bg_item = QTableWidgetItem("")
            chk_bg_item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            self.sources_table.setItem(r_idx, 0, chk_bg_item)

            chk_wrap = QWidget(cell_parent)
            chk_wrap.setProperty("ebookSourceCellWrap", True)
            chk_wrap.setAttribute(Qt.WA_TranslucentBackground, True)
            chk_lay = QHBoxLayout(chk_wrap)
            chk_lay.setContentsMargins(0, 0, 0, 0)
            chk_lay.setAlignment(Qt.AlignCenter)
            chk = QCheckBox(chk_wrap)
            chk.setAccessibleName(f"启用书源 {name}")
            chk.setToolTip("启用或停用此书源")
            chk.setChecked(enabled)
            chk.toggled.connect(lambda checked, s_id=sid: self._on_source_enabled_toggled(s_id, checked))
            chk_lay.addWidget(chk)
            self.sources_table.setCellWidget(r_idx, 0, chk_wrap)

            # Col 1: Source name + host
            host = (urlsplit(url_str).hostname or "").strip()
            disp_name = f"{name}  ({host})" if host else name
            name_item = QTableWidgetItem(disp_name)
            name_item.setData(Qt.UserRole, sid)
            name_item.setData(Qt.UserRole + 1, not enabled)
            self.sources_table.setItem(r_idx, 1, name_item)

            # Col 2: Group
            grp_item = QTableWidgetItem(group)
            grp_item.setData(Qt.UserRole + 1, not enabled)
            self.sources_table.setItem(r_idx, 2, grp_item)

            # Col 3: Category count
            cat_item = QTableWidgetItem(f"{cat_count} 类")
            cat_item.setFont(mono_font(9.0))
            cat_item.setTextAlignment(Qt.AlignCenter)
            cat_item.setData(Qt.UserRole + 1, not enabled)
            self.sources_table.setItem(r_idx, 3, cat_item)

            # Col 4: Formats
            fmt_item = QTableWidgetItem(" / ".join(formats) if formats else "在线全本")
            fmt_item.setData(Qt.UserRole + 1, not enabled)
            self.sources_table.setItem(r_idx, 4, fmt_item)

            # Col 5: Latency & status badge
            badge_wrap = QWidget(cell_parent)
            badge_wrap.setProperty("ebookSourceCellWrap", True)
            badge_wrap.setAttribute(Qt.WA_TranslucentBackground, True)
            bw_lay = QHBoxLayout(badge_wrap)
            bw_lay.setContentsMargins(6, 4, 6, 4)
            bw_lay.setAlignment(Qt.AlignCenter)
            b_txt, b_role = self._format_source_status_badge(status, latency, enabled, checked_at)
            badge = StatusBadge(b_txt, b_role, badge_wrap)
            tip_txt = self._build_source_status_tooltip(row)
            badge_wrap.setToolTip(tip_txt)
            badge.setToolTip(tip_txt)
            bw_lay.addWidget(badge)
            badge_req_w = max(92, badge.sizeHint().width() + 18)
            badge_wrap.setMinimumSize(badge_req_w, 34)
            max_col5_w = max(max_col5_w, badge_req_w)

            badge_bg_item = QTableWidgetItem("")
            badge_bg_item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            badge_bg_item.setSizeHint(QSize(badge_req_w, 42))
            self.sources_table.setItem(r_idx, 5, badge_bg_item)
            self.sources_table.setCellWidget(r_idx, 5, badge_wrap)

            # Col 6: Single-source probe + optional custom remove button
            act_wrap = QWidget(cell_parent)
            act_wrap.setProperty("ebookSourceCellWrap", True)
            act_wrap.setAttribute(Qt.WA_TranslucentBackground, True)
            act_lay = QHBoxLayout(act_wrap)
            act_lay.setContentsMargins(8, 4, 10, 4)
            act_lay.setSpacing(6)
            act_lay.setAlignment(Qt.AlignCenter)

            btn_one_probe = QPushButton("测速", act_wrap)
            btn_one_probe.setObjectName(f"btnProbeSource_{sid}")
            btn_one_probe.setProperty("ebookSourceAction", True)
            btn_one_probe.setFocusPolicy(Qt.StrongFocus)
            btn_one_probe.setCursor(Qt.PointingHandCursor)
            btn_one_probe.setAccessibleName(f"测速 {name}")
            btn_one_probe.setToolTip("测试该书源延迟")
            probe_w = max(56, btn_one_probe.fontMetrics().horizontalAdvance("测速") + 24)
            btn_one_probe.setMinimumSize(probe_w, 28)
            btn_one_probe.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
            btn_one_probe.clicked.connect(lambda _c=False, s_id=sid: self.probe_sources_health([s_id]))
            act_lay.addWidget(btn_one_probe)
            act_req_w = 8 + probe_w + 10

            if is_custom_legado:
                btn_rm = QPushButton("移除", act_wrap)
                btn_rm.setObjectName(f"btnRemoveSource_{sid}")
                btn_rm.setProperty("ebookSourceAction", True)
                btn_rm.setFocusPolicy(Qt.StrongFocus)
                btn_rm.setCursor(Qt.PointingHandCursor)
                btn_rm.setAccessibleName(f"移除 {name}")
                btn_rm.setToolTip("移除自定义书源")
                rm_w = max(56, btn_rm.fontMetrics().horizontalAdvance("移除") + 24)
                btn_rm.setMinimumSize(rm_w, 28)
                btn_rm.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
                btn_rm.clicked.connect(lambda _c=False, s_id=sid, s_n=name: self._remove_custom_source(s_id, s_n))
                act_lay.addWidget(btn_rm)
                act_req_w = 8 + probe_w + 6 + rm_w + 10

            act_wrap.setMinimumSize(act_req_w, 34)
            max_col6_w = max(max_col6_w, act_req_w + 6)

            act_bg_item = QTableWidgetItem("")
            act_bg_item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            act_bg_item.setSizeHint(QSize(act_req_w + 6, 42))
            self.sources_table.setItem(r_idx, 6, act_bg_item)
            self.sources_table.setCellWidget(r_idx, 6, act_wrap)

        self.sources_table.setColumnWidth(5, max_col5_w)
        self.sources_table.setColumnWidth(6, max_col6_w)
        self._sync_sources_item_colors()

    @staticmethod
    def _format_probe_hm(ts: Any) -> str:
        if isinstance(ts, (int, float)) and not isinstance(ts, bool) and ts > 0:
            try:
                return time.strftime("%H:%M", time.localtime(float(ts)))
            except (OSError, OverflowError, ValueError):
                return ""
        return ""

    @classmethod
    def _format_source_status_badge(
        cls,
        status: str,
        latency_ms: Any,
        enabled: bool,
        checked_at: Any = None,
    ) -> tuple[str, str]:
        if not enabled or status == "disabled":
            return "已停用", "muted"
        if status == "untested":
            return "未测速", "muted"
        hm = cls._format_probe_hm(checked_at)
        hm_str = f" · {hm}" if hm else ""
        has_lat = isinstance(latency_ms, (int, float)) and not isinstance(latency_ms, bool)
        lat_str = f" · {int(latency_ms)}ms" if has_lat else ""
        if status == "online":
            return f"在线{lat_str}{hm_str}", "ok"
        if status == "degraded":
            return f"响应为空{lat_str}{hm_str}", "warn"
        if status == "offline":
            return f"不可达{hm_str}", "err"
        if status == "expired":
            return f"已过期{hm_str}", "warn"
        return "未测速", "muted"

    @classmethod
    def _build_source_status_tooltip(cls, row: dict[str, Any]) -> str:
        enabled = bool(row.get("enabled", True))
        status = str(row.get("status") or ("untested" if enabled else "disabled")).lower()
        if not enabled or status == "disabled":
            return "书源已停用"
        checked_hm = cls._format_probe_hm(row.get("checked_at"))
        last_ok_hm = cls._format_probe_hm(row.get("last_success_at"))
        if status == "online":
            return f"本机实测 {checked_hm}".strip()
        if status == "offline":
            if last_ok_hm:
                return f"当前不可达 · 最近成功 {last_ok_hm}"
            return f"探测失败 {checked_hm}".strip()
        if status == "expired":
            if last_ok_hm:
                return f"测速已过期 · 最近成功 {last_ok_hm}"
            return f"测速结果已过期 {checked_hm}".strip()
        if status == "degraded":
            return f"响应为空 {checked_hm}".strip()
        return "尚未执行本机测速"

    def apply_theme(self) -> None:
        self._apply_sources_theme()

    def _apply_sources_theme(self) -> None:
        if self._last_source_dialog is not None and is_qt_valid(self._last_source_dialog):
            self._last_source_dialog.apply_theme()
        tbl = self.__dict__.get("sources_table")
        if tbl is None or not is_qt_valid(tbl):
            return
        tok = studio_theme.token
        sel_hex = _sources_table_selection_hex()
        tbl.setStyleSheet(
            f"""
            QTableWidget#ebookSourcesTable {{
                background: {tok('card')};
                alternate-background-color: {tok('surface')};
                color: {tok('text')};
                border: 1px solid {tok('border')};
                border-radius: 10px;
                gridline-color: transparent;
                selection-background-color: {sel_hex};
                selection-color: {tok('text')};
                outline: none;
            }}
            QTableWidget#ebookSourcesTable:focus {{
                border: 1px solid {tok('accent')};
            }}
            QTableWidget#ebookSourcesTable::item {{
                padding: 6px 8px;
                border-bottom: 1px solid {tok('divider')};
            }}
            QTableWidget#ebookSourcesTable::item:hover {{
                background: {tok('hover')};
                color: {tok('text')};
            }}
            QTableWidget#ebookSourcesTable::item:selected,
            QTableWidget#ebookSourcesTable::item:selected:active,
            QTableWidget#ebookSourcesTable::item:selected:focus {{
                background: {sel_hex};
                color: {tok('text')};
            }}
            QTableWidget#ebookSourcesTable::item:disabled {{
                color: {tok('disabled')};
            }}
            QTableWidget#ebookSourcesTable QHeaderView::section {{
                background: {tok('surface')};
                color: {tok('muted')};
                border: none;
                border-bottom: 1px solid {tok('border')};
                padding: 7px 10px;
                font-weight: 600;
            }}
            QTableWidget#ebookSourcesTable QWidget[ebookSourceCellWrap="true"] {{
                background: transparent;
            }}
            QTableWidget#ebookSourcesTable QPushButton[ebookSourceAction="true"] {{
                background: {tok('card2')};
                color: {tok('text')};
                border: 1px solid {tok('border')};
                border-radius: 6px;
                padding: 3px 10px;
                font-weight: 500;
            }}
            QTableWidget#ebookSourcesTable QPushButton[ebookSourceAction="true"]:hover {{
                background: {tok('hover')};
                color: {tok('text')};
                border-color: {tok('border_strong')};
            }}
            QTableWidget#ebookSourcesTable QPushButton[ebookSourceAction="true"]:focus {{
                border: 1px solid {tok('accent')};
                color: {tok('text')};
            }}
            QTableWidget#ebookSourcesTable QPushButton[ebookSourceAction="true"]:pressed {{
                background: {tok('pressed')};
                color: {tok('text')};
            }}
            QTableWidget#ebookSourcesTable QPushButton[ebookSourceAction="true"]:disabled {{
                background: {tok('surface')};
                color: {tok('disabled')};
                border-color: {tok('border')};
            }}
            """
        )
        self._sync_sources_item_colors()
        tbl.viewport().update()

    def _sync_sources_item_colors(self) -> None:
        tbl = self.__dict__.get("sources_table")
        if tbl is None or not is_qt_valid(tbl):
            return
        text_col = QColor(studio_theme.token("text"))
        muted_col = QColor(studio_theme.token("muted"))
        for r in range(tbl.rowCount()):
            for c in (1, 2, 3, 4):
                it = tbl.item(r, c)
                if it is None:
                    continue
                is_disabled_row = bool(it.data(Qt.UserRole + 1))
                it.setForeground(muted_col if is_disabled_row else text_col)

    def _rebuild_sources_more_menu(self) -> None:
        menu = self.__dict__.get("sources_more_menu")
        if menu is None or not is_qt_valid(menu):
            return
        menu.clear()
        act_import = menu.addAction("导入阅读3.0书源")
        act_import.triggered.connect(self._on_import_legado_clicked)
        act_exporter = menu.addAction("打开多格式导出弹窗")
        act_exporter.triggered.connect(lambda: self._open_batch_export_dialog("epub"))
        act_local_tr = menu.addAction("选择本地书籍转码")
        act_local_tr.triggered.connect(self._on_pick_local_files_for_transcode)

        menu.addSeparator()
        fmt_sub = menu.addMenu("批量导出格式")
        for fmt_key, fmt_label in _QUICK_EXPORT_FORMATS:
            sub_act = fmt_sub.addAction(fmt_label)
            sub_act.setData(fmt_key)
            sub_act.triggered.connect(lambda _c=False, f=fmt_key: self._open_batch_export_dialog(f))

    def _sync_sources_responsive_layout(self) -> None:
        sec = self.__dict__.get("sources_sec")
        if sec is None or not is_qt_valid(sec):
            return
        sec_w = sec.width() if sec.width() > 100 else (
            self.width() if self.width() > 100 else 1090
        )
        narrow = sec_w < 880
        self.btn_import_legado.setVisible(not narrow)
        self.btn_open_exporter.setVisible(not narrow)
        self.btn_sources_more.setVisible(narrow)
        self._rebuild_sources_more_menu()

    def _on_source_enabled_toggled(self, source_id: str, enabled: bool) -> None:
        if not source_id or self._shutting_down:
            return
        try:
            self.hub.set_source_enabled(source_id, bool(enabled))
        except Exception as exc:
            self._flash_toast(f"更新书源状态失败：{exc}", level="err")
            return
        self.refresh_sources()
        self._sync_discover_sources()

    def _remove_custom_source(self, source_id: str, name: str) -> None:
        if not source_id or self._shutting_down:
            return
        removed = False
        if hasattr(self.hub, "remove_custom_source"):
            removed = bool(self.hub.remove_custom_source(source_id))
        if removed:
            self.refresh_sources()
            self._flash_toast(f"已移除自定义书源：{name}", level="ok")

    def probe_sources_health(self, source_ids: list[str] | None = None) -> None:
        if self._shutting_down:
            return
        if self._probe_worker is not None:
            self._retire_worker(self._probe_worker, cancel=True)
            self._probe_worker = None

        self._probe_gen += 1
        gen = self._probe_gen
        target_ids = list(source_ids) if source_ids is not None else None

        self.btn_probe_sources.setEnabled(False)
        self.btn_probe_sources.setText("测速探活中…")
        scope_txt = f"{len(target_ids)} 个书源" if target_ids else "全部书源"
        self.sources_status_lbl.setText(f"正在并发探测 {scope_txt} 延迟与可用性…")

        hub_ref = self.hub

        def _probe_job(stop: Callable[[], bool]) -> dict[str, dict[str, Any]]:
            return hub_ref.probe_sources_health(target_ids, max_workers=12, cancel=stop)

        worker = self._register_worker(FnWorker(_probe_job, parent=None, abandon=True))
        self._probe_worker = worker
        QObject.connect(
            worker,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda reports, err, g=gen, w=worker: self._on_sources_probed(g, w, reports, err),
            Qt.QueuedConnection,
        )
        worker.start()

    def _on_sources_probed(
        self,
        gen: int,
        worker: FnWorker,
        reports: Any,
        error: Any,
    ) -> None:
        release(worker)
        if not is_qt_valid(self):
            return
        if self._probe_worker is worker:
            self._probe_worker = None
        self._retire_worker(worker, cancel=False)
        if self._shutting_down or gen != self._probe_gen:
            return

        self.btn_probe_sources.setEnabled(True)
        self.btn_probe_sources.setText("并发测速探活")

        if error is not None:
            self.sources_status_lbl.setText(f"测速探活未完成：{error}")
            self._flash_toast(f"书源测速失败：{error}", level="err")
            return

        rep_dict = reports if isinstance(reports, dict) else {}
        total = len(rep_dict)
        online = sum(1 for r in rep_dict.values() if isinstance(r, dict) and r.get("status") == "online")
        offline = sum(1 for r in rep_dict.values() if isinstance(r, dict) and r.get("status") == "offline")

        summary = f"测速完成：共探测 {total} 个书源 · 在线 {online} 个 · 不可达 {offline} 个"
        self.sources_status_lbl.setText(summary)
        self.refresh_sources()
        self._flash_toast(summary, level=("ok" if online > 0 else "warn"))

    def _on_import_legado_clicked(self) -> None:
        chosen, _ = QFileDialog.getOpenFileName(
            self,
            "导入阅读3.0书源",
            str(_settings.default_download_dir()),
            "阅读3.0书源 JSON (*.json);;全部文件 (*.*)",
        )
        if not chosen:
            return
        self.import_legado_json_file(chosen)

    def import_legado_json_file(self, path: Path | str) -> dict[str, Any]:
        p = Path(path)
        try:
            raw_text = p.read_text(encoding="utf-8-sig")
        except UnicodeDecodeError:
            raw_text = p.read_text(encoding="gb18030", errors="replace")
        except OSError as exc:
            self._flash_toast(f"读取书源文件失败：{exc}", level="err")
            return {"imported_count": 0, "rejected_count": 0}
        return self.import_legado_json_text(raw_text)

    def import_legado_json_text(self, raw_text: str) -> dict[str, Any]:
        try:
            summary = self.hub.import_legado_sources_json(raw_text)
        except Exception as exc:
            self.sources_status_lbl.setText(f"导入书源未通过校验：{exc}")
            self._flash_toast(f"导入书源失败：{exc}", level="err")
            return {"imported_count": 0, "rejected_count": 0, "error": str(exc)}

        imported = int(summary.get("imported_count") or 0)
        rejected = int(summary.get("rejected_count") or 0)
        if rejected > 0:
            first_reason = ""
            rej_list = summary.get("rejected") or []
            if rej_list and isinstance(rej_list[0], dict):
                first_reason = str(rej_list[0].get("reason") or "")
            if first_reason:
                tail = f"（已过滤 {rejected} 条需登录或含脚本条目：{first_reason}）"
            else:
                tail = f"（已过滤 {rejected} 条不合规条目）"
            msg = f"成功导入 {imported} 条阅读 3.0 书源{tail}"
        else:
            msg = f"成功导入 {imported} 条阅读 3.0 书源"

        self.sources_status_lbl.setText(msg)
        self.refresh_sources()
        self._sync_discover_sources()
        self._flash_toast(
            f"已导入 {imported} 条书源" + (f"（过滤 {rejected} 条）" if rejected else ""),
            level=("ok" if imported > 0 else "warn"),
        )
        return summary


__all__ = [
    "EbookHubPage",
    "audit_ebook_horizontal_sliders",
    "install_ebook_slider_click_jump",
]
