"""搜索 → 结果列表 → 每行右侧“下载”。音乐与电子书页面共用。

页面只做三件事：把关键词交给检索控制器、按关联度列出结果、点击“下载”后
列出这一项实际可选的文件（音质/格式、大小和获取条件），选中即交给主窗口入队。
只有一个可选文件时直接入队。没有来源管理面板，也没有二次确认。
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, replace
import logging
from pathlib import PurePosixPath
import re
import time
import unicodedata

import shiboken6
from PySide6.QtCore import QEvent, QPoint, QTimer, Qt, Signal
from PySide6.QtWidgets import (QAbstractItemView, QComboBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
                               QMenu, QPushButton, QSizePolicy, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

from ..core.aggregation_models import CatalogItem, DownloadOption, SearchPage

MAX_ROWS = 300
MAX_FILES = 50          # 一次选择最多入队的文件数（专辑按曲目分别保存）
MAX_MENU_ROWS = 24      # 菜单里最多列出的可选文件
RESOLVED_TTL = 600      # 已读取的文件列表在这段时间内可直接复用（秒）
_LOG = logging.getLogger('cozone.gui')
_SEPARATORS = re.compile(r'[\W_]+', re.UNICODE)


def _valid(obj):
    return obj is not None and shiboken6.isValid(obj)


def size_text(value):
    if not value:
        return ''
    amount = float(value)
    for unit in ('B', 'KB', 'MB', 'GB'):
        if amount < 1024 or unit == 'GB':
            return f'{int(amount)} B' if unit == 'B' else f'{amount:.1f} {unit}'
        amount /= 1024
    return ''


def condition_text(option, *, supported=True):
    """这一个文件为什么不能直接保存。"""
    if option.availability == 'needs_auth':
        return '需要登录或会员'
    if option.drm or option.availability == 'protected':
        return '受版权保护'
    if option.availability == 'preview':
        return '仅试听/预览'
    if option.availability == 'public' and not supported:
        return '格式暂不支持保存'
    if option.availability == 'public':
        return '来源未提供文件地址'
    return '当前不可下载'


def _blocked_reason(options):
    if any(o.availability == 'needs_auth' for o in options):
        return '需要登录或付费，无法直接下载'
    if any(o.drm or o.availability == 'protected' for o in options):
        return '受版权保护，无法下载'
    if any(o.availability == 'preview' for o in options):
        return '来源只提供试听/预览'
    notes = {o.note.strip()[:160] for o in options
             if o.availability == 'unavailable' and o.note.strip()}
    if len(notes) == 1:
        return notes.pop()
    return '来源没有可直接下载的文件'


@dataclass(frozen=True)
class Choice:
    """下载菜单里的一行。``options`` 为空表示只说明条件、不可选择。"""
    label: str
    options: tuple = ()
    submenu: str = ''
    per_track: bool = False     # 专辑/合集里的文件：保存时用“曲目 - 作品”命名


# ---- 关联度 ----
def _norm(text):
    return _SEPARATORS.sub(' ', unicodedata.normalize('NFKC', str(text or '')).lower()).strip()


def _bigrams(text):
    flat = text.replace(' ', '')
    return {flat[i:i + 2] for i in range(len(flat) - 1)} or ({flat} if flat else set())


def relevance(query, item, noise=()):
    """关键词与一条结果的关联度；越大越靠前。只看标题、作者、专辑。"""
    wanted = _norm(query)
    if not wanted:
        return 0.0
    title, who, album = _norm(item.title), _norm(' '.join(item.creators)), _norm(item.album)
    terms = wanted.split()
    flat_title = title.replace(' ', '')
    # 关键词里写了作者时（“歌手 歌名”），作者栏对得上的那部分不必再出现在标题里。
    phrases = {wanted.replace(' ', ''), ''.join(term for term in terms if term not in who)} - {''}
    score = max((100 if flat_title == phrase else 60 if flat_title.startswith(phrase)
                 else 45 if phrase in flat_title else 0) for phrase in phrases)
    matched = covered = 0
    for term in terms:
        if term in title:
            score += 20
            covered += len(term)
        elif term in who:
            score += 18
        elif term in album:
            score += 6
        else:
            continue
        matched += 1
    if matched == len(terms):
        score += 30
    grams = _bigrams(wanted)
    haystack = (title + who + album).replace(' ', '')
    score += 40 * sum(gram in haystack for gram in grams) / len(grams)
    # 标题里与关键词无关的部分越多，越靠后。
    score -= min(15.0, max(0, len(flat_title) - covered) / 4)
    score -= min(30, 10 * sum(word in title and word not in wanted for word in noise))
    return score


class SimpleCollectionWorkspace(QWidget):
    download_requested = Signal(object)
    status_message = Signal(str)
    search_status = Signal(str)
    results_updated = Signal(int)
    # 主窗口仍会连接这两个信号；简化后的页面不再发出它们。
    manage_sources_requested = Signal()
    connect_source_requested = Signal(str)

    KIND = ''
    OBJECT_NAME = ''
    PLACEHOLDER = ''
    COLUMNS = ()
    NOISE_WORDS = ()         # 标题里出现、但关键词里没有时降低关联度的词
    FILTERS = ()             # ((键, 名称), ...)：结果表上方按歌手/来源筛选
    ACTION = '下载'          # 行右侧按钮的名字（状态提示里用）
    ACTION_HINT = '：选择文件并下载'
    V3_TITLE = ''            # v0.54 P4: V01+ 页头标题（仅 OG_UI_V3=1 时显示）
    V3_DESC = ''             # V01+ 页头说明
    auto_confirm = True      # 在页面上选定文件即视为确认，主窗口不再弹确认框
    lossless_only = False
    provider_filter = ()     # 为空 = 搜索全部来源；自检用它限定单一来源
    confirmation_notes = ()

    def __init__(self, parent=None, *, controller=None, confirm_downloads=None, connection_presets=(),
                 embedded_in_discover=False):
        super().__init__(parent)
        self._embedded = bool(embedded_in_discover)
        self.setObjectName(self.OBJECT_NAME)
        if controller is None:
            from .aggregation_controller import AggregationController
            controller = AggregationController(self.KIND, parent=self)
        self.controller = controller
        self._confirm_downloads = confirm_downloads
        self.closed = False
        self._generation = 0
        self._op = ''            # '' | 'search' | 'detail' | 'choose'
        self._current = ''       # 正在解析或正在选择的条目 key
        self._queue = deque()
        self._items = {}         # key -> CatalogItem（按显示顺序）
        self._buttons = {}       # key -> QPushButton
        self._resolved = {}      # key -> (读取时间, 文件列表)
        self._menu = None        # 正在显示的选择菜单；菜单对象本身只建一次、反复使用
        self._menu_choices = ()
        self._menu_widget = None
        self._submenus = {}
        self._search_note = ''
        self._all_items = ()
        self._filter_boxes = {}
        self._build_ui()
        self._connections = ((controller.search_finished, self._on_search_finished),
                             (controller.detail_finished, self._on_detail_finished),
                             (controller.failed, self._on_failed))
        for signal, slot in self._connections:
            signal.connect(slot)

    # ---- 供主窗口读取的最小契约 ----
    @property
    def generation(self):
        return self._generation

    def reset_context(self):
        """来源或网络设置变化：旧结果作废。"""
        if self.closed:
            return
        self._cancel_pending()
        self._show_items(())
        self._set_status('设置已更新，请重新搜索。')
        self.search_status.emit('idle')

    def close_workspace(self):
        if self.closed:
            return
        self.closed = True
        self._queue.clear()
        self._close_menu()
        self._op = self._current = ''
        for signal, slot in self._connections:
            try:
                signal.disconnect(slot)
            except (RuntimeError, TypeError):
                pass
        try:
            self.controller.close()
        except (RuntimeError, ReferenceError):
            pass

    def closeEvent(self, event):  # noqa: N802
        self.close_workspace()
        super().closeEvent(event)

    # ---- 界面 ----
    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        import os
        if self._embedded:
            layout.setContentsMargins(4, 2, 4, 2)
            layout.setSpacing(8)
        elif os.environ.get("OG_UI_V3", "") == "1":
            layout.setContentsMargins(16, 14, 16, 12)
            layout.setSpacing(12)
            if self.V3_TITLE:
                layout.addWidget(self._build_v3_header())
        bar = QHBoxLayout()
        self.query_edit = QLineEdit(self)
        self.query_edit.setObjectName(self.KIND + 'Query')
        self.query_edit.setAccessibleName(self.PLACEHOLDER)
        self.query_edit.setMaxLength(256)
        self.query_edit.setClearButtonEnabled(True)
        self.search_button = QPushButton('搜索', self)
        self.search_button.setDefault(True)
        if self._embedded:
            from .studio.theme import studio_theme as _st

            self.query_edit.setFixedHeight(36)
            self.search_button.setFixedHeight(36)
            self.search_button.setProperty('tier', 'primary')
            self.search_button.setIcon(_st.icon('search', 'accent_fg', 14))
            self.search_button.style().unpolish(self.search_button)
            self.search_button.style().polish(self.search_button)
        bar.addWidget(self.query_edit, 1)
        bar.addWidget(self.search_button)
        layout.addLayout(bar)
        if self.FILTERS:
            filters = QHBoxLayout()
            for key, label in self.FILTERS:
                filters.addWidget(QLabel(label + '：', self))
                combo = QComboBox(self)
                combo.setObjectName(self.KIND + 'Filter' + key.title())
                combo.setMinimumContentsLength(14)
                combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
                combo.currentIndexChanged.connect(self._filters_changed)
                filters.addWidget(combo)
                self._filter_boxes[key] = combo
            filters.addStretch(1)
            layout.addLayout(filters)
        self.results_table = QTableWidget(0, len(self.COLUMNS) + 1, self)
        self.results_table.setObjectName(self.KIND + 'Results')
        self.results_table.setHorizontalHeaderLabels((*self.COLUMNS, ''))
        self.results_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.results_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.results_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.results_table.setAlternatingRowColors(False)
        self.results_table.setShowGrid(False)
        self.results_table.setProperty('chromeless', True)
        self.results_table.setWordWrap(False)
        self.results_table.verticalHeader().hide()
        self.results_table.verticalHeader().setDefaultSectionSize(36)
        header = self.results_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.Stretch)
        for column in range(1, len(self.COLUMNS)):
            header.setSectionResizeMode(column, QHeaderView.Interactive)
            self.results_table.setColumnWidth(column, 170)
        header.setSectionResizeMode(len(self.COLUMNS), QHeaderView.Fixed)
        self.results_table.setColumnWidth(len(self.COLUMNS), 110)
        self._results_stack = None
        self._empty_state = None
        if self._embedded:
            from PySide6.QtWidgets import QStackedWidget
            from .studio.widgets import EmptyState

            icon_name = getattr(self, 'EMPTY_ICON', 'inbox')
            empty_title = getattr(self, 'EMPTY_TITLE', f'输入关键词搜索{self.V3_TITLE or "资源"}')
            empty_sub = getattr(self, 'EMPTY_SUB', self.V3_DESC or '点击搜索后将列出匹配的公开来源结果')
            self._results_stack = QStackedWidget(self)
            self._empty_state = EmptyState(
                empty_title,
                empty_sub,
                icon_name=icon_name,
                parent=self._results_stack,
            )
            self._results_stack.addWidget(self._empty_state)
            self._results_stack.addWidget(self.results_table)
            self._results_stack.setCurrentWidget(self._empty_state)
            layout.addWidget(self._results_stack, 1)
        else:
            layout.addWidget(self.results_table, 1)
        self.status_label = QLabel(f'输入关键词后回车搜索，点击结果右侧的“{self.ACTION}”。', self)
        self.status_label.setTextFormat(Qt.PlainText)
        self.status_label.setWordWrap(True)
        self.status_label.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Minimum)
        self.status_label.setMinimumHeight(max(24, self.status_label.fontMetrics().height() + 6))
        if self._embedded:
            self.status_label.setProperty('role', 'muted')
            self.status_label.style().unpolish(self.status_label)
            self.status_label.style().polish(self.status_label)
        layout.addWidget(self.status_label)
        self.search_button.clicked.connect(self.search)
        self.query_edit.returnPressed.connect(self.search)
        self.results_table.cellDoubleClicked.connect(self._row_double_clicked)

    def _build_v3_header(self):
        from PySide6.QtGui import QFont
        head = QWidget(self)
        head.setObjectName(self.KIND + "V3Header")
        lay = QVBoxLayout(head)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(3)
        title = QLabel(self.V3_TITLE, head)
        tf = QFont(title.font())
        tf.setPointSizeF(tf.pointSizeF() + 4)
        tf.setWeight(QFont.Weight.DemiBold)
        title.setFont(tf)
        lay.addWidget(title)
        self._v3_title_label = title
        self._v3_desc_label = None
        if self.V3_DESC:
            desc = QLabel(self.V3_DESC, head)
            desc.setWordWrap(True)
            lay.addWidget(desc)
            self._v3_desc_label = desc
        self._recolour_v3_header()
        return head

    def _recolour_v3_header(self):
        if getattr(self, "_recolouring_v3", False):
            return
        self._recolouring_v3 = True
        try:
            from . import theme
            title = getattr(self, "_v3_title_label", None)
            if _valid(title):
                t_css = f"color: {theme.token_hex('text')}; background: transparent;"
                if title.styleSheet() != t_css:
                    title.setStyleSheet(t_css)
            desc = getattr(self, "_v3_desc_label", None)
            if _valid(desc):
                d_css = f"color: {theme.token_hex('muted')}; background: transparent;"
                if desc.styleSheet() != d_css:
                    desc.setStyleSheet(d_css)
        finally:
            self._recolouring_v3 = False

    def changeEvent(self, event):  # noqa: N802
        super().changeEvent(event)
        if (getattr(self, "_v3_title_label", None) is not None
                and not getattr(self, "_recolouring_v3", False)
                and event.type() in (QEvent.PaletteChange, QEvent.ApplicationPaletteChange, QEvent.StyleChange)):
            self._recolour_v3_header()

    def _set_status(self, text):
        if self.closed or not _valid(self):
            return
        text = str(text)[:600]
        self.status_label.setText(text)
        self.status_message.emit(text[:500])

    def _show_items(self, items):
        self._items = {item.key: item for item in items}
        self._buttons = {}
        self._resolved = {}
        table = self.results_table
        table.setRowCount(0)
        table.setRowCount(len(self._items))
        if getattr(self, '_results_stack', None) is not None and getattr(self, '_empty_state', None) is not None:
            show_table = bool(self._items) or bool(getattr(self, '_playlist_mode', False))
            if not show_table and getattr(self, '_has_searched', False):
                self._empty_state.set_content(
                    '未找到匹配结果',
                    '尝试更换关键词，或点击上方来源按钮启用更多公开源',
                )
            self._results_stack.setCurrentWidget(table if show_table else self._empty_state)
        providers = {info.id: info.name for info in getattr(self.controller, 'provider_infos', ())}
        for row, item in enumerate(self._items.values()):
            values = self._row_values(item, providers.get(item.provider_id, item.provider_id))
            for column, value in enumerate(values):
                cell = QTableWidgetItem(str(value))
                cell.setToolTip(str(value))
                table.setItem(row, column, cell)
            button = QPushButton('下载', table)
            button.setObjectName(self.KIND + 'RowDownload')
            button.setFixedHeight(26)
            button.setProperty('tier', 'subtle')
            button.setCursor(Qt.PointingHandCursor)
            button.setToolTip('列出可选的音质/格式并下载')
            button.clicked.connect(lambda _checked=False, key=item.key: self.download(key))
            table.setCellWidget(row, len(self.COLUMNS), button)
            button.style().unpolish(button)
            button.style().polish(button)
            self._buttons[item.key] = button
        self.results_updated.emit(len(self._items))

    # ---- 结果筛选（歌手 / 来源） ----
    def _provider_names(self):
        return {info.id: info.name for info in getattr(self.controller, 'provider_infos', ())}

    def _filter_text(self, item, key):
        if key == 'artist':
            return '、'.join(item.creators) or '未知歌手'
        if key == 'source':
            return self._provider_names().get(item.provider_id, item.provider_id)
        return ''

    def _populate_filters(self, items):
        if not self.FILTERS:
            return
        names = self._provider_names()
        for key, label in self.FILTERS:
            combo = self._filter_boxes.get(key)
            if combo is None:
                continue
            combo.blockSignals(True)
            combo.clear()
            combo.addItem('全部' + label, '')
            if key == 'source':
                values = sorted(set(names.values()))
            else:
                values = sorted({self._filter_text(item, key) for item in items
                                 if self._filter_text(item, key)})
            for value in values:
                combo.addItem(value, value)
            combo.setCurrentIndex(0)
            combo.blockSignals(False)

    def _filtered(self, items):
        result = list(items)
        for key, combo in self._filter_boxes.items():
            value = combo.currentData() or ''
            if value:
                result = [item for item in result if self._filter_text(item, key) == value]
        return result

    def _filters_changed(self, *_args):
        if self.closed or not _valid(self):
            return
        shown = self._filtered(self._all_items)
        self._show_items(shown)
        if self._all_items:
            self._set_status(f'筛选结果 {len(shown)} / {len(self._all_items)} 项。')

    def _mark(self, key, text, *, enabled=False, tip=''):
        button = self._buttons.get(key)
        if _valid(button):
            button.setText(text)
            button.setEnabled(enabled)
            button.setToolTip(tip)

    def _row_double_clicked(self, row, _column):
        keys = tuple(self._items)
        if 0 <= row < len(keys):
            button = self._buttons.get(keys[row])
            if _valid(button) and button.isEnabled():
                self.download(keys[row])

    # ---- 子类钩子 ----
    def _row_values(self, item, provider_name):
        raise NotImplementedError

    def _accept(self, item):
        return True

    def _rank(self, item):
        """关联度相同时的来源先后；数字小的在前。"""
        return 0

    def _choices(self, item, options):
        """把来源返回的文件整理成菜单行：推荐项排第一，不可下载的说明条件。"""
        raise NotImplementedError

    # ---- 搜索 ----
    def _cancel_pending(self):
        self._generation += 1
        self._queue.clear()
        self._close_menu()
        self._op = self._current = ''
        try:
            self.controller.cancel()
        except (RuntimeError, ReferenceError):
            pass

    def search(self):
        if self.closed:
            return
        query = self.query_edit.text().strip()
        if not query:
            self._set_status('请输入关键词。')
            return
        self._cancel_pending()
        self._show_items(())
        self._all_items = ()
        self._populate_filters(())
        self._search_note = ''
        try:
            self.controller.search(query, provider_ids=tuple(self.provider_filter))
        except Exception as error:  # noqa: BLE001 - 控制器给出的都是面向用户的短句
            _LOG.warning('%s 搜索未能开始：%s', self.KIND, error)
            self._set_status(f'搜索未能开始：{error}')
            self.search_status.emit('failed')
            return
        self._op = 'search'
        self._has_searched = True
        self.search_button.setEnabled(False)
        self._set_status('正在搜索全部来源…')
        self.search_status.emit('searching')

    def _is_current(self, operation, request_id):
        return (not self.closed and self._op == operation
                and request_id == getattr(self.controller, 'generation', request_id))

    def _on_search_finished(self, request_id, pages):
        if not self._is_current('search', request_id):
            return
        self._op = ''
        self.search_button.setEnabled(True)
        query = self.query_edit.text()
        ranked, sources = [], 0
        for page in pages if isinstance(pages, (tuple, list)) else ():
            if not isinstance(page, SearchPage):
                continue
            kept = [item for item in page.items if isinstance(item, CatalogItem)
                    and item.kind == self.KIND and not item.redacted and self._accept(item)]
            sources += bool(kept)
            for position, item in enumerate(kept):
                # 关联度高的在前；相同时先看来源先后，再保留来源自己的顺序。
                ranked.append((-round(relevance(query, item, self.NOISE_WORDS), 3), self._rank(item),
                               position, len(ranked), item))
        ranked.sort(key=lambda row: row[:4])
        merged = [row[4] for row in ranked[:MAX_ROWS]]
        self._all_items = tuple(merged)
        self._populate_filters(self._all_items)
        shown = self._filtered(self._all_items)
        self._show_items(shown)
        note = f'（{self._search_note}）' if self._search_note else ''
        if self._search_note and not pages:
            self.search_status.emit('failed')
            self._set_status('搜索失败，来源暂时无法连接，可重试。')
            return
        self.search_status.emit('partial' if self._search_note else 'ready')
        if shown:
            self._set_status(f'找到 {len(shown)} 项（{sources} 个来源，按关联度排序）。'
                             f'点击右侧“{self.ACTION}”{self.ACTION_HINT}。{note}')
        elif merged:
            self._set_status(f'共 {len(merged)} 项，当前筛选没有匹配结果。' + note)
        else:
            self._set_status('没有找到结果，换个关键词试试。' + note)

    # ---- 下载 ----
    def download(self, key):
        if self.closed or key not in self._items or key == self._current or key in self._queue:
            return
        self._queue.append(key)
        self._mark(key, '排队中…')
        self._pump()

    def _pump(self):
        while not self.closed and not self._op and self._queue:
            key = self._queue.popleft()
            item = self._items.get(key)
            if item is None:
                continue
            cached = self._resolved.get(key)
            if cached is not None and time.monotonic() - cached[0] < RESOLVED_TTL:
                self._submit(item, cached[1])   # 刚读取过：直接再给出选项
                continue
            try:
                self.controller.detail(item)
            except Exception as error:  # noqa: BLE001
                _LOG.warning('%s 解析未能开始：%s', self.KIND, error)
                self._mark(key, '重试', enabled=True, tip=str(error)[:300])
                self._set_status(f'{item.title}：{error}')
                continue
            self._op, self._current = 'detail', key
            self._mark(key, '读取中…')
            self._set_status(f'正在读取可下载的文件：{item.title}')

    def _on_detail_finished(self, request_id, item_key, options):
        if not self._is_current('detail', request_id) or item_key != self._current:
            return
        key, self._op, self._current = self._current, '', ''
        item = self._items.get(key)
        if item is not None:
            options = tuple(o for o in (options if isinstance(options, (tuple, list)) else ())
                            if isinstance(o, DownloadOption)
                            and (o.provider_id, o.item_id) == (item.provider_id, item.item_id))
            self._resolved[key] = (time.monotonic(), options)
            self._submit(item, options)
        self._pump()

    def _submit(self, item, options):
        try:
            choices = tuple(self._choices(item, options))
        except ValueError:
            choices = ()
        usable = [choice for choice in choices if choice.options]
        if not usable:
            reason = _blocked_reason(options)
            self._mark(item.key, '无法下载', tip=reason)
            self._set_status(f'{item.title}：{reason}。')
        elif len(choices) == 1:
            self._enqueue(item, usable[0])      # 只有一个文件：不必再选
        else:
            self._open_menu(item, choices)

    # ---- 音质/格式选择 ----
    def _menu_object(self):
        """同一个菜单反复使用（每次清空重填），不在每次选择后销毁重建。"""
        if self._menu_widget is None:
            menu = self._menu_widget = QMenu(self)
            menu.setObjectName(self.KIND + 'DownloadMenu')
            menu.triggered.connect(self._menu_chosen)
            menu.aboutToHide.connect(self._menu_hidden)
        return self._menu_widget

    def _open_menu(self, item, choices):
        menu = self._menu_object()
        menu.clear()
        for submenu in self._submenus.values():
            submenu.clear()
        attached = set()
        for index, choice in enumerate(choices):
            target = menu
            if choice.submenu:
                target = self._submenus.get(choice.submenu)
                if target is None:
                    target = self._submenus[choice.submenu] = QMenu(choice.submenu, menu)
                if choice.submenu not in attached:
                    attached.add(choice.submenu)
                    menu.addMenu(target)
            action = target.addAction(choice.label.replace('&', '&&'))
            action.setData(index)
            action.setEnabled(bool(choice.options))
        self._menu_choices = tuple(choices)
        self._menu, self._op, self._current = menu, 'choose', item.key
        self._mark(item.key, '选择…')
        self._set_status(f'{item.title}：请选择要下载的音质/格式。')
        button = self._buttons.get(item.key)
        if _valid(button) and button.isVisible():
            point = button.mapToGlobal(QPoint(button.width() - menu.sizeHint().width(), button.height()))
        else:
            point = self.results_table.mapToGlobal(self.results_table.rect().center())
        menu.popup(point)

    def _menu_chosen(self, action):
        index, choices = action.data(), self._menu_choices
        if (self._menu is not None and type(index) is int and 0 <= index < len(choices)
                and choices[index].options):
            self._menu_done(self._current, choices[index])

    def _menu_hidden(self):
        # Qt 先发“隐藏”再发“选中”，所以延一拍再判断是不是“没选就关掉了”。
        if self._menu is not None:
            key = self._current
            QTimer.singleShot(0, self, lambda: self._menu_done(key))

    def _menu_done(self, key, chosen=None):
        """菜单关闭：选了就入队，没选就把按钮还原。"""
        if self._menu is None or key != self._current or self._op != 'choose':
            return
        menu, self._menu, self._menu_choices = self._menu, None, ()
        self._op = self._current = ''
        if _valid(menu) and menu.isVisible():
            menu.hide()
        item = self._items.get(key)
        if item is not None and not self.closed:
            if chosen is not None:
                self._enqueue(item, chosen)
            else:
                self._mark(key, '下载', enabled=True, tip='列出可选的音质/格式并下载')
                self._set_status(f'未选择，已取消：{item.title}')
        self._pump()

    def _close_menu(self):
        menu, self._menu, self._menu_choices = self._menu, None, ()
        if _valid(menu) and menu.isVisible():
            menu.hide()

    def _enqueue(self, item, choice):
        chosen = tuple(choice.options)[:MAX_FILES]
        if choice.per_track or len(chosen) > 1:
            # 专辑/合集：每个文件用“曲目 - 作品”命名，保存后能分清。
            def named(option):
                track = PurePosixPath(option.title.replace('\\', '/')).stem.strip() if option.title else ''
                title = f'{track} - {item.title}' if track and track != item.title else item.title
                return replace(item, title=title[:1000])
            selection = tuple((named(option), option) for option in chosen)
        else:
            selection = ((item, chosen[0]),)
        if not selection:
            return False
        try:
            accepted = self._confirm_downloads(selection) is True if self._confirm_downloads else True
        except Exception:  # noqa: BLE001
            _LOG.exception('%s 下载提交失败', self.KIND)
            accepted = False
        if not accepted or self.closed or not _valid(self):
            self._mark(item.key, '重试', enabled=True, tip='未能加入下载队列')
            self._set_status(f'{item.title}：未能加入下载队列，请重试。')
            return False
        for pair in selection:
            self.download_requested.emit(pair)
        self._mark(item.key, '已加入', tip='已加入下载队列：' + choice.label)
        self._set_status(f'已加入下载队列：{item.title}（{choice.label}）。进度见“下载”页。')
        return True

    def _on_failed(self, request_id, message):
        if self.closed:
            return
        if self._is_current('detail', request_id):
            key, self._op, self._current = self._current, '', ''
            item = self._items.get(key)
            self._mark(key, '重试', enabled=True, tip=str(message)[:300])
            if item is not None:
                self._set_status(f'{item.title}：{str(message)[:400]}')
            self._pump()
        elif self._is_current('search', request_id):
            # 部分来源失败不影响其它来源的结果；search_finished 随后仍会到达。
            self._search_note = '部分来源暂时连接不上'


__all__ = ['Choice', 'SimpleCollectionWorkspace', 'MAX_FILES', 'MAX_MENU_ROWS', 'MAX_ROWS',
           'condition_text', 'relevance', 'size_text']
