"""The 漫画 section of the portal (v0.93): shelf, MangaDex search, chapters and the reader.

Opening the section shows a catalogue; one click on a cover opens the reader.  Nothing is requested before the user
enters the section.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
import os
import weakref

from PySide6.QtCore import QRectF, QSize, Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices, QIcon, QPainter, QPainterPath, QPixmap
from PySide6.QtWidgets import (QAbstractItemView, QComboBox, QFileDialog, QFrame, QHBoxLayout, QLabel, QLineEdit,
                               QListView, QListWidget, QListWidgetItem, QMenu, QMessageBox, QPushButton, QStackedWidget,
                               QVBoxLayout, QWidget)

from ...core import comic_downloads
from ...core.comic_local import LocalSource
from ...core.comic_mangadex import LANGUAGES, MORE_RATINGS, RATINGS, MangaDexSource
from ...core.comic_models import Chapter, ComicItem, PageRef
from ...core.comic_store import ComicStore
from ...core.comic_webtoon import CATEGORIES, WebtoonSource
from ..qthreads import FnWorker, disconnect_all, release
from .comic_reader import ComicReader
from .db_section import DbSectionPage
from .section_kit import ElidedLabel, Pager, PictureQueue, StateLine, error_text
from .theme import studio_theme
from .widgets import EmptyState, PillSegment

KEY = "comic"
_COVER = QSize(128, 182)
_MAX_COVER_ICONS = 256
_SHORT_CHAPTER_PRELOAD_DELAY_MS = 150
_LANGUAGE_CHOICES = (("zh,zh-hk,en", "中文优先，含英文"), ("zh,zh-hk", "只看中文"), ("zh", "只看简体中文"), ("en", "只看英文"))
_LANGUAGE_NAMES = {"zh": "简体中文", "zh-hk": "繁体中文", "en": "英文", "ja": "日文"}
_DATA = Qt.UserRole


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

    def __init__(self, parent: QWidget | None = None, *, host: QWidget | None = None, store: ComicStore | None = None,
                 local=None, online=None, webtoon=None):
        super().__init__(parent)
        self.setObjectName("dbComicSection")
        self._host = host
        self.store = store or ComicStore()
        self.local = local or LocalSource()
        self.online = online or MangaDexSource(self._proxy)
        self.webtoon = webtoon or WebtoonSource(self._proxy)
        self._pages: dict[str, tuple[str, object]] = {}      # what each tab shows: (words, result)
        self._after_load: Callable[[], None] | None = None
        self._worker: FnWorker | None = None
        self._again: Callable[[], None] = lambda: None
        self._item: ComicItem | None = None
        self._chapters: list[Chapter] = []
        self._states: dict[str, comic_downloads.State] = {}
        self._chapter: Chapter | None = None
        self._reading_local = False
        self._query = ""
        self._cover_items: dict[tuple[str, str], list[QListWidgetItem]] = {}
        self._cover_icons: dict[tuple[str, str, int], QIcon] = {}
        self._preloaded_chapter: tuple[str, str, list[PageRef]] | None = None
        self._preloaded_offline = False
        self._preload_inflight: tuple[str, str] | None = None
        self._preload_worker: FnWorker | None = None
        self._preload_failed: set[tuple[str, str]] = set()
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
        self.reader = ComicReader(self)
        self.reader.back_requested.connect(self._close_reader)
        self.reader.state.retry.connect(lambda: self._again())
        self.reader.chapter_requested.connect(self._step_chapter)
        self.reader.progress.connect(self._save_progress)
        self.reader.page_changed.connect(self._on_reader_page_changed)
        self.reader.fullscreen_requested.connect(self.window_fullscreen_requested)
        self.stack.addWidget(self.reader)
        self._unbind_theme: Callable[[], None] | None = None
        self._bind_theme()
        self._apply_theme_styles()
        self._apply_filters()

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

    def _apply_theme_styles(self) -> None:
        div = studio_theme.token("divider")
        self._search_ico.setPixmap(studio_theme.pixmap("search", "subtle", 14))
        self.grid.setStyleSheet("QListWidget#comicPosterGrid { background: transparent; border: none; }")
        self.list.setStyleSheet(
            "QListWidget#comicChapterList { background: transparent; border: none; }"
            f"QListWidget#comicChapterList::item {{ border-bottom: 1px solid {div}; padding: 8px 10px; }}"
        )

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
        self.where = PillSegment([("webtoon", "WEBTOON"), ("online", "MangaDex"), ("shelf", "书架")], page)
        self.where.setFixedHeight(32)
        self.where.setStyleSheet("QFrame#studioSegmentBox QPushButton { padding: 0px 11px; }")
        for seg_btn in self.where._buttons.values():
            seg_btn.setMinimumHeight(24)
            seg_btn.setFixedHeight(26)
        self.where.changed.connect(self._show_where)
        row.addWidget(self.where, 0, Qt.AlignVCenter)
        row.addStretch(1)
        self.add_folder = self._button("添加文件夹", self._pick_folder)
        self.add_book = self._button("打开 CBZ / ZIP", self._pick_books)
        for b in (self.add_folder, self.add_book):
            b.setFixedHeight(32)
            row.addWidget(b, 0, Qt.AlignVCenter)

        # Unified 32px search bar integrating QLineEdit + primary search button
        self._search_box = QFrame(page)
        self._search_box.setObjectName("cinemaSearchBox")
        self._search_box.setFixedHeight(32)
        self._search_box.setMinimumWidth(220)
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
        self.search.setMinimumWidth(120)
        self.search.setFixedHeight(28)
        self.search.setStyleSheet("QLineEdit { background: transparent; border: none; padding: 0 4px 0 2px; }")
        self.search.returnPressed.connect(lambda: self._search(1))
        s_lay.addWidget(self.search, 1)
        self.search_button = self._button("搜索", lambda: self._search(1), primary=True, parent=self._search_box)
        self.search_button.setFixedSize(56, 26)
        self.search_button.setStyleSheet("QPushButton { padding: 0px 10px; border-radius: 7px; }")
        s_lay.addWidget(self.search_button, 0, Qt.AlignVCenter)
        row.addWidget(self._search_box, 1, Qt.AlignVCenter)

        self.category = QComboBox(page)
        for key, text in CATEGORIES:
            self.category.addItem(text, key)
        self.category.setAccessibleName("分类")
        self.category.setFixedHeight(32)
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
            combo.setStyleSheet("QComboBox { padding-top: 0px; padding-bottom: 0px; }")
            combo.setCurrentIndex(max(0, combo.findData(self.store.pref(pref))))
            combo.activated.connect(lambda _i, c=combo, k=pref: self._filter_changed(k, c.currentData()))
            row.addWidget(combo, 0, Qt.AlignVCenter)
        lay.addLayout(row)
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
        self.download_button = self._button("下载选中章节", self._download_selected)
        self.select_button = self._button("全选本页", lambda: self.list.selectAll())
        row.addWidget(self.read_button)
        row.addWidget(self.download_button)
        row.addWidget(self.select_button)
        row.addStretch(1)
        row.addWidget(self._button("刷新下载状态", self._refresh_states))
        self.refresh_button = row.itemAt(row.count() - 1).widget()
        lay.addLayout(row)
        self.list = QListWidget(page)
        self.list.setObjectName("comicChapterList")
        self.list.setFrameShape(QFrame.NoFrame)
        self.list.setProperty("chromeless", True)
        self.list.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.list.setAccessibleName("章节列表")
        self.list.itemActivated.connect(lambda i: self._open_chapter(i.data(_DATA)))
        lay.addWidget(self.list, 1)
        self.chapter_pager = Pager(page)
        self.chapter_pager.changed.connect(self._load_chapters)
        lay.addWidget(self.chapter_pager)
        self.stack.addWidget(page)

    # ------------------------------------------------------------ section protocol
    def on_enter(self, params: dict | None = None) -> None:
        if self.stack.currentIndex() == 0:
            last = self.store.pref("where", "webtoon")
            if last != self.where.current:
                self.where.set_current(last)
            self._show_where(self.where.current)
        (self.reader if self.stack.currentWidget() is self.reader else self.grid).setFocus()

    def on_leave(self) -> None:
        self._clear_preload()
        self.reader.flush()
        self.reader.canvas._resized.stop()
        self.reader.set_fullscreen(False)

    def handle_escape(self) -> bool:
        if self.stack.currentWidget() is self.reader:
            if not self.reader.handle_escape():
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
        if self._unbind_theme is not None:
            self._unbind_theme()
            self._unbind_theme = None
        self._cancel()
        self._clear_preload()
        self._cover_items.clear()
        self._cover_icons.clear()
        self.reader.shutdown()
        self.covers.close()
        for source in (self.online, self.webtoon):
            close = getattr(source, "close", None)
            if callable(close):
                close()

    # ------------------------------------------------------------ helpers
    def _settings(self):
        return getattr(getattr(self._host, "host", None), "s", None) or getattr(self._host, "s", None)

    def _proxy(self) -> str | None:
        fn = getattr(self._settings(), "proxy_for", None)
        return fn("sites") if callable(fn) else None

    def _source(self, key: str):
        return {"local": self.local, "webtoon": self.webtoon}.get(key, self.online)

    def _tab_source(self):
        return self.webtoon if self.where.current == "webtoon" else self.online

    def _cancel(self) -> None:
        w, self._worker = self._worker, None
        if w is not None:
            w.cancel()
            disconnect_all(w.done)
            release(w)

    def _run(self, fn, done, line: StateLine, text: str, again) -> None:
        """One foreground request at a time; a newer one replaces it."""
        self._cancel()
        self._again = again
        if line is self.state and self.body.currentWidget() is self.empty:
            line.set("")
        else:
            line.set(text)
        worker = FnWorker(fn, abandon=True)
        self._worker = worker

        def finished(result, error, wk=worker):
            if self._worker is not wk or self._db_section_shut:
                return
            self._worker = None
            release(wk)
            if error is not None:
                line.set(error_text(error, "打开失败，可重试"), retry=True)
                if line is self.state and self.body.currentWidget() is self.empty:
                    self._set_empty("暂时无法加载", "请检查网络或代理后点击上方重试")
            else:
                line.set("")
                done(result)

        worker.done.connect(finished, Qt.QueuedConnection)
        worker.start()

    # ------------------------------------------------------------ browse
    def _show_where(self, key: str) -> None:
        self._cancel()
        self.state.set("")
        self.store.set_pref("where", key)
        (self._show_shelf if key == "shelf" else self._show_online)()

    def _sync_bar(self) -> None:
        shelf = self.where.current == "shelf"
        for w in (self.add_folder, self.add_book):
            w.setVisible(shelf)
        for w in (self._search_box, self.search, self.search_button, self.credit):
            w.setVisible(not shelf)
        self.category.setVisible(self.where.current == "webtoon")
        for w in (self.language, self.rating):
            w.setVisible(self.where.current == "online")
        self.credit.setText("官方免费作品，来自 WEBTOON 繁体中文" if self.where.current == "webtoon"
                            else "作品信息与图片来自 MangaDex，翻译来自各汉化组")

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
        items = self.store.shelf()
        self._fill(items)
        if not items:
            self._set_empty("书架是空的", "看过的作品会自动放到这里，也可以添加本机的漫画文件夹或 CBZ")
        if self.store.problem:
            self.state.set(self.store.problem)

    def _show_online(self) -> None:
        self._sync_bar()
        known = self._pages.get(self.where.current)
        self._query = known[0] if known else ""
        self.search.setText(self._query)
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
        self.online.languages = tuple(str(self.language.currentData() or ",".join(LANGUAGES)).split(","))
        self.online.ratings = RATINGS + (MORE_RATINGS if self.rating.currentData() == "more" else ())

    def _filter_changed(self, key: str, value: str) -> None:
        self.store.set_pref(key, value)
        self._apply_filters()
        self._pages.pop("online", None)
        if self.where.current == "online":
            self._search(1)

    def _category_changed(self) -> None:
        self.webtoon.category = self.category.currentData()
        self.search.clear()
        self._search(1)

    def _search(self, page: int) -> None:
        if self.where.current == "shelf":
            return
        if page == 1:
            self._query = self.search.text().strip()
        self._load_page(page)

    def _load_page(self, page: int) -> None:
        text, tab, source = self._query, self.where.current, self._tab_source()
        if not self._pages.get(tab):
            self.grid.clear()
            self._cover_items.clear()
            self._set_empty("正在搜索…" if text else "正在加载…", "")

        def done(result) -> None:
            self._pages[tab] = (text, result)
            self._show_page(result)

        self._run(lambda stop: source.search(text, page, stop), done, self.state, "正在搜索…" if text else "正在加载…",
                  lambda: self._load_page(page))

    def _show_page(self, result) -> None:
        self._fill(result.items)
        self.grid.scrollToTop()
        self.pager.set(result.page, result.has_next)
        if not result.items:
            self._set_empty("没有找到", "换个关键词" if self.where.current == "webtoon" else "换个关键词，或在语言里选「中文优先，含英文」")

    def _grid_menu(self, at) -> None:
        row = self.grid.itemAt(at)
        if row is None:
            return
        item: ComicItem = row.data(_DATA)
        menu = QMenu(self)
        menu.addAction("开始或继续阅读", lambda: self._read_now(item))
        menu.addAction("查看章节", lambda: self._open_item(item))
        if self.store.on_shelf(item.source, item.id):
            menu.addAction("移出书架", lambda: self._drop_from_shelf(item))
        menu.exec(self.grid.viewport().mapToGlobal(at))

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
        self._cancel()
        self._clear_preload()
        self._after_load = self._read_or_continue if read else None
        self._item = item
        self._chapters, self._states = [], {}
        self.list.clear()
        self.name.set_full(item.title)
        self.about.setText("")
        self.cover.clear()
        local = item.source == "local"
        self.site_button.setText("打开所在文件夹" if local else "在原站打开")
        for w in (self.download_button, self.select_button, self.refresh_button):
            w.setVisible(item.source == "mangadex")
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
            return source.detail(item.id, stop), source.chapters(item.id, start, stop)

        self._offline_chapters()
        self._run(work, self._loaded, self.detail_state, "正在打开…", lambda: self._load(item))

    def _start_page(self, item: ComicItem) -> int:
        value = self.store.pref(f"chapter_page:{item.source}:{item.id}", "1") if item.source != "local" else "1"
        return int(value) if value.isdecimal() else 1

    def _offline_chapters(self) -> None:
        """Downloaded chapters are readable before (and without) any answer from the site."""
        item = self._item
        if item is None or item.source == "local":
            return
        rows = [Chapter(d.chapter, d.title, pages=d.pages) for d in self.store.downloads(item.id)]
        rows = [c for c in rows if comic_downloads.state(self.store, c.id).found]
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
        self._run(lambda stop: source.chapters(item.id, page, stop), self._chapters_done, self.detail_state, "正在读取章节…",
                  lambda: self._load_chapters(page))

    def _chapters_done(self, result) -> None:
        self.chapter_pager.set(result.page, result.has_next)
        if self._item.source != "local":
            self.store.set_pref(f"chapter_page:{self._item.source}:{self._item.id}", str(result.page))
        self._set_chapters(result.chapters)
        if not result.chapters:
            self.detail_state.set("这个语言没有章节，可在列表页换语言" if self._item.source == "mangadex" else "没有可看的章节")

    def _set_chapters(self, chapters: list[Chapter]) -> None:
        self._chapters = list(chapters)
        self.list.clear()
        for c in chapters:
            row = QListWidgetItem()
            row.setData(_DATA, c)
            self.list.addItem(row)
        self._refresh_states()

    def _refresh_states(self) -> None:
        local = self._item is not None and self._item.source == "local"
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
                s = self._states[c.id] = comic_downloads.state(self.store, c.id)
                parts.append({"ready": "已下载", "partial": f"已下载 {s.found}/{s.pages} 页",
                              "missing": "等待下载或文件已移走"}.get(s.state, ""))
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
        self._cancel()
        self._clear_preload()
        self._after_load = None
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

    # ------------------------------------------------------------ reading
    def _read_or_continue(self) -> None:
        seen = self.store.progress(self._item.source, self._item.id)
        if seen is not None:
            known = next((c for c in self._chapters if c.id == seen.chapter), None)
            self._open_chapter(known or Chapter(seen.chapter, seen.chapter_title, pages=seen.pages), start=seen.page)
            return
        first = next((c for c in self._chapters if not c.external_url), None)
        if first is not None:
            self._open_chapter(first)
        elif self._chapters:
            self.detail_state.set("这部作品的章节只能在原站看，双击章节会打开浏览器")

    def _clear_preload(self) -> None:
        self._preload_defer_timer.stop()
        w, self._preload_worker = self._preload_worker, None
        self._preload_inflight = None
        self._preloaded_chapter = None
        self._preloaded_offline = False
        self._preload_failed.clear()
        if w is not None:
            w.cancel()
            disconnect_all(w.done)
            release(w)

    def _adjacent_chapter(self, step: int) -> Chapter | None:
        if self._chapter is None:
            return None
        return self._neighbour(self._position(self._chapter.id), step)

    def _on_deferred_preload_timeout(self) -> None:
        pages = self.reader.canvas.pages
        if not pages:
            return
        self._maybe_start_next_chapter_preload(self.reader.canvas.current, len(pages))

    def _on_reader_page_changed(self, current: int, total: int) -> None:
        if self._db_section_shut or self._item is None or self._chapter is None:
            return
        if self.stack.currentWidget() is not self.reader or self._worker is not None:
            return
        if total <= 0 or current < max(0, total - 3):
            return
        if self._opening_chapter and current == 0 and total > 1:
            self._preload_defer_timer.start()
            return
        self._preload_defer_timer.stop()
        self._maybe_start_next_chapter_preload(current, total)

    def _maybe_start_next_chapter_preload(self, current: int, total: int) -> None:
        if self._db_section_shut or self._item is None or self._chapter is None:
            return
        if self.stack.currentWidget() is not self.reader or self._worker is not None:
            return
        if total <= 0 or current < max(0, total - 3):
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
            return
        self._clear_preload()
        offline = comic_downloads.state(self.store, next_ch.id) if source_key != "local" else None
        ready = offline is not None and offline.state == "ready"
        source = self.local if ready else self._source(source_key)
        target = offline.folder if ready else next_ch.id
        self._preload_inflight = key
        worker = FnWorker(lambda stop, src=source, tgt=target: src.pages(tgt, stop), abandon=True)
        self._preload_worker = worker

        def finished(
            result,
            error,
            wk=worker,
            expected_book=(source_key, book_id),
            expected_key=key,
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
                self._preload_failed.add(expected_key)
                return
            if self._item is None or (self._item.source, self._item.id) != expected_book:
                return
            if self.stack.currentWidget() is not self.reader:
                return
            self._preloaded_chapter = (expected_key[0], expected_key[1], list(result))
            self._preloaded_offline = bool(is_ready)

        worker.done.connect(finished, Qt.QueuedConnection)
        worker.start()

    def _open_chapter(self, chapter: Chapter, start: int | None = None) -> None:
        item = self._item
        if item is None:
            return
        if chapter.external_url:
            QDesktopServices.openUrl(QUrl(chapter.external_url))
            self.detail_state.set("已在浏览器打开原站")
            return
        seen = self.store.progress(item.source, item.id)
        if start is None:
            start = seen.page if seen is not None and seen.chapter == chapter.id else 0
        offline = comic_downloads.state(self.store, chapter.id) if item.source != "local" else None
        ready = offline is not None and offline.state == "ready"
        source = self.local if ready else self._source(item.source)
        target = offline.folder if ready else chapter.id
        line = self.reader.state if self.stack.currentWidget() is self.reader else self.detail_state

        def done(pages: list[PageRef]) -> None:
            self.reader.flush()                      # (the old chapter: turned while the new one was loading)
            self._chapter, self._reading_local = chapter, ready or item.source == "local"
            at = self._position(chapter.id)
            credit = "" if item.source == "local" else self._source(item.source).title + (f" · {chapter.group}" if chapter.group else "")
            style = self._source(item.source)
            self.stack.setCurrentWidget(self.reader)
            self._opening_chapter = True
            try:
                self.reader.open(f"{chapter.title} · {item.title}", pages, source.read, start=start,
                                 mode=seen.mode if seen else getattr(style, "reading", "single"),
                                 rtl=seen.rtl if seen else getattr(style, "right_to_left", False), credit=credit,
                                 has_prev=self._neighbour(at, -1) is not None, has_next=self._neighbour(at, 1) is not None)
            finally:
                self._opening_chapter = False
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
            self._cancel()
            self._clear_preload()
            self._again = lambda: self._open_chapter(chapter, start)
            line.set("")
            done(pages)
            return

        self._clear_preload()

        def work(stop):
            return source.pages(target, stop)

        self._run(work, done, line, "正在打开…", lambda: self._open_chapter(chapter, start))

    def _position(self, chapter_id: str) -> int:
        return next((n for n, c in enumerate(self._chapters) if c.id == chapter_id), -1)

    def _neighbour(self, at: int, step: int) -> Chapter | None:
        """The next readable chapter; another translation of the same number is skipped while there is a newer one."""
        if at < 0:
            return None
        here = self._chapters[at]
        n = at + step
        while 0 <= n < len(self._chapters):
            c = self._chapters[n]
            if not c.external_url and (not here.number or c.number != here.number):
                same = [x for x in self._chapters if x.number and x.number == c.number and not x.external_url]
                return next((x for x in same if x.language == here.language and x.group == here.group),
                            next((x for x in same if x.language == here.language), c))
            n += step
        return None

    def _step_chapter(self, step: int) -> None:
        target = self._adjacent_chapter(step)
        if target is not None:
            self._open_chapter(target, start=0)

    def _save_progress(self, page: int, pages: int, mode: str, rtl: bool) -> None:
        if self._item is not None and self._chapter is not None:
            self.store.save_progress(self._item.source, self._item.id, self._chapter.id, self._chapter.title, page, pages, mode, rtl)

    def _close_reader(self) -> None:
        self._cancel()
        self._clear_preload()
        self.reader.state.set("")
        self.reader.shut()
        self.stack.setCurrentIndex(1)
        self._refresh_states()
        self.list.setFocus()

    def hideEvent(self, e) -> None:  # noqa: N802
        self._preload_defer_timer.stop()
        self.reader._save.stop()
        self.reader.canvas._resized.stop()
        super().hideEvent(e)

    def closeEvent(self, e) -> None:  # noqa: N802
        self.shutdown()
        super().closeEvent(e)
