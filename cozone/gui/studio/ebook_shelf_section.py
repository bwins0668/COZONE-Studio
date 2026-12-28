"""电子书离线书架与右侧速览导出双栏工作台（方案 02 · 左书库·右速览双栏版）。"""
from __future__ import annotations

from collections.abc import Callable, Iterable
import inspect
from pathlib import Path
import time
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QEvent, QObject, QRectF, QSignalBlocker, Qt, SIGNAL, Signal
from PySide6.QtGui import (
    QAction,
    QColor,
    QDragEnterEvent,
    QDragLeaveEvent,
    QDragMoveEvent,
    QDropEvent,
    QFont,
    QFontMetrics,
    QPainter,
    QPen,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ...core.ebook_importer import SUPPORTED_EBOOK_EXTS, import_local_ebooks, is_ebook_path
from ...core.ebook_stream_reader import FullBookCacheManager, FullBookCacheProgress
from ..qthreads import FnWorker, disconnect_all, release
from .ebook_widgets import (
    AsyncCoverPool,
    EbookCoverWidget,
    is_qt_valid,
    normalize_book_card_dict,
    retire_child_widget,
    shared_cover_pool,
)
from .motion import attach_console_hover
from .theme import mono_font, studio_theme
from .widgets import (
    EmptyState,
    PillSegment,
    StatusBadge,
    StudioCard,
    _bind_theme_changed,
)
from .widgets_dialogs import exec_and_cleanup_menu

if TYPE_CHECKING:
    from ...core.ebook_hub import EbookHubService
    from ...core.ebook_store import EbookStore

SHELF_SCOPE_ITEMS: tuple[tuple[str, str], ...] = (
    ("all", "全部"),
    ("reading", "阅读中"),
    ("unread", "未读"),
    ("local", "本地导入"),
)

_SHELF_SCOPE_TIPS: dict[str, str] = {
    "all": "查看全部藏书",
    "reading": "查看阅读中书籍",
    "unread": "查看未读书籍",
    "local": "查看本地导入书籍",
}

SHELF_FORMAT_ITEMS: tuple[tuple[str, str], ...] = (
    ("all", "全部格式"),
    ("epub", "EPUB"),
    ("pdf", "PDF"),
    ("txt", "TXT"),
    ("mobi_azw3", "MOBI/AZW3"),
    ("online", "在线章节"),
)

SHELF_VIEW_ITEMS: tuple[tuple[str, str], ...] = (
    ("grid", "封面网格"),
    ("list", "紧凑列表"),
)

QUICK_EXPORT_SPECS: tuple[tuple[str, str, str], ...] = (
    ("txt", "导出 TXT", "导出为 TXT"),
    ("pdf", "导出 PDF", "导出为 PDF"),
    ("epub", "导出 EPUB", "导出为 EPUB"),
    ("azw3", "导出 AZW3", "导出为 AZW3"),
    ("mobi", "导出 MOBI", "导出为 MOBI"),
    ("md", "导出 MD", "导出为 MD"),
    ("html", "导出 HTML", "导出为 HTML"),
    ("fb2", "导出 FB2", "导出为 FB2"),
)

_GRID_COLUMNS = 4
_FILE_DIALOG_FILTER = (
    "电子书文件 (*.epub *.pdf *.txt *.mobi *.azw3 *.fb2 *.md *.markdown *.html *.htm);;所有文件 (*)"
)


def _has_local_file(book: dict[str, Any]) -> bool:
    fp = str(book.get("file_path") or "").strip()
    if not fp:
        return False
    try:
        return Path(fp).is_file()
    except OSError:
        return False


def _is_online_book(book: dict[str, Any]) -> bool:
    src_type = str(book.get("source_type") or "").strip().lower()
    if src_type == "local":
        return False
    if src_type == "online":
        return True
    fmt = str(book.get("format") or book.get("format_name") or "").strip().lower().lstrip(".")
    if fmt in {"stream", "online", "legado"}:
        return True
    return bool(str(book.get("source_url") or book.get("book_url") or "").strip()) and not _has_local_file(book)


def _is_fully_offline(book: dict[str, Any]) -> bool:
    status = str(book.get("status") or "").strip().lower()
    if status in {"offline", "local", "downloaded", "cached"}:
        return True
    src_type = str(book.get("source_type") or "").strip().lower()
    if src_type == "local":
        return True
    if _has_local_file(book):
        return True
    total_ch = max(0, int(book.get("total_chapters") or 0))
    cached_ch = max(0, int(book.get("cached_chapter_count") or 0))
    if total_ch > 0 and cached_ch >= total_ch:
        return True
    return bool(book.get("offline"))


def _is_reading_book(book: dict[str, Any]) -> bool:
    status = str(book.get("status") or "").strip().lower()
    if status == "reading":
        return True
    pct = float(book.get("progress_pct") or 0.0)
    if 0.0 < pct < 99.95:
        return True
    updated_at = float(book.get("progress_updated_at") or 0.0)
    if updated_at > 0.0 and pct < 99.95:
        return True
    if int(book.get("chapter_index") or 0) > 0 or int(book.get("page_index") or 0) > 0:
        return pct < 99.95
    return False


def _is_unread_book(book: dict[str, Any]) -> bool:
    pct = float(book.get("progress_pct") or 0.0)
    if pct > 0.0:
        return False
    return not _is_reading_book(book)


def _has_reading_history(book: dict[str, Any]) -> bool:
    updated_at = float(book.get("progress_updated_at") or 0.0)
    if updated_at > 0.0:
        return True
    pct = float(book.get("progress_pct") or 0.0)
    if pct > 0.0:
        return True
    if int(book.get("chapter_index") or 0) > 0 or int(book.get("page_index") or 0) > 0:
        return True
    if int(book.get("reading_seconds") or 0) > 0:
        return True
    if str(book.get("status") or "").strip().lower() == "reading":
        return True
    last_opened = float(book.get("last_opened_at") or 0.0)
    added = float(book.get("added_at") or 0.0)
    if last_opened > 0.0 and added > 0.0 and (last_opened - added) > 1.0:
        return True
    return False


def _last_read_timestamp(book: dict[str, Any]) -> float:
    updated_at = float(book.get("progress_updated_at") or 0.0)
    if updated_at > 0.0:
        return updated_at
    last_opened = float(book.get("last_opened_at") or 0.0)
    added = float(book.get("added_at") or 0.0)
    if last_opened > 0.0 and (added <= 0.0 or (last_opened - added) > 1.0):
        return last_opened
    return 0.0


def format_relative_read_time(ts: float, *, now: float | None = None) -> str:
    """Format a UNIX epoch timestamp into compact Chinese relative last-read copy."""
    raw_ts = float(ts or 0.0)
    if raw_ts <= 0.0:
        return "刚刚阅读"
    ref_now = time.time() if now is None else float(now)
    delta = max(0.0, ref_now - raw_ts)
    if delta < 60.0:
        return "刚刚"
    if delta < 3600.0:
        return f"{int(delta // 60)} 分钟前"
    if delta < 86400.0:
        return f"{int(delta // 3600)} 小时前"
    if delta < 7 * 86400.0:
        return f"{int(delta // 86400)} 天前"
    if delta < 30 * 86400.0:
        return f"{int(delta // (7 * 86400))} 周前"
    try:
        return time.strftime("%Y-%m-%d", time.localtime(raw_ts))
    except (OSError, OverflowError, ValueError):
        return "较早阅读"


def _matches_format_filter(book: dict[str, Any], fmt_key: str) -> bool:
    key = str(fmt_key or "all").strip().lower()
    if not key or key == "all":
        return True
    raw_fmt = str(book.get("format") or book.get("format_name") or "").strip().lower().lstrip(".")
    badge = str(book.get("format_badge") or "").strip().upper()
    if key == "epub":
        return raw_fmt in {"epub", "epub3"} or badge == "EPUB"
    if key == "pdf":
        return raw_fmt == "pdf" or badge == "PDF"
    if key == "txt":
        return raw_fmt == "txt" or badge == "TXT"
    if key == "mobi_azw3":
        return raw_fmt in {"mobi", "azw3", "kf8"} or badge in {"MOBI", "AZW3"}
    if key == "online":
        return raw_fmt in {"stream", "online", "legado"} or badge == "在线" or _is_online_book(book)
    return raw_fmt == key


def _matches_scope_filter(book: dict[str, Any], scope_key: str) -> bool:
    key = str(scope_key or "all").strip().lower()
    if not key or key == "all":
        return True
    if key == "reading":
        return _is_reading_book(book)
    if key == "unread":
        return _is_unread_book(book)
    if key == "offline":
        return _is_fully_offline(book)
    if key == "local":
        src_type = str(book.get("source_type") or "").strip().lower()
        status = str(book.get("status") or "").strip().lower()
        prov = str(book.get("provider_id") or book.get("source_id") or "").strip().lower()
        return src_type == "local" or status == "local" or prov == "local"
    if key == "fav":
        return bool(book.get("is_favorite"))
    return True


def _matches_keyword(book: dict[str, Any], keyword: str) -> bool:
    kw = str(keyword or "").strip().lower()
    if not kw:
        return True
    haystack = " ".join(
        str(book.get(field) or "")
        for field in (
            "title",
            "subtitle",
            "author",
            "isbn",
            "publisher",
            "source_name",
            "category",
            "format_badge",
            "format",
        )
    ).lower()
    return all(token in haystack for token in kw.split())


def _status_display(book: dict[str, Any]) -> tuple[str, str]:
    src_type = str(book.get("source_type") or "").strip().lower()
    if src_type == "local" or str(book.get("status") or "").strip().lower() == "local":
        return ("本地导入", "ok")
    cache_state = str(book.get("cache_state") or "").strip().lower()
    cached_ch = max(0, int(book.get("cached_chapter_count") or 0))
    total_ch = max(0, int(book.get("total_chapters") or 0))
    if cache_state == "caching":
        if total_ch > 0:
            return (f"缓存中 {cached_ch}/{total_ch} 章", "accent")
        return ("缓存中", "accent")
    if _is_fully_offline(book):
        return ("已离线", "ok")
    if cache_state == "paused":
        if total_ch > 0:
            return (f"已暂停 {cached_ch}/{total_ch} 章", "warn")
        return ("已暂停", "warn")
    if cached_ch > 0 and total_ch > 0 and cached_ch < total_ch:
        return (f"已缓存 {cached_ch}/{total_ch} 章", "accent")
    if cached_ch > 0 and total_ch <= 0:
        return (f"已缓存 {cached_ch} 章", "accent")
    return ("在线章节", "muted")


def _progress_display(book: dict[str, Any]) -> str:
    pct = max(0.0, min(100.0, float(book.get("progress_pct") or 0.0)))
    if pct >= 99.5:
        return "已读完"
    if pct >= 0.5:
        return f"已读 {int(round(pct))}%"
    if _is_reading_book(book):
        ch_idx = max(0, int(book.get("chapter_index") or 0))
        return f"第 {ch_idx + 1} 章"
    return "未读"


def _derive_book_cache_progress(
    book: dict[str, Any],
    live_progress: FullBookCacheProgress | None = None,
) -> FullBookCacheProgress:
    bid = str(book.get("book_id") or "").strip()
    if live_progress is not None and live_progress.book_id == bid:
        return live_progress
    cached_ch = max(0, int(book.get("cached_chapter_count") or 0))
    total_ch = max(0, int(book.get("total_chapters") or 0))
    raw_failed = book.get("cache_failed_indices") or ()
    failed_tuple = tuple(sorted({int(i) for i in raw_failed if int(i) >= 0}))
    raw_state = str(book.get("cache_state") or "").strip().lower()
    if raw_state == "caching":
        raw_state = "paused"
    if _is_fully_offline(book) or (total_ch > 0 and cached_ch >= total_ch and not failed_tuple):
        eff_total = max(total_ch, cached_ch)
        return FullBookCacheProgress(
            book_id=bid,
            cached_count=eff_total if eff_total > 0 else cached_ch,
            total_count=eff_total,
            failed_indices=(),
            state="completed",
        )
    if raw_state in {"paused", "partial", "cancelled", "failed"}:
        eff_state = raw_state
    elif cached_ch > 0 and (total_ch <= 0 or cached_ch < total_ch):
        eff_state = "paused"
    else:
        eff_state = "idle"
    return FullBookCacheProgress(
        book_id=bid,
        cached_count=cached_ch,
        total_count=total_ch,
        failed_indices=failed_tuple,
        state=eff_state,
        last_error=str(book.get("cache_last_error") or ""),
    )


def _format_cache_count_label(progress: FullBookCacheProgress) -> str:
    cached = max(0, int(progress.cached_count))
    total = max(0, int(progress.total_count))
    if total > 0:
        return f"已缓存 {min(cached, total)}/{total} 章"
    if progress.state == "caching":
        return "正在获取目录…"
    if cached > 0:
        return f"已缓存 {cached} 章"
    return "已缓存 0/0 章"


class EbookShelfGridCard(QFrame):
    """4-column shelf cover card with progress bar, offline cache controls, and 2px themed active border."""

    clicked = Signal(str, bool)
    double_clicked = Signal(str)
    context_action_requested = Signal(str, str)
    cache_requested = Signal(str)
    cache_pause_requested = Signal(str)

    def __init__(
        self,
        book: dict[str, Any],
        *,
        cover_pool: AsyncCoverPool,
        store: Any | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("ebookShelfGridCard")
        self._book: dict[str, Any] = dict(book)
        self._cover_pool = cover_pool
        self._store = store
        self._selected = False
        self._batch_checked = False
        self._raw_title = ""
        self._raw_author = ""
        self._cache_progress: FullBookCacheProgress | None = None

        self.setCursor(Qt.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setMinimumWidth(128)
        self.setMaximumWidth(260)
        self._console_hover = attach_console_hover(self, radius=12.0)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 10, 12, 10)
        lay.setSpacing(6)

        cov_row = QHBoxLayout()
        cov_row.setContentsMargins(0, 0, 0, 0)
        cov_row.addStretch(1)
        self.cover_widget = EbookCoverWidget(self, size=(96, 134), radius=7.0)
        self.cover_widget.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        cov_row.addWidget(self.cover_widget)
        cov_row.addStretch(1)
        lay.addLayout(cov_row)

        self.title_label = QLabel(self)
        self.title_label.setTextFormat(Qt.PlainText)
        self.title_label.setProperty("role", "strong")
        tf = QFont(self.title_label.font())
        tf.setWeight(QFont.Weight.DemiBold)
        self.title_label.setFont(tf)
        lay.addWidget(self.title_label)

        self.author_label = QLabel(self)
        self.author_label.setTextFormat(Qt.PlainText)
        self.author_label.setProperty("role", "muted")
        lay.addWidget(self.author_label)

        meta_row = QHBoxLayout()
        meta_row.setContentsMargins(0, 0, 0, 0)
        meta_row.setSpacing(4)
        self.offline_badge = StatusBadge("", role="muted", parent=self)
        self.progress_label = QLabel(self)
        self.progress_label.setFont(mono_font(8.0))
        self.progress_label.setProperty("role", "muted")
        meta_row.addWidget(self.offline_badge)
        meta_row.addStretch(1)
        meta_row.addWidget(self.progress_label)
        lay.addLayout(meta_row)

        self.progress_bar = QProgressBar(self)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setFixedHeight(4)
        lay.addWidget(self.progress_bar)

        self.cache_status_label = QLabel(self)
        self.cache_status_label.setObjectName("ebookCardCacheStatus")
        self.cache_status_label.setTextFormat(Qt.PlainText)
        self.cache_status_label.setFont(mono_font(8.0))
        self.cache_status_label.setProperty("role", "muted")
        self.cache_status_label.setVisible(False)
        lay.addWidget(self.cache_status_label)

        self.cache_progress_bar = QProgressBar(self)
        self.cache_progress_bar.setObjectName("ebookCardCacheBar")
        self.cache_progress_bar.setRange(0, 100)
        self.cache_progress_bar.setTextVisible(False)
        self.cache_progress_bar.setFixedHeight(4)
        self.cache_progress_bar.setVisible(False)
        lay.addWidget(self.cache_progress_bar)

        self.cache_action_btn = QPushButton("缓存全本", self)
        self.cache_action_btn.setObjectName("ebookCardCacheBtn")
        self.cache_action_btn.setCursor(Qt.PointingHandCursor)
        self.cache_action_btn.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.cache_action_btn.setMinimumHeight(26)
        self.cache_action_btn.setToolTip("离线缓存全部章节")
        self.cache_action_btn.clicked.connect(self._on_cache_action_clicked)
        self.cache_action_btn.setVisible(False)
        lay.addWidget(self.cache_action_btn)

        _bind_theme_changed(self, "_on_theme_changed")
        self._apply_card_theme()
        self.set_book(book)

    @property
    def book_id(self) -> str:
        return str(self._book.get("book_id") or "")

    def book(self) -> dict[str, Any]:
        return dict(self._book)

    def cache_progress(self) -> FullBookCacheProgress | None:
        return self._cache_progress

    def is_selected(self) -> bool:
        return self._selected

    def set_selected(self, selected: bool, *, batch_checked: bool = False) -> None:
        sel = bool(selected)
        chk = bool(batch_checked)
        if sel == self._selected and chk == self._batch_checked:
            return
        self._selected = sel
        self._batch_checked = chk
        self.setProperty("selected", sel)
        self.update()

    def _on_cache_action_clicked(self) -> None:
        bid = self.book_id
        if not bid:
            return
        prog = self._cache_progress
        if prog is not None and prog.state == "caching":
            self.cache_pause_requested.emit(bid)
        else:
            self.cache_requested.emit(bid)

    def _sync_cache_button_metrics(self) -> None:
        if not is_qt_valid(self) or not is_qt_valid(self.cache_action_btn):
            return
        bf = QFont(self.cache_action_btn.font())
        bf.setWeight(QFont.Weight.DemiBold)
        fm = QFontMetrics(bf)
        self.cache_action_btn.setMinimumHeight(max(26, fm.height() + 8))

    def set_cache_progress(self, progress: FullBookCacheProgress | None) -> None:
        self._cache_progress = progress
        is_online = _is_online_book(self._book)
        if not is_online:
            self.cache_status_label.setVisible(False)
            self.cache_progress_bar.setVisible(False)
            self.cache_action_btn.setVisible(False)
            return

        eff = _derive_book_cache_progress(self._book, progress)
        self._cache_progress = eff
        state = eff.state
        cached = max(0, int(eff.cached_count))
        total = max(0, int(eff.total_count))
        is_done = state == "completed" or (total > 0 and cached >= total and not eff.failed_indices)

        if is_done:
            self.offline_badge.set_badge("已离线", "ok")
            if total > 0:
                self.cache_status_label.setText(f"已缓存 {total}/{total} 章")
                self.cache_status_label.setProperty("role", "muted")
                self.cache_status_label.setVisible(True)
            else:
                self.cache_status_label.setVisible(False)
            self.cache_progress_bar.setVisible(False)
            self.cache_action_btn.setVisible(False)
        elif state == "caching":
            self.offline_badge.set_badge("缓存中", "accent")
            self.cache_status_label.setText(_format_cache_count_label(eff))
            self.cache_status_label.setProperty("role", "strong")
            self.cache_status_label.setVisible(True)
            self.cache_progress_bar.setRange(0, max(1, total))
            self.cache_progress_bar.setValue(min(cached, max(1, total)))
            self.cache_progress_bar.setVisible(True)
            self.cache_action_btn.setText("暂停缓存")
            self.cache_action_btn.setToolTip("暂停离线缓存")
            self.cache_action_btn.setProperty("cacheState", "caching")
            self.cache_action_btn.setVisible(True)
        elif state in {"paused", "partial", "cancelled", "failed"} or (cached > 0 and (total <= 0 or cached < total)):
            badge_txt = "已暂停" if state == "paused" else "部分缓存"
            badge_role = "warn" if state in {"paused", "failed"} else "accent"
            self.offline_badge.set_badge(badge_txt, badge_role)
            self.cache_status_label.setText(_format_cache_count_label(eff))
            self.cache_status_label.setProperty("role", "muted")
            self.cache_status_label.setVisible(True)
            if total > 0:
                self.cache_progress_bar.setRange(0, total)
                self.cache_progress_bar.setValue(min(cached, total))
                self.cache_progress_bar.setVisible(True)
            else:
                self.cache_progress_bar.setVisible(False)
            self.cache_action_btn.setText("继续缓存")
            self.cache_action_btn.setToolTip("继续缓存剩余章节")
            self.cache_action_btn.setProperty("cacheState", "paused")
            self.cache_action_btn.setVisible(True)
        else:
            self.offline_badge.set_badge("在线", "muted")
            if total > 0:
                self.cache_status_label.setText(f"已缓存 0/{total} 章")
                self.cache_status_label.setProperty("role", "muted")
                self.cache_status_label.setVisible(True)
            else:
                self.cache_status_label.setVisible(False)
            self.cache_progress_bar.setVisible(False)
            self.cache_action_btn.setText("缓存全本")
            self.cache_action_btn.setToolTip("离线缓存全部章节")
            self.cache_action_btn.setProperty("cacheState", "idle")
            self.cache_action_btn.setVisible(True)

        self._sync_cache_button_metrics()
        self.cache_status_label.style().unpolish(self.cache_status_label)
        self.cache_status_label.style().polish(self.cache_status_label)
        self.cache_action_btn.style().unpolish(self.cache_action_btn)
        self.cache_action_btn.style().polish(self.cache_action_btn)
        self.update()

    def set_book(self, book: dict[str, Any], *, live_progress: FullBookCacheProgress | None = None) -> None:
        self._book = dict(book)
        self._raw_title = str(book.get("title") or "未命名书籍")
        fav_prefix = "★ " if book.get("is_favorite") else ""
        self._raw_title = f"{fav_prefix}{self._raw_title}"
        self._raw_author = str(book.get("author") or "佚名")

        offline = _is_fully_offline(book)
        if offline:
            src_local = str(book.get("source_type") or "").strip().lower() == "local"
            self.offline_badge.set_badge("本地" if src_local else "已离线", "ok")
        else:
            self.offline_badge.set_badge("在线", "muted")

        pct = max(0.0, min(100.0, float(book.get("progress_pct") or 0.0)))
        self.progress_bar.setValue(int(round(pct)))
        self.progress_label.setText(f"{int(round(pct))}%" if pct >= 0.5 else "未读")

        card_payload = dict(book)
        card_payload["offline"] = offline
        self._cover_pool.bind_widget(self.cover_widget, card_payload, store=self._store)
        self.set_cache_progress(live_progress)
        self._elide_labels()
        self.update()

    def _elide_labels(self) -> None:
        avail = max(96, self.width() - 26)
        t_fm = self.title_label.fontMetrics()
        a_fm = self.author_label.fontMetrics()
        self.title_label.setText(t_fm.elidedText(self._raw_title, Qt.ElideRight, avail))
        self.author_label.setText(a_fm.elidedText(self._raw_author, Qt.ElideRight, avail))

    def _apply_card_theme(self) -> None:
        if not is_qt_valid(self):
            return
        text_c = studio_theme.token("text")
        muted_c = studio_theme.token("muted")
        track_c = studio_theme.token("track")
        acc_c = studio_theme.token("accent")
        card2_c = studio_theme.token("card2")
        hover_c = studio_theme.token("hover")
        pressed_c = studio_theme.token("pressed")
        border_strong_c = studio_theme.token("border_strong")
        acc_bg_c = studio_theme.token("accent_bg")
        self.setStyleSheet(
            f"QFrame#ebookShelfGridCard QLabel[role=\"strong\"] {{ color: {text_c}; background: transparent; }}"
            f" QFrame#ebookShelfGridCard QLabel[role=\"muted\"] {{ color: {muted_c}; background: transparent; }}"
            f" QFrame#ebookShelfGridCard QProgressBar {{ background: {track_c}; border: none; border-radius: 2px; }}"
            f" QFrame#ebookShelfGridCard QProgressBar::chunk {{ background: {acc_c}; border-radius: 2px; }}"
            f" QFrame#ebookShelfGridCard QPushButton#ebookCardCacheBtn {{"
            f" background: {card2_c}; color: {text_c}; border: 1px solid {border_strong_c};"
            f" border-radius: 6px; padding: 3px 8px; font-weight: 600; }}"
            f" QFrame#ebookShelfGridCard QPushButton#ebookCardCacheBtn:hover {{"
            f" background: {hover_c}; border-color: {acc_c}; }}"
            f" QFrame#ebookShelfGridCard QPushButton#ebookCardCacheBtn:pressed {{"
            f" background: {pressed_c}; }}"
            f" QFrame#ebookShelfGridCard QPushButton#ebookCardCacheBtn[cacheState=\"caching\"] {{"
            f" background: {acc_bg_c}; color: {text_c}; border: 1px solid {acc_c}; }}"
        )
        self._sync_cache_button_metrics()

    def _on_theme_changed(self) -> None:
        if not is_qt_valid(self):
            return
        self._apply_card_theme()
        self.cover_widget.update()
        self.offline_badge.update()
        self.update()

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        if event.type() in (QEvent.FontChange, QEvent.StyleChange):
            self._sync_cache_button_metrics()
            self._elide_labels()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._elide_labels()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton and self.rect().contains(event.position().toPoint()):
            ctrl = bool(event.modifiers() & Qt.ControlModifier)
            self.clicked.emit(self.book_id, ctrl)
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            self.double_clicked.emit(self.book_id)
        super().mouseDoubleClickEvent(event)

    def contextMenuEvent(self, event) -> None:  # noqa: N802
        bid = self.book_id
        if not bid:
            return
        menu = QMenu(self)
        act_read = menu.addAction("继续阅读")
        act_cache = None
        act_pause = None
        if _is_online_book(self._book) and not _is_fully_offline(self._book):
            prog = self._cache_progress
            if prog is not None and prog.state == "caching":
                act_pause = menu.addAction("暂停缓存")
            elif prog is not None and (prog.cached_count > 0 or prog.state in {"paused", "partial", "cancelled", "failed"}):
                act_cache = menu.addAction("继续缓存")
            else:
                act_cache = menu.addAction("缓存全本")
        fav_txt = "取消收藏" if self._book.get("is_favorite") else "收藏书籍"
        act_fav = menu.addAction(fav_txt)
        act_export = menu.addAction("导出格式")
        menu.addSeparator()
        act_remove = menu.addAction("移出书架")

        chosen = exec_and_cleanup_menu(menu, event.globalPos())
        if chosen is None:
            return
        if chosen is act_read:
            self.context_action_requested.emit(bid, "read")
        elif act_pause is not None and chosen is act_pause:
            self.context_action_requested.emit(bid, "cache_pause")
        elif act_cache is not None and chosen is act_cache:
            self.context_action_requested.emit(bid, "cache")
        elif chosen is act_fav:
            self.context_action_requested.emit(bid, "fav")
        elif chosen is act_export:
            self.context_action_requested.emit(bid, "export")
        elif chosen is act_remove:
            self.context_action_requested.emit(bid, "remove")

    def paintEvent(self, _event) -> None:  # noqa: N802
        w, h = float(self.width()), float(self.height())
        if w <= 4.0 or h <= 4.0:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        radius = float(studio_theme.metric("card_r"))

        if self._selected:
            fill = QColor(studio_theme.token("sel"))
            border_col = QColor(studio_theme.token("accent"))
            rect = QRectF(1.0, 1.0, w - 2.0, h - 2.0)
            p.setBrush(fill)
            p.setPen(QPen(border_col, 2.0))
            p.drawRoundedRect(rect, radius, radius)
        else:
            fill = QColor(studio_theme.token("card"))
            if self._batch_checked:
                border_col = QColor(studio_theme.token("border_strong"))
                pen_w = 1.5
            else:
                border_col = QColor(studio_theme.token("border"))
                pen_w = 1.0
            rect = QRectF(0.5, 0.5, w - 1.0, h - 1.0)
            p.setBrush(fill)
            p.setPen(QPen(border_col, pen_w))
            p.drawRoundedRect(rect, radius, radius)

        ch = getattr(self, "_console_hover", None)
        if ch is not None and (ch.hover_t > 0.005 or ch.pressed or ch.focused):
            ch.paint(p, QRectF(0.0, 0.0, w, h), radius=radius)
        p.end()


class _ContinueReadingBanner(QFrame):
    """Top quick-resume card displaying the most recently read book, progress %, and relative time."""

    resume_requested = Signal(str)

    def __init__(
        self,
        *,
        cover_pool: AsyncCoverPool,
        store: Any | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("ebookShelfContinueBanner")
        self._cover_pool = cover_pool
        self._store = store
        self._book: dict[str, Any] | None = None
        self._raw_title: str = ""
        self._raw_time: str = ""

        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._console_hover = attach_console_hover(self, radius=12.0)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(16, 10, 16, 10)
        lay.setSpacing(12)

        self.cover_widget = EbookCoverWidget(self, size=(40, 56), radius=5.0)
        self.cover_widget.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        lay.addWidget(self.cover_widget, 0, Qt.AlignVCenter)

        info_col = QVBoxLayout()
        info_col.setContentsMargins(0, 0, 0, 0)
        info_col.setSpacing(5)

        top_row = QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(8)

        self.eyebrow_badge = StatusBadge("继续阅读", role="accent", parent=self)
        self.eyebrow_badge.setObjectName("ebookContinueEyebrow")
        top_row.addWidget(self.eyebrow_badge, 0, Qt.AlignVCenter)

        self.title_label = QLabel("", self)
        self.title_label.setObjectName("ebookContinueTitle")
        self.title_label.setTextFormat(Qt.PlainText)
        self.title_label.setProperty("role", "strong")
        tf = QFont(self.title_label.font())
        tf.setWeight(QFont.Weight.DemiBold)
        self.title_label.setFont(tf)
        self.title_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        top_row.addWidget(self.title_label, 1, Qt.AlignVCenter)
        info_col.addLayout(top_row)

        meta_row = QHBoxLayout()
        meta_row.setContentsMargins(0, 0, 0, 0)
        meta_row.setSpacing(10)

        self.progress_bar = QProgressBar(self)
        self.progress_bar.setObjectName("ebookContinueProgressBar")
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setFixedHeight(5)
        self.progress_bar.setFixedWidth(84)
        meta_row.addWidget(self.progress_bar, 0, Qt.AlignVCenter)

        self.progress_label = QLabel("已读 0%", self)
        self.progress_label.setObjectName("ebookContinueProgress")
        self.progress_label.setTextFormat(Qt.PlainText)
        self.progress_label.setProperty("role", "muted")
        self.progress_label.setFont(mono_font(8.5))
        self.progress_label.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Preferred)
        meta_row.addWidget(self.progress_label, 0, Qt.AlignVCenter)

        self.time_label = QLabel("", self)
        self.time_label.setObjectName("ebookContinueTime")
        self.time_label.setTextFormat(Qt.PlainText)
        self.time_label.setProperty("role", "muted")
        self.time_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        meta_row.addWidget(self.time_label, 1, Qt.AlignVCenter)
        info_col.addLayout(meta_row)

        lay.addLayout(info_col, 1)

        self.resume_btn = QPushButton("继续阅读", self)
        self.resume_btn.setObjectName("ebookContinueResumeBtn")
        self.resume_btn.setProperty("tier", "primary")
        self.resume_btn.setCursor(Qt.PointingHandCursor)
        self.resume_btn.setMinimumHeight(32)
        self.resume_btn.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.resume_btn.setToolTip("继续上次阅读")
        self.resume_btn.clicked.connect(self._emit_resume)
        lay.addWidget(self.resume_btn, 0, Qt.AlignVCenter)

        _bind_theme_changed(self, "_apply_theme")
        self._apply_theme()
        self._sync_button_metrics()

    @property
    def book_id(self) -> str:
        return str((self._book or {}).get("book_id") or "")

    def book(self) -> dict[str, Any] | None:
        return dict(self._book) if self._book is not None else None

    def set_book(self, book: dict[str, Any] | None, *, now: float | None = None) -> None:
        if not isinstance(book, dict) or not str(book.get("book_id") or "").strip():
            self._book = None
            self._raw_title = ""
            self._raw_time = ""
            self.setVisible(False)
            return

        self._book = dict(book)
        self._raw_title = str(book.get("title") or "未命名书籍")
        pct = max(0.0, min(100.0, float(book.get("progress_pct") or 0.0)))
        pct_int = int(round(pct))
        self.progress_bar.setValue(pct_int)
        self.progress_label.setText(f"已读 {pct_int}%")

        rel_time = format_relative_read_time(_last_read_timestamp(book), now=now)
        self._raw_time = f"上次阅读 · {rel_time}"

        cover_payload = dict(book)
        cover_payload["offline"] = _is_fully_offline(book)
        self._cover_pool.bind_widget(self.cover_widget, cover_payload, store=self._store)

        self._sync_button_metrics()
        self._elide_labels()
        self.setVisible(True)
        self.update()

    def _emit_resume(self) -> None:
        bid = self.book_id
        if bid:
            self.resume_requested.emit(bid)

    def _sync_button_metrics(self) -> None:
        if not is_qt_valid(self):
            return
        bf = QFont(self.resume_btn.font())
        bf.setWeight(QFont.Weight.DemiBold)
        fm = QFontMetrics(bf)
        icon_extra = (self.resume_btn.iconSize().width() + 8) if not self.resume_btn.icon().isNull() else 0
        # Guarantee >= 12px balanced horizontal padding on each side even under 150% DPI
        self.resume_btn.setMinimumWidth(fm.horizontalAdvance(self.resume_btn.text()) + icon_extra + 28)
        self.resume_btn.setMinimumHeight(max(32, fm.height() + 12))

    def _elide_labels(self) -> None:
        if not is_qt_valid(self):
            return
        fallback_center = max(140, self.width() - 40 - self.resume_btn.sizeHint().width() - 68)
        title_avail = self.title_label.width() if self.title_label.width() > 24 else max(
            80, fallback_center - self.eyebrow_badge.sizeHint().width() - 8
        )
        time_avail = self.time_label.width() if self.time_label.width() > 24 else max(
            64, fallback_center - self.progress_bar.width() - self.progress_label.sizeHint().width() - 20
        )
        self.title_label.setText(
            self.title_label.fontMetrics().elidedText(self._raw_title, Qt.ElideRight, max(48, title_avail))
        )
        self.time_label.setText(
            self.time_label.fontMetrics().elidedText(self._raw_time, Qt.ElideRight, max(40, time_avail))
        )

    def _apply_theme(self) -> None:
        if not is_qt_valid(self):
            return
        pri_fg = studio_theme.token("bg") if studio_theme.is_dark else studio_theme.token("surface")
        self.resume_btn.setIcon(studio_theme.icon("play", "accent_fg", 13, color_override=pri_fg))
        text_c = studio_theme.token("text")
        muted_c = studio_theme.token("muted")
        track_c = studio_theme.token("track")
        acc_c = studio_theme.token("accent")
        self.setStyleSheet(
            f"QFrame#ebookShelfContinueBanner QLabel[role=\"strong\"] {{ color: {text_c}; background: transparent; }}"
            f" QFrame#ebookShelfContinueBanner QLabel[role=\"muted\"] {{ color: {muted_c}; background: transparent; }}"
            f" QFrame#ebookShelfContinueBanner QProgressBar {{ background: {track_c}; border: none; border-radius: 2px; }}"
            f" QFrame#ebookShelfContinueBanner QProgressBar::chunk {{ background: {acc_c}; border-radius: 2px; }}"
            f" QPushButton#ebookContinueResumeBtn {{ padding: 5px 14px; }}"
        )
        self._sync_button_metrics()
        self.cover_widget.update()
        self.eyebrow_badge.update()
        self.update()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._elide_labels()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._sync_button_metrics()
        self._elide_labels()

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        if event.type() in (QEvent.FontChange, QEvent.StyleChange):
            self._sync_button_metrics()
            self._elide_labels()

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton and self.book_id:
            self._emit_resume()
        super().mouseDoubleClickEvent(event)

    def paintEvent(self, _event) -> None:  # noqa: N802
        w, h = float(self.width()), float(self.height())
        if w <= 4.0 or h <= 4.0:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        radius = float(studio_theme.metric("card_r"))

        fill = QColor(studio_theme.token("card"))
        border_col = QColor(studio_theme.token("border_strong"))
        p.setBrush(fill)
        p.setPen(QPen(border_col, 1.0))
        p.drawRoundedRect(QRectF(0.5, 0.5, w - 1.0, h - 1.0), radius, radius)

        acc = QColor(studio_theme.token("accent"))
        p.setPen(Qt.NoPen)
        p.setBrush(acc)
        p.drawRoundedRect(QRectF(3.0, 11.0, 3.0, max(12.0, h - 22.0)), 1.5, 1.5)

        ch = getattr(self, "_console_hover", None)
        if ch is not None and (ch.hover_t > 0.005 or ch.pressed or ch.focused):
            ch.paint(p, QRectF(0.0, 0.0, w, h), radius=radius)
        p.end()


class _ShelfDropBar(QFrame):
    """Calm drag-and-drop import strip for local ebook files and folders."""

    browse_files_requested = Signal()
    browse_folder_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ebookShelfDropBar")
        self._drag_active = False

        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 7, 12, 7)
        lay.setSpacing(8)

        self.icon_label = QLabel(self)
        self.icon_label.setFixedSize(16, 16)
        lay.addWidget(self.icon_label)

        self._full_hint_text = "拖入 EPUB / PDF / TXT / MOBI / AZW3 / FB2 / MD / HTML 文件或文件夹即可导入"
        self.hint_label = QLabel(self._full_hint_text, self)
        self.hint_label.setTextFormat(Qt.PlainText)
        self.hint_label.setProperty("role", "muted")
        self.hint_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        lay.addWidget(self.hint_label, 1)

        self.status_label = QLabel("", self)
        self.status_label.setTextFormat(Qt.PlainText)
        self.status_label.setProperty("role", "muted")
        self.status_label.setVisible(False)
        lay.addWidget(self.status_label)

        self.folder_btn = QPushButton("导入文件夹", self)
        self.folder_btn.setProperty("tier", "ghost")
        self.folder_btn.setCursor(Qt.PointingHandCursor)
        self.folder_btn.setToolTip("选择文件夹导入")
        self.folder_btn.setMinimumHeight(26)
        self.folder_btn.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.folder_btn.clicked.connect(self.browse_folder_requested.emit)
        lay.addWidget(self.folder_btn)

        _bind_theme_changed(self, "_sync_visuals")
        self._sync_visuals()

    def _update_elided_hint(self) -> None:
        avail = max(48, self.hint_label.width())
        self.hint_label.setText(self.hint_label.fontMetrics().elidedText(self._full_hint_text, Qt.ElideRight, avail))

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._update_elided_hint()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._update_elided_hint()

    def set_drag_active(self, active: bool) -> None:
        flag = bool(active)
        if flag == self._drag_active:
            return
        self._drag_active = flag
        self.update()

    def set_status_text(self, text: str) -> None:
        cleaned = str(text or "").strip()
        self.status_label.setText(cleaned)
        self.status_label.setVisible(bool(cleaned))

    def _sync_visuals(self) -> None:
        self.icon_label.setPixmap(studio_theme.pixmap("download", "muted", 15))
        self.folder_btn.setIcon(studio_theme.icon("folder", "muted", 13))
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        w, h = float(self.width()), float(self.height())
        if w <= 4.0 or h <= 4.0:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        rect = QRectF(0.75, 0.75, w - 1.5, h - 1.5)
        if self._drag_active:
            bg = QColor(studio_theme.token("sel"))
            pen = QPen(QColor(studio_theme.token("accent")), 1.5, Qt.DashLine)
        else:
            bg = QColor(studio_theme.token("surface"))
            pen = QPen(QColor(studio_theme.token("border_strong")), 1.0, Qt.DashLine)
        p.setBrush(bg)
        p.setPen(pen)
        p.drawRoundedRect(rect, 9.0, 9.0)
        p.end()


class EbookShelfSection(QWidget):
    """方案 02 · 左书库·右速览双栏版（63% 左侧藏书目录 + 37% 右侧常驻速览与多格式导出台）。"""

    open_book_requested = Signal(str, int)
    cache_online_book_requested = Signal(str)
    cache_pause_requested = Signal(str)
    cache_progress_changed = Signal(str, int, int, str)
    export_book_requested = Signal(list, str)
    go_discover_requested = Signal()

    _import_progress_sig = Signal(int, int, str)
    _cache_progress_sig = Signal(object)

    def __init__(
        self,
        hub: EbookHubService,
        store: EbookStore,
        cover_pool: AsyncCoverPool,
        parent: QWidget | None = None,
        *,
        cache_manager: FullBookCacheManager | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("ebookShelfSection")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.hub = hub
        self.store = store
        self.cover_pool = cover_pool if cover_pool is not None else shared_cover_pool()
        self._hub = self.hub
        self._store = self.store
        self._cover_pool = self.cover_pool

        self._shut = False
        self._all_books: list[dict[str, Any]] = []
        self._visible_books: list[dict[str, Any]] = []
        self._books_by_id: dict[str, dict[str, Any]] = {}
        self._selected_book_id: str = ""
        self._batch_checked_ids: set[str] = set()
        self._grid_cards: dict[str, EbookShelfGridCard] = {}
        self._workers: list[FnWorker] = []
        self._live_workers: set[FnWorker] = set()
        self._toc_worker: FnWorker | None = None

        live_workers_ref = self._live_workers
        workers_list_ref = self._workers

        def _cleanup_on_destroy(
            *_args,
            _live=live_workers_ref,
            _wlist=workers_list_ref,
        ) -> None:
            for w in list(_live):
                w.cancel()
                disconnect_all(w.done)
                release(w)
            _live.clear()
            _wlist.clear()

        self.destroyed.connect(_cleanup_on_destroy)
        self._toc_gen: int = 0
        self._local_toc_cache: dict[str, list[tuple[int, str, int]]] = {}
        self._last_toc_emit_ts: float = 0.0
        self._last_toc_emit_target: tuple[str, int] = ("", -999)
        self._current_book_wants_cache: bool = False
        self._active_grid_cols: int = _GRID_COLUMNS
        self._cache_progress_by_id: dict[str, FullBookCacheProgress] = {}
        self._custom_cache_manager: bool = cache_manager is not None
        self.cache_manager: FullBookCacheManager = (
            cache_manager
            if cache_manager is not None
            else FullBookCacheManager(
                store=self._store,
                session_factory=self._open_online_session_for_book,
            )
        )
        self.cache_manager.add_listener(self._on_manager_cache_progress)

        self.setAcceptDrops(True)
        self._import_progress_sig.connect(self._on_import_progress, Qt.QueuedConnection)
        self._cache_progress_sig.connect(self.update_cache_progress, Qt.QueuedConnection)

        self._build_ui()
        _bind_theme_changed(self, "_apply_theme_styles")
        self._apply_theme_styles()
        self.refresh_shelf()
        self._sync_responsive_layout()

    # ------------------------------------------------------------------ UI construction

    def _build_ui(self) -> None:
        root = QHBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(14)

        # 1. Left Pane (63%): Header, Filter Toolbar, Drag-Drop Bar, Stacked Grid/List/Empty
        self.left_pane = QWidget(self)
        self.left_pane.setMinimumWidth(360)
        left_lay = QVBoxLayout(self.left_pane)
        left_lay.setContentsMargins(0, 0, 0, 0)
        left_lay.setSpacing(10)

        header_row = QHBoxLayout()
        header_row.setContentsMargins(0, 0, 0, 0)
        header_row.setSpacing(8)

        self.title_label = QLabel("离线书架", self.left_pane)
        self.title_label.setProperty("role", "section")
        self.count_badge = StatusBadge("0 本", role="muted", parent=self.left_pane)
        header_row.addWidget(self.title_label)
        header_row.addWidget(self.count_badge)
        header_row.addStretch(1)

        self.view_segment = PillSegment(list(SHELF_VIEW_ITEMS), self.left_pane)
        self.view_segment.set_icons({"grid": "grid", "list": "list"}, 13)
        self.view_segment.setToolTip("切换书架视图")
        self.view_segment.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.view_segment.changed.connect(self._on_view_mode_changed)
        header_row.addWidget(self.view_segment)

        self.import_btn = QPushButton("导入本地书籍", self.left_pane)
        self.import_btn.setCursor(Qt.PointingHandCursor)
        self.import_btn.setMinimumHeight(30)
        self.import_btn.setToolTip("导入本地电子书")
        self.import_btn.clicked.connect(self._prompt_import_files)
        header_row.addWidget(self.import_btn)

        self.batch_export_btn = QPushButton("批量导出", self.left_pane)
        self.batch_export_btn.setProperty("tier", "primary")
        self.batch_export_btn.setCursor(Qt.PointingHandCursor)
        self.batch_export_btn.setMinimumHeight(30)
        self.batch_export_btn.setToolTip("批量导出藏书")
        self.batch_export_btn.clicked.connect(self._on_batch_export_clicked)
        header_row.addWidget(self.batch_export_btn)

        self.more_btn = QPushButton("更多", self.left_pane)
        self.more_btn.setObjectName("btnShelfMore")
        self.more_btn.setFocusPolicy(Qt.StrongFocus)
        self.more_btn.setCursor(Qt.PointingHandCursor)
        self.more_btn.setMinimumHeight(30)
        self.more_btn.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.more_btn.setAccessibleName("更多书架工具")
        self.more_btn.setToolTip("展开更多书架操作")
        self.more_menu = QMenu(self.more_btn)
        self.more_menu.aboutToShow.connect(self._rebuild_shelf_more_menu)
        self.more_btn.setMenu(self.more_menu)
        self.more_btn.setVisible(False)
        header_row.addWidget(self.more_btn)

        left_lay.addLayout(header_row)

        self.continue_banner = _ContinueReadingBanner(
            cover_pool=self._cover_pool,
            store=self._store,
            parent=self.left_pane,
        )
        self.continue_banner.resume_requested.connect(self._on_continue_banner_resume)
        self.continue_banner.setVisible(False)
        left_lay.addWidget(self.continue_banner)

        toolbar_row = QHBoxLayout()
        toolbar_row.setContentsMargins(0, 0, 0, 0)
        toolbar_row.setSpacing(8)

        self.scope_segment = PillSegment(list(SHELF_SCOPE_ITEMS), self.left_pane)
        self.scope_segment.setProperty("shelfScopePills", True)
        self.scope_segment.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.scope_buttons: dict[str, QPushButton] = self.scope_segment._buttons
        for sc_key, sc_btn in self.scope_buttons.items():
            tip = _SHELF_SCOPE_TIPS.get(sc_key, "")
            if tip:
                sc_btn.setToolTip(tip)
        self.scope_segment.changed.connect(self._on_scope_segment_changed)
        toolbar_row.addWidget(self.scope_segment)

        self.scope_combo = QComboBox(self.left_pane)
        self.scope_combo.setMinimumHeight(30)
        self.scope_combo.setMinimumWidth(92)
        self.scope_combo.setAccessibleName("按藏书范围筛选")
        self.scope_combo.setToolTip("按藏书范围筛选")
        for sc_key, sc_label in SHELF_SCOPE_ITEMS:
            self.scope_combo.addItem(sc_label, sc_key)
        self.scope_combo.currentIndexChanged.connect(self._on_scope_combo_changed)
        self.scope_combo.setVisible(False)
        toolbar_row.addWidget(self.scope_combo)

        self.format_combo = QComboBox(self.left_pane)
        self.format_combo.setMinimumHeight(30)
        self.format_combo.setMinimumWidth(98)
        self.format_combo.setToolTip("按文件格式筛选")
        for fmt_key, fmt_label in SHELF_FORMAT_ITEMS:
            self.format_combo.addItem(fmt_label, fmt_key)
        self.format_combo.currentIndexChanged.connect(lambda _idx: self._apply_filters_and_render())
        toolbar_row.addWidget(self.format_combo)

        self.search_box = QFrame(self.left_pane)
        self.search_box.setObjectName("cinemaSearchBox")
        self.search_box.setMinimumWidth(116)
        sb_lay = QHBoxLayout(self.search_box)
        sb_lay.setContentsMargins(12, 0, 12, 0)
        sb_lay.setSpacing(6)
        self.search_icon_lbl = QLabel(self.search_box)
        self.search_icon_lbl.setFixedSize(14, 14)
        sb_lay.addWidget(self.search_icon_lbl)

        self.filter_edit = QLineEdit(self.search_box)
        self.filter_edit.setPlaceholderText("")
        self.filter_edit.setAccessibleName("筛选书架藏书")
        self.filter_edit.setClearButtonEnabled(True)
        self.filter_edit.setMinimumHeight(28)
        self.filter_edit.setToolTip("按条件筛选藏书")
        self.filter_edit.textChanged.connect(lambda _txt: self._apply_filters_and_render())
        sb_lay.addWidget(self.filter_edit, 1)
        toolbar_row.addWidget(self.search_box, 1)

        left_lay.addLayout(toolbar_row)

        self.drop_bar = _ShelfDropBar(self.left_pane)
        self.drop_bar.browse_files_requested.connect(self._prompt_import_files)
        self.drop_bar.browse_folder_requested.connect(self._prompt_import_folder)
        left_lay.addWidget(self.drop_bar)

        self.catalog_stack = QStackedWidget(self.left_pane)

        # Page 0: 4-column cover grid
        self.grid_scroll = QScrollArea(self.catalog_stack)
        self.grid_scroll.setWidgetResizable(True)
        self.grid_scroll.setFrameShape(QFrame.NoFrame)
        self.grid_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)

        self.grid_host = QWidget(self.grid_scroll)
        grid_outer = QVBoxLayout(self.grid_host)
        grid_outer.setContentsMargins(2, 2, 6, 8)
        grid_outer.setSpacing(0)

        self.grid_layout = QGridLayout()
        self.grid_layout.setContentsMargins(0, 0, 0, 0)
        self.grid_layout.setHorizontalSpacing(12)
        self.grid_layout.setVerticalSpacing(12)
        for col in range(_GRID_COLUMNS):
            self.grid_layout.setColumnStretch(col, 1)
        grid_outer.addLayout(self.grid_layout)
        grid_outer.addStretch(1)
        self.grid_scroll.setWidget(self.grid_host)
        self.catalog_stack.addWidget(self.grid_scroll)

        # Page 1: Compact list QTableWidget
        self.list_table = QTableWidget(0, 5, self.catalog_stack)
        self.list_table.setHorizontalHeaderLabels(["书名", "作者", "格式", "阅读进度", "状态"])
        self.list_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.list_table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.list_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.list_table.setAlternatingRowColors(True)
        self.list_table.setShowGrid(False)
        self.list_table.verticalHeader().setVisible(False)
        self.list_table.verticalHeader().setDefaultSectionSize(36)
        hdr = self.list_table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.Stretch)
        hdr.setSectionResizeMode(1, QHeaderView.Interactive)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(4, QHeaderView.ResizeToContents)
        self.list_table.setColumnWidth(1, 130)
        self.list_table.itemSelectionChanged.connect(self._on_table_selection_changed)
        self.list_table.cellDoubleClicked.connect(self._on_table_cell_double_clicked)
        self.list_table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.list_table.customContextMenuRequested.connect(self._on_table_context_menu)
        self.catalog_stack.addWidget(self.list_table)

        # Page 2: EmptyState
        self.empty_state = EmptyState(
            "书架暂无藏书",
            "可前往书城挑选书籍，或将本地电子书拖入上方区域导入",
            icon_name="book",
            action_text="前往书城找书",
            on_action=self.go_discover_requested.emit,
            secondary_text="导入本地书籍",
            on_secondary=self._prompt_import_files,
            parent=self.catalog_stack,
        )
        self.catalog_stack.addWidget(self.empty_state)

        left_lay.addWidget(self.catalog_stack, 1)

        # 2. Right Docked Inspector Card (37%)
        self.inspector_card = StudioCard(self, padding=(16, 15, 16, 15), spacing=10)
        self.inspector_card.setObjectName("ebookShelfInspector")
        self.inspector_card.setMinimumWidth(260)

        self.inspector_stack = QStackedWidget(self.inspector_card)
        self.inspector_card.body_layout().addWidget(self.inspector_stack, 1)

        # Inspector Page 0: Idle / No book selected
        idle_page = QWidget(self.inspector_stack)
        idle_lay = QVBoxLayout(idle_page)
        idle_lay.setContentsMargins(18, 28, 18, 28)
        idle_lay.setSpacing(8)
        idle_lay.addStretch(1)
        self.idle_icon_lbl = QLabel(idle_page)
        self.idle_icon_lbl.setFixedSize(36, 36)
        self.idle_icon_lbl.setAlignment(Qt.AlignCenter)
        idle_lay.addWidget(self.idle_icon_lbl, 0, Qt.AlignCenter)
        idle_title = QLabel("未选择藏书", idle_page)
        idle_title.setProperty("role", "section")
        idle_title.setAlignment(Qt.AlignCenter)
        idle_lay.addWidget(idle_title)
        idle_sub = QLabel("在左侧书架选择任意藏书，即可在此速览章节目录并导出离线格式", idle_page)
        idle_sub.setProperty("role", "muted")
        idle_sub.setWordWrap(True)
        idle_sub.setAlignment(Qt.AlignCenter)
        idle_lay.addWidget(idle_sub)
        idle_lay.addStretch(1)
        self.inspector_stack.addWidget(idle_page)

        # Inspector Page 1: Active Book Detail + Chapter Quick-List + 2x4 Export Matrix
        detail_page = QWidget(self.inspector_stack)
        detail_lay = QVBoxLayout(detail_page)
        detail_lay.setContentsMargins(0, 0, 0, 0)
        detail_lay.setSpacing(10)

        top_info_row = QHBoxLayout()
        top_info_row.setContentsMargins(0, 0, 0, 0)
        top_info_row.setSpacing(14)

        self.inspector_cover = EbookCoverWidget(detail_page, size=(96, 134), radius=8.0)
        self.inspector_cover.clicked.connect(self._on_continue_reading_clicked)
        top_info_row.addWidget(self.inspector_cover, 0, Qt.AlignTop)

        meta_col = QVBoxLayout()
        meta_col.setContentsMargins(0, 0, 0, 0)
        meta_col.setSpacing(6)

        self.inspector_title_lbl = QLabel("未命名书籍", detail_page)
        self.inspector_title_lbl.setTextFormat(Qt.PlainText)
        self.inspector_title_lbl.setWordWrap(True)
        self.inspector_title_lbl.setProperty("role", "section")
        meta_col.addWidget(self.inspector_title_lbl)

        self.inspector_author_lbl = QLabel("佚名", detail_page)
        self.inspector_author_lbl.setTextFormat(Qt.PlainText)
        self.inspector_author_lbl.setWordWrap(True)
        self.inspector_author_lbl.setProperty("role", "muted")
        meta_col.addWidget(self.inspector_author_lbl)

        badges_row = QHBoxLayout()
        badges_row.setContentsMargins(0, 2, 0, 0)
        badges_row.setSpacing(5)
        self.inspector_format_badge = StatusBadge("EPUB", role="accent", parent=detail_page)
        self.inspector_offline_badge = StatusBadge("已离线", role="ok", parent=detail_page)
        self.inspector_progress_badge = StatusBadge("未读", role="muted", parent=detail_page)
        badges_row.addWidget(self.inspector_format_badge)
        badges_row.addWidget(self.inspector_offline_badge)
        badges_row.addWidget(self.inspector_progress_badge)
        badges_row.addStretch(1)
        meta_col.addLayout(badges_row)

        self.inspector_stats_lbl = QLabel("共 0 章 · 已缓存 0 章", detail_page)
        self.inspector_stats_lbl.setTextFormat(Qt.PlainText)
        self.inspector_stats_lbl.setProperty("role", "muted")
        meta_col.addWidget(self.inspector_stats_lbl)
        meta_col.addStretch(1)

        top_info_row.addLayout(meta_col, 1)
        detail_lay.addLayout(top_info_row)

        # Action row: primary Pearl "继续阅读", secondary "缓存全本", ghost "收藏", ghost "移出"
        action_row = QHBoxLayout()
        action_row.setContentsMargins(0, 0, 0, 0)
        action_row.setSpacing(6)

        self.read_btn = QPushButton("继续阅读", detail_page)
        self.read_btn.setProperty("tier", "primary")
        self.read_btn.setCursor(Qt.PointingHandCursor)
        self.read_btn.setMinimumHeight(32)
        self.read_btn.setToolTip("继续上次阅读进度")
        self.read_btn.clicked.connect(self._on_continue_reading_clicked)
        action_row.addWidget(self.read_btn, 1)

        self.cache_btn = QPushButton("缓存全本", detail_page)
        self.cache_btn.setCursor(Qt.PointingHandCursor)
        self.cache_btn.setMinimumHeight(32)
        self.cache_btn.setToolTip("离线缓存全部章节")
        self.cache_btn.clicked.connect(self._on_cache_book_clicked)
        action_row.addWidget(self.cache_btn)

        self.fav_btn = QPushButton("收藏", detail_page)
        self.fav_btn.setProperty("tier", "ghost")
        self.fav_btn.setCheckable(True)
        self.fav_btn.setCursor(Qt.PointingHandCursor)
        self.fav_btn.setMinimumHeight(32)
        self.fav_btn.setToolTip("切换收藏状态")
        self.fav_btn.clicked.connect(self._on_toggle_favorite_clicked)
        action_row.addWidget(self.fav_btn)

        self.remove_btn = QPushButton("移出", detail_page)
        self.remove_btn.setProperty("tier", "ghost")
        self.remove_btn.setCursor(Qt.PointingHandCursor)
        self.remove_btn.setMinimumHeight(32)
        self.remove_btn.setToolTip("从书架移出此书")
        self.remove_btn.clicked.connect(self._on_remove_book_clicked)
        action_row.addWidget(self.remove_btn)

        self.inspector_more_btn = QPushButton("更多", detail_page)
        self.inspector_more_btn.setObjectName("btnShelfInspectorMore")
        self.inspector_more_btn.setProperty("tier", "ghost")
        self.inspector_more_btn.setFocusPolicy(Qt.StrongFocus)
        self.inspector_more_btn.setCursor(Qt.PointingHandCursor)
        self.inspector_more_btn.setMinimumHeight(32)
        self.inspector_more_btn.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.inspector_more_btn.setAccessibleName("更多书籍操作")
        self.inspector_more_btn.setToolTip("更多书籍操作")
        self.inspector_more_menu = QMenu(self.inspector_more_btn)
        self.inspector_more_menu.aboutToShow.connect(self._rebuild_inspector_more_menu)
        self.inspector_more_btn.setMenu(self.inspector_more_menu)
        self.inspector_more_btn.setVisible(False)
        action_row.addWidget(self.inspector_more_btn)

        detail_lay.addLayout(action_row)

        div_top = QFrame(detail_page)
        div_top.setObjectName("studioDialogDivider")
        div_top.setFixedHeight(1)
        detail_lay.addWidget(div_top)

        # 章节目录速览 (QListWidget)
        toc_hdr_row = QHBoxLayout()
        toc_hdr_row.setContentsMargins(0, 0, 0, 0)
        toc_hdr_row.setSpacing(6)
        toc_title = QLabel("章节目录速览", detail_page)
        toc_title.setProperty("role", "strong")
        self.toc_hint_lbl = QLabel("点击章节直达阅读", detail_page)
        self.toc_hint_lbl.setProperty("role", "muted")
        toc_hdr_row.addWidget(toc_title)
        toc_hdr_row.addStretch(1)
        toc_hdr_row.addWidget(self.toc_hint_lbl)
        detail_lay.addLayout(toc_hdr_row)

        self.toc_list = QListWidget(detail_page)
        self.chapter_list = self.toc_list
        self.toc_list.setMinimumHeight(110)
        self.toc_list.setUniformItemSizes(True)
        self.toc_list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.toc_list.setSelectionMode(QAbstractItemView.SingleSelection)
        self.toc_list.itemClicked.connect(self._on_toc_item_activated)
        self.toc_list.itemDoubleClicked.connect(self._on_toc_item_activated)
        detail_lay.addWidget(self.toc_list, 1)

        div_bot = QFrame(detail_page)
        div_bot.setObjectName("studioDialogDivider")
        div_bot.setFixedHeight(1)
        detail_lay.addWidget(div_bot)

        # 多格式离线导出区（合并为 8 格式下拉菜单，保留键盘可达性与代理按钮兼容）
        export_row = QHBoxLayout()
        export_row.setContentsMargins(0, 0, 0, 0)
        export_row.setSpacing(8)

        export_hdr = QLabel("多格式离线导出", detail_page)
        export_hdr.setProperty("role", "strong")
        export_row.addWidget(export_hdr)
        export_row.addStretch(1)

        self.export_format_menu_btn = QPushButton("导出格式", detail_page)
        self.export_format_menu_btn.setObjectName("btnShelfExportFormatMenu")
        self.export_format_menu_btn.setFocusPolicy(Qt.StrongFocus)
        self.export_format_menu_btn.setCursor(Qt.PointingHandCursor)
        self.export_format_menu_btn.setMinimumHeight(30)
        self.export_format_menu_btn.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.export_format_menu_btn.setAccessibleName("选择导出格式")
        self.export_format_menu_btn.setToolTip("选择导出目标格式")
        self.export_format_menu = QMenu(self.export_format_menu_btn)
        self.export_format_actions: dict[str, QAction] = {}
        self.export_format_buttons: dict[str, QPushButton] = {}

        for fmt_code, btn_text, tip_text in QUICK_EXPORT_SPECS:
            act = self.export_format_menu.addAction(btn_text)
            act.setData(fmt_code)
            act.triggered.connect(lambda _c=False, f=fmt_code: self._on_quick_export_format(f))
            self.export_format_actions[fmt_code] = act

            proxy_btn = QPushButton(btn_text, detail_page)
            proxy_btn.setProperty("ebookExportCell", True)
            proxy_btn.setToolTip(tip_text)
            proxy_btn.setVisible(False)
            proxy_btn.clicked.connect(lambda _c=False, f=fmt_code: self._on_quick_export_format(f))
            self.export_format_buttons[fmt_code] = proxy_btn

        self.export_format_menu_btn.setMenu(self.export_format_menu)
        export_row.addWidget(self.export_format_menu_btn)
        detail_lay.addLayout(export_row)

        self.inspector_stack.addWidget(detail_page)

        root.addWidget(self.left_pane, 63)
        root.addWidget(self.inspector_card, 37)
        self._rebuild_shelf_more_menu()
        self._rebuild_inspector_more_menu()

    def _apply_theme_styles(self) -> None:
        if not is_qt_valid(self):
            return
        pri_fg = studio_theme.token("bg") if studio_theme.is_dark else studio_theme.token("surface")
        self.import_btn.setIcon(studio_theme.icon("folder", "text", 13))
        self.batch_export_btn.setIcon(studio_theme.icon("layers", "accent_fg", 13, color_override=pri_fg))
        self.more_btn.setIcon(studio_theme.icon("sliders", "text", 13))
        self.export_format_menu_btn.setIcon(studio_theme.icon("download", "text", 13))
        self.search_icon_lbl.setPixmap(studio_theme.pixmap("search", "muted", 13))
        self.idle_icon_lbl.setPixmap(studio_theme.pixmap("book", "muted", 28))

        self.read_btn.setIcon(studio_theme.icon("play", "accent_fg", 13, color_override=pri_fg))
        cache_txt = self.cache_btn.text()
        if cache_txt == "暂停缓存":
            self.cache_btn.setIcon(studio_theme.icon("pause", "text", 13))
        elif cache_txt == "继续缓存":
            self.cache_btn.setIcon(studio_theme.icon("play", "text", 13))
        else:
            self.cache_btn.setIcon(studio_theme.icon("download", "text", 13))
        self._sync_fav_button_icon()
        self.remove_btn.setIcon(studio_theme.icon("trash", "muted", 13))

        bg_c = studio_theme.token("bg")
        inspector_bg = studio_theme.token("card")
        inspector_border = studio_theme.token("qss_border_strong")
        toc_bg = studio_theme.token("surface")
        toc_border = studio_theme.token("border")
        toc_sel = studio_theme.token("sel")
        cell_bg = studio_theme.token("card2")
        cell_hover = studio_theme.token("hover")
        cell_border = studio_theme.token("qss_border")
        cell_hover_border = studio_theme.token("accent")
        cell_fg = studio_theme.token("text")

        self.setStyleSheet(
            f"QWidget#ebookShelfSection {{ background: {bg_c}; }}"
            f" QFrame#studioSegmentBox[shelfScopePills=\"true\"] QPushButton {{ padding: 5px 14px; }}"
        )
        self._sync_pill_metrics()
        self.inspector_card.setStyleSheet(
            f"""
            QFrame#ebookShelfInspector {{
                background: {inspector_bg};
                border: 1px solid {inspector_border};
                border-radius: 12px;
            }}
            QFrame#ebookShelfInspector QListWidget {{
                background: {toc_bg};
                color: {cell_fg};
                border: 1px solid {toc_border};
                border-radius: 8px;
                padding: 3px;
            }}
            QFrame#ebookShelfInspector QListWidget::item {{
                color: {cell_fg};
                padding: 4px 6px;
                border-radius: 5px;
            }}
            QFrame#ebookShelfInspector QListWidget::item:hover {{
                background: {cell_hover};
                color: {cell_fg};
            }}
            QFrame#ebookShelfInspector QListWidget::item:selected {{
                background: {toc_sel};
                color: {cell_fg};
            }}
            QFrame#ebookShelfInspector QPushButton[ebookExportCell="true"] {{
                background: {cell_bg};
                color: {cell_fg};
                border: 1px solid {cell_border};
                border-radius: 7px;
                padding: 4px 6px;
                font-weight: 500;
            }}
            QFrame#ebookShelfInspector QPushButton[ebookExportCell="true"]:hover {{
                background: {cell_hover};
                border-color: {cell_hover_border};
            }}
            QFrame#ebookShelfInspector QPushButton[ebookExportCell="true"]:disabled {{
                color: {studio_theme.token("disabled")};
            }}
            """
        )

    def _sync_fav_button_icon(self) -> None:
        checked = self.fav_btn.isChecked()
        self.fav_btn.setIcon(studio_theme.icon("star", "accent" if checked else "muted", 13))

    # ------------------------------------------------------------------ Public API

    def refresh_shelf(self, *, select_book_id: str = "") -> None:
        """Reload all shelf books from EbookStore and refresh grid, table, and right inspector."""
        if self._shut:
            return
        try:
            raw_rows = self._store.list_books()
        except Exception:
            raw_rows = []

        normalized_rows: list[dict[str, Any]] = []
        by_id: dict[str, dict[str, Any]] = {}
        for row in raw_rows:
            norm = normalize_book_card_dict(row)
            bid = str(norm.get("book_id") or "").strip()
            if not bid:
                continue
            live_prog = self._cache_progress_by_id.get(bid)
            if live_prog is not None and (live_prog.state == "caching" or self.cache_manager.is_active(bid)):
                norm["cached_chapter_count"] = max(int(norm.get("cached_chapter_count") or 0), live_prog.cached_count)
                norm["total_chapters"] = max(int(norm.get("total_chapters") or 0), live_prog.total_count)
                norm["cache_state"] = live_prog.state
                norm["cache_failed_indices"] = list(live_prog.failed_indices)
            norm["offline"] = _is_fully_offline(norm)
            normalized_rows.append(norm)
            by_id[bid] = norm

        self._all_books = normalized_rows
        self._books_by_id = by_id
        self._batch_checked_ids.intersection_update(by_id.keys())
        self._refresh_continue_banner()

        explicit_id = str(select_book_id or "").strip()
        if explicit_id and explicit_id in by_id:
            target = by_id[explicit_id]
            cur_scope = self.scope_segment.current
            cur_fmt = str(self.format_combo.currentData() or "all")
            cur_kw = self.filter_edit.text()
            if not (
                _matches_scope_filter(target, cur_scope)
                and _matches_format_filter(target, cur_fmt)
                and _matches_keyword(target, cur_kw)
            ):
                with QSignalBlocker(self.scope_segment):
                    self.scope_segment.set_current("all", emit=False)
                with QSignalBlocker(self.scope_combo):
                    self.scope_combo.setCurrentIndex(0)
                with QSignalBlocker(self.format_combo):
                    self.format_combo.setCurrentIndex(0)
                with QSignalBlocker(self.filter_edit):
                    self.filter_edit.setText("")

        self._apply_filters_and_render(select_book_id=explicit_id)

    def selected_book_id(self) -> str:
        """Return currently inspected book_id (or empty string if none)."""
        return str(self._selected_book_id or "")

    def import_paths(
        self,
        paths: Iterable[str | Path],
        *,
        on_done: Callable[..., Any] | None = None,
    ) -> None:
        """Import local ebook files or directories off the GUI thread and refresh the shelf."""
        if self._shut:
            return
        clean_paths: list[Path] = []
        for raw in paths or ():
            s = str(raw or "").strip()
            if s:
                clean_paths.append(Path(s))
        if not clean_paths:
            if callable(on_done):
                self._invoke_on_done(on_done, [])
            return

        self.drop_bar.set_status_text("正在导入本地书籍…")
        self.import_btn.setEnabled(False)
        store = self._store
        prog_sig = self._import_progress_sig

        def _job(stop: Callable[[], bool]) -> list[str]:
            def _on_prog(done_cnt: int, total_cnt: int, cur_name: str = "") -> None:
                if not stop():
                    prog_sig.emit(int(done_cnt), int(total_cnt), str(cur_name or ""))

            return import_local_ebooks(
                clean_paths,
                store,
                progress_cb=_on_prog,
                cancel=stop,
            )

        worker = FnWorker(_job, parent=None, abandon=True)
        self._workers.append(worker)
        self._live_workers.add(worker)
        QObject.connect(
            worker,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, w=worker, cb=on_done: self._on_import_worker_done(w, res, err, cb),
            Qt.QueuedConnection,
        )
        worker.start()

    def focus_search(self) -> None:
        """Focus and select the shelf filter input."""
        self.filter_edit.setFocus(Qt.ShortcutFocusReason)
        self.filter_edit.selectAll()

    def shutdown(self) -> None:
        """Cancel and release all background workers cleanly."""
        if self._shut:
            return
        self._shut = True
        self._cancel_toc_worker()
        try:
            self.cache_manager.remove_listener(self._on_manager_cache_progress)
            if not self._custom_cache_manager:
                self.cache_manager.close(timeout=1.5)
        except Exception:
            pass
        workers = list(self._workers)
        self._workers.clear()
        self._live_workers.clear()
        for w in workers:
            w.cancel()
            disconnect_all(w.done)
            release(w)
        while self.grid_layout.count():
            self.grid_layout.takeAt(0)
        for card in self._grid_cards.values():
            retire_child_widget(card)
        self._grid_cards.clear()

    # ------------------------------------------------------------------ Full-Book Offline Cache Controls

    def _open_online_session_for_book(self, book_id: str) -> Any:
        row = self._store.get_book(book_id)
        if not isinstance(row, dict):
            raise ValueError("未找到书籍记录")
        source_url = str(row.get("source_url") or row.get("book_url") or "").strip()
        if not source_url:
            raise ValueError("该书籍未关联在线书源地址")
        item = {
            "book_id": str(row.get("book_id") or book_id),
            "title": str(row.get("title") or "未命名书籍"),
            "author": str(row.get("author") or "佚名"),
            "authors": list(row.get("authors") or ()),
            "category": str(row.get("category") or ""),
            "intro": str(row.get("description") or row.get("intro") or ""),
            "cover_url": str(row.get("cover_url") or ""),
            "cover_path": str(row.get("cover_path") or ""),
            "book_url": source_url,
            "source_url": source_url,
            "source_id": str(row.get("provider_id") or row.get("source_id") or ""),
            "source_name": str(row.get("source_name") or ""),
            "format": str(row.get("format_name") or row.get("format") or "stream"),
            "kind": "legado",
        }
        open_fn = getattr(self._hub, "open_online_session", None)
        if not callable(open_fn):
            raise ValueError("当前书源服务不支持在线章节流")
        return open_fn(item, self._store)

    def _can_manage_online_cache(self, book_id: str, session: Any | None = None) -> bool:
        if session is not None:
            return True
        if self._custom_cache_manager:
            return True
        if not callable(getattr(self._hub, "open_online_session", None)):
            return False
        book = self._books_by_id.get(book_id) or self._store.get_book(book_id)
        if not isinstance(book, dict):
            return False
        source_url = str(book.get("source_url") or book.get("book_url") or "").strip().lower()
        fmt = str(book.get("format_name") or book.get("format") or "").strip().lower().lstrip(".")
        if fmt not in {"", "stream", "online", "legado"} and any(
            source_url.endswith(ext) for ext in SUPPORTED_EBOOK_EXTS
        ):
            return False
        return bool(source_url)

    def _on_manager_cache_progress(self, progress: FullBookCacheProgress) -> None:
        if self._shut:
            return
        try:
            self._cache_progress_sig.emit(progress)
        except RuntimeError:
            pass

    def start_book_cache(self, book_id: str, session: Any | None = None) -> None:
        """Start or incrementally resume bounded full-book offline caching for ``book_id``."""
        bid = str(book_id or "").strip()
        if not bid or self._shut:
            return
        if not self._can_manage_online_cache(bid, session=session):
            self.cache_online_book_requested.emit(bid)
            return
        try:
            prog = self.cache_manager.start(session if session is not None else bid)
        except Exception:
            self.cache_online_book_requested.emit(bid)
            return
        self.update_cache_progress(prog)

    def pause_book_cache(self, book_id: str) -> None:
        """Pause an active full-book cache job while retaining all atomically persisted chapters."""
        bid = str(book_id or "").strip()
        if not bid or self._shut:
            return
        prog = self.cache_manager.pause(bid)
        self.update_cache_progress(prog)
        self.cache_pause_requested.emit(bid)

    def resume_book_cache(self, book_id: str, session: Any | None = None) -> None:
        """Resume a paused or partial full-book cache job, skipping already-cached chapters."""
        bid = str(book_id or "").strip()
        if not bid or self._shut:
            return
        if not self._can_manage_online_cache(bid, session=session):
            self.cache_online_book_requested.emit(bid)
            return
        try:
            prog = self.cache_manager.resume(bid, session=session)
        except Exception:
            self.cache_online_book_requested.emit(bid)
            return
        self.update_cache_progress(prog)

    def update_cache_progress(self, progress: FullBookCacheProgress) -> None:
        """Apply live ``FullBookCacheProgress`` to matching card, list row, and right inspector."""
        if self._shut or not isinstance(progress, FullBookCacheProgress):
            return
        bid = str(progress.book_id or "").strip()
        if not bid:
            return
        self._cache_progress_by_id[bid] = progress

        book = self._books_by_id.get(bid)
        if book is not None:
            book["cached_chapter_count"] = max(int(book.get("cached_chapter_count") or 0), int(progress.cached_count))
            book["cached_chapters"] = book["cached_chapter_count"]
            book["total_chapters"] = max(int(book.get("total_chapters") or 0), int(progress.total_count))
            book["cache_state"] = progress.state
            book["cache_failed_indices"] = list(progress.failed_indices)
            book["cache_last_error"] = progress.last_error
            if progress.is_complete:
                book["status"] = "offline"
                book["offline"] = True

        card = self._grid_cards.get(bid)
        if is_qt_valid(card):
            if book is not None:
                card._book.update(book)
            card.set_cache_progress(progress)

        for row_idx in range(self.list_table.rowCount()):
            it_title = self.list_table.item(row_idx, 0)
            if it_title is not None and str(it_title.data(Qt.UserRole) or "") == bid:
                it_status = self.list_table.item(row_idx, 4)
                if it_status is not None and book is not None:
                    st_txt, _st_role = _status_display(book)
                    it_status.setText(st_txt)
                break

        if bid == self._selected_book_id and book is not None:
            self._sync_inspector_cache_controls(book, progress)
            if progress.state == "completed":
                self._populate_inspector(book)

        self.cache_progress_changed.emit(
            bid,
            int(progress.cached_count),
            int(progress.total_count),
            str(progress.state),
        )

    def _on_card_cache_requested(self, book_id: str) -> None:
        bid = str(book_id or "").strip()
        if not bid:
            return
        self._set_selected_book(bid, sync_views=True)
        prev = self._cache_progress_by_id.get(bid)
        if prev is not None and prev.state in {"paused", "partial", "cancelled", "failed"}:
            self.resume_book_cache(bid)
        else:
            self.start_book_cache(bid)

    def _on_card_cache_pause_requested(self, book_id: str) -> None:
        bid = str(book_id or "").strip()
        if not bid:
            return
        self._set_selected_book(bid, sync_views=True)
        self.pause_book_cache(bid)

    def _sync_inspector_cache_controls(
        self,
        book: dict[str, Any],
        progress: FullBookCacheProgress | None = None,
    ) -> None:
        eff = _derive_book_cache_progress(book, progress or self._cache_progress_by_id.get(str(book.get("book_id") or "")))
        is_online = _is_online_book(book)
        offline = _is_fully_offline(book) or eff.is_complete
        self._current_book_wants_cache = bool(is_online and not offline)

        if eff.state == "caching":
            self.cache_btn.setText("暂停缓存")
            self.cache_btn.setToolTip("暂停离线缓存")
            self.cache_btn.setIcon(studio_theme.icon("pause", "text", 13))
            self.cache_btn.setEnabled(True)
            st_lbl = _format_cache_count_label(eff)
            self.inspector_offline_badge.set_badge(st_lbl, "accent")
            self.inspector_stats_lbl.setText(f"共 {eff.total_count} 章 · {st_lbl}")
        elif self._current_book_wants_cache and (
            eff.state in {"paused", "partial", "cancelled", "failed"} or eff.cached_count > 0
        ):
            self.cache_btn.setText("继续缓存")
            self.cache_btn.setToolTip("继续缓存剩余章节")
            self.cache_btn.setIcon(studio_theme.icon("play", "text", 13))
            self.cache_btn.setEnabled(True)
            st_txt, st_role = _status_display(book)
            self.inspector_offline_badge.set_badge(st_txt, st_role)
            fail_suffix = f" · 失败 {len(eff.failed_indices)}" if eff.failed_indices else ""
            self.inspector_stats_lbl.setText(f"共 {eff.total_count} 章 · {_format_cache_count_label(eff)}{fail_suffix}")
        else:
            self.cache_btn.setText("缓存全本")
            self.cache_btn.setToolTip("离线缓存全部章节")
            self.cache_btn.setIcon(studio_theme.icon("download", "text", 13))
            self.cache_btn.setEnabled(self._current_book_wants_cache)
            st_txt, st_role = _status_display(book)
            self.inspector_offline_badge.set_badge(st_txt, st_role)
            if is_online and eff.total_count > 0:
                self.inspector_stats_lbl.setText(f"共 {eff.total_count} 章 · {_format_cache_count_label(eff)}")
        self._sync_responsive_layout()

    # ------------------------------------------------------------------ Filtering & Rendering

    def _apply_filters_and_render(self, *, select_book_id: str = "") -> None:
        scope_key = self.scope_segment.current
        fmt_key = str(self.format_combo.currentData() or "all")
        kw = self.filter_edit.text()

        visible = [
            b
            for b in self._all_books
            if _matches_scope_filter(b, scope_key)
            and _matches_format_filter(b, fmt_key)
            and _matches_keyword(b, kw)
        ]
        self._visible_books = visible

        total_cnt = len(self._all_books)
        vis_cnt = len(visible)
        if vis_cnt == total_cnt:
            self.count_badge.set_badge(f"{total_cnt} 本", "muted")
        else:
            self.count_badge.set_badge(f"{vis_cnt} / {total_cnt} 本", "accent")

        self.batch_export_btn.setEnabled(vis_cnt > 0)

        visible_ids = {str(b["book_id"]) for b in visible}
        desired_id = str(select_book_id or "").strip() or self._selected_book_id
        if desired_id and desired_id in visible_ids:
            next_selected = desired_id
        elif visible:
            next_selected = str(visible[0]["book_id"])
        else:
            next_selected = ""

        self._rebuild_grid_cards(visible, next_selected)
        self._rebuild_list_table(visible, next_selected)
        self._sync_catalog_stack_page()
        self._set_selected_book(next_selected, sync_views=False)

    def _sync_catalog_stack_page(self) -> None:
        if not self._visible_books:
            if self._all_books:
                self.empty_state.sub_lbl.setText("当前筛选条件下没有匹配的藏书，可切换分类或清空筛选词")
                self.empty_state.sub_lbl.setVisible(True)
            else:
                self.empty_state.sub_lbl.setText("可前往书城挑选书籍，或将本地电子书拖入上方区域导入")
                self.empty_state.sub_lbl.setVisible(True)
            self.catalog_stack.setCurrentWidget(self.empty_state)
            return

        if self.view_segment.current == "list":
            self.catalog_stack.setCurrentWidget(self.list_table)
        else:
            self.catalog_stack.setCurrentWidget(self.grid_scroll)

    def _on_view_mode_changed(self, _mode: str) -> None:
        self._sync_catalog_stack_page()

    def _rebuild_grid_cards(self, books: list[dict[str, Any]], selected_id: str) -> None:
        while self.grid_layout.count():
            li = self.grid_layout.takeAt(0)
            w = li.widget() if li is not None else None
            if is_qt_valid(w):
                w.hide()

        keep_ids = {str(b["book_id"]) for b in books}
        for stale_id in [bid for bid in self._grid_cards if bid not in keep_ids]:
            old_card = self._grid_cards.pop(stale_id)
            retire_child_widget(old_card, self.grid_layout)

        cols = self._effective_grid_columns()
        self._active_grid_cols = cols
        for col in range(_GRID_COLUMNS):
            self.grid_layout.setColumnStretch(col, 1 if col < cols else 0)
        host_vis = self.grid_host.isVisible()
        for idx, book in enumerate(books):
            bid = str(book["book_id"])
            live_prog = self._cache_progress_by_id.get(bid)
            card = self._grid_cards.get(bid)
            if not is_qt_valid(card):
                card = EbookShelfGridCard(
                    book,
                    cover_pool=self._cover_pool,
                    store=self._store,
                    parent=self.grid_host,
                )
                card.clicked.connect(self._on_grid_card_clicked)
                card.double_clicked.connect(self._on_grid_card_double_clicked)
                card.context_action_requested.connect(self._on_book_context_action)
                card.cache_requested.connect(self._on_card_cache_requested)
                card.cache_pause_requested.connect(self._on_card_cache_pause_requested)
                self._grid_cards[bid] = card
                if live_prog is not None:
                    card.set_cache_progress(live_prog)
            else:
                card.set_book(book, live_progress=live_prog)
            card.set_selected(bid == selected_id, batch_checked=(bid in self._batch_checked_ids))
            row_idx, col_idx = divmod(idx, cols)
            self.grid_layout.addWidget(card, row_idx, col_idx, Qt.AlignTop)
            if card.isHidden() or (host_vis and not card.isVisible()):
                card.show()

    def _rebuild_list_table(self, books: list[dict[str, Any]], selected_id: str) -> None:
        with QSignalBlocker(self.list_table):
            self.list_table.setRowCount(len(books))
            selected_row = -1
            for row_idx, book in enumerate(books):
                bid = str(book["book_id"])
                title_txt = ("★ " if book.get("is_favorite") else "") + str(book.get("title") or "未命名书籍")
                author_txt = str(book.get("author") or "佚名")
                fmt_txt = str(book.get("format_badge") or "EPUB")
                prog_txt = _progress_display(book)
                st_txt, _st_role = _status_display(book)

                it_title = QTableWidgetItem(title_txt)
                it_title.setData(Qt.UserRole, bid)
                it_author = QTableWidgetItem(author_txt)
                it_fmt = QTableWidgetItem(fmt_txt)
                it_fmt.setTextAlignment(Qt.AlignCenter)
                it_prog = QTableWidgetItem(prog_txt)
                it_prog.setTextAlignment(Qt.AlignCenter)
                it_status = QTableWidgetItem(st_txt)
                it_status.setTextAlignment(Qt.AlignCenter)

                self.list_table.setItem(row_idx, 0, it_title)
                self.list_table.setItem(row_idx, 1, it_author)
                self.list_table.setItem(row_idx, 2, it_fmt)
                self.list_table.setItem(row_idx, 3, it_prog)
                self.list_table.setItem(row_idx, 4, it_status)

                if bid == selected_id:
                    selected_row = row_idx

            if selected_row >= 0:
                self.list_table.selectRow(selected_row)
            else:
                self.list_table.clearSelection()

    # ------------------------------------------------------------------ Selection & Right Inspector

    def _on_grid_card_clicked(self, book_id: str, ctrl_held: bool) -> None:
        if not book_id:
            return
        if ctrl_held:
            if book_id in self._batch_checked_ids:
                self._batch_checked_ids.discard(book_id)
            else:
                self._batch_checked_ids.add(book_id)
        else:
            self._batch_checked_ids.clear()
        self._set_selected_book(book_id, sync_views=True)

    def _on_grid_card_double_clicked(self, book_id: str) -> None:
        if not book_id:
            return
        self._set_selected_book(book_id, sync_views=True)
        self.open_book_requested.emit(book_id, -1)

    def _on_table_selection_changed(self) -> None:
        sel_rows = sorted({idx.row() for idx in self.list_table.selectedIndexes()})
        if not sel_rows:
            return
        chosen_ids: list[str] = []
        for r in sel_rows:
            it = self.list_table.item(r, 0)
            if it is not None:
                bid = str(it.data(Qt.UserRole) or "").strip()
                if bid:
                    chosen_ids.append(bid)
        if not chosen_ids:
            return
        if len(chosen_ids) > 1:
            self._batch_checked_ids = set(chosen_ids)
        else:
            self._batch_checked_ids.clear()
        primary_id = chosen_ids[-1]
        self._set_selected_book(primary_id, sync_views=False)
        for bid, card in self._grid_cards.items():
            card.set_selected(bid == primary_id, batch_checked=(bid in self._batch_checked_ids))

    def _on_table_cell_double_clicked(self, row: int, _col: int) -> None:
        it = self.list_table.item(row, 0)
        if it is None:
            return
        bid = str(it.data(Qt.UserRole) or "").strip()
        if bid:
            self._set_selected_book(bid, sync_views=True)
            self.open_book_requested.emit(bid, -1)

    def _on_table_context_menu(self, pos) -> None:
        it = self.list_table.itemAt(pos)
        if it is None:
            return
        row_it = self.list_table.item(it.row(), 0)
        if row_it is None:
            return
        bid = str(row_it.data(Qt.UserRole) or "").strip()
        book = self._books_by_id.get(bid)
        if not bid or book is None:
            return
        self._set_selected_book(bid, sync_views=True)

        menu = QMenu(self)
        act_read = menu.addAction("继续阅读")
        act_cache = None
        act_pause = None
        if _is_online_book(book) and not _is_fully_offline(book):
            live_prog = _derive_book_cache_progress(book, self._cache_progress_by_id.get(bid))
            if live_prog.state == "caching":
                act_pause = menu.addAction("暂停缓存")
            elif live_prog.cached_count > 0 or live_prog.state in {"paused", "partial", "cancelled", "failed"}:
                act_cache = menu.addAction("继续缓存")
            else:
                act_cache = menu.addAction("缓存全本")
        act_fav = menu.addAction("取消收藏" if book.get("is_favorite") else "收藏书籍")
        act_export = menu.addAction("导出格式")
        menu.addSeparator()
        act_remove = menu.addAction("移出书架")

        chosen = exec_and_cleanup_menu(menu, self.list_table.viewport().mapToGlobal(pos))
        if chosen is act_read:
            self._on_book_context_action(bid, "read")
        elif act_pause is not None and chosen is act_pause:
            self._on_book_context_action(bid, "cache_pause")
        elif act_cache is not None and chosen is act_cache:
            self._on_book_context_action(bid, "cache")
        elif chosen is act_fav:
            self._on_book_context_action(bid, "fav")
        elif chosen is act_export:
            self._on_book_context_action(bid, "export")
        elif chosen is act_remove:
            self._on_book_context_action(bid, "remove")

    def _on_book_context_action(self, book_id: str, action: str) -> None:
        if not book_id:
            return
        self._set_selected_book(book_id, sync_views=True)
        if action == "read":
            self.open_book_requested.emit(book_id, -1)
        elif action == "cache":
            self._on_card_cache_requested(book_id)
        elif action == "cache_pause":
            self.pause_book_cache(book_id)
        elif action == "fav":
            self._on_toggle_favorite_clicked()
        elif action == "export":
            self.export_book_requested.emit([book_id], "")
        elif action == "remove":
            self._on_remove_book_clicked()

    def _set_selected_book(self, book_id: str, *, sync_views: bool = True) -> None:
        bid = str(book_id or "").strip()
        if bid not in self._books_by_id:
            bid = ""
        self._selected_book_id = bid

        if sync_views:
            for card_id, card in self._grid_cards.items():
                card.set_selected(card_id == bid, batch_checked=(card_id in self._batch_checked_ids))
            with QSignalBlocker(self.list_table):
                self.list_table.clearSelection()
                if bid:
                    for r in range(self.list_table.rowCount()):
                        it = self.list_table.item(r, 0)
                        if it is not None and str(it.data(Qt.UserRole) or "") == bid:
                            self.list_table.selectRow(r)
                            break

        self._populate_inspector(self._books_by_id.get(bid) if bid else None)

    def _populate_inspector(self, book: dict[str, Any] | None) -> None:
        self._cancel_toc_worker()
        has_book = book is not None and bool(book.get("book_id"))
        self.export_format_menu_btn.setEnabled(has_book)
        for act in self.export_format_actions.values():
            act.setEnabled(has_book)
        for btn in self.export_format_buttons.values():
            btn.setEnabled(has_book)

        if not has_book or book is None:
            self._current_book_wants_cache = False
            self.inspector_stack.setCurrentIndex(0)
            with QSignalBlocker(self.toc_list):
                self.toc_list.clear()
            self._sync_responsive_layout()
            return

        self.inspector_stack.setCurrentIndex(1)
        bid = str(book["book_id"])
        title = str(book.get("title") or "未命名书籍")
        author = str(book.get("author") or "佚名")
        source_name = str(book.get("source_name") or "").strip()
        author_line = f"{author} · {source_name}" if (source_name and source_name != author) else author

        self.inspector_title_lbl.setText(title)
        self.inspector_author_lbl.setText(author_line)

        fmt_badge = str(book.get("format_badge") or "EPUB")
        self.inspector_format_badge.set_badge(fmt_badge, "accent")

        st_txt, st_role = _status_display(book)
        self.inspector_offline_badge.set_badge(st_txt, st_role)

        prog_txt = _progress_display(book)
        prog_role = "accent" if float(book.get("progress_pct") or 0.0) >= 0.5 else "muted"
        self.inspector_progress_badge.set_badge(prog_txt, prog_role)

        offline = _is_fully_offline(book)
        is_fav = bool(book.get("is_favorite"))
        with QSignalBlocker(self.fav_btn):
            self.fav_btn.setChecked(is_fav)
            self.fav_btn.setText("已收藏" if is_fav else "收藏")
        self._sync_fav_button_icon()
        self._sync_inspector_cache_controls(book)

        cover_payload = dict(book)
        cover_payload["offline"] = offline
        self._cover_pool.bind_widget(self.inspector_cover, cover_payload, store=self._store)

        # Populate chapter quick-view list from EbookStore
        try:
            chapters = self._store.list_chapters(bid, include_content=False)
        except Exception:
            chapters = []
        try:
            cached_indices = self._store.cached_chapter_indices(bid)
        except Exception:
            cached_indices = set()

        has_local = _has_local_file(book) or str(book.get("source_type") or "").strip().lower() == "local"
        saved_ch_idx = max(0, int(book.get("chapter_index") or 0))

        if chapters:
            total_ch = max(int(book.get("total_chapters") or 0), len(chapters))
            cached_ch = total_ch if offline else len(cached_indices)
            self.inspector_stats_lbl.setText(f"共 {total_ch} 章 · 已缓存 {cached_ch} 章")
            entries = [
                (int(ch.index), str(ch.title or f"第 {int(ch.index) + 1} 章"), int(ch.level or 1))
                for ch in chapters
            ]
            all_cached = offline or has_local
            self._fill_toc_list_widget(
                entries,
                cached_indices=cached_indices,
                all_cached=all_cached,
                current_idx=saved_ch_idx,
            )
            return

        # Fallback for locally imported files whose chapters were not persisted into book_chapters
        raw_fmt = str(book.get("format") or book.get("format_name") or "").strip().lower().lstrip(".")
        total_ch = max(0, int(book.get("total_chapters") or 0))
        total_pages = max(0, int(book.get("total_pages") or 0))
        cached_ch = total_ch if offline else max(0, int(book.get("cached_chapter_count") or 0))

        if raw_fmt == "pdf" or (total_ch == 0 and total_pages > 0):
            stats = f"共 {total_ch} 章 · 已缓存 {cached_ch} 章"
            if total_pages > 0:
                stats = f"{stats} · {total_pages} 页"
            self.inspector_stats_lbl.setText(stats)
            pdf_entries = [(0, f"原版 PDF 全文（共 {total_pages} 页）" if total_pages > 0 else "原版 PDF 全文", 1)]
            self._fill_toc_list_widget(pdf_entries, cached_indices={0}, all_cached=True, current_idx=0)
            return

        self.inspector_stats_lbl.setText(f"共 {total_ch} 章 · 已缓存 {cached_ch} 章")

        if bid in self._local_toc_cache:
            cached_entries = self._local_toc_cache[bid]
            eff_total = max(total_ch, len(cached_entries))
            self.inspector_stats_lbl.setText(f"共 {eff_total} 章 · 已缓存 {eff_total} 章")
            self._fill_toc_list_widget(cached_entries, cached_indices=set(), all_cached=True, current_idx=saved_ch_idx)
            return

        fp_str = str(book.get("file_path") or "").strip()
        if fp_str and _has_local_file(book):
            with QSignalBlocker(self.toc_list):
                self.toc_list.clear()
                loading_it = QListWidgetItem("正在读取本地章节目录…")
                loading_it.setFlags(Qt.NoItemFlags)
                self.toc_list.addItem(loading_it)
            self._start_local_toc_preview(bid, Path(fp_str), saved_ch_idx)
        else:
            with QSignalBlocker(self.toc_list):
                self.toc_list.clear()
                empty_it = QListWidgetItem("打开阅读后自动同步章节目录")
                empty_it.setData(Qt.UserRole, 0)
                self.toc_list.addItem(empty_it)

    def _fill_toc_list_widget(
        self,
        entries: list[tuple[int, str, int]],
        *,
        cached_indices: set[int],
        all_cached: bool,
        current_idx: int,
    ) -> None:
        with QSignalBlocker(self.toc_list):
            self.toc_list.clear()
            select_row = -1
            for row_i, (ch_idx, ch_title, level) in enumerate(entries):
                is_cached = all_cached or (ch_idx in cached_indices)
                mark = "✓" if is_cached else "·"
                indent = "  " * max(0, min(2, int(level or 1) - 1))
                clean_title = str(ch_title or "").strip() or f"第 {ch_idx + 1} 章"
                item = QListWidgetItem(f"{indent}{mark}  {clean_title}")
                item.setData(Qt.UserRole, int(ch_idx))
                self.toc_list.addItem(item)
                if ch_idx == current_idx and select_row < 0:
                    select_row = row_i
            if select_row >= 0:
                self.toc_list.setCurrentRow(select_row)

    def _cancel_toc_worker(self) -> None:
        self._toc_gen += 1
        if self._toc_worker is not None:
            w = self._toc_worker
            self._toc_worker = None
            self._live_workers.discard(w)
            w.cancel()
            disconnect_all(w.done)
            release(w)

    def _start_local_toc_preview(self, book_id: str, file_path: Path, current_idx: int) -> None:
        self._cancel_toc_worker()
        gen = self._toc_gen

        def _job(stop: Callable[[], bool]) -> list[tuple[int, str, int]]:
            if stop():
                return []
            from ...core.ebook_parser import parse_ebook_file

            doc = parse_ebook_file(file_path, cancel=stop)
            if stop():
                return []
            return [
                (int(ch.index), str(ch.title or f"第 {int(ch.index) + 1} 章"), int(ch.level or 1))
                for ch in (doc.chapters or ())
            ]

        worker = FnWorker(_job, parent=None, abandon=True)
        self._toc_worker = worker
        self._live_workers.add(worker)
        QObject.connect(
            worker,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, w=worker, bid=book_id, g=gen, cidx=current_idx: self._on_local_toc_done(
                w, bid, g, cidx, res, err
            ),
            Qt.QueuedConnection,
        )
        worker.start()

    def _on_local_toc_done(
        self,
        worker: FnWorker,
        book_id: str,
        gen: int,
        current_idx: int,
        result: Any,
        error: Any,
    ) -> None:
        release(worker)
        disconnect_all(worker.done)
        if not is_qt_valid(self):
            return
        self._live_workers.discard(worker)
        if self._toc_worker is worker:
            self._toc_worker = None
        if self._shut or gen != self._toc_gen or book_id != self._selected_book_id:
            return
        if error is None and isinstance(result, list) and result:
            if len(self._local_toc_cache) >= 64:
                self._local_toc_cache.clear()
            self._local_toc_cache[book_id] = result
            self.inspector_stats_lbl.setText(f"共 {len(result)} 章 · 已缓存 {len(result)} 章")
            self._fill_toc_list_widget(result, cached_indices=set(), all_cached=True, current_idx=current_idx)
        else:
            self._fill_toc_list_widget([(0, "开始阅读全文", 1)], cached_indices={0}, all_cached=True, current_idx=0)

    # ------------------------------------------------------------------ Inspector & Toolbar Actions

    def _find_most_recent_read_book(self) -> dict[str, Any] | None:
        candidates = [b for b in self._all_books if _has_reading_history(b)]
        if not candidates:
            return None
        candidates.sort(
            key=lambda b: (
                _last_read_timestamp(b),
                float(b.get("progress_pct") or 0.0),
                float(b.get("last_opened_at") or 0.0),
            ),
            reverse=True,
        )
        return candidates[0]

    def _refresh_continue_banner(self) -> None:
        recent = self._find_most_recent_read_book()
        self.continue_banner.set_book(recent)

    def _on_continue_banner_resume(self, book_id: str) -> None:
        bid = str(book_id or "").strip()
        if not bid:
            return
        if bid in self._books_by_id:
            self._set_selected_book(bid, sync_views=True)
        self.open_book_requested.emit(bid, -1)

    def _on_continue_reading_clicked(self) -> None:
        if self._selected_book_id:
            self.open_book_requested.emit(self._selected_book_id, -1)

    def _on_cache_book_clicked(self) -> None:
        bid = self._selected_book_id
        if not bid:
            return
        book = self._books_by_id.get(bid)
        eff = _derive_book_cache_progress(book or {"book_id": bid}, self._cache_progress_by_id.get(bid))
        if eff.state == "caching":
            self.pause_book_cache(bid)
        elif eff.state in {"paused", "partial", "cancelled", "failed"}:
            self.resume_book_cache(bid)
        else:
            self.start_book_cache(bid)

    def _on_toggle_favorite_clicked(self) -> None:
        bid = self._selected_book_id
        book = self._books_by_id.get(bid)
        if not bid or book is None:
            return
        new_fav = not bool(book.get("is_favorite"))
        try:
            self._store.set_favorite(bid, new_fav)
        except Exception:
            return
        self.refresh_shelf(select_book_id=bid)

    def _on_remove_book_clicked(self) -> None:
        bid = self._selected_book_id
        if not bid:
            return
        try:
            self.cache_manager.cancel(bid)
        except Exception:
            pass
        self._cache_progress_by_id.pop(bid, None)
        self._local_toc_cache.pop(bid, None)
        self._batch_checked_ids.discard(bid)
        try:
            self._store.delete_book(bid)
        except Exception:
            return
        self._selected_book_id = ""
        self.refresh_shelf()

    def _on_toc_item_activated(self, item: QListWidgetItem | None) -> None:
        if item is None or not self._selected_book_id:
            return
        raw_idx = item.data(Qt.UserRole)
        if raw_idx is None:
            return
        try:
            ch_idx = int(raw_idx)
        except (TypeError, ValueError):
            return
        now = time.monotonic()
        target = (self._selected_book_id, ch_idx)
        if target == self._last_toc_emit_target and (now - self._last_toc_emit_ts) < 0.25:
            return
        self._last_toc_emit_ts = now
        self._last_toc_emit_target = target
        self.open_book_requested.emit(self._selected_book_id, ch_idx)

    def _on_quick_export_format(self, fmt_code: str) -> None:
        if self._selected_book_id:
            self.export_book_requested.emit([self._selected_book_id], str(fmt_code or "").strip().lower())

    def _on_batch_export_clicked(self) -> None:
        visible_ids = [str(b["book_id"]) for b in self._visible_books if b.get("book_id")]
        if not visible_ids:
            return
        if self._batch_checked_ids:
            chosen = [bid for bid in visible_ids if bid in self._batch_checked_ids]
            if chosen:
                self.export_book_requested.emit(chosen, "")
                return
        self.export_book_requested.emit(visible_ids, "")

    # ------------------------------------------------------------------ Local File Import & Drag-Drop

    def _prompt_import_files(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(
            self,
            "选择本地电子书",
            "",
            _FILE_DIALOG_FILTER,
        )
        if files:
            self.import_paths(files)

    def _prompt_import_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "选择电子书文件夹", "")
        if folder:
            self.import_paths([folder])

    def _on_import_progress(self, done_cnt: int, total_cnt: int, current_name: str) -> None:
        if self._shut:
            return
        if total_cnt > 0:
            short_name = current_name[:22]
            suffix = f" · {short_name}" if short_name else ""
            self.drop_bar.set_status_text(f"正在导入 ({done_cnt}/{total_cnt}){suffix}")

    def _on_import_worker_done(
        self,
        worker: FnWorker,
        result: Any,
        error: Any,
        on_done: Callable[..., Any] | None,
    ) -> None:
        release(worker)
        disconnect_all(worker.done)
        if not is_qt_valid(self):
            return
        self._live_workers.discard(worker)
        if worker in self._workers:
            self._workers.remove(worker)
        if self._shut:
            return

        self.import_btn.setEnabled(True)
        imported_ids: list[str] = [str(x) for x in result if x] if (error is None and isinstance(result, list)) else []

        if error is not None:
            self.drop_bar.set_status_text("部分文件未能导入")
        elif imported_ids:
            self.drop_bar.set_status_text(f"已导入 {len(imported_ids)} 本书籍")
        else:
            self.drop_bar.set_status_text("未发现受支持的电子书文件")

        first_id = imported_ids[0] if imported_ids else ""
        self.refresh_shelf(select_book_id=first_id)

        if callable(on_done):
            self._invoke_on_done(on_done, imported_ids)

    @staticmethod
    def _invoke_on_done(cb: Callable[..., Any], imported_ids: list[str]) -> None:
        try:
            sig = inspect.signature(cb)
            params = list(sig.parameters.values())
            accepts_arg = any(
                p.kind
                in (
                    inspect.Parameter.POSITIONAL_ONLY,
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                    inspect.Parameter.VAR_POSITIONAL,
                )
                for p in params
            )
        except (TypeError, ValueError):
            accepts_arg = True
        if accepts_arg:
            cb(imported_ids)
        else:
            cb()

    @staticmethod
    def _extract_droppable_paths(mime_data) -> list[Path]:
        if mime_data is None or not mime_data.hasUrls():
            return []
        accepted: list[Path] = []
        for url in mime_data.urls():
            if not url.isLocalFile():
                continue
            local_str = str(url.toLocalFile() or "").strip()
            if not local_str:
                continue
            p = Path(local_str)
            try:
                if p.is_dir():
                    accepted.append(p)
                elif p.is_file() and (is_ebook_path(p) or p.suffix.lower() in SUPPORTED_EBOOK_EXTS):
                    accepted.append(p)
            except OSError:
                continue
        return accepted

    def _on_scope_segment_changed(self, scope_key: str) -> None:
        idx = self.scope_combo.findData(scope_key)
        if idx >= 0 and self.scope_combo.currentIndex() != idx:
            with QSignalBlocker(self.scope_combo):
                self.scope_combo.setCurrentIndex(idx)
        self._apply_filters_and_render()

    def _on_scope_combo_changed(self, _index: int) -> None:
        key = str(self.scope_combo.currentData() or "all")
        if self.scope_segment.current != key:
            with QSignalBlocker(self.scope_segment):
                self.scope_segment.set_current(key, emit=False)
        self._apply_filters_and_render()

    def _effective_left_width(self) -> int:
        if self.left_pane.width() > 80:
            return self.left_pane.width()
        total = self.width() if self.width() > 120 else 1090
        return max(360, int((total - 46) * 0.63))

    def _effective_inspector_width(self) -> int:
        if self.inspector_card.width() > 80:
            return self.inspector_card.width()
        total = self.width() if self.width() > 120 else 1090
        return max(260, int((total - 46) * 0.37))

    def _effective_grid_columns(self) -> int:
        lw = self._effective_left_width()
        if lw < 420:
            return 2
        if lw < 580:
            return 3
        return _GRID_COLUMNS

    def _rebuild_shelf_more_menu(self) -> None:
        self.more_menu.clear()
        act_import_files = self.more_menu.addAction("导入本地书籍")
        act_import_files.triggered.connect(self._prompt_import_files)
        act_import_dir = self.more_menu.addAction("导入文件夹")
        act_import_dir.triggered.connect(self._prompt_import_folder)
        act_batch = self.more_menu.addAction("批量导出")
        act_batch.setEnabled(bool(self._visible_books))
        act_batch.triggered.connect(self._on_batch_export_clicked)

        self.more_menu.addSeparator()
        cur_view = self.view_segment.current
        for v_key, v_label in SHELF_VIEW_ITEMS:
            act_v = self.more_menu.addAction(f"视图：{v_label}")
            act_v.setCheckable(True)
            act_v.setChecked(cur_view == v_key)
            act_v.triggered.connect(lambda _c=False, k=v_key: self.view_segment.set_current(k, emit=True))

        self.more_menu.addSeparator()
        cur_scope = self.scope_segment.current
        for sc_key, sc_label in SHELF_SCOPE_ITEMS:
            act_s = self.more_menu.addAction(f"范围：{sc_label}")
            act_s.setCheckable(True)
            act_s.setChecked(cur_scope == sc_key)
            act_s.triggered.connect(lambda _c=False, k=sc_key: self.scope_segment.set_current(k, emit=True))

    def _rebuild_inspector_more_menu(self) -> None:
        self.inspector_more_menu.clear()
        has_book = bool(self._selected_book_id and self._selected_book_id in self._books_by_id)
        if self._current_book_wants_cache:
            act_cache = self.inspector_more_menu.addAction(self.cache_btn.text() or "缓存全本")
            act_cache.setEnabled(has_book)
            act_cache.triggered.connect(self._on_cache_book_clicked)

        is_fav = self.fav_btn.isChecked()
        act_fav = self.inspector_more_menu.addAction("取消收藏" if is_fav else "收藏")
        act_fav.setEnabled(has_book)
        act_fav.triggered.connect(self._on_toggle_favorite_clicked)

        self.inspector_more_menu.addSeparator()
        act_rm = self.inspector_more_menu.addAction("移出书架")
        act_rm.setEnabled(has_book)
        act_rm.triggered.connect(self._on_remove_book_clicked)

    def _sync_pill_metrics(self) -> None:
        if not is_qt_valid(self):
            return
        for seg in (self.scope_segment, self.view_segment):
            for btn in seg._buttons.values():
                bf = QFont(btn.font())
                bf.setWeight(QFont.Weight.DemiBold)
                fm = QFontMetrics(bf)
                txt_w = fm.horizontalAdvance(btn.text().strip())
                icon_extra = (btn.iconSize().width() + 6) if not btn.icon().isNull() else 0
                # Reserve >= 12px balanced horizontal padding on each side (28px total) for 150% DPI
                btn.setMinimumWidth(txt_w + icon_extra + 28)
                btn.setMinimumHeight(max(28, fm.height() + 10))
        for action_btn in (self.import_btn, self.batch_export_btn, self.more_btn, self.drop_bar.folder_btn):
            if not is_qt_valid(action_btn):
                continue
            bf = QFont(action_btn.font())
            bf.setWeight(QFont.Weight.DemiBold)
            fm = QFontMetrics(bf)
            txt_w = fm.horizontalAdvance(action_btn.text().strip())
            icon_extra = (action_btn.iconSize().width() + 8) if not action_btn.icon().isNull() else 0
            action_btn.setMinimumWidth(txt_w + icon_extra + 24)
        if hasattr(self, "continue_banner") and is_qt_valid(self.continue_banner):
            self.continue_banner._sync_button_metrics()

    def _sync_responsive_layout(self) -> None:
        self._sync_pill_metrics()
        left_w = self._effective_left_width()
        insp_w = self._effective_inspector_width()

        narrow_left = left_w < 580
        self.import_btn.setVisible(not narrow_left)
        self.batch_export_btn.setVisible(not narrow_left)
        self.more_btn.setVisible(narrow_left)

        scope_need = max(240, self.scope_segment.sizeHint().width())
        fmt_need = max(98, self.format_combo.sizeHint().width())
        narrow_scope = left_w < (scope_need + fmt_need + 156)
        self.scope_segment.setVisible(not narrow_scope)
        self.scope_combo.setVisible(narrow_scope)

        insp_btn_need = (
            self.read_btn.sizeHint().width()
            + (self.cache_btn.sizeHint().width() if self._current_book_wants_cache else 0)
            + self.fav_btn.sizeHint().width()
            + self.remove_btn.sizeHint().width()
            + 56
        )
        narrow_insp = insp_w < max(340, insp_btn_need)
        self.cache_btn.setVisible((not narrow_insp) and self._current_book_wants_cache)
        self.fav_btn.setVisible(not narrow_insp)
        self.remove_btn.setVisible(not narrow_insp)
        self.inspector_more_btn.setVisible(narrow_insp)

        self._rebuild_shelf_more_menu()
        self._rebuild_inspector_more_menu()

        new_cols = self._effective_grid_columns()
        if new_cols != self._active_grid_cols and self._visible_books:
            self._rebuild_grid_cards(self._visible_books, self._selected_book_id)

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        if event.type() in (QEvent.FontChange, QEvent.StyleChange):
            self._sync_responsive_layout()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._sync_responsive_layout()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._sync_responsive_layout()

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:  # noqa: N802
        paths = self._extract_droppable_paths(event.mimeData())
        if paths:
            self.drop_bar.set_drag_active(True)
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:  # noqa: N802
        paths = self._extract_droppable_paths(event.mimeData())
        if paths:
            self.drop_bar.set_drag_active(True)
            event.acceptProposedAction()
            return
        super().dragMoveEvent(event)

    def dragLeaveEvent(self, event: QDragLeaveEvent) -> None:  # noqa: N802
        self.drop_bar.set_drag_active(False)
        super().dragLeaveEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:  # noqa: N802
        self.drop_bar.set_drag_active(False)
        paths = self._extract_droppable_paths(event.mimeData())
        if paths:
            event.acceptProposedAction()
            self.import_paths(paths)
            return
        super().dropEvent(event)


__all__ = [
    "EbookShelfGridCard",
    "EbookShelfSection",
    "QUICK_EXPORT_SPECS",
    "SHELF_FORMAT_ITEMS",
    "SHELF_SCOPE_ITEMS",
    "SHELF_VIEW_ITEMS",
    "format_relative_read_time",
]
