"""The 漫画 section of the portal (v0.93): shelf, MangaDex search, chapters and the reader.

Opening the section shows a catalogue; one click on a cover opens the reader.  Nothing is requested before the user
enters the section.
"""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
from dataclasses import replace
import json
import os
from pathlib import Path
import re
import time
import weakref

from PySide6.QtCore import QAbstractAnimation, QObject, SIGNAL, QRectF, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QIcon, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (QAbstractItemView, QComboBox, QFileDialog, QFrame, QHBoxLayout, QLabel, QLineEdit,
                               QListView, QListWidget, QListWidgetItem, QMenu, QMessageBox, QPushButton, QSizePolicy,
                               QStackedWidget, QVBoxLayout, QWidget)

from ...core import comic_downloads
from ...core.comic_local import LocalSource
from ...core.comic_mangadex import (
    CATEGORIES as MANGADEX_CATEGORIES,  # noqa: F401
    LANGUAGES,
    MORE_RATINGS,
    RATINGS,
    MangaDexSource,
)
from ...core.comic_models import Chapter, ComicError, ComicItem, PageRef, image_kind, natural_key
from ...core.comic_open_sources import (
    OnlineSourceSpec,
    OpdsPseComicSource,
    build_open_comic_sources,
    online_source_specs,
)
from ...core.comic_store import ComicStore, ShelfEntry
from ...core.comic_webtoon import CATEGORIES, WebtoonSource, fold as webtoon_fold
from ...core.search_history_store import sanitize_search_query, should_record_query
from ..qthreads import FnWorker, disconnect_all, release
from .comic_reader import ComicReader, _ensure_wcag_contrast
from .db_section import DbSectionPage
from .motion import ShimmerSkeleton, motion_enabled
from .search_history_bar import SearchHistoryBar
from .section_kit import ElidedLabel, Pager, PictureQueue, StateLine, error_text
from .theme import studio_theme
from .widgets import EmptyState, PillSegment

KEY = "comic"
_COVER = QSize(128, 182)
_MAX_COVER_ICONS = 256
_SHORT_CHAPTER_PRELOAD_DELAY_MS = 150
_WEBTOON_MAX_GAP_SKIPS = 2
_CHAPTER_MEMORY_MAX_ENTRIES = 64
_MAX_PRELOAD_FAILED = 256
_PREFETCH_NEXT_CHAPTER_WARM_PAGES = 2
_PREFETCH_NEXT_CHAPTER_MAX_BYTES = 8 << 20
_LANGUAGE_CHOICES = (
    ("zh,zh-hk,en", "中文优先，含英文"),
    ("zh,zh-hk", "只看中文"),
    ("zh", "只看简体中文"),
    ("en", "只看英文"),
    ("zh,zh-hk,en:merge", "中英合并补全"),
)
_SHELF_SOURCES = (
    ("all", "全部来源"),
    ("webtoon", "WEBTOON"),
    ("mangadex", "MangaDex"),
    ("mangadex_zh", "MangaDex 中文"),
    ("archive_manga", "Archive 日漫库"),
    ("archive_comics", "Archive 欧美漫"),
    ("peppercarrot", "小辣椒与胡萝卜"),
    ("xkcd", "xkcd 极客条漫"),
    ("wikimedia_comics", "维基公版漫画"),
    ("opds_pse", "OPDS-PSE 漫库"),
    ("local", "本机"),
)
_SHELF_SORTS = (("recent", "最近阅读"), ("added", "加入时间"), ("title", "书名"))
_LANGUAGE_NAMES = {"zh": "简体中文", "zh-hk": "繁体中文", "en": "英文", "ja": "日文", "fr": "法文"}
_OPDS_URL_PREF_KEY = "opds_pse_url"
_DATA = Qt.UserRole
_SEARCH_HISTORY_PREF_KEY = "search_history"
_SEARCH_HISTORY_MAX_ITEMS = 10
_PAGE_CACHE_MAX = 24
_PAGE_CACHE_TTL_S = 300.0
_INTERACTIVE_TIMEOUT_S = 2.6
_CACHE_CONFIRM_THRESHOLD = 50
_KIND_TO_EXT: dict[str, str] = {
    "jpeg": ".jpg",
    "png": ".png",
    "webp": ".webp",
    "gif": ".gif",
    "bmp": ".bmp",
    "avif": ".avif",
}
_PICTURE_EXTS = frozenset({".jpg", ".jpeg", ".jfif", ".png", ".webp", ".gif", ".avif", ".bmp"})
_HASH_SUFFIX_RE = re.compile(r"__[0-9a-fA-F]{6,16}$")


