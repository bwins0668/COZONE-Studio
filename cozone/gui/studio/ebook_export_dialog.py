"""电子书多格式离线转换与读书笔记导出对话框。"""
from __future__ import annotations

from collections.abc import Sequence
import inspect
from pathlib import Path
import re
from typing import Any, Callable

from PySide6.QtCore import QSize, Qt, QUrl, Signal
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
from ..qthreads import FnWorker, release
from .ebook_widgets import (
    EbookCoverWidget,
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
        self.setMinimumWidth(560)

        self._books: list[Any] = _coerce_book_list(books)
        self._store = store
        self._stream_factory: Callable[..., Any] | None = (
            stream_factory if callable(stream_factory) else None
        )
        self._worker: FnWorker | None = None
        self._exported_paths: list[Path] = []
        self._mode: str = "notes" if str(initial_mode or "").strip().lower() == "notes" else "full"
        self._preferred_full_fmt: str = str(initial_format or "epub").strip().lower().lstrip(".") or "epub"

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
        self.font_size_spin.setMinimumHeight(30)

        spacing_lbl = QLabel("行距", typo_box)
        spacing_lbl.setProperty("role", "muted")
        self.line_spacing_spin = QDoubleSpinBox(typo_box)
        self.line_spacing_spin.setRange(1.20, 2.60)
        self.line_spacing_spin.setSingleStep(0.05)
        self.line_spacing_spin.setDecimals(2)
        self.line_spacing_spin.setValue(1.75)
        self.line_spacing_spin.setMinimumHeight(30)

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

        self.start_btn = QPushButton("开始导出", self)
        self.start_btn.setMinimumHeight(34)
        self.start_btn.setMinimumWidth(124)
        self.start_btn.setDefault(True)
        self.start_btn.clicked.connect(self.start_export)

        style_dialog_buttons(
            primary=(self.start_btn,),
            pill=(self.browse_dir_btn,),
            ghost=(self.cancel_btn, self.open_dir_btn),
        )
        btn_bar.addWidget(self.cancel_btn)
        btn_bar.addWidget(self.start_btn)
        root.addLayout(btn_bar)

        self._progress_signal.connect(self._on_progress_updated, Qt.QueuedConnection)
        self._populate_format_combo(initial_fmt=self._preferred_full_fmt)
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

            meta_col.addWidget(t_lbl)
            meta_col.addWidget(s_lbl)
            row.addLayout(meta_col, 1)

            state_txt = "已离线" if info.get("offline") else "在线书源"
            state_role = "ok" if info.get("offline") else "muted"
            row.addWidget(StatusBadge(state_txt, role=state_role, parent=card))
            lay.addLayout(row)
            return card

        hdr = QHBoxLayout()
        hdr.setContentsMargins(0, 0, 0, 0)
        h_lbl = QLabel(f"批量导出队列（共 {len(self._books)} 本）", card)
        h_lbl.setProperty("role", "strong")
        hdr.addWidget(h_lbl, 1)
        lay.addLayout(hdr)

        scroll = QScrollArea(card)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.NoFrame)
        scroll.setMaximumHeight(104)
        inner = QWidget(scroll)
        il = QVBoxLayout(inner)
        il.setContentsMargins(0, 0, 4, 0)
        il.setSpacing(4)
        for idx, b in enumerate(self._books[:40], 1):
            info = _describe_book_entry(b)
            line = QLabel(f"{idx}. 《{info['title']}》 · {info['author']}", inner)
            line.setTextFormat(Qt.PlainText)
            line.setProperty("role", "muted")
            il.addWidget(line)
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

    def _on_format_changed(self, _index: int = 0) -> None:
        if self._mode == "full":
            self._preferred_full_fmt = self.selected_format()
        self._sync_parameter_controls()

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

    def _on_progress_updated(self, pct: int, message: str) -> None:
        clamped = max(0, min(100, int(pct)))
        self.progress_bar.setValue(clamped)
        self.percent_badge.set_badge(f"{clamped}%", "accent" if clamped < 100 else "ok")
        if message:
            self.status_label.setText(message)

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
        if store is not None and norm.get("book_url"):
            try:
                from ...core.ebook_hub import EbookHubService

                return EbookHubService().open_online_session(norm, store)
            except Exception:
                return None
        return None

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
        title = norm["title"]
        prefix = f"[{book_idx + 1}/{total_books}] " if total_books > 1 else ""
        base_pct = int((book_idx * 100) / max(1, total_books))
        span_pct = max(1, int(100 / max(1, total_books)))

        # Direct session object or dict with embedded stream session
        direct_sess = None
        if hasattr(entry, "download_full_book"):
            direct_sess = entry
        elif isinstance(entry, dict):
            direct_sess = entry.get("session") or entry.get("stream_session")

        db_row = store.get_book(book_id) if (store is not None and book_id and hasattr(store, "get_book")) else None
        file_path = str((db_row or {}).get("file_path") or norm.get("file_path") or "").strip()

        # 1. Local / already-downloaded file on disk
        if file_path and Path(file_path).is_file():
            self._progress_signal.emit(base_pct + int(span_pct * 0.15), f"{prefix}正在解析《{title}》...")
            if store is not None and book_id and hasattr(store, "load_book_document"):
                doc = store.load_book_document(book_id)
                if doc is not None and doc.chapters:
                    return doc, book_id
            from ...core.ebook_parser import parse_ebook_file

            doc = parse_ebook_file(file_path, cancel=stop)
            return doc, (book_id or doc.metadata.stable_book_id())

        # 2. Check whether online book still has uncached chapters
        total_ch = int((db_row or {}).get("total_chapters") or norm.get("total_chapters") or 0)
        if direct_sess is not None and hasattr(direct_sess, "toc"):
            total_ch = max(total_ch, len(getattr(direct_sess, "toc", ()) or ()))
        status = str((db_row or {}).get("status") or norm.get("status") or "").strip().lower()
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
                self._progress_signal.emit(base_pct + 2, f"{prefix}正在下载《{title}》剩余章节...")

                def _on_dl_progress(done_n: int, total_n: int, ch_title: str = "") -> None:
                    frac = min(1.0, max(0.0, done_n / max(1, total_n)))
                    pct = base_pct + int(span_pct * 0.58 * frac)
                    tail = f" · {ch_title}" if ch_title else ""
                    self._progress_signal.emit(
                        pct,
                        f"{prefix}正在缓存章节 ({done_n}/{total_n}){tail}",
                    )

                doc = session.download_full_book(progress_cb=_on_dl_progress, cancel=stop)
                resolved_id = (
                    str(getattr(session, "book_id", "") or "")
                    or doc.metadata.stable_book_id()
                    or book_id
                )
                return doc, resolved_id

        # 3. Load cached chapters from store
        if store is not None and book_id and hasattr(store, "load_book_document"):
            doc = store.load_book_document(book_id)
            if doc is not None and doc.chapters:
                return doc, book_id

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

        norm = _describe_book_entry(entry)
        book_id = str(norm.get("book_id") or "").strip()
        if store is not None and book_id and hasattr(store, "get_book"):
            row = store.get_book(book_id)
            if isinstance(row, dict):
                merged = dict(norm)
                merged.update({k: v for k, v in row.items() if v not in (None, "", [])})
                norm = normalize_book_card_dict(merged)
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
        if self._worker is not None or not self._books:
            return
        raw_dir = self.output_dir_edit.text().strip()
        out_dir = Path(raw_dir) if raw_dir else (default_download_dir() / "Ebooks")
        options = self.current_export_options()
        mode = self._mode
        books_snapshot = list(self._books)
        store = self._resolve_store()

        self._exported_paths = []
        self._set_busy(True)
        self._on_progress_updated(1, "正在准备导出任务...")

        def _run_batch(stop: Callable[[], bool]) -> list[str]:
            out_dir.mkdir(parents=True, exist_ok=True)
            total = len(books_snapshot)
            used_paths: set[Path] = set()
            written: list[str] = []

            for idx, entry in enumerate(books_snapshot):
                if stop():
                    raise ValueError("已取消导出")
                base_pct = int((idx * 100) / max(1, total))
                span_pct = max(1, int(100 / max(1, total)))
                prefix = f"[{idx + 1}/{total}] " if total > 1 else ""

                if mode == "notes":
                    meta, book_id = self._resolve_metadata_only(entry, store)
                    notes = self._collect_annotations(entry, book_id, store)
                    stem = _sanitize_export_stem(f"{meta.title}_读书笔记")
                    target_path = self._allocate_output_path(out_dir, stem, options.fmt, used_paths)
                    self._progress_signal.emit(
                        base_pct + int(span_pct * 0.35),
                        f"{prefix}正在导出《{meta.title}》高亮与读书笔记...",
                    )
                    saved = ebook_exporter.export_annotations(
                        meta,
                        notes,
                        target_path,
                        fmt=options.fmt,
                        options=options,
                    )
                    written.append(str(saved))
                else:
                    doc, book_id = self._load_or_download_full_book(
                        entry,
                        store,
                        book_idx=idx,
                        total_books=total,
                        stop=stop,
                    )
                    if stop():
                        raise ValueError("已取消导出")
                    notes = (
                        self._collect_annotations(entry, book_id, store)
                        if options.include_annotations
                        else []
                    )
                    stem = _sanitize_export_stem(doc.metadata.title)
                    target_path = self._allocate_output_path(out_dir, stem, options.fmt, used_paths)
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
                        frac = min(1.0, max(0.0, done_n / max(1, total_n)))
                        pct = min(99, _s + int(_sp * frac))
                        detail = label or f"正在排版导出《{_t}》 ({options.fmt.upper()})"
                        self._progress_signal.emit(pct, f"{_pf}{detail}")

                    self._progress_signal.emit(
                        export_start_pct,
                        f"{prefix}正在导出《{doc.metadata.title}》为 {options.fmt.upper()}...",
                    )
                    saved = ebook_exporter.export_book(
                        doc,
                        target_path,
                        options=options,
                        annotations=notes,
                        progress_cb=_on_export_prog,
                        cancel=stop,
                    )
                    written.append(str(saved))

                done_pct = int(((idx + 1) * 100) / max(1, total))
                self._progress_signal.emit(min(99, done_pct), f"{prefix}已完成 {idx + 1}/{total}")

            return written

        worker = FnWorker(_run_batch, self)
        self._worker = worker
        worker.done.connect(
            lambda res, err, w=worker: self._on_export_done(w, res, err),
            Qt.QueuedConnection,
        )
        worker.start()

    def _on_export_done(self, worker: FnWorker, result: Any, error: Any) -> None:
        if self._worker is worker:
            self._worker = None
        release(worker)
        self._set_busy(False)

        if error is not None:
            err_text = str(error)
            if "取消" in err_text:
                self.status_label.setText("导出已取消")
                self.percent_badge.set_badge("已取消", "muted")
            else:
                self.status_label.setText(f"导出失败：{err_text}")
                self.percent_badge.set_badge("失败", "err")
            self.cancel_btn.setText("关闭")
            return

        paths = [Path(p) for p in (result or ()) if p]
        self._exported_paths = paths
        self.progress_bar.setValue(100)
        self.percent_badge.set_badge("100%", "ok")
        if len(paths) == 1:
            self.status_label.setText(f"导出完成：{paths[0].name}")
        else:
            self.status_label.setText(f"导出完成：共生成 {len(paths)} 个文件")
        self.cancel_btn.setText("关闭")
        self.export_completed.emit([str(p) for p in paths])

    def cancel_export(self) -> None:
        if self._worker is not None:
            self._worker.cancel()

    def _on_cancel_clicked(self) -> None:
        if self._worker is not None:
            self.status_label.setText("正在停止导出任务...")
            self._worker.cancel()
            return
        if self._exported_paths:
            self.accept()
        else:
            self.reject()

    def reject(self) -> None:
        if self._worker is not None:
            self._worker.cancel()
            self._worker.wait(1500)
            release(self._worker)
            self._worker = None
        super().reject()

    def closeEvent(self, event) -> None:  # noqa: N802
        if self._worker is not None:
            self._worker.cancel()
            self._worker.wait(1500)
            release(self._worker)
            self._worker = None
        super().closeEvent(event)


__all__ = [
    "EXPORT_FORMAT_ITEMS",
    "EXPORT_MODE_ITEMS",
    "EbookExportDialog",
    "NOTES_FORMAT_ITEMS",
    "PDF_PAPER_PRESETS",
    "TXT_ENCODING_ITEMS",
]
