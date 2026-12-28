"""电子书多格式离线转换与读书笔记导出对话框。"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
import inspect
from pathlib import Path
import re
import threading
from typing import Any, Callable

from PySide6.QtCore import QObject, QSize, Qt, QUrl, SIGNAL, Signal
from PySide6.QtGui import QDesktopServices, QFont
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ...core import ebook_exporter
from ...core.ebook_ast import AnnotationItem, BookDocument, BookMetadata, ExportOptions
from ...core.settings import default_download_dir
from ..qthreads import FnWorker, disconnect_all, release
from .ebook_widgets import (
    EbookCoverWidget,
    is_qt_valid,
    normalize_book_card_dict,
    shared_cover_pool,
)
from .theme import studio_theme
from .widgets import (
    PillSegment,
    StatusBadge,
    StudioCard,
    _bind_theme_changed,
    polish_studio_dialog,
    style_dialog_buttons,
)

EXPORT_FORMAT_ITEMS: tuple[tuple[str, str], ...] = (
    ("txt", "TXT 纯文本 (.txt)"),
    ("pdf", "出版排版 PDF (.pdf)"),
    ("epub", "标准电子书 EPUB 3 (.epub)"),
    ("azw3", "Kindle 原生 AZW3 (.azw3)"),
    ("mobi", "Kindle 经典 MOBI (.mobi)"),
    ("md", "Markdown 笔记 (.md)"),
    ("html", "单文件网页 HTML5 (.html)"),
    ("fb2", "FictionBook (.fb2)"),
)

NOTES_FORMAT_ITEMS: tuple[tuple[str, str], ...] = (
    ("md", "Markdown 笔记 (.md)"),
    ("txt", "TXT 纯文本 (.txt)"),
    ("pdf", "出版排版 PDF (.pdf)"),
)

EXPORT_MODE_ITEMS: tuple[tuple[str, str], ...] = (
    ("full", "导出整书"),
    ("notes", "仅导出高亮与读书笔记 (MD / TXT / PDF)"),
)

PDF_PAPER_PRESETS: tuple[tuple[str, str], ...] = (
    ("A4", "A4"),
    ("A5", "A5"),
    ("B5", "B5"),
    ("Kindle6", "6寸墨水屏"),
    ("Mobile", "手机竖屏"),
)

TXT_ENCODING_ITEMS: tuple[tuple[str, str], ...] = (
    ("utf-8", "UTF-8"),
    ("utf-8-sig", "UTF-8 BOM"),
    ("gb18030", "GB18030"),
)

FONT_FAMILY_ITEMS: tuple[tuple[str, str], ...] = (
    ("Microsoft YaHei", "微软雅黑"),
    ("SimSun", "宋体"),
    ("KaiTi", "楷体"),
)

_INVALID_FILENAME_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_WINDOWS_RESERVED_STEMS: frozenset[str] = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        "COM1",
        "COM2",
        "COM3",
        "COM4",
        "COM5",
        "COM6",
        "COM7",
        "COM8",
        "COM9",
        "LPT1",
        "LPT2",
        "LPT3",
        "LPT4",
        "LPT5",
        "LPT6",
        "LPT7",
        "LPT8",
        "LPT9",
    }
)


def _sanitize_export_stem(title: str) -> str:
    cleaned = _INVALID_FILENAME_CHARS_RE.sub("_", str(title or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if not cleaned:
        cleaned = "未命名书籍"
    if cleaned.upper() in _WINDOWS_RESERVED_STEMS:
        cleaned = f"_{cleaned}_"
    return cleaned[:110]


def _coerce_book_list(books: Any) -> list[Any]:
    if books is None:
        return []
    if isinstance(books, (dict, BookDocument, BookMetadata)):
        return [books]
    if hasattr(books, "download_full_book") and not isinstance(books, Sequence):
        return [books]
    if isinstance(books, Sequence) and not isinstance(books, (str, bytes, bytearray)):
        return [b for b in books if b is not None]
    return [books]


def _describe_book_entry(entry: Any) -> dict[str, Any]:
    if hasattr(entry, "metadata") and not isinstance(entry, dict):
        meta = getattr(entry, "metadata", None)
        if isinstance(meta, BookMetadata):
            norm = normalize_book_card_dict(meta)
            if hasattr(entry, "chapters"):
                ch_count = len(getattr(entry, "chapters", ()) or ())
                norm["total_chapters"] = ch_count
                norm["offline"] = ch_count > 0
            elif hasattr(entry, "toc"):
                norm["total_chapters"] = len(getattr(entry, "toc", ()) or ())
            return norm
    return normalize_book_card_dict(entry)


@dataclass(slots=True)
class ExportBookReceipt:
    """Per-book export outcome preserved across partial failures, cancellation, and retries."""

    index: int
    title: str
    author: str = ""
    status: str = "pending"
    output_path: Path | None = None
    planned_path: Path | None = None
    error: str = ""


class EbookExportDialog(QDialog):
    """Modal dialog for offline 8-format book conversion and reading-notes export."""

    export_completed = Signal(list)
    _progress_signal = Signal(int, str)

    def __init__(
        self,
        books: Sequence[dict[str, Any] | BookDocument | Any] | dict[str, Any] | BookDocument | Any,
        store: Any | None = None,
        stream_factory: Callable[..., Any] | QWidget | None = None,
        parent: QWidget | None = None,
        *,
        initial_format: str = "epub",
        initial_mode: str = "full",
        output_dir: Path | str | None = None,
    ) -> None:
        if isinstance(stream_factory, QWidget) and parent is None:
            parent = stream_factory
            stream_factory = None
        super().__init__(parent)
        self.setWindowTitle("导出电子书")
        self.setMinimumWidth(620)

        self._books: list[Any] = _coerce_book_list(books)
        self._store = store
        self._stream_factory: Callable[..., Any] | None = (
            stream_factory if callable(stream_factory) else None
        )
        self._worker: FnWorker | None = None
        self._cancel_event: threading.Event | None = None
        self._live_workers: set[FnWorker] = set()
        self._live_cancel_events: set[threading.Event] = set()
        self._shut: bool = False

        live_workers_ref = self._live_workers
        live_cancels_ref = self._live_cancel_events

        def _cleanup_on_destroy(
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

        self.destroyed.connect(_cleanup_on_destroy)
        self._exported_paths: list[Path] = []
        self._mode: str = "notes" if str(initial_mode or "").strip().lower() == "notes" else "full"
        self._preferred_full_fmt: str = str(initial_format or "epub").strip().lower().lstrip(".") or "epub"
        self._last_run_signature: tuple[str, str, str] | None = None
        self._receipts: list[ExportBookReceipt] = []
        for idx, b in enumerate(self._books):
            info = _describe_book_entry(b)
            self._receipts.append(
                ExportBookReceipt(index=idx, title=info["title"], author=info["author"])
            )
        self._book_row_widgets: list[tuple[StatusBadge, QLabel]] = []

        default_dir = Path(output_dir) if output_dir is not None else (default_download_dir() / "Ebooks")

        root = QVBoxLayout(self)
        book_count = len(self._books)
        subtitle = (
            f"已选 {book_count} 本书籍 · 本地离线转换排版与笔记导出"
            if book_count > 1
            else "选择目标格式与排版参数 · 本地离线生成"
        )
        self.dialog_header = polish_studio_dialog(
            self,
            root,
            "导出电子书",
            subtitle,
            margins=(18, 16, 18, 16),
            spacing=10,
        )

        # 1. Selected books summary card
        self.books_card = self._build_books_summary_card()
        root.addWidget(self.books_card)

        # 2. Export mode toggle: 导出整书 vs 仅导出高亮与读书笔记 (MD / TXT / PDF)
        mode_row = QHBoxLayout()
        mode_row.setContentsMargins(0, 0, 0, 0)
        mode_row.setSpacing(10)
        mode_lbl = QLabel("导出范围", self)
        mode_lbl.setProperty("role", "muted")
        self.mode_segment = PillSegment(list(EXPORT_MODE_ITEMS), self)
        self.mode_segment.set_current(self._mode, emit=False)
        self.mode_segment.changed.connect(self._on_mode_changed)
        mode_row.addWidget(mode_lbl)
        mode_row.addWidget(self.mode_segment, 1)
        root.addLayout(mode_row)

        # 3. Format & layout parameter card
        self.params_card = StudioCard(self, padding=(14, 12, 14, 12), spacing=10)
        pl = self.params_card.body_layout()

        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(10)

        fmt_lbl = QLabel("目标格式", self.params_card)
        fmt_lbl.setProperty("role", "muted")
        self.format_combo = QComboBox(self.params_card)
        self.format_combo.setMinimumHeight(30)
        self.format_combo.currentIndexChanged.connect(self._on_format_changed)
        grid.addWidget(fmt_lbl, 0, 0)
        grid.addWidget(self.format_combo, 0, 1, 1, 3)

        self.paper_lbl = QLabel("PDF 纸张", self.params_card)
        self.paper_lbl.setProperty("role", "muted")
        self.paper_preset_combo = QComboBox(self.params_card)
        self.paper_preset_combo.setMinimumHeight(30)
        for key, label in PDF_PAPER_PRESETS:
            self.paper_preset_combo.addItem(label, key)
        idx_a5 = self.paper_preset_combo.findData("A5")
        if idx_a5 >= 0:
            self.paper_preset_combo.setCurrentIndex(idx_a5)

        self.encoding_lbl = QLabel("TXT 编码", self.params_card)
        self.encoding_lbl.setProperty("role", "muted")
        self.txt_encoding_combo = QComboBox(self.params_card)
        self.txt_encoding_combo.setMinimumHeight(30)
        for key, label in TXT_ENCODING_ITEMS:
            self.txt_encoding_combo.addItem(label, key)

        grid.addWidget(self.paper_lbl, 1, 0)
        grid.addWidget(self.paper_preset_combo, 1, 1)
        grid.addWidget(self.encoding_lbl, 1, 2)
        grid.addWidget(self.txt_encoding_combo, 1, 3)

        self.font_lbl = QLabel("排版字体", self.params_card)
        self.font_lbl.setProperty("role", "muted")
        self.font_family_combo = QComboBox(self.params_card)
        self.font_family_combo.setMinimumHeight(30)
        for family, label in FONT_FAMILY_ITEMS:
            self.font_family_combo.addItem(label, family)

        typo_box = QWidget(self.params_card)
        typo_box.setMinimumHeight(34)
        typo_lay = QHBoxLayout(typo_box)
        typo_lay.setContentsMargins(0, 0, 0, 0)
        typo_lay.setSpacing(6)

        size_lbl = QLabel("字号", typo_box)
        size_lbl.setProperty("role", "muted")
        self.font_size_spin = QDoubleSpinBox(typo_box)
        self.font_size_spin.setRange(8.0, 28.0)
        self.font_size_spin.setSingleStep(0.5)
        self.font_size_spin.setDecimals(1)
        self.font_size_spin.setValue(11.5)
        self.font_size_spin.setSuffix(" pt")
        self.font_size_spin.setMinimumHeight(32)

        spacing_lbl = QLabel("行距", typo_box)
        spacing_lbl.setProperty("role", "muted")
        self.line_spacing_spin = QDoubleSpinBox(typo_box)
        self.line_spacing_spin.setRange(1.20, 2.60)
        self.line_spacing_spin.setSingleStep(0.05)
        self.line_spacing_spin.setDecimals(2)
        self.line_spacing_spin.setValue(1.75)
        self.line_spacing_spin.setMinimumHeight(32)

        typo_lay.addWidget(size_lbl)
        typo_lay.addWidget(self.font_size_spin)
        typo_lay.addWidget(spacing_lbl)
        typo_lay.addWidget(self.line_spacing_spin)

        grid.addWidget(self.font_lbl, 2, 0)
        grid.addWidget(self.font_family_combo, 2, 1)
        grid.addWidget(typo_box, 2, 2, 1, 2)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        pl.addLayout(grid)

        # Checkboxes row
        chk_row = QHBoxLayout()
        chk_row.setContentsMargins(0, 2, 0, 0)
        chk_row.setSpacing(16)
        self.include_cover_chk = QCheckBox("包含封面", self.params_card)
        self.include_cover_chk.setChecked(True)
        self.include_toc_chk = QCheckBox("自动生成章节目录", self.params_card)
        self.include_toc_chk.setChecked(True)
        self.include_annotations_chk = QCheckBox("附带高亮与批注", self.params_card)
        self.include_annotations_chk.setChecked(False)
        chk_row.addWidget(self.include_cover_chk)
        chk_row.addWidget(self.include_toc_chk)
        chk_row.addWidget(self.include_annotations_chk)
        chk_row.addStretch(1)
        pl.addLayout(chk_row)

        # Output directory chooser row
        dir_row = QHBoxLayout()
        dir_row.setContentsMargins(0, 2, 0, 0)
        dir_row.setSpacing(8)
        dir_lbl = QLabel("输出目录", self.params_card)
        dir_lbl.setProperty("role", "muted")
        self.output_dir_edit = QLineEdit(self.params_card)
        self.output_dir_edit.setPlaceholderText("")
        self.output_dir_edit.setAccessibleName("导出输出目录")
        self.output_dir_edit.setText(str(default_dir))
        self.output_dir_edit.setMinimumHeight(30)

        self.browse_dir_btn = QPushButton("选择目录", self.params_card)
        self.browse_dir_btn.setToolTip("选择导出文件夹")
        self.browse_dir_btn.setMinimumHeight(30)
        self.browse_dir_btn.clicked.connect(self._choose_output_dir)

        self.open_dir_btn = QPushButton("打开目录", self.params_card)
        self.open_dir_btn.setToolTip("打开导出文件夹")
        self.open_dir_btn.setMinimumHeight(30)
        self.open_dir_btn.clicked.connect(self._open_output_dir)

        dir_row.addWidget(dir_lbl)
        dir_row.addWidget(self.output_dir_edit, 1)
        dir_row.addWidget(self.browse_dir_btn)
        dir_row.addWidget(self.open_dir_btn)
        pl.addLayout(dir_row)

        preview_row = QHBoxLayout()
        preview_row.setContentsMargins(0, 2, 0, 0)
        preview_row.setSpacing(8)
        preview_title = QLabel("输出预览", self.params_card)
        preview_title.setProperty("role", "muted")
        self.preview_label = QLabel("", self.params_card)
        self.preview_label.setObjectName("exportPathPreview")
        self.preview_label.setProperty("role", "subtle")
        self.preview_label.setTextFormat(Qt.PlainText)
        self.preview_label.setWordWrap(True)
        preview_row.addWidget(preview_title, 0, Qt.AlignTop)
        preview_row.addWidget(self.preview_label, 1)
        pl.addLayout(preview_row)

        root.addWidget(self.params_card)

        # 4. Progress bar & task status strip
        prog_card = StudioCard(self, padding=(14, 10, 14, 10), spacing=6)
        pgl = prog_card.body_layout()
        status_row = QHBoxLayout()
        status_row.setContentsMargins(0, 0, 0, 0)
        status_row.setSpacing(8)
        self.status_label = QLabel("准备就绪", prog_card)
        self.status_label.setProperty("role", "muted")
        self.status_label.setTextFormat(Qt.PlainText)
        self.percent_badge = StatusBadge("0%", role="muted", parent=prog_card)
        status_row.addWidget(self.status_label, 1)
        status_row.addWidget(self.percent_badge)
        pgl.addLayout(status_row)

        self.progress_bar = QProgressBar(prog_card)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setFixedHeight(7)
        pgl.addWidget(self.progress_bar)
        root.addWidget(prog_card)

        # 5. Footer action buttons
        btn_bar = QHBoxLayout()
        btn_bar.setContentsMargins(0, 4, 0, 0)
        btn_bar.setSpacing(8)
        btn_bar.addStretch(1)

        self.cancel_btn = QPushButton("取消", self)
        self.cancel_btn.setMinimumHeight(34)
        self.cancel_btn.clicked.connect(self._on_cancel_clicked)

        self.retry_failed_btn = QPushButton("仅重试失败项", self)
        self.retry_failed_btn.setToolTip("只重试失败书籍")
        self.retry_failed_btn.setMinimumHeight(34)
        self.retry_failed_btn.setVisible(False)
        self.retry_failed_btn.setEnabled(False)
        self.retry_failed_btn.clicked.connect(self.retry_failed)

        self.start_btn = QPushButton("开始导出", self)
        self.start_btn.setMinimumHeight(34)
        self.start_btn.setMinimumWidth(124)
        self.start_btn.setDefault(True)
        self.start_btn.clicked.connect(self.start_export)

        style_dialog_buttons(
            primary=(self.start_btn,),
            pill=(self.browse_dir_btn, self.retry_failed_btn),
            ghost=(self.cancel_btn, self.open_dir_btn),
        )
        btn_bar.addWidget(self.cancel_btn)
        btn_bar.addWidget(self.retry_failed_btn)
        btn_bar.addWidget(self.start_btn)
        root.addLayout(btn_bar)

        self.output_dir_edit.textChanged.connect(self._on_output_dir_changed)
        self._progress_signal.connect(self._on_progress_updated, Qt.QueuedConnection)
        self._populate_format_combo(initial_fmt=self._preferred_full_fmt)
        self._refresh_preview_and_receipts_ui()
        self._sync_icons()
        _bind_theme_changed(self, "_sync_icons")

        if not self._books:
            self.start_btn.setEnabled(False)
            self.status_label.setText("未选择待导出的书籍")

    def _sync_icons(self) -> None:
        self.browse_dir_btn.setIcon(studio_theme.icon("folder", "text", 13))
        self.open_dir_btn.setIcon(studio_theme.icon("external", "muted", 13))
        self.start_btn.setIcon(studio_theme.icon("download", "accent_fg", 14))
        self.browse_dir_btn.setIconSize(QSize(13, 13))
        self.open_dir_btn.setIconSize(QSize(13, 13))
        self.start_btn.setIconSize(QSize(14, 14))

    def _build_books_summary_card(self) -> StudioCard:
        card = StudioCard(self, padding=(12, 10, 12, 10), spacing=6)
        lay = card.body_layout()
        self._book_row_widgets = []
        if not self._books:
            empty = QLabel("当前队列为空", card)
            empty.setProperty("role", "muted")
            lay.addWidget(empty)
            return card

        if len(self._books) == 1:
            info = _describe_book_entry(self._books[0])
            row = QHBoxLayout()
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(12)
            cov = EbookCoverWidget(card, size=(42, 58))
            shared_cover_pool().bind_widget(cov, info, store=self._store)
            row.addWidget(cov)

            meta_col = QVBoxLayout()
            meta_col.setContentsMargins(0, 0, 0, 0)
            meta_col.setSpacing(3)
            t_lbl = QLabel(info["title"], card)
            t_lbl.setTextFormat(Qt.PlainText)
            t_lbl.setProperty("role", "strong")
            tf = QFont(t_lbl.font())
            tf.setWeight(QFont.Weight.DemiBold)
            t_lbl.setFont(tf)

            sub_parts = [info["author"]]
            if info.get("source_name"):
                sub_parts.append(info["source_name"])
            if info.get("total_chapters"):
                sub_parts.append(f"共 {info['total_chapters']} 章")
            s_lbl = QLabel(" · ".join(sub_parts), card)
            s_lbl.setTextFormat(Qt.PlainText)
            s_lbl.setProperty("role", "muted")

            detail_lbl = QLabel("", card)
            detail_lbl.setTextFormat(Qt.PlainText)
            detail_lbl.setProperty("role", "subtle")
            detail_lbl.setWordWrap(True)

            meta_col.addWidget(t_lbl)
            meta_col.addWidget(s_lbl)
            meta_col.addWidget(detail_lbl)
            row.addLayout(meta_col, 1)

            state_txt = "已离线" if info.get("offline") else "在线书源"
            state_role = "ok" if info.get("offline") else "muted"
            badge = StatusBadge(state_txt, role=state_role, parent=card)
            row.addWidget(badge)
            self._book_row_widgets.append((badge, detail_lbl))
            lay.addLayout(row)
            return card

        hdr = QHBoxLayout()
        hdr.setContentsMargins(0, 0, 0, 0)
        h_lbl = QLabel(f"批量导出队列（共 {len(self._books)} 本）", card)
        h_lbl.setProperty("role", "strong")
        self.batch_summary_badge = StatusBadge(f"待处理 {len(self._books)}", role="muted", parent=card)
        hdr.addWidget(h_lbl, 1)
        hdr.addWidget(self.batch_summary_badge)
        lay.addLayout(hdr)

        scroll = QScrollArea(card)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.NoFrame)
        scroll.setMinimumHeight(min(220, max(96, len(self._books) * 68)))
        scroll.setMaximumHeight(240)
        inner = QWidget(scroll)
        il = QVBoxLayout(inner)
        il.setContentsMargins(0, 0, 4, 0)
        il.setSpacing(6)
        for idx, b in enumerate(self._books[:40], 1):
            info = _describe_book_entry(b)
            item_box = QWidget(inner)
            item_lay = QHBoxLayout(item_box)
            item_lay.setContentsMargins(0, 2, 0, 2)
            item_lay.setSpacing(8)

            text_col = QVBoxLayout()
            text_col.setContentsMargins(0, 0, 0, 0)
            text_col.setSpacing(1)
            line = QLabel(f"{idx}. 《{info['title']}》 · {info['author']}", item_box)
            line.setTextFormat(Qt.PlainText)
            line.setProperty("role", "strong")
            detail = QLabel("", item_box)
            detail.setTextFormat(Qt.PlainText)
            detail.setProperty("role", "subtle")
            detail.setWordWrap(True)
            text_col.addWidget(line)
            text_col.addWidget(detail)

            badge = StatusBadge("待导出", role="muted", parent=item_box)
            item_lay.addLayout(text_col, 1)
            item_lay.addWidget(badge, 0, Qt.AlignTop)
            self._book_row_widgets.append((badge, detail))
            il.addWidget(item_box)
        if len(self._books) > 40:
            more = QLabel(f"其余 {len(self._books) - 40} 本将在队列中依次导出", inner)
            more.setProperty("role", "subtle")
            il.addWidget(more)
        scroll.setWidget(inner)
        lay.addWidget(scroll)
        return card

    def selected_mode(self) -> str:
        return self._mode

    def selected_format(self) -> str:
        data = self.format_combo.currentData()
        return str(data or "epub").strip().lower()

    def exported_paths(self) -> list[Path]:
        return list(self._exported_paths)

    def book_receipts(self) -> list[ExportBookReceipt]:
        return [replace(r) for r in self._receipts]

    def receipt_counts(self) -> dict[str, int]:
        counts = {
            "total": len(self._receipts),
            "succeeded": 0,
            "failed": 0,
            "cancelled": 0,
            "pending": 0,
        }
        for r in self._receipts:
            key = r.status if r.status in counts else "pending"
            counts[key] += 1
        return counts

    def current_export_options(self) -> ExportOptions:
        return ExportOptions(
            fmt=self.selected_format(),
            txt_encoding=str(self.txt_encoding_combo.currentData() or "utf-8"),
            line_ending="\n",
            include_toc=bool(self.include_toc_chk.isChecked()),
            include_cover=bool(self.include_cover_chk.isChecked()),
            include_annotations=bool(self.include_annotations_chk.isChecked()),
            page_preset=str(self.paper_preset_combo.currentData() or "A5"),
            font_family=str(self.font_family_combo.currentData() or "Microsoft YaHei"),
            font_size_pt=float(self.font_size_spin.value()),
            line_spacing=float(self.line_spacing_spin.value()),
            indent_paragraphs=True,
        )

    def _populate_format_combo(self, *, initial_fmt: str = "") -> None:
        items = NOTES_FORMAT_ITEMS if self._mode == "notes" else EXPORT_FORMAT_ITEMS
        target_fmt = (initial_fmt or self.selected_format()).lower()
        self.format_combo.blockSignals(True)
        self.format_combo.clear()
        for fmt_key, label in items:
            self.format_combo.addItem(label, fmt_key)
        idx = self.format_combo.findData(target_fmt)
        if idx < 0:
            fallback = "md" if self._mode == "notes" else "epub"
            idx = max(0, self.format_combo.findData(fallback))
        self.format_combo.setCurrentIndex(idx)
        self.format_combo.blockSignals(False)
        self._sync_parameter_controls()

    def _on_mode_changed(self, mode_key: str) -> None:
        new_mode = "notes" if str(mode_key or "").strip().lower() == "notes" else "full"
        if self._mode == "full" and new_mode == "notes":
            self._preferred_full_fmt = self.selected_format()
        self._mode = new_mode
        keep_fmt = self.selected_format() if new_mode == "notes" else self._preferred_full_fmt
        self._populate_format_combo(initial_fmt=keep_fmt)
        self._refresh_preview_and_receipts_ui()

    def _on_format_changed(self, _index: int = 0) -> None:
        if self._mode == "full":
            self._preferred_full_fmt = self.selected_format()
        self._sync_parameter_controls()
        self._refresh_preview_and_receipts_ui()

    def _on_output_dir_changed(self, _text: str = "") -> None:
        self._refresh_preview_and_receipts_ui()

    def _current_output_dir(self) -> Path:
        raw_dir = self.output_dir_edit.text().strip()
        return Path(raw_dir) if raw_dir else (default_download_dir() / "Ebooks")

    def _current_run_signature(self) -> tuple[str, str, str]:
        return (str(self._current_output_dir()), self._mode, self.selected_format())

    def _collect_batch_input_paths(self, store: Any | None) -> list[Path]:
        paths: list[Path] = []
        for entry in self._books:
            candidates: list[str] = []
            if isinstance(entry, dict):
                for key in ("file_path", "source_path", "local_path"):
                    val = str(entry.get(key) or "").strip()
                    if val:
                        candidates.append(val)
            norm = _describe_book_entry(entry)
            val_norm = str(norm.get("file_path") or "").strip()
            if val_norm:
                candidates.append(val_norm)
            book_id = str(norm.get("book_id") or "").strip()
            if store is not None and book_id and hasattr(store, "get_book"):
                row = store.get_book(book_id)
                if isinstance(row, dict):
                    val_db = str(row.get("file_path") or "").strip()
                    if val_db:
                        candidates.append(val_db)
            for raw in candidates:
                if not raw.lower().startswith(("http://", "https://")):
                    paths.append(Path(raw))
        return paths

    def _book_export_title(self, entry: Any, store: Any | None) -> str:
        if isinstance(entry, BookDocument):
            return entry.metadata.title or "未命名书籍"
        if isinstance(entry, BookMetadata):
            return entry.title or "未命名书籍"
        if hasattr(entry, "metadata") and isinstance(getattr(entry, "metadata", None), BookMetadata):
            return entry.metadata.title or "未命名书籍"
        if isinstance(entry, dict):
            if isinstance(entry.get("document"), BookDocument):
                return entry["document"].metadata.title or "未命名书籍"
            raw_title = str(entry.get("title") or "").strip()
            if raw_title:
                return raw_title
        norm = _describe_book_entry(entry)
        book_id = str(norm.get("book_id") or "").strip()
        if store is not None and book_id and hasattr(store, "get_book"):
            row = store.get_book(book_id)
            if isinstance(row, dict) and str(row.get("title") or "").strip():
                return str(row["title"]).strip()
        return norm["title"]

    @staticmethod
    def _desired_output_path(out_dir: Path, title: str, mode: str, fmt: str) -> Path:
        clean_ext = fmt.lstrip(".").lower() or ("md" if mode == "notes" else "epub")
        raw_stem = f"{title}_读书笔记" if mode == "notes" else title
        stem = _sanitize_export_stem(raw_stem)
        return out_dir / f"{stem}.{clean_ext}"

    def preview_output_paths(self) -> list[Path]:
        if not self._books:
            return []
        out_dir = self._current_output_dir()
        fmt = self.selected_format()
        mode = self._mode
        store = self._store
        same_run = self._last_run_signature == (str(out_dir), mode, fmt)
        protected = self._collect_batch_input_paths(store)
        reserved: list[Path] = []
        if same_run:
            for r in self._receipts:
                if r.status == "succeeded" and r.output_path is not None:
                    reserved.append(r.output_path)

        planned_list: list[Path] = []
        for idx, entry in enumerate(self._books):
            receipt = self._receipts[idx]
            if same_run and receipt.status == "succeeded" and receipt.output_path is not None:
                planned = receipt.output_path
            else:
                title = self._book_export_title(entry, store)
                desired = self._desired_output_path(out_dir, title, mode, fmt)
                planned = ebook_exporter.plan_nonconflicting_output_path(
                    desired,
                    protected_paths=protected,
                    reserved_paths=reserved,
                )
                reserved.append(planned)
            receipt.planned_path = planned
            planned_list.append(planned)
        return planned_list

    def _sync_retry_button(self) -> None:
        if not hasattr(self, "retry_failed_btn"):
            return
        counts = self.receipt_counts()
        can_retry = (
            self._worker is None
            and counts["failed"] > 0
            and self._last_run_signature == self._current_run_signature()
        )
        if can_retry:
            self.retry_failed_btn.setText(f"仅重试失败项 ({counts['failed']})")
            self.retry_failed_btn.setVisible(True)
            self.retry_failed_btn.setEnabled(True)
        else:
            self.retry_failed_btn.setVisible(False)
            self.retry_failed_btn.setEnabled(False)

    def _refresh_preview_and_receipts_ui(self) -> None:
        if not hasattr(self, "preview_label"):
            return
        paths = self.preview_output_paths()
        out_dir = self._current_output_dir()
        fmt = self.selected_format()
        same_run = self._last_run_signature == (str(out_dir), self._mode, fmt)

        if not paths:
            self.preview_label.setText("未选择待导出的书籍")
        elif len(paths) == 1:
            planned = paths[0]
            title = self._book_export_title(self._books[0], self._store)
            desired = self._desired_output_path(out_dir, title, self._mode, fmt)
            if same_run and self._receipts[0].status == "succeeded" and self._receipts[0].output_path is not None:
                saved = self._receipts[0].output_path
                self.preview_label.setText(f"{saved.name}  →  {saved}")
            elif planned.name != desired.name:
                self.preview_label.setText(f"{planned.name}  →  {planned}（检测到同名文件，自动另存）")
            else:
                self.preview_label.setText(f"{planned.name}  →  {planned}")
        else:
            names = "、".join(p.name for p in paths[:3])
            suffix = f" 等 {len(paths)} 个文件" if len(paths) > 3 else f"（共 {len(paths)} 个文件）"
            self.preview_label.setText(f"{out_dir}  →  {names}{suffix}")

        counts = self.receipt_counts()
        if hasattr(self, "batch_summary_badge"):
            if same_run and counts["pending"] < counts["total"]:
                parts = [f"成功 {counts['succeeded']}"]
                if counts["failed"]:
                    parts.append(f"失败 {counts['failed']}")
                if counts["cancelled"]:
                    parts.append(f"未处理 {counts['cancelled']}")
                role = "ok" if counts["succeeded"] == counts["total"] else ("err" if counts["failed"] else "warn")
                self.batch_summary_badge.set_badge(" · ".join(parts), role)
            else:
                self.batch_summary_badge.set_badge(f"待处理 {counts['total']}", "muted")

        for idx, (badge, detail_lbl) in enumerate(self._book_row_widgets):
            if idx >= len(self._receipts):
                break
            r = self._receipts[idx]
            planned = r.planned_path
            if same_run and r.status == "succeeded" and r.output_path is not None:
                badge.set_badge("已导出", "ok")
                detail_lbl.setText(f"已保存：{r.output_path}")
            elif same_run and r.status == "failed":
                badge.set_badge("失败", "err")
                detail_lbl.setText(f"失败原因：{r.error}")
            elif same_run and r.status == "cancelled":
                badge.set_badge("未处理", "muted")
                detail_lbl.setText(f"未处理：{r.error or '导出已取消'}")
            else:
                if len(self._books) == 1:
                    info = _describe_book_entry(self._books[0])
                    badge.set_badge("已离线" if info.get("offline") else "在线书源", "ok" if info.get("offline") else "muted")
                else:
                    badge.set_badge("待导出", "muted")
                detail_lbl.setText(f"预计输出：{planned.name}" if planned is not None else "")

        self._sync_retry_button()

    def _sync_parameter_controls(self) -> None:
        fmt = self.selected_format()
        is_full = self._mode == "full"
        is_pdf = fmt == "pdf"
        is_txt = fmt == "txt"

        self.paper_lbl.setEnabled(is_pdf)
        self.paper_preset_combo.setEnabled(is_pdf)
        self.font_lbl.setEnabled(is_pdf)
        self.font_family_combo.setEnabled(is_pdf)
        self.font_size_spin.setEnabled(is_pdf)
        self.line_spacing_spin.setEnabled(is_pdf)

        self.encoding_lbl.setEnabled(is_txt)
        self.txt_encoding_combo.setEnabled(is_txt)

        self.include_cover_chk.setEnabled(is_full and fmt in {"pdf", "epub", "azw3", "mobi", "html", "fb2"})
        self.include_toc_chk.setEnabled(is_full)
        self.include_annotations_chk.setEnabled(is_full)

    def _choose_output_dir(self) -> None:
        cur = self.output_dir_edit.text().strip() or str(default_download_dir() / "Ebooks")
        chosen = QFileDialog.getExistingDirectory(self, "选择导出目录", cur)
        if chosen:
            self.output_dir_edit.setText(chosen)

    def _open_output_dir(self) -> None:
        target = Path(self.output_dir_edit.text().strip() or (default_download_dir() / "Ebooks"))
        try:
            target.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))

    def _set_busy(self, busy: bool) -> None:
        self.start_btn.setEnabled(not busy and bool(self._books))
        self.mode_segment.setEnabled(not busy)
        self.format_combo.setEnabled(not busy)
        self.output_dir_edit.setEnabled(not busy)
        self.browse_dir_btn.setEnabled(not busy)
        if busy:
            self.retry_failed_btn.setEnabled(False)
            self.paper_preset_combo.setEnabled(False)
            self.txt_encoding_combo.setEnabled(False)
            self.font_family_combo.setEnabled(False)
            self.font_size_spin.setEnabled(False)
            self.line_spacing_spin.setEnabled(False)
            self.include_cover_chk.setEnabled(False)
            self.include_toc_chk.setEnabled(False)
            self.include_annotations_chk.setEnabled(False)
            self.cancel_btn.setText("取消导出")
        else:
            self._sync_parameter_controls()
            self._sync_retry_button()

    def _on_progress_updated(self, pct: int, message: str) -> None:
        if self._shut:
            return
        clamped = max(0, min(100, int(pct)))
        self.progress_bar.setValue(clamped)
        self.percent_badge.set_badge(f"{clamped}%", "accent" if clamped < 100 else "ok")
        if message:
            self.status_label.setText(message)

    def _emit_progress_safe(self, pct: int, message: str, cancel_ev: threading.Event | None = None) -> None:
        if self._shut or (cancel_ev is not None and cancel_ev.is_set()):
            return
        try:
            self._progress_signal.emit(pct, message)
        except RuntimeError:
            pass

    def _resolve_store(self) -> Any | None:
        if self._store is not None:
            return self._store
        try:
            from ...core.ebook_store import shared_ebook_store

            self._store = shared_ebook_store()
        except Exception:
            self._store = None
        return self._store

    def _open_stream_session(self, entry: Any, norm: dict[str, Any], store: Any) -> Any | None:
        if hasattr(entry, "download_full_book"):
            return entry
        if isinstance(entry, dict):
            for key in ("session", "stream_session"):
                sess = entry.get(key)
                if sess is not None and hasattr(sess, "download_full_book"):
                    return sess
        if self._stream_factory is not None:
            sig = inspect.signature(self._stream_factory)
            params = [
                p
                for p in sig.parameters.values()
                if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
            ]
            has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
            payload = entry if isinstance(entry, dict) else norm
            if has_varargs or len(params) >= 2:
                return self._stream_factory(payload, store)
            return self._stream_factory(payload)
        source_type = str(norm.get("source_type") or "").strip().lower()
        status = str(norm.get("status") or "").strip().lower()
        book_url = str(norm.get("book_url") or "").strip()
        is_remote_url = book_url.lower().startswith(("http://", "https://"))
        if store is not None and is_remote_url and source_type != "local" and status != "local":
            try:
                from ...core.ebook_hub import EbookHubService

                return EbookHubService().open_online_session(norm, store)
            except Exception:
                return None
        return None

    @staticmethod
    def _apply_preferred_title(doc: BookDocument, preferred_title: str) -> BookDocument:
        clean = str(preferred_title or "").strip()
        if clean and doc.metadata.title != clean:
            return replace(doc, metadata=replace(doc.metadata, title=clean))
        return doc

    def _load_or_download_full_book(
        self,
        entry: Any,
        store: Any,
        *,
        book_idx: int,
        total_books: int,
        stop: Callable[[], bool],
    ) -> tuple[BookDocument, str]:
        if isinstance(entry, BookDocument):
            return entry, entry.metadata.stable_book_id()
        if hasattr(entry, "metadata") and hasattr(entry, "chapters") and not isinstance(entry, dict):
            meta = entry.metadata
            bid = meta.stable_book_id() if isinstance(meta, BookMetadata) else ""
            return entry, bid
        if isinstance(entry, dict) and isinstance(entry.get("document"), BookDocument):
            doc = entry["document"]
            return doc, doc.metadata.stable_book_id()

        norm = _describe_book_entry(entry)
        book_id = str(norm.get("book_id") or "").strip()
        db_row = store.get_book(book_id) if (store is not None and book_id and hasattr(store, "get_book")) else None
        preferred_title = ""
        if isinstance(entry, dict) and str(entry.get("title") or "").strip():
            preferred_title = str(entry["title"]).strip()
        elif isinstance(db_row, dict) and str(db_row.get("title") or "").strip():
            preferred_title = str(db_row["title"]).strip()
        title = preferred_title or norm["title"]
        prefix = f"[{book_idx + 1}/{total_books}] " if total_books > 1 else ""
        base_pct = int((book_idx * 100) / max(1, total_books))
        span_pct = max(1, int(100 / max(1, total_books)))

        # Direct session object or dict with embedded stream session
        direct_sess = None
        if hasattr(entry, "download_full_book"):
            direct_sess = entry
        elif isinstance(entry, dict):
            direct_sess = entry.get("session") or entry.get("stream_session")

        file_path = str((db_row or {}).get("file_path") or norm.get("file_path") or "").strip()
        source_type = str((db_row or {}).get("source_type") or norm.get("source_type") or "").strip().lower()
        status = str((db_row or {}).get("status") or norm.get("status") or "").strip().lower()
        book_url = str((db_row or {}).get("book_url") or norm.get("book_url") or "").strip()
        is_remote_url = book_url.lower().startswith(("http://", "https://"))

        # 1. Local / already-downloaded file on disk
        if file_path and Path(file_path).is_file():
            self._emit_progress_safe(base_pct + int(span_pct * 0.15), f"{prefix}正在解析《{title}》...")
            if store is not None and book_id and hasattr(store, "load_book_document"):
                doc = store.load_book_document(book_id)
                if doc is not None and doc.chapters:
                    return self._apply_preferred_title(doc, preferred_title), book_id
            from ...core.ebook_parser import parse_ebook_file

            doc = parse_ebook_file(file_path, cancel=stop)
            doc = self._apply_preferred_title(doc, preferred_title)
            return doc, (book_id or doc.metadata.stable_book_id())

        if file_path and not Path(file_path).is_file():
            if store is not None and book_id and hasattr(store, "load_book_document"):
                doc = store.load_book_document(book_id)
                if doc is not None and doc.chapters:
                    return self._apply_preferred_title(doc, preferred_title), book_id
            if direct_sess is None and (source_type == "local" or status == "local" or not is_remote_url):
                raise FileNotFoundError(f"无法读取《{title}》：本地文件不存在（{file_path}）。")

        # 2. Check whether online book still has uncached chapters
        total_ch = int((db_row or {}).get("total_chapters") or norm.get("total_chapters") or 0)
        if direct_sess is not None and hasattr(direct_sess, "toc"):
            total_ch = max(total_ch, len(getattr(direct_sess, "toc", ()) or ()))
        cached_indices: set[int] = set()
        if store is not None and book_id and hasattr(store, "cached_chapter_indices"):
            cached_indices = set(store.cached_chapter_indices(book_id))

        all_chapters_cached = (
            total_ch > 0
            and len(cached_indices) >= total_ch
        ) or (status == "offline" and len(cached_indices) > 0 and total_ch <= len(cached_indices))

        if not all_chapters_cached:
            session = direct_sess or self._open_stream_session(entry, norm, store)
            if session is not None and hasattr(session, "download_full_book"):
                self._emit_progress_safe(base_pct + 2, f"{prefix}正在下载《{title}》剩余章节...")

                def _on_dl_progress(done_n: int, total_n: int, ch_title: str = "") -> None:
                    if stop():
                        return
                    frac = min(1.0, max(0.0, done_n / max(1, total_n)))
                    pct = base_pct + int(span_pct * 0.58 * frac)
                    tail = f" · {ch_title}" if ch_title else ""
                    self._emit_progress_safe(
                        pct,
                        f"{prefix}正在缓存章节 ({done_n}/{total_n}){tail}",
                    )

                doc = session.download_full_book(progress_cb=_on_dl_progress, cancel=stop)
                resolved_id = (
                    str(getattr(session, "book_id", "") or "")
                    or doc.metadata.stable_book_id()
                    or book_id
                )
                return self._apply_preferred_title(doc, preferred_title), resolved_id

        # 3. Load cached chapters from store
        if store is not None and book_id and hasattr(store, "load_book_document"):
            doc = store.load_book_document(book_id)
            if doc is not None and doc.chapters:
                return self._apply_preferred_title(doc, preferred_title), book_id

        raise ValueError(f"无法读取《{title}》的完整章节，请先检查书源连接或本地文件。")

    def _collect_annotations(self, entry: Any, book_id: str, store: Any) -> list[AnnotationItem]:
        if isinstance(entry, dict) and isinstance(entry.get("annotations"), list):
            return [a for a in entry["annotations"] if isinstance(a, AnnotationItem)]
        if store is not None and book_id and hasattr(store, "list_annotations"):
            return list(store.list_annotations(book_id))
        return []

    def _resolve_metadata_only(self, entry: Any, store: Any) -> tuple[BookMetadata, str]:
        if isinstance(entry, BookDocument):
            return entry.metadata, entry.metadata.stable_book_id()
        if isinstance(entry, BookMetadata):
            return entry, entry.stable_book_id()
        if hasattr(entry, "metadata") and isinstance(getattr(entry, "metadata", None), BookMetadata):
            meta = entry.metadata
            return meta, meta.stable_book_id()
        if isinstance(entry, dict) and isinstance(entry.get("document"), BookDocument):
            doc = entry["document"]
            return doc.metadata, doc.metadata.stable_book_id()

        has_inline_notes = isinstance(entry, dict) and isinstance(entry.get("annotations"), list)
        has_session = isinstance(entry, dict) and any(
            hasattr(entry.get(k), "download_full_book") for k in ("session", "stream_session")
        )

        norm = _describe_book_entry(entry)
        book_id = str(norm.get("book_id") or "").strip()
        row = None
        if store is not None and book_id and hasattr(store, "get_book"):
            row = store.get_book(book_id)
            if isinstance(row, dict):
                merged = dict(norm)
                merged.update({k: v for k, v in row.items() if v not in (None, "", [])})
                if isinstance(entry, dict) and str(entry.get("title") or "").strip():
                    merged["title"] = str(entry["title"]).strip()
                norm = normalize_book_card_dict(merged)

        file_path = str((row or {}).get("file_path") or norm.get("file_path") or "").strip()
        if file_path and not Path(file_path).is_file() and not has_inline_notes:
            raise FileNotFoundError(f"无法导出《{norm['title']}》的读书笔记：本地文件不存在（{file_path}）。")
        if not isinstance(row, dict) and not file_path and not has_inline_notes and not has_session:
            raise ValueError(f"无法导出《{norm['title']}》的读书笔记：未找到书籍记录或本地文件。")

        meta = BookMetadata(
            title=norm["title"],
            authors=norm["authors"],
            book_id=book_id,
            isbn=str(norm.get("isbn") or ""),
            language=str(norm.get("language") or "zh"),
            publisher=str(norm.get("publisher") or ""),
            pub_year=str(norm.get("pub_year") or ""),
            category=str(norm.get("category") or ""),
            description=str(norm.get("intro") or ""),
            source_id=str(norm.get("source_id") or ""),
            source_name=str(norm.get("source_name") or ""),
            source_url=str(norm.get("book_url") or norm.get("source_url") or ""),
            cover_url=str(norm.get("cover_url") or ""),
            cover_bytes=norm.get("cover_bytes") or b"",
            format_hint=str(norm.get("format_badge") or "epub").lower(),
        )
        return meta, (book_id or meta.stable_book_id())

    @staticmethod
    def _allocate_output_path(out_dir: Path, stem: str, ext: str, used_paths: set[Path]) -> Path:
        clean_ext = ext.lstrip(".").lower()
        candidate = out_dir / f"{stem}.{clean_ext}"
        counter = 2
        while candidate in used_paths:
            candidate = out_dir / f"{stem} ({counter}).{clean_ext}"
            counter += 1
        used_paths.add(candidate)
        return candidate

    def start_export(self) -> None:
        self._start_export_run(only_failed=False)

    def retry_failed(self) -> None:
        self._start_export_run(only_failed=True)

    def _start_export_run(self, *, only_failed: bool) -> None:
        if self._worker is not None or not self._books:
            return
        out_dir = self._current_output_dir()
        options = self.current_export_options()
        mode = self._mode
        books_snapshot = list(self._books)
        store = self._resolve_store()

        if only_failed:
            target_indices = [i for i, r in enumerate(self._receipts) if r.status == "failed"]
            if not target_indices:
                return
            for i in target_indices:
                self._receipts[i].status = "pending"
                self._receipts[i].output_path = None
                self._receipts[i].error = ""
        else:
            target_indices = list(range(len(books_snapshot)))
            for r in self._receipts:
                r.status = "pending"
                r.output_path = None
                r.error = ""
            self._exported_paths = []

        self._last_run_signature = (str(out_dir), mode, options.fmt)
        self._active_target_indices = list(target_indices)
        protected_inputs = self._collect_batch_input_paths(store)
        for r in self._receipts:
            if r.status == "succeeded" and r.output_path is not None:
                protected_inputs.append(r.output_path)

        self._set_busy(True)
        start_msg = "正在重试失败书籍..." if only_failed else "正在准备导出任务..."
        self._on_progress_updated(1, start_msg)

        cancel_ev = threading.Event()
        self._cancel_event = cancel_ev
        self._live_cancel_events.add(cancel_ev)

        def _run_batch(stop: Callable[[], bool]) -> list[tuple[int, str, str, str]]:
            def effective_stop() -> bool:
                return cancel_ev.is_set() or stop()
            out_dir.mkdir(parents=True, exist_ok=True)
            run_total = len(target_indices)
            updates: list[tuple[int, str, str, str]] = []

            for step_pos, idx in enumerate(target_indices):
                if effective_stop():
                    for rem_idx in target_indices[step_pos:]:
                        updates.append((rem_idx, "cancelled", "", "未处理（导出已取消）"))
                    break

                entry = books_snapshot[idx]
                base_pct = int((step_pos * 100) / max(1, run_total))
                span_pct = max(1, int(100 / max(1, run_total)))
                prefix = f"[{step_pos + 1}/{run_total}] " if run_total > 1 else ""

                try:
                    if mode == "notes":
                        meta, book_id = self._resolve_metadata_only(entry, store)
                        if effective_stop():
                            raise ValueError("已取消导出")
                        notes = self._collect_annotations(entry, book_id, store)
                        target_path = self._desired_output_path(out_dir, meta.title, "notes", options.fmt)
                        self._emit_progress_safe(
                            base_pct + int(span_pct * 0.35),
                            f"{prefix}正在导出《{meta.title}》高亮与读书笔记...",
                            cancel_ev,
                        )
                        saved = ebook_exporter.export_annotations(
                            meta,
                            notes,
                            target_path,
                            fmt=options.fmt,
                            options=options,
                            cancel=effective_stop,
                            protected_paths=protected_inputs,
                        )
                        updates.append((idx, "succeeded", str(saved), ""))
                    else:
                        doc, book_id = self._load_or_download_full_book(
                            entry,
                            store,
                            book_idx=step_pos,
                            total_books=run_total,
                            stop=effective_stop,
                        )
                        if effective_stop():
                            raise ValueError("已取消导出")
                        notes = (
                            self._collect_annotations(entry, book_id, store)
                            if options.include_annotations
                            else []
                        )
                        target_path = self._desired_output_path(out_dir, doc.metadata.title, "full", options.fmt)
                        export_start_pct = base_pct + int(span_pct * 0.60)
                        export_span_pct = max(1, (base_pct + span_pct) - export_start_pct)

                        def _on_export_prog(
                            done_n: int,
                            total_n: int,
                            label: str = "",
                            _s=export_start_pct,
                            _sp=export_span_pct,
                            _pf=prefix,
                            _t=doc.metadata.title,
                        ) -> None:
                            if effective_stop():
                                return
                            frac = min(1.0, max(0.0, done_n / max(1, total_n)))
                            pct = min(99, _s + int(_sp * frac))
                            detail = label or f"正在排版导出《{_t}》 ({options.fmt.upper()})"
                            self._emit_progress_safe(pct, f"{_pf}{detail}", cancel_ev)

                        self._emit_progress_safe(
                            export_start_pct,
                            f"{prefix}正在导出《{doc.metadata.title}》为 {options.fmt.upper()}...",
                            cancel_ev,
                        )
                        saved = ebook_exporter.export_book(
                            doc,
                            target_path,
                            options=options,
                            annotations=notes,
                            progress_cb=_on_export_prog,
                            cancel=effective_stop,
                            protected_paths=protected_inputs,
                        )
                        updates.append((idx, "succeeded", str(saved), ""))

                    done_pct = int(((step_pos + 1) * 100) / max(1, run_total))
                    self._emit_progress_safe(
                        min(99, done_pct),
                        f"{prefix}已完成 {step_pos + 1}/{run_total}",
                        cancel_ev,
                    )
                except Exception as exc:
                    err_text = str(exc) or type(exc).__name__
                    if effective_stop() or "取消" in err_text:
                        updates.append((idx, "cancelled", "", "导出已取消"))
                        for rem_idx in target_indices[step_pos + 1 :]:
                            updates.append((rem_idx, "cancelled", "", "未处理（导出已取消）"))
                        break
                    updates.append((idx, "failed", "", f"{type(exc).__name__}: {err_text}"))

            return updates

        worker = FnWorker(_run_batch, parent=None, abandon=True)
        self._worker = worker
        self._live_workers.add(worker)
        QObject.connect(
            worker,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, w=worker: self._on_export_done(w, res, err),
            Qt.QueuedConnection,
        )
        worker.start()

    def _on_export_done(self, worker: FnWorker, result: Any, error: Any) -> None:
        release(worker)
        disconnect_all(worker.done)
        if not is_qt_valid(self):
            return
        self._live_workers.discard(worker)
        if self._worker is worker:
            self._worker = None
            if self._cancel_event is not None:
                self._live_cancel_events.discard(self._cancel_event)
            self._cancel_event = None
        if self._shut:
            return

        for idx, st, saved_str, err_str in (result or ()):
            if 0 <= idx < len(self._receipts):
                r = self._receipts[idx]
                r.status = st
                r.output_path = Path(saved_str) if (st == "succeeded" and saved_str) else None
                r.error = err_str

        if error is not None:
            err_text = str(error)
            fallback_status = "cancelled" if "取消" in err_text else "failed"
            for idx in getattr(self, "_active_target_indices", ()):
                if 0 <= idx < len(self._receipts) and self._receipts[idx].status == "pending":
                    self._receipts[idx].status = fallback_status
                    self._receipts[idx].output_path = None
                    self._receipts[idx].error = "导出已取消" if fallback_status == "cancelled" else err_text

        self._exported_paths = [
            r.output_path
            for r in self._receipts
            if r.status == "succeeded" and r.output_path is not None
        ]
        self._set_busy(False)
        self._refresh_preview_and_receipts_ui()

        counts = self.receipt_counts()
        total = counts["total"]
        succeeded = counts["succeeded"]
        failed = counts["failed"]
        cancelled = counts["cancelled"]
        self.cancel_btn.setText("关闭")

        if total > 0 and succeeded == total:
            self.progress_bar.setValue(100)
            self.percent_badge.set_badge("100%", "ok")
            if len(self._exported_paths) == 1:
                self.status_label.setText(f"导出完成：{self._exported_paths[0].name}")
            else:
                self.status_label.setText(f"导出完成：共生成 {len(self._exported_paths)} 个文件")
            self.export_completed.emit([str(p) for p in self._exported_paths])
            return

        pct = int((succeeded * 100) / max(1, total))
        self.progress_bar.setValue(pct)
        if cancelled > 0:
            self.percent_badge.set_badge("已取消", "muted")
            parts = [f"成功 {succeeded}"]
            if failed:
                parts.append(f"失败 {failed}")
            parts.append(f"未处理 {cancelled}")
            self.status_label.setText("导出已取消：" + " · ".join(parts))
            return

        if succeeded > 0 and failed > 0:
            self.percent_badge.set_badge(f"{succeeded}/{total}", "warn")
            self.status_label.setText(f"部分完成：成功 {succeeded} · 失败 {failed}（可仅重试失败项）")
            return

        first_err = next((r.error for r in self._receipts if r.error), "导出失败")
        self.percent_badge.set_badge("失败", "err")
        self.status_label.setText(f"导出失败：{first_err}")

    def _teardown_worker(self) -> None:
        cancel_ev = self._cancel_event
        self._cancel_event = None
        if cancel_ev is not None:
            cancel_ev.set()
            self._live_cancel_events.discard(cancel_ev)
        worker = self._worker
        self._worker = None
        if worker is not None:
            self._live_workers.discard(worker)
            worker.cancel()
            disconnect_all(worker.done)
            release(worker)

    def cancel_export(self) -> None:
        if self._cancel_event is not None:
            self._cancel_event.set()
        if self._worker is not None:
            self._worker.cancel()

    def _on_cancel_clicked(self) -> None:
        if self._worker is not None:
            self.status_label.setText("正在停止导出任务...")
            self.cancel_export()
            return
        if self._exported_paths:
            self.accept()
        else:
            self.reject()

    def shutdown(self) -> None:
        self._shut = True
        unbind = getattr(self, "_unbind_theme", None)
        if callable(unbind):
            unbind()
        disconnect_all(self._progress_signal)
        self._teardown_worker()

    def done(self, result: int) -> None:
        self.shutdown()
        super().done(result)

    def reject(self) -> None:
        self.shutdown()
        super().reject()

    def closeEvent(self, event) -> None:  # noqa: N802
        self.shutdown()
        super().closeEvent(event)


__all__ = [
    "EXPORT_FORMAT_ITEMS",
    "EXPORT_MODE_ITEMS",
    "EbookExportDialog",
    "ExportBookReceipt",
    "NOTES_FORMAT_ITEMS",
    "PDF_PAPER_PRESETS",
    "TXT_ENCODING_ITEMS",
]