class _ComicGridShimmerSkeleton(ShimmerSkeleton):
    """Animated portrait comic-cover grid skeleton bound strictly to visibility (0% idle CPU on hide)."""

    def __init__(self, parent: QWidget | None = None, *, rows: int = 3) -> None:
        super().__init__(parent, rows=rows, card_height=58)
        self.setObjectName("comicBrowseSkeleton")
        self.setMinimumHeight(180)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

    def is_animating(self) -> bool:
        clock_active = bool(self._clock_binding is not None and self._clock_binding.active)
        anim_running = bool(self._anim.state() == QAbstractAnimation.Running)
        return clock_active or anim_running

    def shutdown(self) -> None:
        binding = getattr(self, "_clock_binding", None)
        if binding is not None:
            try:
                binding.close()
            except Exception:
                pass
            self._clock_binding = None
        try:
            if self._anim.state() == QAbstractAnimation.Running:
                self._anim.stop()
        except RuntimeError:
            pass
        self.hide()

    def paintEvent(self, _event) -> None:  # noqa: N802
        w = self.width()
        h = self.height()
        if w < 120 or h < 80:
            return
        base_cell_w = _COVER.width() + 28
        cell_h = _COVER.height() + 62
        avail = max(base_cell_w, w - 12)
        cols = max(1, avail // base_cell_w)
        cell_w = max(base_cell_w, avail // cols)
        card_w = float(_COVER.width())
        cover_h = float(_COVER.height())
        vis_rows = max(1, min(self._rows, int((h + cell_h - 1) // max(1, cell_h))))

        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        cover_col = studio_theme.color("card2")
        bar_col = studio_theme.color("card2")
        border_col = studio_theme.color("border")
        hi_col = QColor(studio_theme.color("text" if studio_theme.is_dark else "surface"))
        hi_col.setAlpha(24 if studio_theme.is_dark else 118)
        animate_shimmer = motion_enabled(self)

        for r in range(vis_rows):
            top_y = 8.0 + r * cell_h
            if top_y > h:
                break
            for c in range(cols):
                left_x = 6.0 + c * cell_w + max(0.0, (cell_w - card_w) * 0.5)
                cov_r = QRectF(left_x, top_y, card_w, cover_h).adjusted(0.5, 0.5, -0.5, -0.5)
                t1_w = card_w * (0.86 - ((r + c) % 3) * 0.08)
                t2_w = card_w * (0.52 + ((r + c) % 2) * 0.14)
                t1_r = QRectF(left_x + (card_w - t1_w) * 0.5, cov_r.bottom() + 9.0, t1_w, 11.5)
                t2_r = QRectF(left_x + (card_w - t2_w) * 0.5, t1_r.bottom() + 7.0, t2_w, 9.0)

                p.setBrush(cover_col)
                p.setPen(QPen(border_col, 1.0))
                p.drawRoundedRect(cov_r, 8.0, 8.0)

                p.setPen(Qt.NoPen)
                p.setBrush(bar_col)
                p.drawRoundedRect(t1_r, 4.5, 4.5)
                p.drawRoundedRect(t2_r, 4.0, 4.0)

                if animate_shimmer:
                    cx = cov_r.left() + self._phase * cov_r.width()
                    span = max(48.0, cov_r.width() * 0.42)
                    grad = QLinearGradient(cx - span, 0.0, cx + span, 0.0)
                    trans = QColor(hi_col)
                    trans.setAlpha(0)
                    grad.setColorAt(0.0, trans)
                    grad.setColorAt(0.5, hi_col)
                    grad.setColorAt(1.0, trans)
                    p.setBrush(grad)
                    p.drawRoundedRect(cov_r, 8.0, 8.0)
                    p.drawRoundedRect(t1_r, 4.5, 4.5)
                    p.drawRoundedRect(t2_r, 4.0, 4.0)

        p.end()


class _ComicChapterShimmerSkeleton(ShimmerSkeleton):
    """Animated row-list shimmer skeleton for chapter loading (0% idle CPU when hidden)."""

    def __init__(self, parent: QWidget | None = None, *, rows: int = 6, card_height: int = 46) -> None:
        super().__init__(parent, rows=rows, card_height=card_height)
        self.setObjectName("comicChapterSkeleton")
        self.setMinimumHeight(140)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

    def is_animating(self) -> bool:
        clock_active = bool(self._clock_binding is not None and self._clock_binding.active)
        anim_running = bool(self._anim.state() == QAbstractAnimation.Running)
        return clock_active or anim_running

    def shutdown(self) -> None:
        binding = getattr(self, "_clock_binding", None)
        if binding is not None:
            try:
                binding.close()
            except Exception:
                pass
            self._clock_binding = None
        try:
            if self._anim.state() == QAbstractAnimation.Running:
                self._anim.stop()
        except RuntimeError:
            pass
        self.hide()


def _round_pixmap(pm: QPixmap, radius: float = 8.0) -> QPixmap:
    if pm.isNull() or pm.width() <= 0 or pm.height() <= 0:
        return pm
    dpr = max(1.0, float(pm.devicePixelRatio() or 1.0))
    out = QPixmap(pm.size())
    out.fill(Qt.transparent)
    out.setDevicePixelRatio(dpr)
    lw = pm.width() / dpr
    lh = pm.height() / dpr
    p = QPainter(out)
    p.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform, True)
    path = QPainterPath()
    path.addRoundedRect(QRectF(0.0, 0.0, lw, lh), radius, radius)
    p.setClipPath(path)
    p.drawPixmap(0, 0, pm)
    p.end()
    return out


def mount_comic_section(portal) -> "ComicSection":
    return ComicSection(host=getattr(portal, "_studio", None))


class ComicSection(DbSectionPage):
    section_key = KEY
    _cache_event_sig = Signal(str, object)

    def __init__(self, parent: QWidget | None = None, *, host: QWidget | None = None, store: ComicStore | None = None,
                 local=None, online=None, webtoon=None, extra_sources: dict[str, object] | None = None):
        super().__init__(parent)
        self.setObjectName("dbComicSection")
        self._host = host
        self.store = store or ComicStore()
        self.local = local or LocalSource()
        self.online = online or MangaDexSource(self._proxy)
        self.webtoon = webtoon or WebtoonSource(self._proxy)
        self._source_specs: dict[str, OnlineSourceSpec] = {sp.key: sp for sp in online_source_specs()}
        built_open = build_open_comic_sources(
            self._proxy,
            opds_url=self.store.pref(_OPDS_URL_PREF_KEY, ""),
        )
        if extra_sources:
            built_open.update(extra_sources)
        self._extra_sources: dict[str, object] = built_open
        self._active_online_key: str = "webtoon"
        self._browse_gen: int = 0
        self._syncing_source_combo: bool = False
        self._active_menu: QMenu | None = None
        self._ctx_menu: QMenu | None = None
        self._unbind_cache_listener: Callable[[], None] | None = None
        self._cache_listener_mgr = None
        self._pages: dict[str, tuple[str, object]] = {}      # what each source shows: (words, result)
        self._page_cache: OrderedDict[tuple[str, str, str, str, int, str], tuple[float, object]] = OrderedDict()
        self._interactive_timeout_s: float = _INTERACTIVE_TIMEOUT_S
        self._pending_req_ctx: tuple[FnWorker, StateLine] | None = None
        self._request_deadline_timer = QTimer(self)
        self._request_deadline_timer.setSingleShot(True)
        self._request_deadline_timer.timeout.connect(self._on_request_timeout)
        self._after_load: Callable[[], None] | None = None
        self._worker: FnWorker | None = None
        self._again: Callable[[], None] = lambda: None
        self._item: ComicItem | None = None
        self._chapters: list[Chapter] = []
        self._browse_chapter_page = 1
        self._browse_chapter_has_next = False
        self._read_chapters: list[Chapter] = []
        self._read_chapter_page = 1
        self._read_chapter_has_next = False
        self._states: dict[str, comic_downloads.State] = {}
        self._chapter: Chapter | None = None
        self._reading_local = False
        self._query = ""
        self._category_tab = ""
        self._shelf_entries: list[ShelfEntry] = []
        self._shelf_query = ""
        self._syncing_search = False
        self._update_worker: FnWorker | None = None
        self._cover_items: dict[tuple[str, str], list[QListWidgetItem]] = {}
        self._cover_icons: dict[tuple[str, str, int], QIcon] = {}
        self._preloaded_chapter: tuple[str, str, list[PageRef]] | None = None
        self._preloaded_pages_bytes: dict[tuple[str, str, int], bytes] = {}
        self._preloaded_offline = False
        self._preload_inflight: tuple[str, str] | None = None
        self._preload_worker: FnWorker | None = None
        self._preload_failed: OrderedDict[tuple[str, str], None] = OrderedDict()
        self._reader: ComicReader | None = None
        self._opening_chapter = False
        self._preload_defer_timer = QTimer(self)
        self._preload_defer_timer.setSingleShot(True)
        self._preload_defer_timer.setInterval(_SHORT_CHAPTER_PRELOAD_DELAY_MS)
        self._preload_defer_timer.timeout.connect(self._on_deferred_preload_timeout)

        self.covers = PictureQueue(self._fetch_cover, limit=4, budget=48 << 20, size=(_COVER.width() * 2, _COVER.height() * 2),
                                   parent=self)
        self.covers.ready.connect(self._cover_ready)
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        self.stack = QStackedWidget(self)
        root.addWidget(self.stack)
        self._build_browse()
        self._build_detail()
        self._cache_event_sig.connect(self._on_cache_event, Qt.QueuedConnection)
        self._bind_cache_listener_safe()
        self._unbind_theme: Callable[[], None] | None = None
        self._bind_theme()
        self._apply_theme_styles()
        self._apply_filters()
        self._sync_bar()

    @property
    def reader(self) -> ComicReader:
        if self._reader is None:
            reader = ComicReader(self)
            reader.back_requested.connect(self._close_reader)
            reader.state.retry.connect(lambda: self._again())
            reader.chapter_requested.connect(self._step_chapter)
            reader.progress.connect(self._save_progress)
            reader.page_changed.connect(self._on_reader_page_changed)
            reader.bottom_prefetch_requested.connect(self._on_reader_bottom_prefetch)
            reader.spread_offset_changed.connect(self._on_spread_offset_changed)
            reader.fullscreen_requested.connect(self.window_fullscreen_requested)
            reader.cache_chapter_requested.connect(self._cache_current_chapter)
            if hasattr(self, "stack"):
                self.stack.addWidget(reader)
            self._reader = reader
        return self._reader

    @reader.setter
    def reader(self, value: ComicReader | None) -> None:
        old = self._reader
        if old is value:
            return
        if old is not None and hasattr(self, "stack") and isinstance(old, QWidget):
            if self.stack.indexOf(old) >= 0:
                self.stack.removeWidget(old)
        self._reader = value
        if value is not None and hasattr(self, "stack") and isinstance(value, QWidget):
            if self.stack.indexOf(value) < 0:
                self.stack.addWidget(value)

    def _mark_preload_failed(self, key: tuple[str, str]) -> None:
        self._preload_failed[key] = None
        self._preload_failed.move_to_end(key)
        while len(self._preload_failed) > _MAX_PRELOAD_FAILED:
            self._preload_failed.popitem(last=False)

    def flush(self) -> None:
        if self._reader is not None:
            self._reader.flush()

    def on_section_shutdown(self) -> None:
        self.shutdown()

    def _bind_theme(self) -> None:
        ref = weakref.ref(self)
        bound = [True]

        def _unbind(*_args) -> None:
            if not bound[0]:
                return
            bound[0] = False
            try:
                studio_theme.theme_changed.disconnect(_on_theme)
            except (RuntimeError, TypeError):
                pass

        def _on_theme(_name: str = "") -> None:
            w = ref()
            if w is None or w._db_section_shut:
                _unbind()
                return
            try:
                _ = w.objectName()
                w._apply_theme_styles()
            except RuntimeError:
                _unbind()

        self._unbind_theme = _unbind
        studio_theme.theme_changed.connect(_on_theme)
        try:
            self.destroyed.connect(_unbind)
        except (AttributeError, RuntimeError, TypeError):
            pass

    def apply_theme(self) -> None:
        if self._db_section_shut:
            return
        self._apply_theme_styles()

    def _apply_theme_styles(self) -> None:
        bg_c = studio_theme.color("bg")
        surface_c = studio_theme.color("surface")
        card_c = studio_theme.color("card")
        input_c = studio_theme.color("input")
        accent_c = studio_theme.color("accent")
        accent_hover_c = studio_theme.color("accent_hover")
        div = studio_theme.token("divider")
        border_strong = studio_theme.token("border_strong")

        bg_text = _ensure_wcag_contrast(studio_theme.color("text"), bg_c, 4.5).name()
        bg_muted = _ensure_wcag_contrast(studio_theme.color("muted"), bg_c, 4.5).name()
        card_text = _ensure_wcag_contrast(studio_theme.color("text"), card_c, 4.5).name()
        card_muted = _ensure_wcag_contrast(studio_theme.color("muted"), card_c, 4.5).name()
        input_fg = _ensure_wcag_contrast(studio_theme.color("text"), input_c, 4.5).name()
        surface_fg = _ensure_wcag_contrast(studio_theme.color("text"), surface_c, 4.5).name()
        accent_fg = _ensure_wcag_contrast(studio_theme.color("accent_fg"), accent_c, 4.5).name()
        accent_hover_fg = _ensure_wcag_contrast(studio_theme.color("accent_fg"), accent_hover_c, 4.5).name()

        self._search_ico.setPixmap(studio_theme.pixmap("search", "subtle", 14))
        self.grid.setStyleSheet(
            f"QListWidget#comicPosterGrid {{ background: transparent; border: none; color: {bg_text}; }}"
            f"QListWidget#comicPosterGrid::item {{ color: {bg_text}; }}"
        )
        self.list.setStyleSheet(
            f"QListWidget#comicChapterList {{ background: transparent; border: none; color: {bg_text}; }}"
            f"QListWidget#comicChapterList::item {{ border-bottom: 1px solid {div}; padding: 8px 10px; color: {bg_text}; }}"
        )
        self.credit.setStyleSheet(f"QLabel {{ color: {bg_muted}; background: transparent; }}")
        self.about.setStyleSheet(f"QLabel {{ color: {bg_text}; background: transparent; }}")
        self.source_combo.setStyleSheet(
            f"QComboBox#comicOnlineSourceCombo {{ background: {input_c.name()}; color: {input_fg}; "
            f"border: 1px solid {border_strong}; border-radius: 7px; padding: 0px 10px; }}"
        )
        self.opds_bar.setStyleSheet(
            f"QFrame#comicOpdsBar {{ background: {card_c.name()}; border: 1px solid {border_strong}; border-radius: 8px; }}"
            f"QFrame#comicOpdsBar QLabel {{ color: {card_muted}; background: transparent; }}"
            f"QFrame#comicOpdsBar QLineEdit {{ background: {input_c.name()}; color: {input_fg}; "
            f"border: 1px solid {border_strong}; border-radius: 6px; padding: 0px 8px; }}"
            f"QFrame#comicOpdsBar QPushButton#comicOpdsConnectBtn {{ background: {accent_c.name()}; color: {accent_fg}; "
            f"border: none; border-radius: 6px; padding: 0px 12px; }}"
            f"QFrame#comicOpdsBar QPushButton#comicOpdsConnectBtn:hover {{ background: {accent_hover_c.name()}; color: {accent_hover_fg}; }}"
            f"QFrame#comicOpdsBar QLabel#comicOpdsHint {{ color: {card_text}; }}"
        )
        _ = surface_fg
        self.cache_local_button.setIcon(studio_theme.icon("download", "muted", 14, color_override=bg_muted))
        self.cache_dir_button.setIcon(studio_theme.icon("folder", "muted", 14, color_override=bg_muted))
        self.cache_queue_button.setIcon(studio_theme.icon("layers", "muted", 14, color_override=bg_muted))
        self.browse_skeleton.update()
        self.chapter_skeleton.update()

    # ------------------------------------------------------------ building
    def _button(self, text: str, slot, *, primary: bool = False, name: str = "", parent: QWidget | None = None) -> QPushButton:
        b = QPushButton(text, parent or self)
        b.setProperty("tier", "primary" if primary else "ghost")
        b.setAutoDefault(False)
        b.setCursor(Qt.PointingHandCursor)
        b.setMinimumHeight(30)
        b.setAccessibleName(name or text)
        b.clicked.connect(lambda: slot())
        return b

    def _build_browse(self) -> None:
        page = QWidget(self)
        lay = QVBoxLayout(page)
        lay.setContentsMargins(12, 10, 12, 8)
        row = QHBoxLayout()
        row.setSpacing(8)
        self._browse_top_row = row
        self.where = PillSegment(
            [("webtoon", "WEBTOON"), ("online", "MangaDex"), ("hub", "更多漫源"), ("shelf", "书架")],
            page,
        )
        self.where.setFixedHeight(32)
        self.where.setStyleSheet("QFrame#studioSegmentBox QPushButton { padding: 0px 11px; }")
        for seg_btn in self.where._buttons.values():
            seg_btn.setMinimumHeight(24)
            seg_btn.setFixedHeight(26)
        self.where.changed.connect(self._show_where)
        row.addWidget(self.where, 0, Qt.AlignVCenter)

        self.source_combo = QComboBox(page)
        self.source_combo.setObjectName("comicOnlineSourceCombo")
        for spec in online_source_specs():
            self.source_combo.addItem(spec.title, spec.key)
        self.source_combo.setAccessibleName("在线漫画源")
        self.source_combo.setToolTip("切换在线漫画源")
        self.source_combo.setFixedHeight(32)
        self.source_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.source_combo.setMinimumContentsLength(10)
        self.source_combo.setMinimumWidth(148)
        self.source_combo.setMaximumWidth(196)
        self.source_combo.activated.connect(lambda _i: self._on_source_combo_activated())
        row.addWidget(self.source_combo, 0, Qt.AlignVCenter)
        row.addStretch(1)
        self.add_folder = self._button("添加文件夹", self._pick_folder)
        self.add_book = self._button("打开 CBZ / ZIP", self._pick_books)
        self.check_updates_button = self._button("检查更新", self._check_shelf_updates, name="检查书架更新")
        for b in (self.add_folder, self.add_book, self.check_updates_button):
            b.setFixedHeight(32)
            row.addWidget(b, 0, Qt.AlignVCenter)

        # Unified 32px search bar integrating QLineEdit + primary search button
        self._search_box = QFrame(page)
        self._search_box.setObjectName("cinemaSearchBox")
        self._search_box.setFixedHeight(32)
        self._search_box.setMinimumWidth(160)
        self._search_box.setMaximumWidth(380)
        s_lay = QHBoxLayout(self._search_box)
        s_lay.setContentsMargins(8, 1, 2, 1)
        s_lay.setSpacing(4)
        self._search_ico = QLabel(self._search_box)
        self._search_ico.setFixedSize(14, 14)
        self._search_ico.setAlignment(Qt.AlignCenter)
        s_lay.addWidget(self._search_ico, 0, Qt.AlignVCenter)
        self.search = QLineEdit(self._search_box)
        self.search.setPlaceholderText("搜索作品名")
        self.search.setAccessibleName("搜索作品名")
        self.search.setMaxLength(120)
        self.search.setMinimumWidth(100)
        self.search.setFixedHeight(28)
        self.search.setStyleSheet("QLineEdit { background: transparent; border: none; padding: 0 4px 0 2px; }")
        self.search.returnPressed.connect(lambda: self._search(1))
        self.search.textChanged.connect(self._on_search_text_changed)
        s_lay.addWidget(self.search, 1)
        self.search_button = self._button("搜索", lambda: self._search(1), primary=True, parent=self._search_box)
        self.search_button.setFixedSize(56, 26)
        self.search_button.setStyleSheet("QPushButton { padding: 0px 10px; border-radius: 7px; }")
        s_lay.addWidget(self.search_button, 0, Qt.AlignVCenter)
        row.addWidget(self._search_box, 1, Qt.AlignVCenter)

        self.shelf_source = QComboBox(page)
        for key, text in _SHELF_SOURCES:
            self.shelf_source.addItem(text, key)
        self.shelf_source.setAccessibleName("书架来源筛选")
        self.shelf_source.setFixedHeight(32)
        self.shelf_source.setStyleSheet("QComboBox { padding-top: 0px; padding-bottom: 0px; }")
        self.shelf_source.activated.connect(lambda _i: self._apply_shelf_view())
        row.addWidget(self.shelf_source, 0, Qt.AlignVCenter)

        self.shelf_sort = QComboBox(page)
        for key, text in _SHELF_SORTS:
            self.shelf_sort.addItem(text, key)
        self.shelf_sort.setAccessibleName("书架排序")
        self.shelf_sort.setFixedHeight(32)
        self.shelf_sort.setStyleSheet("QComboBox { padding-top: 0px; padding-bottom: 0px; }")
        self.shelf_sort.setCurrentIndex(max(0, self.shelf_sort.findData(self.store.pref("shelf_sort", "recent"))))
        self.shelf_sort.activated.connect(lambda _i: self._shelf_sort_changed())
        row.addWidget(self.shelf_sort, 0, Qt.AlignVCenter)

        self.category = QComboBox(page)
        for key, text in CATEGORIES:
            self.category.addItem(text, key)
        self._category_tab = "webtoon"
        self.category.setAccessibleName("分类")
        self.category.setFixedHeight(32)
        self.category.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.category.setMinimumContentsLength(7)
        self.category.setStyleSheet("QComboBox { padding-top: 0px; padding-bottom: 0px; }")
        self.category.activated.connect(lambda _i: self._category_changed())
        row.addWidget(self.category, 0, Qt.AlignVCenter)
        self.language = QComboBox(page)
        for key, text in _LANGUAGE_CHOICES:
            self.language.addItem(text, key)
        self.language.setAccessibleName("章节语言")
        self.rating = QComboBox(page)
        for key, text in (("normal", "全年龄与轻度"), ("more", "包含成人内容")):
            self.rating.addItem(text, key)
        self.rating.setAccessibleName("内容分级")
        for combo, pref in ((self.language, "language"), (self.rating, "rating")):
            combo.setFixedHeight(32)
            combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
            combo.setMinimumContentsLength(9 if combo is self.language else 8)
            combo.setStyleSheet("QComboBox { padding-top: 0px; padding-bottom: 0px; }")
            combo.setCurrentIndex(max(0, combo.findData(self.store.pref(pref))))
            combo.activated.connect(lambda _i, c=combo, k=pref: self._filter_changed(k, c.currentData()))
            row.addWidget(combo, 0, Qt.AlignVCenter)
        lay.addLayout(row)

        self.opds_bar = QFrame(page)
        self.opds_bar.setObjectName("comicOpdsBar")
        self.opds_bar.setFixedHeight(38)
        opds_lay = QHBoxLayout(self.opds_bar)
        opds_lay.setContentsMargins(10, 4, 8, 4)
        opds_lay.setSpacing(8)
        self.opds_label = QLabel("OPDS 漫库地址", self.opds_bar)
        self.opds_label.setObjectName("comicOpdsLabel")
        opds_lay.addWidget(self.opds_label, 0, Qt.AlignVCenter)
        self.opds_url_edit = QLineEdit(self.opds_bar)
        self.opds_url_edit.setObjectName("comicOpdsUrlEdit")
        self.opds_url_edit.setAccessibleName("OPDS 目录地址")
        self.opds_url_edit.setPlaceholderText("输入公开 OPDS 1.2 / Komga / Kavita 目录地址（http 或 https）")
        self.opds_url_edit.setMaxLength(1024)
        self.opds_url_edit.setFixedHeight(28)
        self.opds_url_edit.setText(self.store.pref(_OPDS_URL_PREF_KEY, ""))
        self.opds_url_edit.returnPressed.connect(self._apply_opds_url)
        opds_lay.addWidget(self.opds_url_edit, 1, Qt.AlignVCenter)
        self.opds_connect_btn = self._button(
            "连接漫库",
            self._apply_opds_url,
            primary=True,
            name="连接 OPDS 漫库",
            parent=self.opds_bar,
        )
        self.opds_connect_btn.setObjectName("comicOpdsConnectBtn")
        self.opds_connect_btn.setFixedHeight(28)
        self.opds_connect_btn.setToolTip("连接远程 OPDS 目录")
        opds_lay.addWidget(self.opds_connect_btn, 0, Qt.AlignVCenter)
        self.opds_bar.hide()
        lay.addWidget(self.opds_bar)

        self.search_history_bar = SearchHistoryBar(page, max_visible=8, compact=True)
        self.search_history_bar.bind_callbacks(
            load_fn=self._load_search_history,
            on_select=self._on_search_history_selected,
            remove_fn=self._remove_search_history,
            clear_fn=self._clear_search_history,
        )
        lay.addWidget(self.search_history_bar)
        self.state = StateLine(page)
        self.state.retry.connect(lambda: self._again())
        lay.addWidget(self.state)
        self.body = QStackedWidget(page)
        self.empty = EmptyState("", "", icon_name="book", parent=self.body)
        self.body.addWidget(self.empty)
        self.grid = QListWidget(self.body)
        self.grid.setObjectName("comicPosterGrid")
        self.grid.setFrameShape(QFrame.NoFrame)
        self.grid.setProperty("chromeless", True)
        self.grid.setViewMode(QListView.IconMode)
        self.grid.setResizeMode(QListView.Adjust)
        self.grid.setMovement(QListView.Static)
        self.grid.setUniformItemSizes(True)
        self.grid.setIconSize(_COVER)
        self.grid.setGridSize(QSize(_COVER.width() + 28, _COVER.height() + 62))
        self.grid.setWordWrap(True)
        self.grid.setTextElideMode(Qt.ElideRight)
        self.grid.setAccessibleName("漫画列表")
        self.grid.itemClicked.connect(lambda i: self._read_now(i.data(_DATA)))
        self.grid.itemActivated.connect(lambda i: self._read_now(i.data(_DATA)))
        self.grid.setContextMenuPolicy(Qt.CustomContextMenu)
        self.grid.customContextMenuRequested.connect(self._grid_menu)
        self.grid.verticalScrollBar().valueChanged.connect(self._want_covers)
        self.body.addWidget(self.grid)
        self.browse_skeleton = _ComicGridShimmerSkeleton(self.body, rows=3)
        self.body.addWidget(self.browse_skeleton)
        lay.addWidget(self.body, 1)
        self.pager = Pager(page)
        self.pager.changed.connect(self._search)
        lay.addWidget(self.pager)
        self.credit = QLabel("", page)
        self.credit.setProperty("role", "muted")
        lay.addWidget(self.credit)
        self.stack.addWidget(page)

    def _build_detail(self) -> None:
        page = QWidget(self)
        lay = QVBoxLayout(page)
        lay.setContentsMargins(12, 10, 12, 8)
        top = QHBoxLayout()
        top.addWidget(self._button("返回", self._back_to_browse, name="返回漫画列表"))
        self.name = ElidedLabel(page)
        self.name.setProperty("role", "section")
        top.addWidget(self.name, 1)
        self.shelf_button = self._button("加入书架", self._toggle_shelf)
        self.site_button = self._button("在原站打开", self._open_site)
        top.addWidget(self.shelf_button)
        top.addWidget(self.site_button)
        lay.addLayout(top)
        self.detail_state = StateLine(page)
        self.detail_state.retry.connect(lambda: self._again())
        lay.addWidget(self.detail_state)
        head = QHBoxLayout()
        self.cover = QLabel(page)
        self.cover.setFixedSize(_COVER)
        self.cover.setAlignment(Qt.AlignCenter)
        head.addWidget(self.cover, 0, Qt.AlignTop)
        self.about = QLabel("", page)
        self.about.setTextFormat(Qt.PlainText)
        self.about.setWordWrap(True)
        self.about.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        self.about.setMaximumHeight(_COVER.height())
        head.addWidget(self.about, 1)
        lay.addLayout(head)
        row = QHBoxLayout()
        self.read_button = self._button("开始阅读", self._read_or_continue, primary=True)
        self.cache_local_button = self._button("缓存到本地", self._cache_selected_or_default)
        self.cache_local_button.setObjectName("comicCacheLocalBtn")
        self.cache_local_button.setToolTip("缓存选中章节到本地")
        self.cache_dir_button = self._button("缓存目录", self._pick_cache_directory)
        self.cache_dir_button.setObjectName("comicCacheDirBtn")
        self.cache_dir_button.setToolTip("选择本地缓存目录")
        self.cache_queue_button = self._button("缓存队列", self._open_cache_dialog)
        self.cache_queue_button.setObjectName("comicCacheQueueBtn")
        self.cache_queue_button.setToolTip("打开本地缓存管理")
        self.download_button = self._button("下载选中章节", self._download_selected)
        self.select_button = self._button("全选本页", lambda: self.list.selectAll())
        row.addWidget(self.read_button)
        row.addWidget(self.cache_local_button)
        row.addWidget(self.cache_dir_button)
        row.addWidget(self.cache_queue_button)
        row.addWidget(self.download_button)
        row.addWidget(self.select_button)
        row.addStretch(1)
        row.addWidget(self._button("刷新下载状态", self._refresh_states))
        self.refresh_button = row.itemAt(row.count() - 1).widget()
        lay.addLayout(row)
        self.chapter_body = QStackedWidget(page)
        self.chapter_body.setObjectName("comicChapterBody")
        self.list = QListWidget(self.chapter_body)
        self.list.setObjectName("comicChapterList")
        self.list.setFrameShape(QFrame.NoFrame)
        self.list.setProperty("chromeless", True)
        self.list.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.list.setAccessibleName("章节列表")
        self.list.itemActivated.connect(lambda i: self._open_chapter_from_list(i.data(_DATA)))
        self.list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.list.customContextMenuRequested.connect(self._chapter_menu)
        self.chapter_body.addWidget(self.list)
        self.chapter_skeleton = _ComicChapterShimmerSkeleton(self.chapter_body, rows=6, card_height=46)
        self.chapter_body.addWidget(self.chapter_skeleton)
        self.chapter_body.setCurrentWidget(self.list)
        lay.addWidget(self.chapter_body, 1)
        self.chapter_pager = Pager(page)
        self.chapter_pager.changed.connect(self._load_chapters)
        lay.addWidget(self.chapter_pager)
        self.stack.addWidget(page)

    # ------------------------------------------------------------ section protocol
    def _hide_popups(self) -> None:
        for attr in ("_active_menu", "_ctx_menu"):
            menu = getattr(self, attr, None)
            setattr(self, attr, None)
            if menu is not None:
                try:
                    menu.hide()
                    menu.close()
                    menu.deleteLater()
                except RuntimeError:
                    pass
        if self._reader is not None:
            self._reader._hide_jump_popup()

    def on_enter(self, params: dict | None = None) -> None:
        self._bind_cache_listener_safe()
        if params and isinstance(params.get("source"), str):
            req_src = str(params["source"]).strip()
            if req_src in self._source_specs:
                self.select_online_source(req_src)
                self.grid.setFocus()
                return
        if self.stack.currentIndex() == 0:
            last = self.store.pref("where", "webtoon")
            if last not in ("webtoon", "online", "hub", "shelf"):
                if last in self._extra_sources:
                    self.store.set_pref("hub_source", last)
                    last = "hub"
                else:
                    last = "webtoon"
            if last != self.where.current:
                self.where.set_current(last, emit=False)
            self._show_where(self.where.current)
        (self._reader if (self._reader is not None and self.stack.currentWidget() is self._reader) else self.grid).setFocus()

    def on_leave(self) -> None:
        self._hide_popups()
        self._clear_preload()
        if self._reader is not None:
            self._reader.flush()
            self._reader.canvas._resized.stop()
            self._reader.set_fullscreen(False)

    def handle_escape(self) -> bool:
        if self._reader is not None and self.stack.currentWidget() is self._reader:
            if not self._reader.handle_escape():
                self._close_reader()
            return True
        if self.stack.currentIndex() == 1:
            self._back_to_browse()
            return True
        return False

    def shutdown(self) -> None:
        if self._db_section_shut:
            return
        self._db_section_shut = True
        self._hide_popups()
        self._unbind_cache_events()
        disconnect_all(self._cache_event_sig)
        if self._unbind_theme is not None:
            self._unbind_theme()
            self._unbind_theme = None
        self._cancel()
        self._cancel_update_check()
        self._clear_preload()
        self._clear_page_cache()
        self._pages.clear()
        self._cover_items.clear()
        self._cover_icons.clear()
        self.browse_skeleton.shutdown()
        self.chapter_skeleton.shutdown()
        if self._reader is not None:
            self._reader.shutdown()
        self.covers.close()
        for source in (self.online, self.webtoon, *self._extra_sources.values()):
            close = getattr(source, "close", None)
            if callable(close):
                close()

    # ------------------------------------------------------------ helpers
    @property
    def _chapter_page(self) -> int:
        if hasattr(self, "stack") and self._reader is not None and self.stack.currentWidget() is self._reader:
            return self._read_chapter_page
        return self._browse_chapter_page

    @_chapter_page.setter
    def _chapter_page(self, value: int) -> None:
        self._browse_chapter_page = max(1, int(value or 1))

    @property
    def _chapter_has_next(self) -> bool:
        if hasattr(self, "stack") and self._reader is not None and self.stack.currentWidget() is self._reader:
            return self._read_chapter_has_next
        return self._browse_chapter_has_next

    @_chapter_has_next.setter
    def _chapter_has_next(self, value: bool) -> None:
        self._browse_chapter_has_next = bool(value)

    def _set_read_context(self, chapters: list[Chapter], page: int, has_next: bool) -> None:
        self._read_chapters = list(chapters)
        self._read_chapter_page = max(1, int(page or 1))
        self._read_chapter_has_next = bool(has_next)
        if self._item is not None and self._item.source != "local":
            self.store.set_pref(
                f"read_chapter_page:{self._item.source}:{self._item.id}",
                str(self._read_chapter_page),
            )

    def _active_read_chapters(self) -> list[Chapter]:
        return self._read_chapters if self._read_chapters else self._chapters

    def _open_chapter_from_list(self, chapter: Chapter | None) -> None:
        if chapter is None:
            return
        self._set_read_context(self._chapters, self._browse_chapter_page, self._browse_chapter_has_next)
        self._open_chapter(chapter)

    def _settings(self):
        return getattr(getattr(self._host, "host", None), "s", None) or getattr(self._host, "s", None)

    def _proxy(self) -> str | None:
        fn = getattr(self._settings(), "proxy_for", None)
        return fn("sites") if callable(fn) else None

    def online_source_keys(self) -> tuple[str, ...]:
        """Return ordered keys for all 9 registered online comic sources."""
        return tuple(self._source_specs.keys())

    @property
    def active_online_source_key(self) -> str:
        return self._resolve_online_key(self.where.current)

    def _resolve_online_key(self, tab: str) -> str:
        if tab == "webtoon":
            return "webtoon"
        if tab == "online":
            return "mangadex"
        if tab == "hub":
            saved = self.store.pref("hub_source", "mangadex_zh")
            return saved if saved in self._extra_sources else "mangadex_zh"
        return self._active_online_key

    def _source(self, key: str):
        if key == "local":
            return self.local
        if key == "webtoon":
            return self.webtoon
        if key in ("mangadex", "online"):
            return self.online
        return self._extra_sources.get(key, self.online)

    def _tab_source(self):
        return self._source(self.active_online_source_key)

    def select_online_source(self, source_key: str) -> None:
        """Switch directly to any of the 9 online comic sources with full state isolation."""
        key = str(source_key or "").strip()
        if key == "online":
            key = "mangadex"
        if key not in self._source_specs:
            raise ValueError(f"Unknown online comic source: {source_key!r}")
        if key == "webtoon":
            self._active_online_key = "webtoon"
            if self.where.current != "webtoon":
                self.where.set_current("webtoon", emit=False)
            self._show_where("webtoon")
        elif key == "mangadex":
            self._active_online_key = "mangadex"
            if self.where.current != "online":
                self.where.set_current("online", emit=False)
            self._show_where("online")
        else:
            self.store.set_pref("hub_source", key)
            self._active_online_key = key
            if self.where.current != "hub":
                self.where.set_current("hub", emit=False)
            self._show_where("hub")

    def _on_source_combo_activated(self) -> None:
        if self._syncing_source_combo:
            return
        chosen = str(self.source_combo.currentData() or "")
        if chosen in self._source_specs:
            self.select_online_source(chosen)

    def set_opds_url(self, url: str, *, reload: bool = True) -> bool:
        """Configure and SSRF-validate the OPDS-PSE catalog URL."""
        cleaned = str(url or "").strip()
        opds_src = self._extra_sources.get("opds_pse")
        if not isinstance(opds_src, OpdsPseComicSource):
            return False
        try:
            checked = opds_src.set_feed_url(cleaned)
        except ComicError as exc:
            self._cancel()
            self._pages.pop("opds_pse", None)
            self._evict_source_page_cache("opds_pse")
            if self.active_online_source_key == "opds_pse" and self.where.current != "shelf":
                self.grid.clear()
                self._cover_items.clear()
                self.pager.set(1, False)
                self._set_empty("地址未通过安全检查", str(exc))
                self.state.set(str(exc), retry=False)
            return False
        self.store.set_pref(_OPDS_URL_PREF_KEY, checked)
        self.opds_url_edit.setText(checked)
        self._pages.pop("opds_pse", None)
        self._evict_source_page_cache("opds_pse")
        if reload and self.active_online_source_key == "opds_pse" and self.where.current != "shelf":
            self._search(1)
        return True

    def _apply_opds_url(self) -> None:
        self.set_opds_url(self.opds_url_edit.text(), reload=True)

    def _evict_source_page_cache(self, src_key: str) -> None:
        aliases = {src_key, "online"} if src_key == "mangadex" else {src_key}
        for k in list(self._page_cache.keys()):
            if k and k[0] in aliases:
                self._page_cache.pop(k, None)

    def set_interactive_timeout_s(self, timeout_s: float) -> None:
        """Configure interactive catalog/search/chapter timeout budget in seconds."""
        self._interactive_timeout_s = max(0.05, float(timeout_s))

    def _page_cache_key(self, tab: str, page: int, query: str) -> tuple[str, str, str, str, int, str]:
        t = str(tab or "")
        q = str(query or "").strip()
        p = max(1, int(page or 1))
        if t == "webtoon":
            return ("webtoon", str(getattr(self.webtoon, "category", "today") or "today"), "", "", p, q)
        if t in ("online", "mangadex"):
            return (
                "online",
                str(getattr(self.online, "category", "latest") or "latest"),
                str(self.language.currentData() or ""),
                str(self.rating.currentData() or ""),
                p,
                q,
            )
        src = self._source(t)
        cat = str(getattr(src, "category", "") or "")
        extra = ""
        if t == "mangadex_zh":
            extra = str(self.rating.currentData() or "")
        elif t == "opds_pse":
            extra = str(getattr(src, "feed_url", "") or "")
        return (t, cat, extra, "", p, q)

    def _get_cached_page(self, key: tuple[str, str, str, str, int, str]):
        if self._db_section_shut:
            return None
        entry = self._page_cache.get(key)
        if entry is None:
            return None
        ts, page_obj = entry
        if (time.monotonic() - ts) > _PAGE_CACHE_TTL_S:
            self._page_cache.pop(key, None)
            return None
        self._page_cache.move_to_end(key)
        return page_obj

    def _put_cached_page(self, key: tuple[str, str, str, str, int, str], page_obj) -> None:
        if self._db_section_shut or not getattr(page_obj, "items", None):
            return
        self._page_cache[key] = (time.monotonic(), page_obj)
        self._page_cache.move_to_end(key)
        while len(self._page_cache) > _PAGE_CACHE_MAX:
            self._page_cache.popitem(last=False)

    def _clear_page_cache(self) -> None:
        self._page_cache.clear()

    def _cancel(self) -> None:
        self._request_deadline_timer.stop()
        self._pending_req_ctx = None
        w, self._worker = self._worker, None
        if w is not None:
            w.cancel()
            disconnect_all(w.done)
            release(w)

    def _on_request_timeout(self) -> None:
        ctx = self._pending_req_ctx
        self._pending_req_ctx = None
        if self._db_section_shut or ctx is None:
            return
        wk, line = ctx
        if self._worker is not wk:
            return
        self._cancel()
        if line is self.detail_state:
            self.chapter_body.setCurrentWidget(self.list)
        if line is self.state and self.body.currentWidget() in (self.empty, self.browse_skeleton):
            self._set_empty("请求超时", "连接超时，请检查网络或代理后点击上方重试")
        line.set("加载超时，可重试", retry=True)

    def _cancel_update_check(self) -> None:
        w, self._update_worker = self._update_worker, None
        if w is not None:
            w.cancel()
            disconnect_all(w.done)
            release(w)
        if hasattr(self, "check_updates_button"):
            self.check_updates_button.setEnabled(True)

    def _run(self, fn, done, line: StateLine, text: str, again, *, timeout_s: float | None = None) -> None:
        """One foreground request at a time; a newer one replaces it."""
        self._cancel()
        self._again = again
        if line is self.state and self.body.currentWidget() is self.empty:
            line.set("")
        else:
            line.set(text)
        eff_timeout = None if timeout_s is None else max(0.05, float(timeout_s))
        if eff_timeout is not None:
            deadline = time.monotonic() + eff_timeout

            def _bounded_fn(stop, _fn=fn, _dl=deadline):
                timed_out = [False]

                def _eff_stop() -> bool:
                    if stop():
                        return True
                    if time.monotonic() >= _dl:
                        timed_out[0] = True
                        return True
                    return False

                try:
                    res = _fn(_eff_stop)
                except ComicError as exc:
                    if timed_out[0] and exc.kind == "cancelled":
                        raise ComicError("加载超时，可重试", "network") from None
                    raise
                if timed_out[0]:
                    raise ComicError("加载超时，可重试", "network")
                return res

            worker = FnWorker(_bounded_fn, abandon=True)
        else:
            worker = FnWorker(fn, abandon=True)
        self._worker = worker
        self._pending_req_ctx = (worker, line)

        def finished(result, error, wk=worker):
            if self._worker is not wk or self._db_section_shut:
                return
            self._request_deadline_timer.stop()
            self._pending_req_ctx = None
            self._worker = None
            release(wk)
            if line is self.detail_state:
                self.chapter_body.setCurrentWidget(self.list)
            if error is not None:
                line.set(error_text(error, "打开失败，可重试"), retry=True)
                if line is self.state and self.body.currentWidget() in (self.empty, self.browse_skeleton):
                    self._set_empty("暂时无法加载", "请检查网络或代理后点击上方重试")
            else:
                line.set("")
                done(result)

        QObject.connect(worker, SIGNAL("done(PyObject,PyObject)"), self, finished, Qt.QueuedConnection)
        if eff_timeout is not None:
            self._request_deadline_timer.start(max(50, int(round(eff_timeout * 1000.0))))
        worker.start()

    # ------------------------------------------------------------ browse
    def _show_where(self, key: str) -> None:
        self._hide_popups()
        self._browse_gen += 1
        self._cancel()
        self.state.set("")
        self.store.set_pref("where", key)
        if key != "shelf":
            self._active_online_key = self._resolve_online_key(key)
            self.store.set_pref("online_source", self._active_online_key)
        (self._show_shelf if key == "shelf" else self._show_online)()

    def _populate_categories(self, src_key: str) -> None:
        spec = self._source_specs.get(src_key)
        if spec is None:
            return
        want = spec.categories
        if self._category_tab != src_key:
            self.category.blockSignals(True)
            try:
                self.category.clear()
                for key, text in want:
                    self.category.addItem(text, key)
                self._category_tab = src_key
            finally:
                self.category.blockSignals(False)
        src = self._source(src_key)
        default_cat = want[0][0] if want else ""
        current_cat = getattr(src, "category", default_cat) or default_cat
        idx = self.category.findData(current_cat)
        self.category.setCurrentIndex(max(0, idx))

    def _sync_bar(self) -> None:
        tab = self.where.current
        shelf = tab == "shelf"
        src_key = self._active_online_key if not shelf else ""
        for w in (self.add_folder, self.add_book, self.check_updates_button, self.shelf_source, self.shelf_sort):
            w.setVisible(shelf)
        self.source_combo.setVisible(not shelf)
        if not shelf:
            self._syncing_source_combo = True
            try:
                idx = self.source_combo.findData(src_key)
                if idx >= 0:
                    self.source_combo.setCurrentIndex(idx)
            finally:
                self._syncing_source_combo = False
        for w in (self._search_box, self.search, self.search_button):
            w.setVisible(True)
        self.search.setPlaceholderText("筛选书架作品（简/繁）" if shelf else "搜索作品名")
        self.opds_bar.setVisible(not shelf and src_key == "opds_pse")
        self.credit.setVisible(not shelf)
        if not shelf:
            self._populate_categories(src_key)
        self.category.setVisible(not shelf and self.category.count() > 0)
        self.language.setVisible(not shelf and src_key == "mangadex")
        self.rating.setVisible(not shelf and src_key in ("mangadex", "mangadex_zh"))
        if not shelf:
            spec = self._source_specs.get(src_key)
            self.credit.setText(spec.credit if spec is not None else "")
        browse_page = self.stack.widget(0)
        if hasattr(self, "_browse_top_row"):
            self._browse_top_row.invalidate()
        if browse_page is not None and browse_page.layout() is not None:
            browse_page.layout().invalidate()
        if self.stack.layout() is not None:
            self.stack.layout().invalidate()
        if self.layout() is not None:
            self.layout().invalidate()

    def _set_empty(self, title: str, text: str) -> None:
        self.empty.title_lbl.setText(title)
        self.empty.sub_lbl.setText(text)
        self.empty.sub_lbl.setVisible(bool(text))
        # StateLine owns the single retry button; never render a duplicate retry CTA inside EmptyState.
        if self.empty.action_btn is not None:
            self.empty.action_btn.hide()
        if self.empty.secondary_btn is not None:
            self.empty.secondary_btn.hide()
        self.empty._sync_btn_row_visibility()
        self.body.setCurrentWidget(self.empty)

    def _show_shelf(self) -> None:
        self._sync_bar()
        self.pager.set(1, False)
        self._shelf_entries = self.store.shelf_entries()
        self._syncing_search = True
        try:
            self.search.setText(self._shelf_query)
        finally:
            self._syncing_search = False
        self._apply_shelf_view()
        if self.store.problem:
            self.state.set(self.store.problem)

    def _shelf_sort_changed(self) -> None:
        sort_key = str(self.shelf_sort.currentData() or "recent")
        self.store.set_pref("shelf_sort", sort_key)
        self._apply_shelf_view()

    def _apply_shelf_view(self) -> None:
        if self.where.current != "shelf":
            return
        entries = list(self._shelf_entries)
        if not entries:
            self._fill([])
            self._set_empty("书架是空的", "看过的作品会自动放到这里，也可以添加本机的漫画文件夹或 CBZ")
            return
        src_filter = str(self.shelf_source.currentData() or "all")
        if src_filter != "all":
            entries = [e for e in entries if e.item.source == src_filter]
        needle = webtoon_fold(self._shelf_query)
        if needle:
            entries = [
                e for e in entries
                if needle in webtoon_fold(e.item.title) or needle in webtoon_fold(e.item.subtitle)
            ]
        sort_key = str(self.shelf_sort.currentData() or "recent")
        if sort_key == "added":
            entries.sort(key=lambda e: e.added, reverse=True)
        elif sort_key == "title":
            entries.sort(key=lambda e: natural_key(e.item.title))
        else:
            entries.sort(key=lambda e: (e.last_read or e.added, e.added), reverse=True)
        items: list[ComicItem] = []
        for e in entries:
            it = e.item
            if self.store.has_update(it.source, it.id):
                sub = f"有更新 · {it.subtitle}" if it.subtitle else "有更新"
                it = replace(it, subtitle=sub)
            items.append(it)
        self._fill(items)
        if not items:
            self._set_empty("没有匹配的书架作品", "换个筛选词或切换来源筛选")

    def _on_search_text_changed(self, text: str) -> None:
        if self._syncing_search:
            return
        if self.where.current == "shelf":
            self._shelf_query = text.strip()
            self._apply_shelf_view()

    def _check_shelf_updates(self) -> None:
        if self._db_section_shut:
            return
        self._cancel_update_check()
        entries = self.store.shelf_entries()
        targets = [
            e.item
            for e in entries
            if e.item.source != "local" and getattr(self._source(e.item.source), "online", False)
        ]
        if not targets:
            self.state.set("书架上没有在线漫画可检查")
            return
        self.check_updates_button.setEnabled(False)
        self.state.set(f"正在检查 {len(targets)} 部漫画更新…")

        def work(stop):
            checked: list[tuple[str, str, str]] = []
            failed = 0
            limited: set[str] = set()
            for item in targets:
                if stop():
                    return checked, failed, limited
                if item.source in limited:
                    continue
                src = self._source(item.source)
                try:
                    ch_page = src.chapters(item.id, 1, stop)
                except ComicError as e:
                    if e.kind == "cancelled":
                        return checked, failed, limited
                    if e.kind == "limited":
                        limited.add(item.source)
                    failed += 1
                    continue
                except Exception:  # noqa: BLE001
                    failed += 1
                    continue
                last_id = ch_page.chapters[-1].id if ch_page.chapters else ""
                marker = f"{ch_page.total}|{last_id}" if (ch_page.total or last_id) else ""
                checked.append((item.source, item.id, marker))
            return checked, failed, limited

        worker = FnWorker(work, abandon=True)
        self._update_worker = worker

        def finished(result, error, wk=worker) -> None:
            if self._update_worker is not wk:
                return
            self._update_worker = None
            release(wk)
            if self._db_section_shut:
                return
            self.check_updates_button.setEnabled(True)
            if error is not None or not isinstance(result, tuple):
                self.state.set(error_text(error, "检查更新失败，可重试"))
                return
            checked, failed, limited = result
            updated = 0
            for src_key, comic_id, marker in checked:
                if not marker:
                    continue
                prev = self.store.latest_marker(src_key, comic_id)
                self.store.set_latest_marker(src_key, comic_id, marker)
                if prev and prev != marker:
                    self.store.set_has_update(src_key, comic_id, True)
                    updated += 1
            if self.where.current == "shelf":
                self._show_shelf()
            summary = f"检查完成：发现 {updated} 部有更新" if updated else "检查完成：全部已是最新"
            if limited:
                summary += "（部分来源暂时限流）"
            elif failed:
                summary += f"（{failed} 部检查失败）"
            self.state.set(summary)

        QObject.connect(worker, SIGNAL("done(PyObject,PyObject)"), self, finished, Qt.QueuedConnection)
        worker.start()

    def _show_online(self) -> None:
        self._sync_bar()
        src_key = self.active_online_source_key
        known = self._pages.get(src_key)
        self._query = known[0] if known else ""
        self._syncing_search = True
        try:
            self.search.setText(self._query)
        finally:
            self._syncing_search = False
        if known:
            self._show_page(known[1])
        else:
            self._load_page(1)

    def _dpr_info(self) -> tuple[float, int]:
        ratio = max(1.0, float(self.devicePixelRatioF() or 1.0))
        return ratio, max(100, int(round(ratio * 100)))

    def _fill(self, items: list[ComicItem]) -> None:
        self.grid.clear()
        self._cover_items.clear()
        blank = QPixmap(_COVER)
        blank.fill(Qt.transparent)
        blank_icon = QIcon(blank)
        _, dpr_key = self._dpr_info()
        for i in items:
            cached = self._cover_icons.get((i.source, i.cover, dpr_key)) if i.cover else None
            row = QListWidgetItem(cached if cached is not None else blank_icon, self._label(i))
            row.setData(_DATA, i)
            row.setToolTip(i.title)
            row.setTextAlignment(Qt.AlignHCenter | Qt.AlignTop)
            self.grid.addItem(row)
            if i.cover:
                self._cover_items.setdefault((i.source, i.cover), []).append(row)
        self.body.setCurrentWidget(self.grid)
        QTimer.singleShot(0, self, self._want_covers)

    def _label(self, item: ComicItem) -> str:
        """The second line (year, or how far the user has read) must not be pushed out by a long title."""
        if not item.subtitle:
            return item.title
        fm, room = self.grid.fontMetrics(), _COVER.width() - 4
        return (fm.elidedText(item.title, Qt.ElideRight, room) + "\n" + fm.elidedText(item.subtitle, Qt.ElideMiddle, room))

    def _visible_items(self) -> list[QListWidgetItem]:
        area = self.grid.viewport().rect().adjusted(0, -200, 0, 400)
        return [r for r in (self.grid.item(n) for n in range(self.grid.count())) if self.grid.visualItemRect(r).intersects(area)]

    def _want_covers(self, *_a) -> None:
        if self._db_section_shut:
            return
        keys = [(i.source, i.cover) for i in (r.data(_DATA) for r in self._visible_items()) if i.cover]
        if self._item is not None and self._item.cover:
            keys.append((self._item.source, self._item.cover))
        self.covers.want(keys, keep=set(keys))
        for key in keys:
            if self.covers.image(key) is not None:
                self._cover_ready(key)

    def _fetch_cover(self, key, stop) -> bytes:
        return self._source(key[0]).cover(key[1], stop)

    def _cover_ready(self, key) -> None:
        if self._db_section_shut or not isinstance(key, tuple) or len(key) != 2:
            return
        source, cover_url = key
        ratio, dpr_key = self._dpr_info()
        icon_key = (source, cover_url, dpr_key)
        icon = self._cover_icons.get(icon_key)
        pix: QPixmap | None = None
        if icon is None:
            image = self.covers.image(key)
            if image is None:
                return
            target = QSize(max(1, int(round(_COVER.width() * ratio))), max(1, int(round(_COVER.height() * ratio))))
            pix = QPixmap.fromImage(image).scaled(target, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            pix.setDevicePixelRatio(ratio)
            pix = _round_pixmap(pix, 8.0)
            icon = QIcon(pix)
            if len(self._cover_icons) >= _MAX_COVER_ICONS:
                self._cover_icons.pop(next(iter(self._cover_icons)))
            self._cover_icons[icon_key] = icon
        rows = self._cover_items.get(key)
        if rows:
            alive: list[QListWidgetItem] = []
            for row in rows:
                try:
                    row.setIcon(icon)
                    alive.append(row)
                except RuntimeError:
                    continue
            if alive:
                if len(alive) != len(rows):
                    self._cover_items[key] = alive
            else:
                self._cover_items.pop(key, None)
        if self._item is not None and (self._item.source, self._item.cover) == key:
            if pix is None:
                pix = icon.pixmap(_COVER)
            self.cover.setPixmap(pix)

    def resizeEvent(self, e) -> None:  # noqa: N802
        super().resizeEvent(e)
        QTimer.singleShot(0, self, self._want_covers)

    def _pick_folder(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "选择漫画文件夹", self.store.pref("folder"))
        if path:
            self.store.set_pref("folder", path)
            self.add_local([path])

    def _pick_books(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(self, "选择漫画文件", self.store.pref("folder"), "漫画压缩包 (*.cbz *.zip)")
        if paths:
            self.store.set_pref("folder", os.path.dirname(paths[0]))
            self.add_local(paths)

    def add_local(self, paths: list[str]) -> None:
        for p in paths:
            self.store.add(LocalSource.item(os.path.normpath(p)))
        self._show_shelf()
        if len(paths) == 1:
            self._open_item(LocalSource.item(os.path.normpath(paths[0])))

    def _apply_filters(self) -> None:
        raw_lang = str(self.language.currentData() or ",".join(LANGUAGES))
        merge = raw_lang.endswith(":merge")
        lang_spec = raw_lang[:-6] if merge else raw_lang
        self.online.languages = tuple(lang_spec.split(","))
        self.online.merge_languages = merge
        ratings = RATINGS + (MORE_RATINGS if self.rating.currentData() == "more" else ())
        self.online.ratings = ratings
        md_zh = self._extra_sources.get("mangadex_zh")
        if md_zh is not None and hasattr(md_zh, "ratings"):
            md_zh.ratings = ratings

    def _filter_changed(self, key: str, value: str) -> None:
        self.store.set_pref(key, value)
        self._apply_filters()
        self._pages.pop("mangadex", None)
        self._pages.pop("mangadex_zh", None)
        if self.where.current != "shelf" and self.active_online_source_key in ("mangadex", "mangadex_zh"):
            self._search(1)

    def _category_changed(self) -> None:
        cat = self.category.currentData()
        if self.where.current == "shelf":
            return
        src_key = self.active_online_source_key
        src = self._source(src_key)
        if hasattr(src, "category"):
            src.category = cat
        self._pages.pop(src_key, None)
        self._syncing_search = True
        try:
            self.search.clear()
        finally:
            self._syncing_search = False
        self._search(1)

    def _load_search_history(self) -> list[str]:
        raw = self.store.pref(_SEARCH_HISTORY_PREF_KEY, "")
        if not raw:
            return []
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return []
        if not isinstance(data, list):
            return []
        cleaned: list[str] = []
        seen: set[str] = set()
        for entry in data:
            if not isinstance(entry, str):
                continue
            q = sanitize_search_query(entry)
            if not q or not should_record_query(q):
                continue
            cf = q.casefold()
            if cf in seen:
                continue
            seen.add(cf)
            cleaned.append(q)
            if len(cleaned) >= _SEARCH_HISTORY_MAX_ITEMS:
                break
        return cleaned

    def _save_search_history(self, items: list[str]) -> None:
        cleaned: list[str] = []
        seen: set[str] = set()
        for entry in items:
            q = sanitize_search_query(entry)
            if not q or not should_record_query(q):
                continue
            cf = q.casefold()
            if cf in seen:
                continue
            seen.add(cf)
            cleaned.append(q)
            if len(cleaned) >= _SEARCH_HISTORY_MAX_ITEMS:
                break
        self.store.set_pref(_SEARCH_HISTORY_PREF_KEY, json.dumps(cleaned, ensure_ascii=False))

    def _refresh_search_history_bar(self) -> None:
        bar = getattr(self, "search_history_bar", None)
        if bar is not None:
            try:
                bar.refresh()
            except RuntimeError:
                pass

    def _record_search_history(self, query: str) -> None:
        clean = sanitize_search_query(query)
        if not clean or not should_record_query(clean):
            return
        existing = self._load_search_history()
        cf = clean.casefold()
        updated = [clean] + [q for q in existing if q.casefold() != cf][: _SEARCH_HISTORY_MAX_ITEMS - 1]
        self._save_search_history(updated)
        self._refresh_search_history_bar()

    def _remove_search_history(self, query: str) -> None:
        target = sanitize_search_query(query).casefold()
        if not target:
            return
        existing = self._load_search_history()
        remaining = [q for q in existing if q.casefold() != target]
        if len(remaining) != len(existing):
            self._save_search_history(remaining)
        self._refresh_search_history_bar()

    def _clear_search_history(self) -> None:
        self._save_search_history([])
        self._refresh_search_history_bar()

    def _on_search_history_selected(self, query: str) -> None:
        q = sanitize_search_query(query)
        if not q:
            return
        self._syncing_search = True
        try:
            self.search.setText(q)
        finally:
            self._syncing_search = False
        self._search(1)

    def _search(self, page: int) -> None:
        if self.where.current == "shelf":
            self._shelf_query = self.search.text().strip()
            if self._shelf_query:
                self._record_search_history(self._shelf_query)
            self._apply_shelf_view()
            return
        if page == 1:
            self._query = self.search.text().strip()
            if self._query:
                self._record_search_history(self._query)
        self._load_page(page)

    def _load_page(self, page: int) -> None:
        text, src_key, source = self._query, self.active_online_source_key, self._tab_source()
        if src_key == "opds_pse" and not getattr(source, "feed_url", ""):
            self._cancel()
            self.grid.clear()
            self._cover_items.clear()
            self.pager.set(1, False)
            self._set_empty("未配置 OPDS 漫库", "在上方输入公开 OPDS 1.2 / Komga / Kavita 目录地址后点击连接漫库")
            return
        self._browse_gen += 1
        req_gen = self._browse_gen
        cache_key = self._page_cache_key(src_key, page, text)
        cached = self._get_cached_page(cache_key)
        was_swr = cached is not None
        if was_swr:
            self._pages[src_key] = (text, cached)
            self._show_page(cached)
        else:
            self.grid.clear()
            self._cover_items.clear()
            self.body.setCurrentWidget(self.browse_skeleton)

        def done(result, expected_src=src_key, expected_gen=req_gen) -> None:
            if self._db_section_shut:
                return
            if getattr(result, "items", None):
                self._put_cached_page(cache_key, result)
            self._pages[expected_src] = (text, result)
            if (
                self.where.current == "shelf"
                or self.active_online_source_key != expected_src
                or self._browse_gen != expected_gen
            ):
                return
            if was_swr and getattr(result, "items", None):
                existing_ids = [
                    (self.grid.item(i).data(_DATA).source, self.grid.item(i).data(_DATA).id)
                    for i in range(self.grid.count())
                    if self.grid.item(i) is not None and self.grid.item(i).data(_DATA) is not None
                ]
                incoming_ids = [(it.source, it.id) for it in result.items]
                if existing_ids == incoming_ids and self.pager.page == result.page:
                    self.pager.set(result.page, result.has_next)
                    return
            self._show_page(result)

        self._run(
            lambda stop: source.search(text, page, stop),
            done,
            self.state,
            "正在搜索…" if text else "正在加载…",
            lambda: self._load_page(page),
            timeout_s=self._interactive_timeout_s,
        )

    def _show_page(self, result) -> None:
        self._fill(result.items)
        self.grid.scrollToTop()
        self.pager.set(result.page, result.has_next)
        if not result.items:
            hint = (
                "换个关键词，或在语言里选「中文优先，含英文」"
                if self.active_online_source_key == "mangadex"
                else "换个关键词或切换其他分类"
            )
            self._set_empty("没有找到", hint)

    def _grid_menu(self, at) -> None:
        row = self.grid.itemAt(at)
        if row is None:
            return
        self._hide_popups()
        item: ComicItem = row.data(_DATA)
        menu = QMenu(self)
        self._active_menu = menu
        menu.addAction("开始或继续阅读", lambda: self._read_now(item))
        menu.addAction("查看章节", lambda: self._open_item(item))
        if self.store.on_shelf(item.source, item.id):
            menu.addAction("移出书架", lambda: self._drop_from_shelf(item))
        try:
            menu.exec(self.grid.viewport().mapToGlobal(at))
        finally:
            if self._active_menu is menu:
                self._active_menu = None
            menu.hide()
            menu.deleteLater()

    def _drop_from_shelf(self, item: ComicItem) -> None:
        self.store.remove(item.source, item.id)
        if self.where.current == "shelf":
            self._show_shelf()

    # ------------------------------------------------------------ detail
    def _read_now(self, item: ComicItem | None) -> None:
        """One click: straight into the reader, where the user stopped or at the first chapter."""
        if item is None or self.stack.currentIndex() != 0:         # (the second click of a double click)
            return
        self._open_item(item, read=True)

    def _open_item(self, item: ComicItem | None, *, read: bool = False) -> None:
        if item is None:
            return
        if self._reader is not None:
            self._reader.flush()
        self._chapter = None
        self._cancel()
        self._clear_preload()
        self._after_load = self._read_or_continue if read else None
        self._item = item
        self._chapters, self._states = [], {}
        self._browse_chapter_page = 1
        self._browse_chapter_has_next = False
        self._read_chapters = []
        self._read_chapter_page = 1
        self._read_chapter_has_next = False
        self.list.clear()
        self.name.set_full(item.title)
        self.about.setText("")
        self.cover.clear()
        local = item.source == "local"
        self.site_button.setText("打开所在文件夹" if local else "在原站打开")
        # Legacy comic_downloads path stays strictly scoped to MangaDex (v0.93 test contract).
        self.download_button.setVisible(item.source in ("mangadex", "mangadex_zh"))
        for w in (
            self.cache_local_button,
            self.cache_dir_button,
            self.cache_queue_button,
            self.select_button,
            self.refresh_button,
        ):
            w.setVisible(not local)
        self._bind_cache_listener_safe()
        self.chapter_pager.set(1, False)
        self._sync_detail()
        self.stack.setCurrentIndex(1)
        self.list.setFocus()
        self._want_covers()
        self._load(item)

    def _load(self, item: ComicItem) -> None:
        source = self._source(item.source)
        start = self._start_page(item)

        def work(stop):
            det = source.detail(item.id, stop)
            ch = source.chapters(item.id, start, stop)
            if start > 1 and not ch.chapters:
                ch = source.chapters(item.id, 1, stop)
            return det, ch

        self._offline_chapters()
        if self.list.count() == 0:
            self.chapter_body.setCurrentWidget(self.chapter_skeleton)
        else:
            self.chapter_body.setCurrentWidget(self.list)
        self._run(
            work,
            self._loaded,
            self.detail_state,
            "正在打开…",
            lambda: self._load(item),
            timeout_s=self._interactive_timeout_s,
        )

    def _start_page(self, item: ComicItem) -> int:
        value = self.store.pref(f"chapter_page:{item.source}:{item.id}", "1") if item.source != "local" else "1"
        return int(value) if value.isdecimal() else 1

    def _offline_chapters(self) -> None:
        """Downloaded or locally cached chapters are readable before (and without) any answer from the site."""
        item = self._item
        if item is None or item.source == "local":
            return
        rows: list[Chapter] = []
        seen_ids: set[str] = set()
        dl_rows = self.store.downloads(item.id)
        for d in dl_rows:
            if comic_downloads.state_for(d, d.chapter).found:
                rows.append(Chapter(d.chapter, d.title, pages=d.pages))
                seen_ids.add(d.chapter)
        prefix = f"{item.id}::"
        cached_tasks = []
        try:
            mgr = self._portal_cache_manager()
            cached_tasks = mgr.list_tasks(section_key="comic", status_filter="completed")
        except Exception:  # noqa: BLE001
            cached_tasks = []
        cached_rows: list[Chapter] = []
        for task in cached_tasks:
            if getattr(task, "source_key", "") != item.source:
                continue
            tid = str(getattr(task, "item_id", "") or "")
            if not tid.startswith(prefix):
                continue
            ch_id = tid[len(prefix):]
            if not ch_id or ch_id in seen_ids:
                continue
            if self._find_chapter_cached_path(item.source, item.id, ch_id) is None:
                continue
            raw_title = str(getattr(task, "title", "") or "")
            sep_prefix = f"{item.title} - "
            if item.title and raw_title.startswith(sep_prefix):
                ch_title = raw_title[len(sep_prefix):].strip() or raw_title
            elif " - " in raw_title:
                ch_title = raw_title.split(" - ", 1)[1].strip() or raw_title
            else:
                ch_title = raw_title or ch_id
            pages_n = max(0, int(getattr(task, "total_units", 0) or getattr(task, "done_units", 0) or 0))
            cached_rows.append(Chapter(ch_id, ch_title, pages=pages_n))
            seen_ids.add(ch_id)
        cached_rows.sort(key=lambda c: natural_key(c.title or c.id))
        rows.extend(cached_rows)
        if rows:
            self._set_chapters(rows)

    def _loaded(self, result) -> None:
        detail, chapters = result
        if detail.item.source != "local":
            # (the picture of the list stays: another one would be fetched only to show the same cover)
            self._item = replace(detail.item, cover=self._item.cover or detail.item.cover)
        self.name.set_full(self._item.title)
        about = [" · ".join(x for x in ("、".join(detail.authors), " / ".join(detail.tags[:10])) if x), detail.description]
        self.about.setText("\n\n".join(x for x in about if x)[:900])
        if self.store.on_shelf(self._item.source, self._item.id):
            self.store.add(self._item)
        self._chapters_done(chapters)
        self._want_covers()
        then, self._after_load = self._after_load, None
        if then is not None:
            then()

    def _load_chapters(self, page: int) -> None:
        item, source = self._item, self._source(self._item.source)
        self.chapter_body.setCurrentWidget(self.chapter_skeleton)
        self._run(
            lambda stop: source.chapters(item.id, page, stop),
            self._chapters_done,
            self.detail_state,
            "正在读取章节…",
            lambda: self._load_chapters(page),
            timeout_s=self._interactive_timeout_s,
        )

    def _chapters_done(self, result) -> None:
        self.chapter_body.setCurrentWidget(self.list)
        self._browse_chapter_page = max(1, int(result.page))
        self._browse_chapter_has_next = bool(result.has_next)
        self.chapter_pager.set(result.page, result.has_next)
        if self._item is not None and self._item.source != "local":
            self.store.set_pref(f"chapter_page:{self._item.source}:{self._item.id}", str(result.page))
            if self.store.has_update(self._item.source, self._item.id):
                self.store.set_has_update(self._item.source, self._item.id, False)
            if result.page == 1 and result.chapters:
                marker = f"{result.total}|{result.chapters[-1].id}"
                self.store.set_latest_marker(self._item.source, self._item.id, marker)
        self._set_chapters(result.chapters)
        if not result.chapters:
            self.detail_state.set("这个语言没有章节，可在列表页换语言" if self._item.source == "mangadex" else "没有可看的章节")

    def _set_chapters(self, chapters: list[Chapter]) -> None:
        self.chapter_body.setCurrentWidget(self.list)
        self._chapters = list(chapters)
        self.list.clear()
        for c in chapters:
            row = QListWidgetItem()
            row.setData(_DATA, c)
            self.list.addItem(row)
        self._refresh_states()

    def _refresh_states(self) -> None:
        local = self._item is not None and self._item.source == "local"
        by_ch = (
            {d.chapter: d for d in self.store.downloads(self._item.id)}
            if (self._item is not None and not local)
            else {}
        )
        for n in range(self.list.count()):
            row = self.list.item(n)
            c: Chapter = row.data(_DATA)
            parts = [c.title]
            if c.language:
                parts.append(_LANGUAGE_NAMES.get(c.language, c.language))
            if c.group:
                parts.append(c.group)
            if c.pages:
                parts.append(f"{c.pages} 页")
            if c.external_url:
                parts.append("在原站阅读")
            elif not local:
                s = self._states[c.id] = comic_downloads.state_for(by_ch.get(c.id), c.id)
                dl_badge = {"ready": "已下载", "partial": f"已下载 {s.found}/{s.pages} 页",
                            "missing": "等待下载或文件已移走"}.get(s.state, "")
                if dl_badge:
                    parts.append(dl_badge)
                if self._item is not None:
                    cache_badge = self._chapter_cache_badge(self._item.source, self._item.id, c.id)
                    if cache_badge:
                        parts.append(cache_badge)
            row.setText("   ·   ".join(p for p in parts if p))
            row.setToolTip(row.text())
        self._sync_detail()

    def _sync_detail(self) -> None:
        item = self._item
        if item is None:
            return
        seen = self.store.progress(item.source, item.id)
        self.read_button.setText(f"继续：{seen.chapter_title[:18]} 第 {seen.page + 1} 页" if seen else "开始阅读")
        self.read_button.setEnabled(bool(seen) or any(not c.external_url for c in self._chapters))
        self.shelf_button.setText("移出书架" if self.store.on_shelf(item.source, item.id) else "加入书架")
        self.shelf_button.setEnabled(not self.store.problem)

    def _toggle_shelf(self) -> None:
        if self.store.on_shelf(self._item.source, self._item.id):
            self.store.remove(self._item.source, self._item.id)
        else:
            self.store.add(self._item)
        self._sync_detail()

    def _open_site(self) -> None:
        item = self._item
        if item.source != "local":
            QDesktopServices.openUrl(QUrl(self._source(item.source).page_url(item.id)))
        else:
            folder = item.id if os.path.isdir(item.id) else os.path.dirname(item.id)
            QDesktopServices.openUrl(QUrl.fromLocalFile(folder))

    def _back_to_browse(self) -> None:
        self._hide_popups()
        self._cancel()
        self._clear_preload()
        self._after_load = None
        self.chapter_body.setCurrentWidget(self.list)
        self.detail_state.set("")
        self.stack.setCurrentIndex(0)
        if self.where.current == "shelf":
            self._show_shelf()
        self.grid.setFocus()
        self._want_covers()

    # ------------------------------------------------------------ downloads
    def _download_selected(self) -> None:
        chapters = [i.data(_DATA) for i in self.list.selectedItems()]
        if not chapters:
            self.detail_state.set("先在列表里选中要下载的章节")
            return
        engine, settings = getattr(self._host, "host", None), self._settings()
        if engine is None or settings is None or self.store.problem:
            self.detail_state.set("下载服务暂时不可用")
            return
        if len(chapters) > comic_downloads.BATCH and not self._confirm(len(chapters)):
            return
        added, known, refused = comic_downloads.enqueue(self.store, engine.sched, settings, self._item.id, chapters)
        if added or known:
            self.store.add(self._item)
        text = [f"已加入下载 {added} 话" if added else "", f"{known} 话已在队列或已下载" if known else "",
                f"{refused} 话只能在原站看" if refused else ""]
        self._refresh_states()
        self.detail_state.set("，".join(t for t in text if t))

    def _confirm(self, n: int) -> bool:
        return QMessageBox.question(self, "下载章节", f"要把 {n} 话加入下载吗？",
                                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No) == QMessageBox.Yes

    # ------------------------------------------------------------ portal cache (all online sources)
    @staticmethod
    def _cache_item_id(comic_id: str, chapter_id: str) -> str:
        return f"{comic_id}::{chapter_id}"

    @staticmethod
    def _cache_task_id(source_key: str, comic_id: str, chapter_id: str) -> str:
        return f"comic:{source_key}:{comic_id}::{chapter_id}"

    def _unbind_cache_events(self) -> None:
        unbind, self._unbind_cache_listener = self._unbind_cache_listener, None
        self._cache_listener_mgr = None
        if callable(unbind):
            try:
                unbind()
            except Exception:  # noqa: BLE001
                pass

    def _portal_cache_manager(self):
        from ...core.db_cache_manager import shared_portal_cache_manager

        mgr = shared_portal_cache_manager()
        self._ensure_cache_listener(mgr)
        return mgr

    def _ensure_cache_listener(self, mgr=None):
        if self._db_section_shut:
            return None
        if mgr is None:
            from ...core.db_cache_manager import shared_portal_cache_manager

            mgr = shared_portal_cache_manager()
        if mgr is self._cache_listener_mgr and self._unbind_cache_listener is not None:
            return mgr
        self._unbind_cache_events()
        ref = weakref.ref(self)

        def _on_mgr_event(event: str, payload: object = None) -> None:
            sec = ref()
            if sec is None or sec._db_section_shut:
                return
            try:
                sec._cache_event_sig.emit(str(event or ""), payload)
            except RuntimeError:
                pass

        self._unbind_cache_listener = mgr.add_listener(_on_mgr_event)
        self._cache_listener_mgr = mgr
        return mgr

    def _bind_cache_listener_safe(self) -> None:
        if self._db_section_shut:
            return
        try:
            self._ensure_cache_listener()
        except Exception:  # noqa: BLE001
            pass

    def _on_cache_event(self, event: str, payload: object) -> None:
        if self._db_section_shut:
            return
        if event == "settings_changed":
            return
        if payload is not None and hasattr(payload, "section_key"):
            if getattr(payload, "section_key", "") != "comic":
                return
            if self._item is not None:
                p_src = str(getattr(payload, "source_key", "") or "")
                p_item = str(getattr(payload, "item_id", "") or "")
                if p_src and p_item and (p_src != self._item.source or not p_item.startswith(f"{self._item.id}::")):
                    return
        self.refresh_cache_badges()
        if (
            self._reader is not None
            and self.stack.currentWidget() is self._reader
            and self._item is not None
            and self._chapter is not None
            and payload is not None
            and getattr(payload, "status", "") == "completed"
            and getattr(payload, "task_id", "") == self._cache_task_id(self._item.source, self._item.id, self._chapter.id)
        ):
            self._reader.show_notice("当前章节已缓存到本地")

    def _find_chapter_cached_path(self, source_key: str, comic_id: str, chapter_id: str) -> Path | None:
        if not source_key or source_key == "local" or not comic_id or not chapter_id:
            return None
        try:
            return self._portal_cache_manager().find_cached_path(
                "comic", source_key, self._cache_item_id(comic_id, chapter_id)
            )
        except Exception:  # noqa: BLE001
            return None

    def _get_chapter_cache_task(self, source_key: str, comic_id: str, chapter_id: str):
        if not source_key or source_key == "local" or not comic_id or not chapter_id:
            return None
        try:
            return self._portal_cache_manager().get_task(self._cache_task_id(source_key, comic_id, chapter_id))
        except Exception:  # noqa: BLE001
            return None

    def _is_chapter_caching(self, source_key: str, comic_id: str, chapter_id: str) -> bool:
        task = self._get_chapter_cache_task(source_key, comic_id, chapter_id)
        return task is not None and getattr(task, "status", "") in ("queued", "running")

    def _chapter_cache_badge(self, source_key: str, comic_id: str, chapter_id: str) -> str:
        if self._find_chapter_cached_path(source_key, comic_id, chapter_id) is not None:
            return "已缓存"
        task = self._get_chapter_cache_task(source_key, comic_id, chapter_id)
        if task is None:
            return ""
        status = str(getattr(task, "status", "") or "")
        if status == "running":
            pct = int(round(float(getattr(task, "progress_pct", 0.0) or 0.0)))
            return f"缓存中 {pct}%" if pct > 0 else "缓存中"
        if status == "queued":
            return "等待缓存"
        if status == "paused":
            return "缓存暂停"
        return ""

    def _resolve_offline_chapter(self, source_key: str, comic_id: str, chapter_id: str) -> str | None:
        """Return a valid local .cbz file or image folder path if the chapter is ready offline."""
        if not source_key or source_key == "local":
            return None
        cached_path = self._find_chapter_cached_path(source_key, comic_id, chapter_id)
        if cached_path is not None:
            return str(cached_path)
        offline = comic_downloads.state(self.store, chapter_id)
        if offline is not None and offline.state == "ready" and offline.folder:
            return str(offline.folder)
        return None

    def _sync_reader_cache_state(self) -> None:
        if self._db_section_shut or self._reader is None:
            return
        item, chapter = self._item, self._chapter
        if item is None or chapter is None:
            return
        if item.source == "local":
            self._reader.set_cache_state(available=False, cached=False, in_progress=False)
            return
        is_cached = self._resolve_offline_chapter(item.source, item.id, chapter.id) is not None
        is_caching = False if is_cached else self._is_chapter_caching(item.source, item.id, chapter.id)
        self._reader.set_cache_state(available=True, cached=is_cached, in_progress=is_caching)

    def refresh_cache_badges(self) -> None:
        if self._db_section_shut:
            return
        if self._item is not None and self.list.count() > 0:
            self._refresh_states()
        if self._reader is not None and self.stack.currentWidget() is self._reader:
            self._sync_reader_cache_state()

    def refresh_cache_dir_hint(self) -> None:
        if self._db_section_shut:
            return
        try:
            out_dir = self._portal_cache_manager().effective_output_dir()
        except Exception:  # noqa: BLE001
            return
        if self._item is not None and self.stack.currentIndex() == 1:
            self.detail_state.set(f"当前缓存目录：{out_dir}")

    def _build_page_fetcher(self, source_key: str, chapter_id: str) -> Callable:
        """Build a cancel- and progress-aware page fetcher reusing the source's exact session/headers."""
        source = self._source(source_key)

        def _report_progress(progress_cb, done: int, total: int, bytes_acc: int) -> None:
            if not callable(progress_cb):
                return
            try:
                progress_cb(done, total, bytes_acc)
            except TypeError:
                try:
                    progress_cb(done, total)
                except TypeError:
                    pass

        def _fetch(progress_cb=None, cancel_check=None) -> list[tuple[str, bytes]]:
            stop = cancel_check if callable(cancel_check) else (lambda: False)
            if stop():
                return []
            try:
                page_refs = source.pages(chapter_id, stop)
            except ComicError as exc:
                if exc.kind == "cancelled" and stop():
                    return []
                raise
            if not page_refs or stop():
                return []
            total = len(page_refs)
            width = 4 if total >= 1000 else 3
            bytes_acc = 0
            _report_progress(progress_cb, 0, total, 0)
            pages_out: list[tuple[str, bytes]] = []
            for idx, page_ref in enumerate(page_refs):
                if stop():
                    return []
                try:
                    data = source.read(page_ref, stop)
                except ComicError as exc:
                    if exc.kind == "cancelled" and stop():
                        return []
                    raise
                if stop():
                    return []
                ext = _KIND_TO_EXT.get(image_kind(data), "")
                if not ext and page_ref.name:
                    raw_ext = os.path.splitext(page_ref.name)[1].lower()
                    if raw_ext in _PICTURE_EXTS:
                        ext = ".jpg" if raw_ext in (".jpeg", ".jfif") else raw_ext
                if not ext:
                    ext = ".jpg"
                pages_out.append((f"{idx + 1:0{width}d}{ext}", data))
                bytes_acc += len(data)
                _report_progress(progress_cb, idx + 1, total, bytes_acc)
            return pages_out

        return _fetch

    def _build_cover_fetcher(self, source_key: str, cover_url: str) -> Callable[[], bytes | None] | None:
        if not cover_url or source_key == "local":
            return None
        source = self._source(source_key)
        cover_fn = getattr(source, "cover", None)
        if not callable(cover_fn):
            return None

        def _fetch_cover() -> bytes | None:
            try:
                data = cover_fn(cover_url, lambda: False)
                return bytes(data) if data else None
            except Exception:  # noqa: BLE001
                return None

        return _fetch_cover

    def _confirm_cache(self, n: int) -> bool:
        return QMessageBox.question(
            self,
            "缓存章节",
            f"要把 {n} 话加入本地缓存吗？",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        ) == QMessageBox.Yes

    def _enqueue_chapters_to_cache(
        self,
        chapters: list[Chapter],
        *,
        custom_output_dir: str = "",
        comic_format: str = "",
        feedback_in_reader: bool = False,
        skip_confirm: bool = False,
    ) -> tuple[int, int, int, int]:
        item = self._item
        if item is None or item.source == "local":
            return (0, 0, 0, 0)
        unique: list[Chapter] = []
        seen_ids: set[str] = set()
        for ch in chapters:
            if ch is None or ch.id in seen_ids:
                continue
            seen_ids.add(ch.id)
            unique.append(ch)
        readable = [c for c in unique if not c.external_url]
        external_n = len(unique) - len(readable)
        if not readable:
            msg = "所选章节只能在原站看" if external_n else "没有可缓存的章节"
            if feedback_in_reader:
                self.reader.show_notice(msg)
            else:
                self.detail_state.set(msg)
            return (0, 0, 0, external_n)
        if not skip_confirm and len(readable) > _CACHE_CONFIRM_THRESHOLD and not self._confirm_cache(len(readable)):
            return (0, 0, 0, external_n)
        mgr = self._portal_cache_manager()
        queued = cached = in_queue = 0
        for ch in readable:
            _task, tag = mgr.enqueue_comic_chapter(
                source_key=item.source,
                comic_id=item.id,
                comic_title=item.title or item.id,
                chapter_id=ch.id,
                chapter_title=ch.title or ch.id,
                page_fetcher=self._build_page_fetcher(item.source, ch.id),
                cover_url=item.cover,
                cover_fetcher=self._build_cover_fetcher(item.source, item.cover),
                custom_output_dir=custom_output_dir,
                comic_format=comic_format,
            )
            if tag in ("queued", "requeued"):
                queued += 1
            elif tag == "already_cached":
                cached += 1
            elif tag == "already_queued":
                in_queue += 1
        if (queued or cached or in_queue) and not self.store.problem:
            self.store.add(item)
        if feedback_in_reader:
            if queued:
                self.reader.show_notice("已加入本地缓存队列")
            elif cached:
                self.reader.show_notice("当前章节已缓存到本地")
            elif in_queue:
                self.reader.show_notice("当前章节已在缓存队列中")
            self._sync_reader_cache_state()
        else:
            parts = [
                f"已加入本地缓存 {queued} 话" if queued else "",
                f"{cached} 话已缓存到本地" if cached else "",
                f"{in_queue} 话已在缓存队列" if in_queue else "",
                f"{external_n} 话只能在原站看" if external_n else "",
            ]
            self._refresh_states()
            self.detail_state.set("，".join(p for p in parts if p))
        return (queued, cached, in_queue, external_n)

    def _cache_selected_or_default(self) -> None:
        """Cache selected chapters; when none selected, cache current row or first uncached chapter."""
        item = self._item
        if item is None or item.source == "local":
            return
        selected = [i.data(_DATA) for i in self.list.selectedItems() if i.data(_DATA) is not None]
        if selected:
            self._enqueue_chapters_to_cache(selected)
            return
        readable = [c for c in self._chapters if not c.external_url]
        if not readable:
            self.detail_state.set("没有可缓存的章节")
            return
        cur_row = self.list.currentItem()
        cur_ch = cur_row.data(_DATA) if cur_row is not None else None
        if cur_ch is not None and not cur_ch.external_url:
            target = cur_ch
        else:
            target = next(
                (c for c in readable if self._find_chapter_cached_path(item.source, item.id, c.id) is None),
                readable[0],
            )
        self._enqueue_chapters_to_cache([target])

    def _cache_all_chapters(self) -> None:
        item = self._item
        if item is None or item.source == "local":
            return
        if not self._chapters:
            self.detail_state.set("没有可缓存的章节")
            return
        self._enqueue_chapters_to_cache(list(self._chapters))

    def _cache_current_chapter(self) -> None:
        item, chapter = self._item, self._chapter
        if item is None or chapter is None or item.source == "local":
            self.reader.show_notice("当前已是本地文件")
            return
        self._enqueue_chapters_to_cache([chapter], feedback_in_reader=True)

    def _cache_chapters_to_custom_dir(self, chapters: list[Chapter]) -> None:
        from .db_cache_drawer import pick_portal_cache_directory

        chosen = pick_portal_cache_directory(
            self,
            manager=self._portal_cache_manager(),
            title="选择本章缓存目录",
            persist=False,
        )
        if not chosen:
            return
        self._enqueue_chapters_to_cache(chapters, custom_output_dir=chosen)

    def _pick_cache_directory(self) -> None:
        from .db_cache_drawer import pick_portal_cache_directory

        chosen = pick_portal_cache_directory(self, manager=self._portal_cache_manager(), persist=True)
        if chosen:
            self.detail_state.set(f"缓存目录已设为：{chosen}")

    def _open_cache_dialog(self) -> None:
        from .db_cache_drawer import _find_portal_ancestor, open_portal_cache_dialog

        has_portal = _find_portal_ancestor(self) is not None
        dlg = open_portal_cache_dialog(self, section_key="comic")
        if not has_portal and dlg is not None and hasattr(dlg, "open_item_requested"):
            try:
                dlg.open_item_requested.connect(self._on_cache_dialog_open_item, Qt.UniqueConnection)
            except (RuntimeError, TypeError):
                pass

    def _on_cache_dialog_open_item(self, section_key: str, source_key: str, item_id: str, output_path: str) -> None:
        if section_key == "comic" and not self._db_section_shut:
            self.open_cached_item(source_key, item_id, output_path)

    def _open_cached_path_in_explorer(self, path: str | Path) -> bool:
        from .db_cache_drawer import open_path_in_explorer

        return bool(open_path_in_explorer(path))

    def _build_chapter_menu(self, chapter: Chapter) -> QMenu:
        menu = QMenu(self)
        item = self._item
        local = item is None or item.source == "local"
        offline_path = (
            None
            if local or item is None
            else self._resolve_offline_chapter(item.source, item.id, chapter.id)
        )
        read_label = "离线阅读" if (not local and offline_path is not None) else "开始阅读"
        menu.addAction(read_label, lambda ch=chapter: self._open_chapter_from_list(ch))
        if not local and item is not None:
            if not chapter.external_url:
                menu.addAction("缓存本章到本地", lambda ch=chapter: self._enqueue_chapters_to_cache([ch]))
                menu.addAction("选择目录并缓存…", lambda ch=chapter: self._cache_chapters_to_custom_dir([ch]))
            act_all = menu.addAction("缓存全部章节", self._cache_all_chapters)
            act_all.setEnabled(any(not c.external_url for c in self._chapters))
            if offline_path is not None:
                menu.addAction("打开所在目录", lambda p=offline_path: self._open_cached_path_in_explorer(p))
            menu.addSeparator()
            menu.addAction("打开缓存管理", self._open_cache_dialog)
        elif local:
            menu.addAction("打开所在目录", lambda p=chapter.id: self._open_cached_path_in_explorer(p))
        return menu

    def _chapter_menu(self, at) -> None:
        row = self.list.itemAt(at)
        if row is None or self._item is None:
            return
        chapter: Chapter | None = row.data(_DATA)
        if chapter is None:
            return
        self._hide_popups()
        menu = self._build_chapter_menu(chapter)
        self._ctx_menu = menu
        try:
            menu.exec(self.list.viewport().mapToGlobal(at))
        finally:
            if self._ctx_menu is menu:
                self._ctx_menu = None
            try:
                menu.hide()
                menu.close()
                menu.deleteLater()
            except RuntimeError:
                pass

    def _open_local_path_in_reader(
        self,
        local_path: Path,
        *,
        item: ComicItem,
        chapter: Chapter,
        start: int | None = None,
    ) -> None:
        seen = self.store.progress(item.source, item.id)
        if start is None:
            start = seen.page if seen is not None and seen.chapter == chapter.id else 0
        line = (
            self._reader.state
            if (self._reader is not None and self.stack.currentWidget() is self._reader)
            else self.detail_state
        )
        target = str(local_path)
        self._clear_preload()

        def done(pages_out) -> None:
            if self._reader is not None:
                self._reader.flush()
            self._chapter, self._reading_local = chapter, True
            read_list = self._active_read_chapters()
            at = self._position(chapter.id, read_list)
            style = self._source(item.source)
            credit = "" if item.source == "local" else getattr(style, "title", item.source) + (
                f" · {chapter.group}" if chapter.group else ""
            )
            self.stack.setCurrentWidget(self.reader)
            read_page = self._read_chapter_page if self._read_chapters else self._browse_chapter_page
            read_has_next = self._read_chapter_has_next if self._read_chapters else self._browse_chapter_has_next
            next_ch = self._neighbour(at, 1, read_list)
            has_prev = self._neighbour(at, -1, read_list) is not None or (item.source != "local" and read_page > 1)
            has_next = next_ch is not None or (item.source != "local" and read_has_next)
            next_title = next_ch.title if next_ch is not None else ""
            self._opening_chapter = True
            try:
                self.reader.open(
                    f"{chapter.title} · {item.title}",
                    pages_out,
                    self.local.read,
                    start=start,
                    mode=seen.mode if seen else getattr(style, "reading", "single"),
                    rtl=seen.rtl if seen else getattr(style, "right_to_left", False),
                    credit=credit,
                    has_prev=has_prev,
                    has_next=has_next,
                    spread_offset=self.store.spread_offset(item.source, item.id),
                    can_cache=(item.source != "local"),
                    is_cached=(item.source != "local"),
                    is_caching=False,
                    next_chapter_title=next_title,
                )
            finally:
                self._opening_chapter = False
            if not self.store.problem:
                self.store.add(item)

        def work(stop):
            pages_out = self.local.pages(target, stop)
            if not pages_out:
                raise ComicError("本地缓存中没有可阅读的图片", "missing")
            return pages_out

        self._run(
            work,
            done,
            line,
            "正在打开本地缓存…",
            lambda: self._open_local_path_in_reader(local_path, item=item, chapter=chapter, start=start),
        )

    def open_cached_item(self, source_key: str, item_id: str, output_path: str) -> bool:
        """Open a locally cached .cbz archive or image folder directly in ComicReader (zero network)."""
        if self._db_section_shut:
            return False
        self._hide_popups()
        src_key = str(source_key or "").strip() or "local"
        raw_id = str(item_id or "").strip()
        path = Path(str(output_path or "").strip()) if str(output_path or "").strip() else None
        if path is None or not path.exists():
            if src_key != "local" and raw_id:
                try:
                    path = self._portal_cache_manager().find_cached_path("comic", src_key, raw_id)
                except Exception:  # noqa: BLE001
                    path = None
        if path is None or not path.exists():
            line = self.detail_state if self.stack.currentIndex() == 1 else self.state
            line.set("本地缓存文件不存在或已被移动")
            return False

        if "::" in raw_id:
            comic_id, chapter_id = raw_id.split("::", 1)
        else:
            comic_id, chapter_id = (raw_id or str(path)), (raw_id or str(path))

        comic_title = ""
        chapter_title = ""
        if src_key != "local" and raw_id:
            task = self._get_chapter_cache_task(src_key, comic_id, chapter_id)
            if task is not None and getattr(task, "title", ""):
                t_text = str(task.title)
                if " - " in t_text:
                    comic_title, chapter_title = (part.strip() for part in t_text.split(" - ", 1))
                else:
                    chapter_title = t_text.strip()
        if not chapter_title:
            raw_stem = path.stem if path.is_file() else path.name
            chapter_title = _HASH_SUFFIX_RE.sub("", raw_stem).strip() or raw_stem or chapter_id
        if not comic_title:
            comic_title = path.parent.name or comic_id

        if self._item is None or self._item.source != src_key or self._item.id != comic_id:
            self._item = ComicItem(src_key, comic_id, comic_title)
            self._chapters, self._states = [], {}
            self._browse_chapter_page = 1
            self._browse_chapter_has_next = False
            self._read_chapters = []
            self._read_chapter_page = 1
            self._read_chapter_has_next = False
            self.name.set_full(self._item.title)
            self.about.setText("")
            self.cover.clear()
            local = src_key == "local"
            self.site_button.setText("打开所在文件夹" if local else "在原站打开")
            self.download_button.setVisible(src_key in ("mangadex", "mangadex_zh"))
            for w in (
                self.cache_local_button,
                self.cache_dir_button,
                self.cache_queue_button,
                self.select_button,
                self.refresh_button,
            ):
                w.setVisible(not local)
            self.chapter_pager.set(1, False)
            self._offline_chapters()

        chapter = next((c for c in self._chapters if c.id == chapter_id), None)
        if chapter is None:
            chapter = Chapter(chapter_id, chapter_title)
            self._set_chapters([*self._chapters, chapter])
        self._set_read_context(self._chapters, max(1, self._browse_chapter_page), self._browse_chapter_has_next)
        self._open_local_path_in_reader(path, item=self._item, chapter=chapter)
        return True

    # ------------------------------------------------------------ reading
    def _read_hint_page(self, item: ComicItem) -> int:
        if item.source == "local":
            return 1
        raw = self.store.pref(f"read_chapter_page:{item.source}:{item.id}", "")
        if raw.isdecimal() and int(raw) >= 1:
            return int(raw)
        return max(1, self._browse_chapter_page)

    def _resume_by_chapter_id(self, seen) -> None:
        item = self._item
        if item is None:
            return
        title_hint = seen.chapter_title or seen.chapter
        if item.source == "local":
            known = next((c for c in self._chapters if c.id == seen.chapter), None)
            if known is None:
                self.detail_state.set(f"上次阅读的章节「{title_hint}」已失效或不存在，请从目录重新选择")
                return
            self._set_read_context(self._chapters, 1, False)
            self._open_chapter(known, start=seen.page)
            return

        if self._resolve_offline_chapter(item.source, item.id, seen.chapter) is not None:
            known = (
                next((c for c in self._read_chapters if c.id == seen.chapter), None)
                or next((c for c in self._chapters if c.id == seen.chapter), None)
            )
            if not self._read_chapters and any(c.id == seen.chapter for c in self._chapters):
                self._set_read_context(self._chapters, self._browse_chapter_page, self._browse_chapter_has_next)
            self._open_chapter(
                known or Chapter(seen.chapter, seen.chapter_title, pages=seen.pages),
                start=seen.page,
            )
            return

        source = self._source(item.source)
        hint_page = self._read_hint_page(item)
        target_id = seen.chapter

        def locate_work(stop):
            checked: set[int] = set()
            hint_pg = None
            found_ch: Chapter | None = None
            found_page = None

            if hint_page >= 1:
                checked.add(hint_page)
                hint_pg = source.chapters(item.id, hint_page, stop)
                hit = next((c for c in hint_pg.chapters if c.id == target_id), None)
                if hit is not None:
                    found_ch, found_page = hit, hint_pg

            if found_ch is None and not (hint_page == 1 and hint_pg is not None and not hint_pg.has_next):
                p = 1
                max_pages = 50
                while p <= max_pages:
                    if stop():
                        return None
                    if p in checked:
                        if p == hint_page and hint_pg is not None and not hint_pg.has_next:
                            break
                        p += 1
                        continue
                    cur_pg = source.chapters(item.id, p, stop)
                    checked.add(p)
                    hit = next((c for c in cur_pg.chapters if c.id == target_id), None)
                    if hit is not None:
                        found_ch, found_page = hit, cur_pg
                        break
                    if not cur_pg.has_next or not cur_pg.chapters:
                        break
                    p += 1

            if found_ch is None or found_page is None:
                raise ComicError(f"上次阅读的章节「{title_hint}」已失效或不存在，请从目录重新选择", "missing")
            return found_ch, found_page

        def locate_done(payload) -> None:
            if payload is None:
                return
            found_ch, found_page = payload
            self._set_read_context(found_page.chapters, found_page.page, found_page.has_next)
            self._open_chapter(found_ch, start=seen.page)

        self._run(
            locate_work,
            locate_done,
            self.detail_state,
            "正在定位上次阅读位置…",
            self._read_or_continue,
        )

    def _read_or_continue(self) -> None:
        item = self._item
        if item is None:
            return
        seen = self.store.progress(item.source, item.id)
        if seen is not None:
            self._resume_by_chapter_id(seen)
            return
        if item.source == "local" or self._browse_chapter_page == 1:
            first = next((c for c in self._chapters if not c.external_url), None)
            if first is not None:
                self._set_read_context(
                    self._chapters,
                    1,
                    self._browse_chapter_has_next if item.source != "local" else False,
                )
                self._open_chapter(first)
            elif self._chapters:
                self.detail_state.set("这部作品的章节只能在原站看，双击章节会打开浏览器")
            return
        source = self._source(item.source)

        def done_first(ch_page) -> None:
            first = next((c for c in ch_page.chapters if not c.external_url), None)
            if first is not None:
                self._set_read_context(ch_page.chapters, ch_page.page, ch_page.has_next)
                self._open_chapter(first)
            elif ch_page.chapters:
                self.detail_state.set("这部作品的章节只能在原站看，双击章节会打开浏览器")
            else:
                self.detail_state.set("没有可看的章节")

        self._run(
            lambda stop: source.chapters(item.id, 1, stop),
            done_first,
            self.detail_state,
            "正在定位起始章节…",
            self._read_or_continue,
        )

    def _clear_preload(self) -> None:
        self._preload_defer_timer.stop()
        w, self._preload_worker = self._preload_worker, None
        self._preload_inflight = None
        self._preloaded_chapter = None
        self._preloaded_pages_bytes.clear()
        self._preloaded_offline = False
        self._preload_failed.clear()
        if w is not None:
            w.cancel()
            disconnect_all(w.done)
            release(w)
        if not self._db_section_shut and self._reader is not None:
            try:
                self._reader.set_next_chapter_prefetch("idle")
            except RuntimeError:
                pass

    def _chapter_mem_key(self, source: str, comic_id: str) -> str:
        return f"chapter_pages:{source}:{comic_id}"

    def _load_chapter_memory(self, source: str, comic_id: str) -> OrderedDict[str, int]:
        raw = self.store.pref(self._chapter_mem_key(source, comic_id), "")
        if not raw:
            return OrderedDict()
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            return OrderedDict()
        out: OrderedDict[str, int] = OrderedDict()
        if isinstance(parsed, dict):
            for k, v in parsed.items():
                if isinstance(k, str) and k and isinstance(v, int) and v >= 0:
                    out[k] = v
        return out

    def _remember_chapter_page(self, source: str, comic_id: str, chapter_id: str, page: int) -> None:
        if not source or not comic_id or not chapter_id or self.store.problem:
            return
        mem = self._load_chapter_memory(source, comic_id)
        mem[chapter_id] = max(0, int(page))
        mem.move_to_end(chapter_id)
        while len(mem) > _CHAPTER_MEMORY_MAX_ENTRIES:
            mem.popitem(last=False)
        self.store.set_pref(self._chapter_mem_key(source, comic_id), json.dumps(mem, ensure_ascii=False))

    def saved_chapter_page(self, source: str, comic_id: str, chapter_id: str) -> int:
        """Return remembered 0-based page index for ``chapter_id`` (0 if unread)."""
        if not source or not comic_id or not chapter_id:
            return 0
        seen = self.store.progress(source, comic_id)
        if seen is not None and seen.chapter == chapter_id:
            return max(0, int(seen.page))
        return max(0, int(self._load_chapter_memory(source, comic_id).get(chapter_id, 0)))

    def _adjacent_chapter(self, step: int) -> Chapter | None:
        if self._chapter is None:
            return None
        seq = self._active_read_chapters()
        return self._neighbour(self._position(self._chapter.id, seq), step, seq)

    def _on_deferred_preload_timeout(self) -> None:
        if self._reader is None:
            return
        pages = self._reader.canvas.pages
        if not pages:
            return
        self._maybe_start_next_chapter_preload(self._reader.canvas.current, len(pages))

    def _on_reader_bottom_prefetch(self, current: int, total: int) -> None:
        if self._db_section_shut or self._item is None or self._chapter is None:
            return
        if self._reader is None or self.stack.currentWidget() is not self._reader or self._worker is not None:
            return
        self._preload_defer_timer.stop()
        self._maybe_start_next_chapter_preload(current, total, force=True)

    def _on_reader_page_changed(self, current: int, total: int) -> None:
        if self._db_section_shut or self._item is None or self._chapter is None:
            return
        if self._reader is None or self.stack.currentWidget() is not self._reader or self._worker is not None:
            return
        if total <= 0 or current < max(0, total - 3):
            return
        if self._opening_chapter and current == 0 and total > 1:
            self._preload_defer_timer.start()
            return
        self._preload_defer_timer.stop()
        self._maybe_start_next_chapter_preload(current, total)

    def _maybe_start_next_chapter_preload(self, current: int, total: int, *, force: bool = False) -> None:
        if self._db_section_shut or self._item is None or self._chapter is None:
            return
        if self._reader is None or self.stack.currentWidget() is not self._reader or self._worker is not None:
            return
        if total <= 0 or (not force and current < max(0, total - 3)):
            return
        next_ch = self._adjacent_chapter(1)
        if next_ch is None or next_ch.external_url:
            return
        source_key = self._item.source
        book_id = self._item.id
        key = (source_key, next_ch.id)
        if self._preload_inflight == key or key in self._preload_failed:
            return
        if self._preloaded_chapter is not None and self._preloaded_chapter[:2] == key:
            self._reader.set_next_chapter_prefetch(
                "ready",
                title=next_ch.title,
                page_count=len(self._preloaded_chapter[2]),
                warmed_pages=len(self._preloaded_pages_bytes),
            )
            return
        self._clear_preload()
        offline_target = self._resolve_offline_chapter(source_key, book_id, next_ch.id)
        ready = offline_target is not None
        source = self.local if ready else self._source(source_key)
        target = offline_target if ready else next_ch.id
        self._preload_inflight = key
        self._reader.set_next_chapter_prefetch("loading", title=next_ch.title)

        def _preload_work(stop, src=source, tgt=target, src_k=source_key, ch_id=next_ch.id):
            page_refs = list(src.pages(tgt, stop))
            warm_bytes: dict[tuple[str, str, int], bytes] = {}
            total_bytes = 0
            for pref in page_refs[:_PREFETCH_NEXT_CHAPTER_WARM_PAGES]:
                if stop():
                    break
                try:
                    raw = src.read(pref, stop)
                except Exception:  # noqa: BLE001
                    break
                if not raw:
                    continue
                if total_bytes + len(raw) > _PREFETCH_NEXT_CHAPTER_MAX_BYTES:
                    break
                warm_bytes[(src_k, ch_id, pref.index)] = bytes(raw)
                total_bytes += len(raw)
            return page_refs, warm_bytes

        worker = FnWorker(_preload_work, abandon=True)
        self._preload_worker = worker

        def finished(
            result,
            error,
            wk=worker,
            expected_book=(source_key, book_id),
            expected_key=key,
            expected_title=next_ch.title,
            is_ready=ready,
        ) -> None:
            if self._preload_worker is not wk:
                return
            self._preload_worker = None
            if self._preload_inflight == expected_key:
                self._preload_inflight = None
            release(wk)
            if self._db_section_shut:
                return
            if error is not None or not result:
                self._mark_preload_failed(expected_key)
                if self._reader is not None:
                    self._reader.set_next_chapter_prefetch("failed", title=expected_title)
                return
            page_refs, warm_bytes = result
            if not page_refs:
                self._mark_preload_failed(expected_key)
                if self._reader is not None:
                    self._reader.set_next_chapter_prefetch("failed", title=expected_title)
                return
            if self._item is None or (self._item.source, self._item.id) != expected_book:
                return
            if self._reader is None or self.stack.currentWidget() is not self._reader:
                return
            self._preloaded_chapter = (expected_key[0], expected_key[1], list(page_refs))
            self._preloaded_pages_bytes = dict(warm_bytes)
            self._preloaded_offline = bool(is_ready)
            self._reader.set_next_chapter_prefetch(
                "ready",
                title=expected_title,
                page_count=len(page_refs),
                warmed_pages=len(warm_bytes),
            )

        QObject.connect(worker, SIGNAL("done(PyObject,PyObject)"), self, finished, Qt.QueuedConnection)
        worker.start()

    def _gap_candidates(self, chapter: Chapter, step: int) -> list[Chapter]:
        """Collect ``chapter`` plus up to ``_WEBTOON_MAX_GAP_SKIPS`` subsequent chapters for WEBTOON gap recovery."""
        cands = [chapter]
        if step not in (-1, 1):
            return cands
        seq = self._active_read_chapters()
        cur = chapter
        for _ in range(_WEBTOON_MAX_GAP_SKIPS):
            nxt = self._neighbour(self._position(cur.id, seq), step, seq)
            if nxt is None or nxt.external_url:
                break
            cands.append(nxt)
            cur = nxt
        return cands

    def _open_chapter(self, chapter: Chapter, start: int | None = None, *, step: int = 0) -> None:
        item = self._item
        if item is None:
            return
        if chapter.external_url:
            QDesktopServices.openUrl(QUrl(chapter.external_url))
            self.detail_state.set("已在浏览器打开原站")
            return
        if not self._read_chapters and any(c.id == chapter.id for c in self._chapters):
            self._set_read_context(self._chapters, self._browse_chapter_page, self._browse_chapter_has_next)
        seen = self.store.progress(item.source, item.id)
        if start is None:
            start = self.saved_chapter_page(item.source, item.id, chapter.id)
        offline_target = self._resolve_offline_chapter(item.source, item.id, chapter.id)
        ready = offline_target is not None
        source = self.local if ready else self._source(item.source)
        target = offline_target if ready else chapter.id
        line = (
            self._reader.state
            if (self._reader is not None and self.stack.currentWidget() is self._reader)
            else self.detail_state
        )

        def done(payload, *, read_fn=None) -> None:
            actual_chapter, pages, skipped = payload
            if self._reader is not None:
                self._reader.flush()                      # (the old chapter: turned while the new one was loading)
            self._chapter, self._reading_local = actual_chapter, ready or item.source == "local"
            read_list = self._active_read_chapters()
            at = self._position(actual_chapter.id, read_list)
            credit = "" if item.source == "local" else self._source(item.source).title + (
                f" · {actual_chapter.group}" if actual_chapter.group else ""
            )
            style = self._source(item.source)
            self.stack.setCurrentWidget(self.reader)
            read_page = self._read_chapter_page if self._read_chapters else self._browse_chapter_page
            read_has_next = self._read_chapter_has_next if self._read_chapters else self._browse_chapter_has_next
            next_ch = self._neighbour(at, 1, read_list)
            has_prev = self._neighbour(at, -1, read_list) is not None or (item.source != "local" and read_page > 1)
            has_next = next_ch is not None or (item.source != "local" and read_has_next)
            next_title = next_ch.title if next_ch is not None else ""
            actual_cached = (
                item.source != "local"
                and (ready or self._resolve_offline_chapter(item.source, item.id, actual_chapter.id) is not None)
            )
            actual_caching = (
                False
                if (item.source == "local" or actual_cached)
                else self._is_chapter_caching(item.source, item.id, actual_chapter.id)
            )
            self._opening_chapter = True
            try:
                self.reader.open(
                    f"{actual_chapter.title} · {item.title}",
                    pages,
                    read_fn or source.read,
                    start=start,
                    mode=seen.mode if seen else getattr(style, "reading", "single"),
                    rtl=seen.rtl if seen else getattr(style, "right_to_left", False),
                    credit=credit,
                    has_prev=has_prev,
                    has_next=has_next,
                    spread_offset=self.store.spread_offset(item.source, item.id),
                    can_cache=(item.source != "local"),
                    is_cached=actual_cached,
                    is_caching=actual_caching,
                    next_chapter_title=next_title,
                )
            finally:
                self._opening_chapter = False
            if skipped > 0:
                self.reader.notice.setText(f"已自动跳过 {skipped} 个缺失章节")
                self.reader.notice.show()
            self.store.add(item)

        preloaded = self._preloaded_chapter
        if (
            preloaded is not None
            and preloaded[0] == item.source
            and preloaded[1] == chapter.id
            and preloaded[2]
            and self._preloaded_offline == ready
        ):
            pages = list(preloaded[2])
            warm = dict(self._preloaded_pages_bytes)
            self._cancel()
            self._clear_preload()
            self._again = lambda: self._open_chapter(chapter, start, step=step)
            line.set("")
            prefetched_read = None
            if warm:
                base_read = source.read
                ch_prefix = (item.source, chapter.id)

                def _prefetched_read(page_ref: PageRef, stop, _w=warm, _b=base_read, _p=ch_prefix) -> bytes:
                    hit = _w.pop((_p[0], _p[1], page_ref.index), None)
                    if hit is not None:
                        return hit
                    return _b(page_ref, stop)

                prefetched_read = _prefetched_read
            done((chapter, pages, 0), read_fn=prefetched_read)
            return

        self._clear_preload()
        allow_gap_skip = item.source == "webtoon" and not ready and step in (-1, 1)
        candidates = self._gap_candidates(chapter, step) if allow_gap_skip else [chapter]

        def work(stop):
            if not allow_gap_skip:
                pages_out = source.pages(target, stop)
                if not pages_out:
                    raise ComicError(f"章节「{chapter.title or chapter.id}」已失效或不存在，请从目录选择其他章节", "missing")
                return chapter, pages_out, 0
            last_err: ComicError | None = None
            for idx, cand in enumerate(candidates):
                try:
                    pages_out = source.pages(cand.id, stop)
                    if not pages_out:
                        raise ComicError(f"章节「{cand.title or cand.id}」已失效或不存在", "missing")
                    return cand, pages_out, idx
                except ComicError as e:
                    if e.kind in ("external", "missing") and idx + 1 < len(candidates):
                        last_err = e
                        continue
                    raise
            raise last_err or ComicError("这一话不能在这里看，可到原站看", "external")

        self._run(work, done, line, "正在打开…", lambda: self._open_chapter(chapter, start, step=step))

    def _position(self, chapter_id: str, chapters: list[Chapter] | None = None) -> int:
        seq = self._chapters if chapters is None else chapters
        return next((n for n, c in enumerate(seq) if c.id == chapter_id), -1)

    def _neighbour(self, at: int, step: int, chapters: list[Chapter] | None = None) -> Chapter | None:
        """The next readable chapter; another translation of the same number is skipped while there is a newer one."""
        seq = self._chapters if chapters is None else chapters
        if at < 0 or at >= len(seq):
            return None
        here = seq[at]
        n = at + step
        while 0 <= n < len(seq):
            c = seq[n]
            if not c.external_url and (not here.number or c.number != here.number):
                same = [x for x in seq if x.number and x.number == c.number and not x.external_url]
                return next((x for x in same if x.language == here.language and x.group == here.group),
                            next((x for x in same if x.language == here.language), c))
            n += step
        return None

    def _pick_boundary_chapter(self, chapters: list[Chapter], step: int, ref: Chapter | None) -> Chapter | None:
        readable = [c for c in chapters if not c.external_url]
        if not readable:
            return None
        edge = readable[0] if step > 0 else readable[-1]
        if ref is None or not edge.number:
            return edge
        same = [c for c in readable if c.number == edge.number]
        return next(
            (c for c in same if c.language == ref.language and c.group == ref.group),
            next((c for c in same if c.language == ref.language), edge),
        )

    def _step_chapter(self, step: int) -> None:
        target = self._adjacent_chapter(step)
        if target is not None:
            self._open_chapter(target, start=0, step=step)
            return
        item = self._item
        if item is None or item.source == "local":
            return
        cur_read_page = self._read_chapter_page if self._read_chapters else self._browse_chapter_page
        cur_read_has_next = self._read_chapter_has_next if self._read_chapters else self._browse_chapter_has_next
        next_page = cur_read_page + (1 if step > 0 else -1)
        if (step > 0 and not cur_read_has_next) or (step < 0 and next_page < 1):
            return
        ref = self._chapter
        source = self._source(item.source)
        line = (
            self._reader.state
            if (self._reader is not None and self.stack.currentWidget() is self._reader)
            else self.detail_state
        )

        def done(result) -> None:
            picked = self._pick_boundary_chapter(result.chapters, step, ref)
            if picked is None:
                line.set("相邻分页没有可在这里阅读的章节")
                return
            self._set_read_context(result.chapters, result.page, result.has_next)
            self._open_chapter(picked, start=0, step=step)

        self._run(
            lambda stop: source.chapters(item.id, next_page, stop),
            done,
            line,
            "正在读取相邻章节…",
            lambda: self._step_chapter(step),
        )

    def _on_spread_offset_changed(self, enabled: bool) -> None:
        if self._item is not None:
            self.store.set_spread_offset(self._item.source, self._item.id, enabled)

    def _save_progress(self, page: int, pages: int, mode: str, rtl: bool) -> None:
        if self._item is not None and self._chapter is not None:
            self.store.save_progress(self._item.source, self._item.id, self._chapter.id, self._chapter.title, page, pages, mode, rtl)
            self._remember_chapter_page(self._item.source, self._item.id, self._chapter.id, page)

    def _close_reader(self) -> None:
        self._cancel()
        self._clear_preload()
        if self._reader is not None:
            self._reader.state.set("")
            self._reader.shut()
        self.stack.setCurrentIndex(1)
        self._refresh_states()
        self.list.setFocus()

    def hideEvent(self, e) -> None:  # noqa: N802
        self._hide_popups()
        self._preload_defer_timer.stop()
        if self._reader is not None:
            self._reader.flush()
            self._reader._save.stop()
            self._reader.canvas._resized.stop()
        super().hideEvent(e)

    def closeEvent(self, e) -> None:  # noqa: N802
        self.shutdown()
        super().closeEvent(e)
