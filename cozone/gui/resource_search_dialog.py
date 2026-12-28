"""Embeddable native resource-search workbench; link actions stay inside the search workspace.

No import starts a controller, network operation, browser, subscription reader or
transfer session. Background HTTP functions receive only plain values and a stop
callable; their results cross a queued signal before touching any widget.
"""
from __future__ import annotations

from dataclasses import replace
from html import escape
import importlib
import time
from typing import Any

from PySide6.QtCore import QItemSelectionModel, QSize, QTimer, Qt, Signal, Slot
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QCheckBox, QComboBox,
    QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QHBoxLayout, QHeaderView,
    QLabel, QLineEdit, QMenu, QPlainTextEdit, QPushButton, QSizePolicy,
    QSpinBox, QSplitter, QTableView, QToolButton, QVBoxLayout, QWidget)

from .studio.theme import studio_theme
from ..core.resource_models import DEFAULT_SLOW_KIB, MAX_SOURCES, Catalog, ResourceHit, SearchOptions
# v0.43-style pure move: the catalog-sync cluster and its two pure state helpers live in
# resource_catalog_sync; the helpers are re-exported here (``X as X``) so existing imports
# (mw_resource_search) and ``resource_search_dialog.X`` keep working.
from .resource_catalog_sync import (
    ResourceCatalogSyncMixin,
    resource_catalog_state as resource_catalog_state,
    save_resource_catalog_state as save_resource_catalog_state,
)
from .resource_search_model import KEY_ROLE, ResourceSearchModel, format_size

_LAZY_EXPORTS: dict[str, tuple[str, str | None]] = {
    "ResourceSourcesDialog": (".resource_sources_dialog", "ResourceSourcesDialog"),
    "ResourceSourcesModel": (".resource_sources_dialog", "ResourceSourcesModel"),
}


def __getattr__(name: str) -> Any:
    g = globals()
    if name in g:
        return g[name]
    spec = _LAZY_EXPORTS.get(name)
    if spec is not None:
        mod_name, attr_name = spec
        mod = importlib.import_module(mod_name, __package__)
        return getattr(mod, attr_name) if attr_name else mod
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_LAZY_EXPORTS))

_STATE_LABELS = {"idle": "尚未搜索", "searching": "正在搜索", "resolving": "正在读取详情磁力", "paused": "已暂停",
    "fault": "清理未确认，已停止",
    "finished": "本轮完成", "cancelled": "已取消", "closed": "已关闭"}


def _label(text, parent=None):
    result = QLabel(text, parent)
    result.setTextFormat(Qt.PlainText)
    return result


def reconcile_resource_sources(current, saved, provenance=None):
    """Keep saved source slots and independent additions across software updates."""
    from ..core.resource_rules import additional_source_ids
    from ..core.resource_store import reconcile_catalog_sources

    return reconcile_catalog_sources(current, saved, provenance, additional_ids=additional_source_ids())


class ResourceSearchWidget(ResourceCatalogSyncMixin, QWidget):
    proxy_requested = Signal()
    search_status = Signal(str)
    # v0.44 direct download: the widget only emits the explicit selection; the main-window bridge
    # owns the gate check, the single confirmation and the scheduler admission (no queue here).
    download_requested = Signal(object, int)  # (tuple[ResourceHit, ...], cap KiB/s) for the main-window bridge
    external_open_selected = Signal(object)  # one ResourceHit for the OS default external BT client

    def __init__(
        self,
        parent=None,
        *,
        store=None,
        controller=None,
        embedded_in_discover=False,
        preloaded_catalog=None,
        preloaded_sources=None,
        preloaded_provenance=None,
        preloaded_omitted=(),
    ):
        super().__init__(parent)
        self._embedded = bool(embedded_in_discover)
        self.setObjectName("resourceSearchWidget")
        self.setWindowTitle("资源搜索")
        self.setMinimumSize(420, 320)
        self._closed = False
        self._owns_store = store is None
        self._store = store
        self._source_provenance = None
        self.controller = controller
        self._catalog = Catalog()
        self._source_states = {}
        self._controller_fault = False
        self._generation = -1
        self._generation_floor = -1
        self._accept_keyword = None
        self._pending_hits = None
        self._pending_details = None
        self._detail_completion = None
        self._download_intent = None
        self._logical_selection = ()
        self._logical_current = None
        self._restoring_selection = False
        self._search_hits = ()
        self._total_loaded = 0
        self._favorites = ()
        self._advanced = SearchOptions()
        self._regex_requested = ""
        self._filtering = False
        self._filter_error = ""
        self._aux_calls = []
        self._catalog_worker = None
        self._catalog_stop = None
        self._catalog_serial = 0
        self._catalog_preview = None
        self._child_dialogs = []
        self._connections = []
        errors = []
        if preloaded_catalog is not None:
            self._catalog = preloaded_catalog
        else:
            try:
                from ..core.resource_rules import load_builtin_catalog
                self._catalog = load_builtin_catalog()
            except (ImportError, OSError, ValueError) as exc:
                errors.append(f"内置 catalog 未就绪：{exc}")
        if self._store is None:
            try:
                from ..core.resource_store import ResourceStore
                self._store = ResourceStore()
            except ImportError as exc:
                errors.append(f"资源存储未就绪：{exc}")
        sources = self._catalog.sources
        if self._store is not None:
            try:
                if preloaded_sources is not None:
                    sources = tuple(preloaded_sources)
                    self._source_provenance = preloaded_provenance
                    omitted = tuple(preloaded_omitted or ())
                else:
                    saved, self._source_provenance = resource_catalog_state(self._store)
                    sources, omitted = reconcile_resource_sources(sources, saved, self._source_provenance)
                if self._source_provenance is not None:
                    # Do not label persisted public rules with the bundled
                    # snapshot's URLs or hashes, which may describe older rules.
                    marker = self._source_provenance
                    self._catalog = Catalog(sources, {"version": marker["version"],
                        "catalog_origin": marker["origin"], "rules_sha256": marker["rules_sha256"],
                        "confirmed_at": marker["confirmed_at"]}, self._catalog.warnings)
                if omitted:
                    self.setProperty("resourceSourcesOmitted", len(omitted))
                    errors.append(f"资源库超过{MAX_SOURCES}项，另有{len(omitted)}个自定义源暂未显示；原保存目录未改写")
            except Exception as exc:
                self.setProperty("resourceStoreError", True)
                errors.append(f"读取资源库开关失败：{exc}")
        if self.controller is None:
            try:
                from .resource_search_controller import ResourceSearchController
                self.controller = ResourceSearchController(sources, parent=self)
            except (ImportError, RuntimeError) as exc:
                errors.append(f"搜索控制器未就绪：{exc}")
        else:
            sources = tuple(self.controller.sources)
        self._build_ui(sources)
        if self.controller is not None:
            for signal, slot in ((self.controller.changed, self._on_changed),
                                 (self.controller.page_ready, self._on_page),
                                 (self.controller.finished, self._on_finished)):
                signal.connect(slot, Qt.QueuedConnection)
                self._connections.append((signal, slot))
            self._search_hits = tuple(self.controller.hits)
            self._pending_hits = self._search_hits
            self._flush_hits()
            if getattr(self.controller, "state", None) == "fault":
                self._controller_fault = True
                error = getattr(self.controller, "containment_fault", "") or "后台进程退出尚未确认，请重启应用后重试"
                errors.insert(0, f"{_STATE_LABELS['fault']}；{error}")
        self._update_controls()
        if self._embedded:
            self._apply_embedded_studio_chrome()
        if errors:
            self._message("；".join(errors))

    def sizeHint(self):
        return QSize(900, 560)

    def _build_ui(self, sources):
        import os
        from PySide6.QtGui import QFont
        v3 = os.environ.get("OG_UI_V3", "") == "1"
        layout = QVBoxLayout(self)
        if v3:
            layout.setContentsMargins(16, 14, 16, 12)
            layout.setSpacing(12)
        else:
            layout.setContentsMargins(10, 8, 10, 8)
            layout.setSpacing(6)
        title_row = QHBoxLayout()
        title = _label("资源搜索", self)
        self._title_label = title
        font = title.font()
        if v3:
            font.setPointSizeF(18)
            font.setWeight(QFont.Weight.DemiBold)
        else:
            font.setPointSizeF(13)
            font.setBold(True)
        title.setFont(font)
        title_row.addWidget(title)
        title_row.addStretch()
        self.sources_button = QPushButton("资源库(&R)", self)
        self.sources_button.clicked.connect(self.manage_sources)
        self.proxy_button = QPushButton("代理管理(&P)", self)
        self.proxy_button.setToolTip("打开代理管理，保留系统代理设置。")
        self.proxy_button.clicked.connect(self._request_proxy)
        title_row.addWidget(self.sources_button)
        title_row.addWidget(self.proxy_button)
        layout.addLayout(title_row)
        query = QHBoxLayout()
        keyword_label = _label("关键词(&K)", self)
        self._keyword_label = keyword_label
        self.keyword = QLineEdit(self)
        self.keyword.setAccessibleName("资源搜索关键词")
        self.keyword.addAction(studio_theme.icon("search", "muted", 14), QLineEdit.LeadingPosition)
        self.keyword.setMaxLength(512)
        keyword_label.setBuddy(self.keyword)
        self.keyword.returnPressed.connect(self.start_search)
        self.start_button = QPushButton("开始(&S)", self)
        self.pause_button = QPushButton("暂停(&A)", self)
        self.next_button = QPushButton("下一页(&N)", self)
        self.start_button.clicked.connect(self.start_search)
        self.pause_button.clicked.connect(self.toggle_pause)
        self.next_button.clicked.connect(self.load_more)
        query.addWidget(keyword_label)
        query.addWidget(self.keyword, 1)
        query.addWidget(self.start_button)
        query.addWidget(self.pause_button)
        query.addWidget(self.next_button)
        layout.addLayout(query)
        self.splitter = QSplitter(Qt.Horizontal, self)
        self.splitter.setChildrenCollapsible(False)
        source_panel = QWidget(self.splitter)
        source_layout = QVBoxLayout(source_panel)
        source_layout.setContentsMargins(0, 0, 0, 0)
        self.catalog_label = _label(f"资源库状态（{len(sources)}）", self)
        self.catalog_label.setToolTip("动态源使用隔离浏览器")
        source_layout.addWidget(self.catalog_label)
        self.source_model = __getattr__("ResourceSourcesModel")(sources, self)
        self.source_table = QTableView(self)
        self.source_table.setAccessibleName("各资源库搜索状态与错误")
        self.source_table.setModel(self.source_model)
        self.source_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.source_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.source_table.setTabKeyNavigation(False)
        self.source_table.verticalHeader().hide()
        self.source_table.setWordWrap(False)
        self.source_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.source_table.setColumnWidth(1, 90)
        self.source_table.hideColumn(2)
        source_layout.addWidget(self.source_table, 1)
        source_panel.setMinimumWidth(140)
        result_panel = QWidget(self.splitter)
        result_layout = QVBoxLayout(result_panel)
        result_layout.setContentsMargins(0, 0, 0, 0)
        result_layout.setSpacing(5)
        filters = QHBoxLayout()
        self.loaded_filter = QLineEdit(self)
        self.loaded_filter.setAccessibleName("筛选已加载结果标题")
        self.loaded_filter.addAction(studio_theme.icon("search", "muted", 14), QLineEdit.LeadingPosition)
        self.loaded_filter.setMaxLength(512)
        self.loaded_filter.setMinimumWidth(80)
        filters.addWidget(self.loaded_filter, 1)
        self.sort_combo = QComboBox(self)
        self.sort_combo.setAccessibleName("已加载结果排序")
        for name, key in (("原始顺序", "relevance"), ("标题", "title"), ("大小", "size"), ("日期", "date")):
            self.sort_combo.addItem(name, key)
        filters.addWidget(self.sort_combo)
        self.descending = QCheckBox("倒序", self)
        filters.addWidget(self.descending)
        self.filter_button = QPushButton("筛选…", self)
        self.filter_button.clicked.connect(self.edit_filters)
        filters.addWidget(self.filter_button)
        result_layout.addLayout(filters)
        views = QHBoxLayout()
        self.favorites_only = QCheckBox("收藏库(&B)", self)
        self.valid_only = QCheckBox("仅有效磁链", self)
        views.addWidget(self.favorites_only)
        views.addWidget(self.valid_only)
        views.addStretch()
        self.loaded_label = _label("已加载结果：0", self)
        views.addWidget(self.loaded_label)
        result_layout.addLayout(views)
        self.model = ResourceSearchModel(self)
        self.table = QTableView(self)
        self.table.setObjectName("resourceResults")
        self.table.setAccessibleName("已加载资源结果；Enter 详情；Ctrl+C 复制；菜单键打开操作")
        self.table.setModel(self.model)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.table.setTabKeyNavigation(False)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setWordWrap(False)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(max(25, self.fontMetrics().height() + 8))
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.table.horizontalHeader().setMinimumSectionSize(45)
        for column, width in ((1, 90), (2, 90), (3, 100), (4, 120)):
            self.table.setColumnWidth(column, width)
        self.table.horizontalHeader().setSectionsClickable(True)
        self.table.horizontalHeader().sectionClicked.connect(self._header_sort)
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._context_menu)
        self.table.doubleClicked.connect(lambda _: self.show_details())
        self.table.selectionModel().selectionChanged.connect(self._capture_selection)
        self.table.selectionModel().selectionChanged.connect(self._update_actions)
        self.model.sort_requested.connect(self._set_sort)
        self._result_layout = result_layout
        self._result_stack = None
        self._empty_state = None
        if self._embedded:
            from PySide6.QtWidgets import QStackedWidget
            from .studio.widgets import EmptyState

            self._result_stack = QStackedWidget(self)
            self._empty_state = EmptyState(
                "输入片名、番剧、资料或关键词检索",
                "在公开 BT 和磁力来源中查找资源。",
                icon_name="magnet",
                parent=self._result_stack,
            )
            self._result_stack.addWidget(self._empty_state)
            self._result_stack.addWidget(self.table)
            self._result_stack.setCurrentWidget(self._empty_state)
            result_layout.addWidget(self._result_stack, 1)
        else:
            result_layout.addWidget(self.table, 1)
        self.splitter.addWidget(source_panel)
        self.splitter.addWidget(result_panel)
        self.splitter.setStretchFactor(0, 0)
        self.splitter.setStretchFactor(1, 1)
        self.splitter.setSizes([195, 675])
        layout.addWidget(self.splitter, 1)
        actions = QHBoxLayout()
        self._actions_layout = actions
        # v0.44: the download entry exists only while the BT gate is open; with the
        # gate closed the workbench keeps the retirement-era search-only surface.
        self.download_queue_button = None
        if not self._download_gate_reason():
            self.download_queue_button = QPushButton("加入下载队列(&D)", self)
            self.download_queue_button.setObjectName("resourceDownloadSelected")
            self.download_queue_button.clicked.connect(self.queue_selected)
        self.enrich_button = QPushButton("补全来源磁链(&L)", self)
        self.enrich_button.clicked.connect(self.read_source_links)
        self.favorite_button = QPushButton("收藏(&F)", self)
        self.favorite_button.clicked.connect(self.save_favorites)
        self.export_button = QPushButton("导出…(&E)", self)
        self.export_button.clicked.connect(self.export_selected)
        self.details_button = QPushButton("详情(&I)", self)
        self.details_button.clicked.connect(self.show_details)
        self.copy_button = QPushButton("复制磁链(&C)", self)
        self.copy_button.clicked.connect(self.copy_selected)
        for button in (self.download_queue_button, self.copy_button, self.export_button, self.details_button,
                       self.favorite_button, self.enrich_button):
            if button is not None:
                actions.addWidget(button)
        self.more_button = QToolButton(self)
        self.more_button.setText("更多")
        self.more_button.setPopupMode(QToolButton.InstantPopup)
        self.more_menu = QMenu(self.more_button)
        self.external_open_action = self.more_menu.addAction("用外部 BT 客户端打开", self.open_external_selected)
        self.qr_action = self.more_menu.addAction("磁链二维码…", self.show_qr)
        self.enrich_action = self.more_menu.addAction("补全来源磁链", self.read_source_links)
        self.remove_favorite_action = self.more_menu.addAction("取消选中收藏", self.remove_favorites)
        self.remove_selected_action = self.more_menu.addAction("从列表移除所选结果", self.remove_selected)
        self.more_menu.addAction("全选当前结果", self.table.selectAll)
        self.more_menu.addSeparator()
        self.bt_toggle_action = self.more_menu.addAction("启用内置 BT 下载")
        self.bt_toggle_action.setCheckable(True)
        self.bt_toggle_action.setChecked(not self._download_gate_reason())
        self.bt_toggle_action.triggered.connect(self._toggle_builtin_bt)
        self.more_menu.aboutToShow.connect(self._sync_bt_menu_state)
        self.catalog_sync_action = self.more_menu.addAction("同步 BTSOU 公开规则（先预览）…", self.sync_public_catalog)
        self.catalog_cancel_action = self.more_menu.addAction("取消公开规则同步/预览", self.cancel_catalog_sync)
        self.cancel_details_action = self.more_menu.addAction("取消详情读取/补全", self.cancel_detail_reading)
        self.more_button.setMenu(self.more_menu)
        actions.addWidget(self.more_button)
        actions.addStretch()
        layout.addLayout(actions)
        self.status = _label("输入关键词开始；规则导入不代表资源在线可用。", self)
        self.status.setObjectName("resourceSearchStatus")
        self.status.setAccessibleName("资源搜索操作反馈")
        self.status.setWordWrap(True)
        self.status.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.status.setMaximumHeight(self.fontMetrics().lineSpacing() * 3 + 8)
        layout.addWidget(self.status)
        self._batch_timer = QTimer(self)
        self._batch_timer.setSingleShot(True)
        self._batch_timer.setInterval(45)
        self._batch_timer.timeout.connect(self._flush_hits)
        self._filter_timer = QTimer(self)
        self._filter_timer.setSingleShot(True)
        self._filter_timer.setInterval(120)
        self._filter_timer.timeout.connect(self._apply_filter)
        self.loaded_filter.textChanged.connect(lambda: self._filter_timer.start())
        self.sort_combo.currentIndexChanged.connect(self._apply_filter)
        self.descending.toggled.connect(self._apply_filter)
        self.valid_only.toggled.connect(self._apply_filter)
        self.favorites_only.toggled.connect(self._toggle_favorites)
        for sequence, callback in ((QKeySequence.Copy, self.copy_selected),
                (QKeySequence.Delete, self.remove_selected),
                (QKeySequence.SelectAll, self.table.selectAll),
                (QKeySequence("Return"), self.show_details),
                (QKeySequence("Shift+F10"), self._keyboard_menu),
                (QKeySequence("Menu"), self._keyboard_menu)):
            shortcut = QShortcut(sequence, self.table)
            shortcut.setContext(Qt.WidgetShortcut)
            shortcut.activated.connect(callback)
        # Keep explicit native focus order through the splitter and both action rows.
        chain = [self.keyword, self.start_button, self.pause_button, self.next_button,
            self.sources_button, self.proxy_button, self.source_table, self.loaded_filter,
            self.sort_combo, self.descending, self.filter_button, self.favorites_only,
            self.valid_only, self.table, self.download_queue_button, self.copy_button, self.export_button,
            self.details_button, self.favorite_button, self.enrich_button, self.more_button]
        chain = [control for control in chain if control is not None]
        for control in chain:
            control.setFocusPolicy(Qt.StrongFocus)
        for first, second in zip(chain, chain[1:]):
            QWidget.setTabOrder(first, second)

    def _message(self, message):
        if not self._closed:
            value = str(message)
            self.status.setText(value[:1200])
            self.status.setToolTip("<qt>" + escape(value).replace("\n", "<br>") + "</qt>")

    def _request_proxy(self):
        if not self._closed:
            self.proxy_requested.emit()

    def _download_gate_reason(self):
        from ..core import bt_policy

        return "" if bt_policy.bt_enabled() else bt_policy.BT_REMOVED_MESSAGE

    def _sync_bt_menu_state(self):
        if not self._closed:
            self.bt_toggle_action.setChecked(not self._download_gate_reason())

    def _sync_download_button(self):
        gate_open = not self._download_gate_reason()
        if gate_open:
            if self.download_queue_button is None:
                self.download_queue_button = QPushButton(
                    "加入下载队列" if self._embedded else "加入下载队列(&D)",
                    self,
                )
                self.download_queue_button.setObjectName("resourceDownloadSelected")
                if self._embedded:
                    self.download_queue_button.setProperty("tier", "primary")
                    self.download_queue_button.setFixedHeight(28)
                    self.download_queue_button.setCursor(Qt.PointingHandCursor)
                    self.download_queue_button.style().unpolish(self.download_queue_button)
                    self.download_queue_button.style().polish(self.download_queue_button)
                self.download_queue_button.setFocusPolicy(Qt.StrongFocus)
                self.download_queue_button.clicked.connect(self.queue_selected)
                self._actions_layout.insertWidget(0, self.download_queue_button)
            self.download_queue_button.show()
        elif self.download_queue_button is not None:
            self.download_queue_button.hide()
        self.bt_toggle_action.setChecked(gate_open)
        self._update_actions()

    def _toggle_builtin_bt(self, checked):
        if self._closed:
            return
        from ..core import bt_policy
        from ..core.settings import Settings

        enabled = bool(checked)
        try:
            settings = Settings.load()
            settings.bt_enabled = enabled
            settings.save()
        except Exception as exc:
            self.bt_toggle_action.setChecked(not self._download_gate_reason())
            self._message(f"保存内置 BT 开关失败：{exc}")
            return
        if bt_policy._OVERRIDE is not None:
            bt_policy.override_bt_enabled(enabled)
        else:
            bt_policy.override_bt_enabled(None)
        self._sync_download_button()
        if enabled:
            self._message("内置 BT 已启用，可加入下载或用外部客户端打开。")
        else:
            self._message("已关闭内置 BT 下载；仍可搜索、复制磁链，并「用外部 BT 客户端打开」。")

    def queue_selected(self, cap_kib=DEFAULT_SLOW_KIB):
        """Emit the explicit selection for the main-window admission bridge; nothing is queued here.

        Detail-only rows first read their source magnet (same explicit enrichment as
        「补全来源磁链」); the download intent completes when the details arrive.
        """
        if self._closed:
            return
        from .resource_download_controller import MAX_DOWNLOAD_HITS

        if isinstance(cap_kib, bool):
            cap_kib = DEFAULT_SLOW_KIB
        cap = max(0, int(cap_kib))
        reason = self._download_gate_reason()
        if reason:
            self._message(reason)
            return
        selected = self.selected_hits()
        ready = tuple(hit for hit in selected if hit.downloadable)
        pending = tuple(hit for hit in selected if not hit.downloadable and hit.detail_url)
        if not ready and not pending:
            self._message("选中结果尚无有效磁链；有详情的结果可先补全来源磁链。")
            return
        if len(ready) + len(pending) > MAX_DOWNLOAD_HITS:
            self._message(f"一次最多加入 {MAX_DOWNLOAD_HITS} 条磁链，请减少选择后重试。")
            return
        if pending:
            self.read_source_links()
            if self._pending_details is not None:
                self._download_intent = {"keys": tuple(hit.key for hit in pending),
                                         "ready": tuple(hit.key for hit in ready),
                                         "cap": cap}
            return
        self.download_requested.emit(ready, cap)

    def open_external_selected(self):
        """Emit one selected magnet for the OS default external BT client (the built-in fallback)."""
        if self._closed:
            return
        magnets = tuple(hit for hit in self.selected_hits() if hit.downloadable)
        if len(magnets) != 1:
            self._message("请只选择一条有效磁链，再交给外部 BT 客户端打开。")
            return
        self.external_open_selected.emit(magnets[0])

    def selected_hits(self) -> tuple[ResourceHit, ...]:
        rows = sorted(index.row() for index in self.table.selectionModel().selectedRows())
        return tuple(self.model.hit_at(row) for row in rows if self.model.hit_at(row) is not None)

    def _capture_selection(self, *args):
        if self._restoring_selection:
            return
        selected_rows = {i.row() for i in self.table.selectionModel().selectedRows()}
        logical = [key for key in self._logical_selection
                   if self.model.row_for_key(key) in selected_rows]
        for row in sorted(selected_rows):
            if not any(self.model.row_for_key(key) == row for key in logical):
                logical.append(self.model.hit_at(row).key)
        self._logical_selection = tuple(logical)
        current = self.table.currentIndex()
        if current.isValid() and self.model.row_for_key(self._logical_current) != current.row():
            self._logical_current = self.model.data(current, KEY_ROLE)

    def selected_keys(self) -> tuple[str, ...]:
        """Logical selections can contain two old aliases mapped to one magnet row."""
        self._capture_selection()
        return self._logical_selection

    def _selection(self):
        self._capture_selection()
        current = self.table.currentIndex()
        key = self._logical_current if current.isValid() else None
        return self._logical_selection, key

    def _restore_selection(self, saved):
        keys, current = saved
        selection = self.table.selectionModel()
        self._restoring_selection = True
        try:
            selection.clearSelection()
            for key in keys:
                row = self.model.row_for_key(key)
                if row >= 0:
                    selection.select(self.model.index(row, 0), QItemSelectionModel.Select | QItemSelectionModel.Rows)
            row = self.model.row_for_key(current) if current else -1
            selection.setCurrentIndex(self.model.index(row, 0) if row >= 0 else self.model.index(-1, -1),
                                      QItemSelectionModel.NoUpdate)
            self._logical_selection = tuple(key for key in keys if self.model.row_for_key(key) >= 0)
            self._logical_current = current if row >= 0 else None
        finally:
            self._restoring_selection = False
        self._update_actions()

    @Slot()
    def start_search(self):
        if self._closed or self.controller is None:
            return
        if self._controller_fault or getattr(self.controller, "state", None) == "fault":
            self._message(f"清理未确认，已停止；{self._filter_error or '搜索未开始，请重启应用后重试'}")
            self.search_status.emit('failed')
            return
        keyword = self.keyword.text().strip()
        if not keyword:
            self._message("输入关键词以搜索。")
            self.keyword.setFocus()
            return
        self._invalidate_catalog_sync()
        self._clear_pending_details()
        self._accept_keyword = keyword
        self._generation_floor = self._generation + 1
        self._pending_hits = None
        self._batch_timer.stop()
        self._search_hits = ()
        self._total_loaded = 0
        if self.favorites_only.isChecked():
            self.favorites_only.setChecked(False)
        self.model.set_hits(())
        try:
            options = SearchOptions(regex=self._advanced.regex)
            self.controller.start(keyword, options=options)
            self._regex_requested = options.regex
            self._filter_error = ""
        except Exception as exc:
            self._message(f"搜索未能开始：{exc}")
            self.search_status.emit('failed')
        self._update_controls()

    @Slot()
    def toggle_pause(self):
        if self._closed or self.controller is None:
            return
        if self._controller_fault or getattr(self.controller, "state", None) == "fault":
            self._message("清理未确认，已停止；不能继续资源请求，请重启应用后重试。")
            return
        try:
            if self.controller.state == "paused":
                self.controller.resume()
            else:
                self.controller.pause()
        except Exception as exc:
            self._message(f"暂停/继续失败：{exc}")
        self._update_controls()

    @Slot()
    def load_more(self):
        if self._closed or self.controller is None:
            return
        if self._controller_fault or getattr(self.controller, "state", None) == "fault":
            self._message("清理未确认，已停止；下一页请求未开始，请重启应用后重试。")
            return
        try:
            self.controller.load_more()
        except Exception as exc:
            self._message(f"下一页未能开始：{exc}")
        self._update_controls()

    @Slot(object)
    def _on_changed(self, snapshot):
        if self._closed or not isinstance(snapshot, dict):
            return
        generation = snapshot.get("generation")
        if type(generation) is not int or generation < max(self._generation, self._generation_floor):
            return
        if self._accept_keyword is not None and snapshot.get("keyword") != self._accept_keyword:
            return
        self._generation = generation
        self._filtering = bool(snapshot.get("filtering", False))
        self._filter_error = str(snapshot.get("filter_error", ""))
        self._source_states = dict(snapshot.get("sources", {}))
        self.source_model.set_states(self._source_states)
        self._pending_hits = tuple(snapshot.get("hits", ()))
        self._total_loaded = max(0, int(snapshot.get("total_loaded", len(self._pending_hits))))
        if not self._batch_timer.isActive():
            self._batch_timer.start()
        state = str(snapshot.get("state", "idle"))
        intent = self._pending_details
        if intent is not None:
            if generation > intent["generation"] or state in ("cancelled", "closed", "fault"):
                self._clear_pending_details()
            elif (generation == intent["generation"] and state == "finished" and not intent.get("completed")
                    and self.controller.generation == generation):
                self._detail_completion = (intent, dict(self.controller.detail_results), dict(self.controller.detail_errors))
        errors = sum(bool(v.get("error")) for v in self._source_states.values() if isinstance(v, dict))
        if state == 'finished' and not self._filtering:
            completed = any(v.get('state') == 'finished' for v in self._source_states.values())
            if not completed and not self._pending_hits:
                self.search_status.emit('failed')
            else:
                self.search_status.emit('partial' if errors else 'ready')
        elif state in ('searching', 'cancelled', 'paused', 'idle'):
            self.search_status.emit(state)
        elif state == 'fault':
            self.search_status.emit('failed')
        note = f"；{errors} 个源报错，可选中左表查看完整原因" if errors else ""
        if snapshot.get("truncated"):
            note += "；达到结果上限，未加载的结果不参与排序"
        self._controller_fault = state == "fault"
        if self._controller_fault:
            self._filter_timer.stop()
            self._invalidate_catalog_sync()
            for _kind, _worker, stopped, _completed in self._aux_calls:
                stopped.set()
            self._clear_pending_details()
            error = (snapshot.get("error") or self._filter_error
                     or getattr(self.controller, "containment_fault", "")
                     or next((value.get("error") for value in self._source_states.values()
                              if isinstance(value, dict) and value.get("error")), "后台进程退出尚未确认"))
            self._message(f"{_STATE_LABELS['fault']}；{error}")
        elif self._filter_error:
            self._message(f"正则筛选失败：{self._filter_error}；保留上次结果和选择。")
        elif self._filtering:
            self._message("后台正则筛选中；只处理已加载搜索结果，不会重新联网。")
        else:
            self._message(f"{_STATE_LABELS.get(state, state)}；已加载 {snapshot.get('total_loaded', len(self._pending_hits))} 条{note}。")
        self._update_controls(state)
        if self._controller_fault:
            # Disable submission in the same fault callback. Waiting for the
            # batched table flush leaves a clickable request button meanwhile.
            self._update_actions()

    @Slot(object)
    def _on_page(self, page):
        # SearchPage has no generation field; it must never be ingested separately
        # from the controller's generation-bearing changed snapshot.
        if not self._closed:
            self._update_controls()

    @Slot()
    def _on_finished(self):
        if not self._closed:
            self._update_controls()

    @Slot()
    def _flush_hits(self):
        if self._closed or self._pending_hits is None:
            return
        self._search_hits = self._pending_hits
        self._pending_hits = None
        if not self.favorites_only.isChecked():
            saved = self._selection()
            try:
                self.model.set_hits(self._search_hits)
                self._restore_selection(saved)
            except (ImportError, ValueError, TypeError) as exc:
                self._message(f"结果处理未就绪：{exc}")
        self._update_count()
        completion, self._detail_completion = self._detail_completion, None
        if completion is not None:
            self._consume_details(*completion)

    def _update_count(self):
        total = len(self.model.loaded_hits) if self.favorites_only.isChecked() else max(self._total_loaded, len(self.model.loaded_hits))
        self.loaded_label.setText(f"已加载：{len(self.model.hits)} / {total}")
        regex_state = ("清理未确认，已停止" if self._controller_fault else "后台执行中" if self._filtering
                       else "失败，保留旧结果" if self._filter_error else "已启用" if self._regex_requested else "未启用")
        self.loaded_label.setToolTip("仅筛选和排序已加载结果。"
                                    f"显示数 / 已加载数。正则：{regex_state}。")
        if getattr(self, "_result_stack", None) is not None and getattr(self, "_empty_state", None) is not None:
            show_table = (
                len(self.model.hits) > 0
                or self.favorites_only.isChecked()
                or getattr(getattr(self, "controller", None), "state", "") == "searching"
            )
            self._result_stack.setCurrentWidget(self.table if show_table else self._empty_state)
            if not show_table and self._total_loaded == 0 and getattr(getattr(self, "controller", None), "state", "") == "finished":
                self._empty_state.set_content(
                    "未找到匹配结果",
                    "可以尝试更换关键词、放宽大小/正则筛选条件，或打开右上角「资源库设置」启用更多源",
                )
        self._update_actions()

    def _update_controls(self, state=None):
        state = state or (self.controller.state if self.controller is not None else "closed")
        ready = not self._closed and self.controller is not None and state not in ("fault", "closed") and not self._controller_fault
        self.start_button.setEnabled(ready)
        self.pause_button.setEnabled(ready and state in ("searching", "paused"))
        if self._embedded:
            self.pause_button.setText("继续" if state == "paused" else "暂停")
        else:
            self.pause_button.setText("继续(&A)" if state == "paused" else "暂停(&A)")
        more = any(v.get("has_more") for v in self._source_states.values() if isinstance(v, dict))
        self.next_button.setEnabled(ready and not self._filtering and state in ("finished", "idle") and more)

    @Slot()
    def _update_actions(self, *args):
        selected = self.selected_hits()
        active = bool(selected) and not self._closed
        fault = self._controller_fault or getattr(self.controller, "state", None) == "fault"
        for button in (self.favorite_button, self.export_button, self.details_button):
            button.setEnabled(active)
        if self.download_queue_button is not None:
            gate_open = not self._download_gate_reason()
            self.download_queue_button.setVisible(gate_open)
            self.download_queue_button.setEnabled(
                gate_open and active and not fault and any(hit.downloadable or hit.detail_url for hit in selected)
            )
        self.copy_button.setEnabled(active and any(hit.downloadable for hit in selected))
        self.external_open_action.setEnabled(active and len(selected) == 1 and selected[0].downloadable)
        self.qr_action.setEnabled(active and len(selected) == 1 and selected[0].downloadable)
        self.enrich_button.setEnabled(active and not fault and any(hit.detail_url for hit in selected))
        self.enrich_action.setEnabled(self.enrich_button.isEnabled())
        self.remove_favorite_action.setEnabled(active)
        self.catalog_sync_action.setEnabled(not self._closed and not fault and self._catalog_worker is None and not self.catalog_pending)
        self.catalog_cancel_action.setEnabled(not self._closed and (self._catalog_worker is not None or self._catalog_preview is not None))
        self.cancel_details_action.setEnabled(not self._closed and self._pending_details is not None)

    @Slot()
    def _apply_filter(self, *args):
        if self._closed:
            return
        if self._controller_fault or getattr(self.controller, "state", None) == "fault":
            self._message(f"清理未确认，已停止；{self._filter_error or '筛选未开始，请重启应用后重试'}")
            return
        saved = self._selection()
        options = replace(self._advanced, regex="", sort_by=self.sort_combo.currentData(),
                          descending=self.descending.isChecked())
        try:
            # The model performs only bounded literal filters/sorting. Regex is
            # exclusively evaluated by the controller's owned background slot.
            self.model.set_filter(self.loaded_filter.text(), options,
                                  valid_only=self.valid_only.isChecked())
            self._restore_selection(saved)
            self._update_count()
            if not self.favorites_only.isChecked() and self._advanced.regex != self._regex_requested:
                self._request_refilter()
        except (ImportError, ValueError, TypeError) as exc:
            self._message(f"筛选未应用：{exc}；仍显示上次有效筛选。")

    def _request_refilter(self):
        if self._closed or self.controller is None:
            return
        if not callable(getattr(self.controller, "refilter", None)):
            self._message("后台正则筛选接口未就绪；保留上次结果，不会重新联网。")
            return
        floor = self._generation_floor
        self._invalidate_catalog_sync()
        self._clear_pending_details()
        self._generation_floor = self._generation + 1
        try:
            options = SearchOptions(regex=self._advanced.regex)
            self.controller.refilter(options)
            self._regex_requested = options.regex
            self._filter_error = ""
            self._message("后台正则筛选已提交；只处理已加载搜索结果，不会重新联网。")
        except Exception as exc:
            self._generation_floor = floor
            self._message(f"后台正则筛选未能开始：{exc}；保留上次结果和选择。")

    def _header_sort(self, column):
        kind = {0: "title", 1: "size", 2: "date"}.get(column)
        if kind:
            descending = self.sort_combo.currentData() == kind and not self.descending.isChecked()
            self._set_sort(kind, descending)

    def _set_sort(self, kind, descending):
        self.sort_combo.setCurrentIndex(self.sort_combo.findData(kind))
        self.descending.setChecked(descending)
        self._apply_filter()

    def edit_filters(self):
        if self._closed:
            return
        from .studio.widgets import polish_studio_dialog, style_dialog_buttons

        dialog = QDialog(self)
        dialog.setWindowTitle("筛选已加载结果")
        dialog.setMinimumWidth(460)
        root = QVBoxLayout(dialog)
        polish_studio_dialog(
            dialog,
            root,
            "筛选已加载结果",
            "仅重筛已加载结果，不会重新联网",
            margins=(18, 16, 18, 16),
            spacing=10,
        )
        form = QFormLayout()
        form.setSpacing(8)
        exact = QCheckBox("筛选标题完全匹配", dialog)
        exact.setChecked(self._advanced.exact)
        minimum = QSpinBox(dialog)
        minimum.setRange(0, 2_000_000)
        minimum.setSuffix(" MiB")
        minimum.setValue(self._advanced.minimum_size // (1024 * 1024))
        maximum = QSpinBox(dialog)
        maximum.setRange(0, 2_000_000)
        maximum.setSpecialValueText("不限")
        maximum.setSuffix(" MiB")
        maximum.setValue((self._advanced.maximum_size or 0) // (1024 * 1024))
        unknown = QCheckBox("保留未知大小", dialog)
        unknown.setChecked(self._advanced.include_unknown_size)
        date_after = QLineEdit(self._advanced.date_after, dialog)
        date_after.setMaxLength(32)
        date_before = QLineEdit(self._advanced.date_before, dialog)
        date_before.setMaxLength(32)
        fmt_edit = QLineEdit(" ".join(self._advanced.formats), dialog)
        fmt_edit.setMaxLength(128)
        excluded = QLineEdit(" ".join(self._advanced.exclude_words), dialog)
        excluded.setMaxLength(512)
        regex = QLineEdit(self._advanced.regex, dialog)
        regex.setObjectName("resourceRegexFilter")
        regex.setAccessibleName("已加载搜索结果正则表达式")
        regex.setMaxLength(512)
        regex.setEnabled(not self.favorites_only.isChecked())
        form.addRow(exact)
        form.addRow("最小大小", minimum)
        form.addRow("最大大小", maximum)
        form.addRow(unknown)
        form.addRow("更新不早于 (YYYY-MM-DD)", date_after)
        form.addRow("更新不晚于 (YYYY-MM-DD)", date_before)
        form.addRow("格式 / 类别（空格分隔）", fmt_edit)
        form.addRow("排除词（空格分隔）", excluded)
        form.addRow("正则表达式", regex)
        root.addLayout(form)
        note = _label("正则在后台限时执行，只重筛已加载搜索结果，不联网；错式/超时保留旧结果。"
                      + ("收藏库仅使用文字筛选。" if self.favorites_only.isChecked() else ""), dialog)
        note.setProperty("role", "muted")
        note.setWordWrap(True)
        root.addWidget(note)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel, dialog)
        ok_btn = buttons.button(QDialogButtonBox.Ok)
        cancel_btn = buttons.button(QDialogButtonBox.Cancel)
        if ok_btn is not None:
            ok_btn.setText("应用筛选")
        if cancel_btn is not None:
            cancel_btn.setText("取消")
        style_dialog_buttons(primary=(ok_btn,), ghost=(cancel_btn,))
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        root.addWidget(buttons)
        try:
            if dialog.exec() == QDialog.Accepted and not self._closed:
                max_mib = maximum.value()
                fmts = tuple(tok.strip().lstrip(".").lower() for tok in fmt_edit.text().replace(",", " ").split() if tok.strip())
                self._advanced = replace(self._advanced, exact=exact.isChecked(),
                    minimum_size=minimum.value() * 1024 * 1024,
                    maximum_size=(max_mib * 1024 * 1024) if max_mib > 0 else None,
                    include_unknown_size=unknown.isChecked(),
                    date_after=date_after.text().strip(),
                    date_before=date_before.text().strip(),
                    formats=fmts,
                    exclude_words=tuple(excluded.text().split()),
                    regex=regex.text())
                retry = bool(self._filter_error) and self._advanced.regex == self._regex_requested
                self._apply_filter()
                if retry and not self.favorites_only.isChecked():
                    self._request_refilter()
        finally:
            dialog.deleteLater()

    def read_source_links(self):
        """Read configured HTTP details only; no transfer engine or queue exists here."""
        if self._closed:
            return
        if self._controller_fault or getattr(self.controller, "state", None) == "fault":
            self._message("清理未确认，已停止；来源磁链读取未开始。")
            return
        hits = tuple(hit for hit in self.selected_hits() if hit.detail_url)
        if not hits:
            self._message("请选中有来源详情的结果补全磁链。")
            return
        self._clear_pending_details()
        try:
            token = self.controller.resolve_source_links(tuple(hit.key for hit in hits))
            if type(token) is not int:
                raise ValueError("详情控制器没有返回有效 generation token")
            self._generation_floor = token
            self._pending_details = {"keys": tuple(hit.key for hit in hits), "generation": token,
                "titles": {hit.key: hit.title for hit in hits},
                "original": {hit.key: hit.magnet for hit in hits}, "completed": False}
            self._message("正在读取磁链，仅补充完整哈希相同的连接。可在「更多」中取消。")
            self._update_actions()
        except Exception as error:
            self._message(f"来源磁链读取未开始：{error}；原结果保留。")



    def _clear_pending_details(self):
        self._pending_details = None
        self._detail_completion = None
        self._download_intent = None

    def cancel_detail_reading(self):
        pending = self._pending_details is not None
        self._clear_pending_details()
        if pending and self.controller is not None and not self._closed:
            self.controller.cancel()
            self._message("已取消来源磁链读取；已加载的结果和原磁链保留。")
        if not self._closed:
            self._update_actions()

    def _consume_details(self, intent, results, errors):
        if (self._closed or self._pending_details is not intent or intent.get("completed")
                or self._generation != intent["generation"] or self.controller.generation != intent["generation"]):
            return
        from ..core.torrent_meta import parse_magnet

        intent["completed"] = True
        found, failures = set(), []
        try:
            for key in intent["keys"]:
                if errors.get(key):
                    failures.append(f"{intent['titles'][key]}：{errors[key]}")
                    continue
                original_uri = intent["original"][key]
                original = parse_magnet(original_uri) if original_uri else None
                candidates = tuple(results.get(key, ()))
                if not candidates:
                    failures.append(f"{intent['titles'][key]}：详情没有可用磁链")
                for hit in candidates:
                    if not isinstance(hit, ResourceHit) or not hit.downloadable:
                        failures.append(f"{intent['titles'][key]}：详情磁链无效")
                        break
                    current = parse_magnet(hit.magnet)
                    if original is not None and original.ident and (current.btih, current.btmh) != (original.btih, original.btmh):
                        failures.append(f"{intent['titles'][key]}：完整哈希与原磁链不一致")
                        break
                    found.add(hit.key)
        except Exception:
            failures.append("详情结果无法读取")
        finally:
            if self._pending_details is intent:
                self._pending_details = None
                self._detail_completion = None
            self._update_actions()
        if failures:
            self._message(f"已读取 {len(found)} 条来源磁链；部分详情读取失败，原结果保留：" + "；".join(failures))
        elif not self._download_gate_reason():
            self._message(f"已读取 {len(found)} 条来源磁链；可直接加入下载队列，或复制、导出、收藏。")
        else:
            self._message(f"已读取 {len(found)} 条来源磁链；请选择结果复制、导出或收藏。")
        download_intent, self._download_intent = self._download_intent, None
        if download_intent is not None and not self._closed:
            hits, seen_keys = [], set()
            for key in (*download_intent["ready"], *download_intent["keys"]):
                row = self.model.row_for_key(key)
                hit = self.model.hit_at(row) if row is not None and row >= 0 else None
                if hit is not None and hit.downloadable and hit.key not in seen_keys:
                    seen_keys.add(hit.key)
                    hits.append(hit)
            if hits:
                if failures:
                    self._message(f"已加入 {len(hits)} 条有效磁链；部分条目详情读取失败，未加入：" + "；".join(failures))
                self.download_requested.emit(tuple(hits), download_intent["cap"])
            elif failures:
                self._message("下载未开始：" + "；".join(failures))
            else:
                self._message("详情读取完成，但没有可下载的磁链；原结果保留。")



    def _context_menu(self, position):
        if self._closed:
            return
        index = self.table.indexAt(position)
        if not index.isValid():
            return
        selection = self.table.selectionModel()
        if not selection.isRowSelected(index.row()):
            selection.select(index, QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Rows)
        selection.setCurrentIndex(index, QItemSelectionModel.NoUpdate)
        menu = self.build_context_menu()
        try:
            menu.exec(self.table.viewport().mapToGlobal(position))
        finally:
            menu.deleteLater()

    def _keyboard_menu(self):
        index = self.table.currentIndex()
        if index.isValid():
            self._context_menu(self.table.visualRect(index).center())

    def build_context_menu(self):
        """All resource actions manipulate links and metadata only."""
        menu = QMenu(self)
        selected = self.selected_hits()
        active = bool(selected) and not self._closed
        fault = self._controller_fault or getattr(self.controller, "state", None) == "fault"
        menu.addAction("复制磁链", self.copy_selected).setEnabled(active and any(hit.downloadable for hit in selected))
        for label, callback in (("导出…", self.export_selected), ("详情", self.show_details),
                                ("收藏", self.save_favorites)):
            menu.addAction(label, callback).setEnabled(active)
        menu.addAction("补全来源磁链", self.read_source_links).setEnabled(
            active and not fault and any(hit.detail_url for hit in selected))
        menu.addAction("磁链二维码…", self.show_qr).setEnabled(
            active and len(selected) == 1 and selected[0].downloadable)
        external = menu.addAction("用外部 BT 客户端打开", self.open_external_selected)
        external.setEnabled(active and len(selected) == 1 and selected[0].downloadable)
        if not self._download_gate_reason():
            can_download = active and not fault and any(hit.downloadable or hit.detail_url for hit in selected)
            full_speed = menu.addAction("加入下载（不限速）", lambda: self.queue_selected(cap_kib=0))
            full_speed.setEnabled(can_download)
            download = menu.addAction(f"限速下载（{DEFAULT_SLOW_KIB} KiB/s）",
                                      lambda: self.queue_selected(cap_kib=DEFAULT_SLOW_KIB))
            download.setEnabled(can_download)
        menu.addSeparator()
        menu.addAction("全选当前列表 (Ctrl+A)", self.table.selectAll).setEnabled(self.model.rowCount() > 0)
        menu.addAction(f"从列表移除 ({len(selected)}) (Del)", self.remove_selected).setEnabled(active)
        return menu

    def remove_selected(self):
        if self._closed:
            return
        keys = tuple(h.key for h in self.selected_hits())
        if not keys:
            return
        removed = self.model.remove_keys(keys)
        if removed:
            self._capture_selection()
            self._update_actions()
            self.loaded_label.setText(f"已加载结果：{self.model.rowCount()}")
            self._message(f"已从当前结果列表移除 {removed} 条记录。")


    def _store_call(self, method, *args):
        if self._closed:
            return None
        if self._store is None:
            self._message("资源存储未就绪；没有修改收藏。")
            return None
        try:
            return getattr(self._store, method)(*args)
        except Exception as exc:
            self._message(f"资源存储操作失败：{exc}")
            return None

    def save_favorites(self):
        hits = self.selected_hits()
        if hits:
            count = self._store_call("save_favorites", hits)
            if count is not None:
                self._message(f"已收藏 {count} 条资源；搜索收藏与已下载文件库分开保存。")

    def remove_favorites(self):
        keys = tuple(h.key for h in self.selected_hits())
        if keys:
            count = self._store_call("remove_favorites", keys)
            if count is not None:
                if self.favorites_only.isChecked():
                    self._toggle_favorites(True)
                self._message(f"已取消 {count} 条收藏。")

    def _toggle_favorites(self, enabled):
        if self._closed:
            return
        saved = self._selection()
        if enabled:
            hits = self._store_call("favorites")
            if hits is None:
                self.favorites_only.blockSignals(True)
                self.favorites_only.setChecked(False)
                self.favorites_only.blockSignals(False)
                return
            self._favorites = tuple(hits)
            self.model.set_hits(self._favorites)
        else:
            self.model.set_hits(self._search_hits)
        self._apply_filter()
        self._restore_selection(saved)
        self._update_count()

    def export_selected(self):
        if self._closed:
            return
        hits = self.selected_hits()
        if not hits:
            return
        path, selected_filter = QFileDialog.getSaveFileName(self, "导出选中资源（默认移除凭据与 tracker）",
                                                           "resources.json", "JSON (*.json);;CSV (*.csv)")
        if not path or self._closed:
            return
        try:
            from ..core.resource_export import export_hits
            kind = "csv" if selected_filter.startswith("CSV") else "json"
            count = export_hits(hits, path, format=kind)
            self._message(f"已导出 {count} 条资源；默认脱敏链接，不包含代理订阅。")
        except ImportError:
            self._message("资源导出模块未就绪；没有写入文件。")
        except Exception as exc:
            self._message(f"导出失败：{exc}")

    def copy_selected(self):
        if self._closed:
            return
        selected = self.selected_hits()
        magnets = tuple(dict.fromkeys(hit.magnet for hit in selected if hit.downloadable))
        if not magnets:
            self._message("选中结果尚无有效磁链；有详情的结果可先补全来源磁链。")
            return
        QApplication.clipboard().setText("\n".join(magnets))
        self._message(f"已复制 {len(magnets)} 条磁链。")

    def _show_text(self, title, text):
        if self._closed:
            return
        from .studio.widgets import polish_studio_dialog, style_dialog_buttons

        dialog = QDialog(self)
        dialog.setWindowTitle(title)
        dialog.resize(620, 420)
        dialog.setAttribute(Qt.WA_DeleteOnClose)
        layout = QVBoxLayout(dialog)
        polish_studio_dialog(
            dialog,
            layout,
            str(title or "详情"),
            margins=(18, 16, 18, 16),
            spacing=10,
        )
        content = QPlainTextEdit(dialog)
        content.setReadOnly(True)
        content.setPlainText(text)
        content.setAccessibleName(title)
        layout.addWidget(content, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.Close, dialog)
        close_btn = buttons.button(QDialogButtonBox.Close)
        if close_btn is not None:
            close_btn.setText("关闭")
        style_dialog_buttons(ghost=(close_btn,))
        buttons.rejected.connect(dialog.close)
        layout.addWidget(buttons)
        self._child_dialogs.append(dialog)
        dialog.finished.connect(lambda: self._forget_dialog(dialog))
        dialog.show()
        return dialog

    def _forget_dialog(self, dialog):
        if dialog in self._child_dialogs:
            self._child_dialogs.remove(dialog)

    def show_details(self):
        hits = self.selected_hits()
        if hits and not self._closed:
            hit = hits[0]
            self._show_text("资源详情", f"{hit.title}\n\n大小：{format_size(hit)}\n日期：{hit.date_text or '未知'}\n"
                f"来源：{'、'.join(hit.sources) or hit.source_name or hit.source_id}\n"
                f"磁链哈希：{hit.info_hash or '无有效身份'}\n\n{hit.magnet}\n{hit.detail_url}\n\n"
                "仅显示已加载元数据，不证明在线可用；不会自动打开网页或调用外部程序。")

    def show_qr(self):
        hits = self.selected_hits()
        if self._closed or len(hits) != 1 or not hits[0].downloadable:
            self._message("请只选中一条有效磁链生成分享二维码。")
            return
        try:
            from .resource_qr_dialog import ResourceQrDialog

            dialog = ResourceQrDialog(hits[0].magnet, parent=self)
            dialog.setAttribute(Qt.WA_DeleteOnClose)
            self._child_dialogs.append(dialog)
            dialog.finished.connect(lambda: self._forget_dialog(dialog))
            dialog.show()
        except ImportError:
            self._message("二维码模块未就绪；不会用占位图冒充二维码。")
        except Exception as error:
            self._message(f"二维码生成失败：{error}")






    # PySide6 6.12: a queued @Slot inherited from a non-QObject mixin loses self.sender()
    # once the instance meta-object is rebuilt by __init__'s signal connects, so the two
    # queued catalog slots are re-declared here as thin pass-throughs. Their bodies stay
    # verbatim in ResourceCatalogSyncMixin; this only restores Qt meta-object registration.
    @Slot(object, object)
    def _catalog_done(self, envelope, error):
        ResourceCatalogSyncMixin._catalog_done(self, envelope, error)

    @Slot()
    def _catalog_finished(self):
        ResourceCatalogSyncMixin._catalog_finished(self)

    def manage_sources(self):
        if self._closed:
            return
        if self.property("resourceStoreError"):
            self._message("资源目录或来源不可读，修复后可保存。原文件已保留。")
            return
        if self.property("resourceSourcesOmitted"):
            self._message("目录超出显示上限，整理后可保存。原自定义源已保留。")
            return
        dialog = __getattr__("ResourceSourcesDialog")(self.source_model.sources, self,
            metadata=self._catalog.metadata, states=self._source_states)
        try:
            if dialog.exec() != QDialog.Accepted or self._closed:
                return
            sources = dialog.sources
            if self._store is None:
                self._message("资源存储未就绪；资源库开关没有保存或应用。")
                return
            self._store.save_sources(sources)
            self._invalidate_catalog_sync()
            self._clear_pending_details()
            if self.controller is not None:
                self.controller.set_sources(sources)
            self.source_model.set_sources(sources)
            self._message("资源库开关已应用；动态源只在组件可用且明确启用后查询，不自动启用上游停用源。")
        except Exception as exc:
            self._message(f"资源库开关未能应用：{exc}")
        finally:
            dialog.deleteLater()


    def wait_for_shutdown(self, timeout_ms=0):
        """Bounded parent-exit join for the owned public-rule HTTP calls."""
        until = time.monotonic() + max(0, timeout_ms) / 1000
        for kind, worker, stopped, completed in self._aux_calls:
            try:
                if worker.isRunning():
                    worker.wait(max(0, int((until - time.monotonic()) * 1000)))
            except RuntimeError:
                pass
            if not completed.is_set():
                completed.wait(max(0, until - time.monotonic()))
        return all(completed.is_set() for kind, worker, stopped, completed in self._aux_calls)

    def _apply_embedded_studio_chrome(self):
        """Hide standalone headers/mnemonics and align search & result actions to Studio tokens."""
        from .studio.theme import studio_theme as _st

        if getattr(self, "_title_label", None) is not None:
            self._title_label.hide()
        if getattr(self, "_keyword_label", None) is not None:
            self._keyword_label.setText("关键词")
            self._keyword_label.setProperty("role", "muted")
        self.catalog_label.setProperty("role", "muted")
        self.sources_button.hide()
        self.proxy_button.hide()
        self.keyword.setFixedHeight(36)
        self.start_button.setFixedHeight(36)
        self.start_button.setText("开始搜索")
        self.start_button.setIcon(_st.icon("search", "accent_fg", 14))
        self.start_button.setProperty("tier", "primary")
        self.pause_button.setText("继续" if getattr(getattr(self, "controller", None), "state", "") == "paused" else "暂停")
        self.next_button.setText("下一页")
        self.favorites_only.setText("收藏库")
        self.copy_button.setText("复制磁链")
        self.enrich_button.setText("补全磁链")
        self.favorite_button.setText("收藏")
        self.export_button.setText("导出…")
        self.details_button.setText("详情")
        if self.download_queue_button is not None:
            self.download_queue_button.setText("加入下载队列")
            self.download_queue_button.setProperty("tier", "primary")
            self.download_queue_button.setFixedHeight(28)
            self.download_queue_button.setCursor(Qt.PointingHandCursor)
        self.loaded_label.setProperty("role", "muted")
        self.status.setProperty("role", "muted")
        self.loaded_filter.setFixedHeight(32)
        self.table.setAlternatingRowColors(False)
        self.table.setProperty("chromeless", True)
        self.source_table.setAlternatingRowColors(False)
        self.source_table.setProperty("chromeless", True)
        for btn in (
            self.pause_button,
            self.next_button,
            self.filter_button,
            self.copy_button,
            self.enrich_button,
        ):
            btn.setProperty("tier", "subtle")
            btn.setFixedHeight(28)
            btn.setCursor(Qt.PointingHandCursor)
        for btn in (
            self.export_button,
            self.details_button,
            self.favorite_button,
            self.more_button,
        ):
            btn.setProperty("chrome", "tool")
            btn.setProperty("tier", "ghost")
            btn.setFixedHeight(28)
            btn.setCursor(Qt.PointingHandCursor)
        for w in (
            self.start_button,
            self.pause_button,
            self.next_button,
            self.filter_button,
            self.copy_button,
            self.export_button,
            self.details_button,
            self.favorite_button,
            self.enrich_button,
            self.more_button,
            self.loaded_label,
            self.catalog_label,
            self._keyword_label,
            self.status,
            self.table,
            self.source_table,
            self.download_queue_button,
        ):
            if w is not None:
                w.style().unpolish(w)
                w.style().polish(w)

    def shutdown(self):
        """Idempotent and nonblocking; retire HTTP work and reject late generations."""
        if self._closed:
            return
        self._closed = True
        self._invalidate_catalog_sync()
        self._clear_pending_details()
        for _kind, _worker, stopped, _completed in self._aux_calls:
            stopped.set()
        self._batch_timer.stop()
        self._filter_timer.stop()
        self._pending_hits = None
        for signal, slot in self._connections:
            try:
                signal.disconnect(slot)
            except (RuntimeError, TypeError):
                pass
        self._connections.clear()
        if self.controller is not None:
            self.controller.close()
        if self._catalog_worker is not None:
            from .qthreads import disconnect_all, release

            worker, self._catalog_worker = self._catalog_worker, None
            worker.cancel()
            disconnect_all(worker.done, worker.finished)
            release(worker)
        for dialog in list(self._child_dialogs):
            try:
                if hasattr(dialog, "shutdown"):
                    dialog.shutdown()
                dialog.close()
            except RuntimeError:
                pass
        self._child_dialogs.clear()
        if self._owns_store and self._store is not None:
            self._store.close()
        self.setEnabled(False)

    def closeEvent(self, event):
        self.shutdown()
        super().closeEvent(event)
