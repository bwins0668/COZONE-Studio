"""Netdisk virtual table model & Circuit-Breaker source manager dialog."""
from __future__ import annotations

import uuid
import weakref

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QObject, QSize, Qt, SIGNAL, Signal
from PySide6.QtGui import QColor, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from ...core.netdisk_search_adapters import search_netdisk_sources
from ...core.netdisk_search_models import (
    ALL_NETDISK_FILTER_PLATFORMS,
    ALL_SEARCH_PLATFORMS,
    AVAILABILITY_TIER_LABELS,
    LOGIN_FREE_PLATFORMS,
    NETDISK_LABELS,
    SOURCE_KINDS,
    VALIDITY_CHALLENGE,
    VALIDITY_EXPIRED,
    VALIDITY_UNKNOWN,
    VALIDITY_VALID,
    NetdiskHit,
    NetdiskSource,
)
from ...core.netdisk_search_store import (
    NetdiskSourceStore,
    curated_netdisk_source_presets,
    export_source_pack,
    import_source_pack,
)
from ...core.netdisk_source_health import (
    NetdiskHitGroup,
    NetdiskSourceCircuitBreaker,
    NetdiskSourceHealth,
    sync_remote_netdisk_feed,
)
from ..qthreads import FnWorker, disconnect_all, release
from .theme import mono_font, platform_accent, studio_theme
from .widgets import (
    StatusBadge,
    polish_studio_dialog,
    studio_alert,
    studio_prompt,
    style_dialog_buttons,
)


_KIND_LABELS = {
    "pansearch_web": "PanSearch 免代理直连",
    "pansou_api": "PanSou / PanSeek API",
    "wp_json": "WordPress 资源站 (REST)",
    "html_detail_web": "网页直连资源站",
    "tg_web": "TG 公开频道 (t.me/s)",
    "github_lanzou": "GitHub 蓝奏云索引",
    "custom_json": "自定义 JSON 接口",
    "rss_atom_web": "RSS / Atom 订阅汇总",
    "discourse_api": "Discourse 社区 JSON",
}

def _validity_color(validity: str) -> str | None:
    role = {
        VALIDITY_VALID: "ok",
        VALIDITY_EXPIRED: "err",
        VALIDITY_CHALLENGE: "warn",
    }.get(validity)
    return studio_theme.token(role) if role else None


_VALIDITY_LABELS = {
    VALIDITY_UNKNOWN: "未确认",
    VALIDITY_VALID: "有效",
    VALIDITY_EXPIRED: "已失效",
    VALIDITY_CHALLENGE: "需验证",
}


_CB_BADGE = {
    "healthy": ("健康", "ok"),
    "degraded": ("降级", "warn"),
    "open_circuit": ("熔断暂停", "err"),
}
_CB_ICON_SPEC: dict[str, tuple[str, str]] = {
    "healthy": ("check", "ok"),
    "degraded": ("alert", "warn"),
    "open_circuit": ("alert", "err"),
}


class _VirtualCellProxy:
    """Zero-allocation QTableWidgetItem-like view over virtualized NetdiskHitTableModel cells."""

    def __init__(self, model: QAbstractTableModel, row: int, col: int):
        self._idx = model.index(row, col)
        self._model = model

    def text(self) -> str:
        val = self._model.data(self._idx, Qt.DisplayRole)
        return "" if val is None else str(val)

    def data(self, role: int = Qt.UserRole):
        return self._model.data(self._idx, role)

    def toolTip(self) -> str:  # noqa: N802
        val = self._model.data(self._idx, Qt.ToolTipRole)
        return "" if val is None else str(val)


class NetdiskHitTableModel(QAbstractTableModel):
    """Virtualized O(1)-allocation model backing NetdiskSearchWidget results (flat & grouped)."""

    _HEADERS = ("平台", "资源标题", "提取码", "来源渠道", "时间", "状态", "大小", "格式", "就绪")

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._grouped = False
        self._hits: list[NetdiskHit] = []
        self._groups: list[NetdiskHitGroup] = []

    def set_entries(self, hits: list[NetdiskHit], groups: list[NetdiskHitGroup], *, grouped: bool) -> None:
        self.beginResetModel()
        self._grouped = bool(grouped)
        self._hits = list(hits or ())
        self._groups = list(groups or ()) if self._grouped else []
        self.endResetModel()

    def clear(self) -> None:
        if not self._hits and not self._groups:
            return
        self.beginResetModel()
        self._hits = []
        self._groups = []
        self.endResetModel()

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        if parent.isValid():
            return 0
        return len(self._groups) if self._grouped else len(self._hits)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else 9

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.DisplayRole):  # noqa: N802
        if role == Qt.DisplayRole and orientation == Qt.Horizontal and 0 <= section < 9:
            return self._HEADERS[section]
        return None

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole):
        if not index.isValid():
            return None
        row, col = index.row(), index.column()
        if self._grouped:
            if not 0 <= row < len(self._groups):
                return None
            grp = self._groups[row]
            best = grp.best_hit
            if role == Qt.UserRole and col == 0:
                return best
            if role == Qt.UserRole + 1 and col == 0:
                return grp
            if role == Qt.DisplayRole:
                if col == 0:
                    badges = " / ".join(
                        (f"★{NETDISK_LABELS.get(p, p)}" if p in LOGIN_FREE_PLATFORMS else NETDISK_LABELS.get(p, p))
                        for p in grp.platforms[:4]
                    )
                    return f"{badges} ({len(grp.hits)} 链)" if len(grp.hits) > 1 else badges
                return (
                    "",
                    grp.title,
                    best.password or "—",
                    f"{len(grp.hits)} 盘镜像 · 点此对比" if len(grp.hits) > 1 else best.source_name,
                    best.date_text or "—",
                    _VALIDITY_LABELS.get(best.validity, best.validity),
                    best.display_size,
                    best.display_formats,
                    AVAILABILITY_TIER_LABELS.get(best.availability_tier, best.availability_tier or "—"),
                )[col]
            if role == Qt.ToolTipRole:
                if col == 1:
                    return "\n".join(f"[{h.platform_label}] {h.url} (码:{h.password or '无'})" for h in grp.hits[:6])
                if col == 2 and best.password:
                    return "单击立即复制提取码"
                if col == 3 and len(grp.hits) > 1:
                    return "单击在右侧抽屉对比并选下同组所有镜像"
                if col in (5, 8) and best.validity_reason:
                    return best.validity_reason
            if role == Qt.ForegroundRole:
                if col == 0:
                    return QColor(studio_theme.token("ok")) if grp.has_login_free else QColor(platform_accent(best.platform, studio_theme.name))
                if col == 2:
                    return QColor(studio_theme.token("accent" if best.password else "muted"))
                if col == 3 and len(grp.hits) > 1:
                    return QColor(studio_theme.token("accent"))
                if col == 5:
                    vc = _validity_color(best.validity)
                    return QColor(vc) if vc else None
                if col == 8:
                    trole = {"L1": "ok", "L2": "accent", "L3": "warn", "L4": "err"}.get(best.availability_tier)
                    return QColor(studio_theme.token(trole)) if trole else None
            if role == Qt.FontRole and col == 2:
                return mono_font(9.0, bold=True)
            if role == Qt.TextAlignmentRole:
                if col in (2, 7, 8):
                    return int(Qt.AlignCenter)
                if col == 6:
                    return int(Qt.AlignRight | Qt.AlignVCenter)
            return None

        if not 0 <= row < len(self._hits):
            return None
        hit = self._hits[row]
        if role == Qt.UserRole and col == 0:
            return hit
        is_free = hit.platform in LOGIN_FREE_PLATFORMS
        if role == Qt.DisplayRole:
            plat_txt = f"★ {hit.platform_label} · 免登" if is_free else hit.platform_label
            return (
                plat_txt,
                hit.title,
                hit.password or "—",
                hit.channel or hit.source_name,
                hit.date_text or "—",
                _VALIDITY_LABELS.get(hit.validity, hit.validity),
                hit.display_size,
                hit.display_formats,
                AVAILABILITY_TIER_LABELS.get(hit.availability_tier, hit.availability_tier or "—"),
            )[col]
        if role == Qt.ToolTipRole:
            if col == 0 and is_free:
                return "支持免登录直接下载"
            if col == 1:
                return f"{hit.url}\n提取码：{hit.password or '无'}"
            if col == 2 and hit.password:
                return "单击立即复制提取码"
            if col in (5, 8) and hit.validity_reason:
                return hit.validity_reason
        if role == Qt.ForegroundRole:
            if col == 0:
                return QColor(studio_theme.token("ok")) if is_free else QColor(platform_accent(hit.platform, studio_theme.name))
            if col == 2:
                return QColor(studio_theme.token("accent" if hit.password else "muted"))
            if col == 5:
                vc = _validity_color(hit.validity)
                return QColor(vc) if vc else None
            if col == 8:
                trole = {"L1": "ok", "L2": "accent", "L3": "warn", "L4": "err"}.get(hit.availability_tier)
                return QColor(studio_theme.token(trole)) if trole else None
        if role == Qt.FontRole and col == 2:
            return mono_font(9.0, bold=True)
        if role == Qt.TextAlignmentRole:
            if col in (2, 7, 8):
                return int(Qt.AlignCenter)
            if col == 6:
                return int(Qt.AlignRight | Qt.AlignVCenter)
        return None


class VirtualNetdiskTable(QTableView):
    """Virtualized QTableView preserving QTableWidget helpers (.rowCount, .item, cellClicked, itemDoubleClicked)."""

    cellClicked = Signal(int, int)
    itemDoubleClicked = Signal(object)

    def __init__(self, model: NetdiskHitTableModel, parent: QWidget | None = None):
        super().__init__(parent)
        self._nd_model = model
        self.setModel(model)
        self.clicked.connect(lambda idx: self.cellClicked.emit(idx.row(), idx.column()))
        self.doubleClicked.connect(lambda idx: self.itemDoubleClicked.emit(self.item(idx.row(), idx.column())))

    def rowCount(self) -> int:  # noqa: N802
        return self._nd_model.rowCount()

    def columnCount(self) -> int:  # noqa: N802
        return self._nd_model.columnCount()

    def setRowCount(self, count: int) -> None:  # noqa: N802
        if int(count) <= 0:
            self._nd_model.clear()

    def item(self, row: int, col: int) -> _VirtualCellProxy | None:
        if not 0 <= row < self._nd_model.rowCount() or not 0 <= col < self._nd_model.columnCount():
            return None
        return _VirtualCellProxy(self._nd_model, row, col)


class NetdiskSourcesDialog(QDialog):
    """Manage PanSou API endpoints, Telegram public channel groups, and GitHub/custom netdisk sources."""

    def __init__(
        self,
        store: NetdiskSourceStore,
        parent: QWidget | None = None,
        *,
        circuit_breaker: NetdiskSourceCircuitBreaker | None = None,
    ):
        super().__init__(parent)
        self.setObjectName("ogStudioModal")
        self.setWindowTitle("网盘源管理")
        self.resize(860, 560)
        self._store = store
        self._health = NetdiskSourceHealth(store._dir)
        self._circuit_breaker = circuit_breaker or NetdiskSourceCircuitBreaker(health=self._health)
        self._sources: list[NetdiskSource] = list(store.load())
        self._current_idx: int = -1
        self._loading = False
        self._workers: set[FnWorker] = set()
        self._shut: bool = False

        root = QVBoxLayout(self)
        polish_studio_dialog(
            self,
            root,
            "网盘源管理",
            "内置 PanSearch、PanSou 与资源站直连；公开频道走搜索代理。",
            margins=(18, 16, 18, 16),
            spacing=10,
        )

        split = QSplitter(Qt.Horizontal, self)
        root.addWidget(split, 1)

        # Left list + compact primary/menu toolbar (fits cleanly inside 290px width)
        left = QWidget(split)
        llay = QVBoxLayout(left)
        llay.setContentsMargins(0, 0, 6, 0)
        llay.setSpacing(8)

        self.list_widget = QListWidget(left)
        self.list_widget.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.list_widget.setAlternatingRowColors(False)
        self.list_widget.setIconSize(QSize(14, 14))
        self.list_widget.currentRowChanged.connect(self._on_row_selected)
        QShortcut(QKeySequence(Qt.Key_Delete), self.list_widget, self._delete_current, context=Qt.WidgetShortcut)
        llay.addWidget(self.list_widget, 1)

        left_actions = QHBoxLayout()
        left_actions.setContentsMargins(0, 0, 0, 0)
        left_actions.setSpacing(4)

        self.add_source_btn = QPushButton("新增", left)
        self.add_source_btn.setProperty("tier", "subtle")
        self.add_source_btn.setFixedHeight(28)
        self.add_source_btn.setCursor(Qt.PointingHandCursor)
        self.add_source_btn.setToolTip("新增网盘搜索源")
        add_menu = QMenu(self.add_source_btn)
        add_menu.addAction("PanSou / PanSeek API", lambda: self._add_preset("pansou_api"))
        add_menu.addAction("WordPress 资源站", lambda: self._add_preset("wp_json"))
        add_menu.addAction("网页直连资源站", lambda: self._add_preset("html_detail_web"))
        add_menu.addAction("Telegram 公开频道", lambda: self._add_preset("tg_web"))
        add_menu.addSeparator()
        add_menu.addAction("精选预设源…", self._add_curated_preset)
        self.add_source_btn.setMenu(add_menu)

        self.quick_test_btn = QPushButton("测试", left)
        self.quick_test_btn.setProperty("chrome", "tool")
        self.quick_test_btn.setProperty("tier", "ghost")
        self.quick_test_btn.setFixedHeight(28)
        self.quick_test_btn.setCursor(Qt.PointingHandCursor)
        self.quick_test_btn.setToolTip("测试当前选中源")
        self.quick_test_btn.clicked.connect(self._test_current_source)

        self.delete_btn = QPushButton("删除", left)
        self.delete_btn.setProperty("tier", "danger")
        self.delete_btn.setFixedHeight(28)
        self.delete_btn.setCursor(Qt.PointingHandCursor)
        self.delete_btn.clicked.connect(self._delete_current)

        self.more_actions_btn = QPushButton("更多操作", left)
        self.more_actions_btn.setProperty("chrome", "tool")
        self.more_actions_btn.setProperty("tier", "ghost")
        self.more_actions_btn.setFixedHeight(28)
        self.more_actions_btn.setCursor(Qt.PointingHandCursor)
        more_menu = QMenu(self.more_actions_btn)
        more_menu.addAction("导入 JSON…", self._import_json)
        more_menu.addAction("导出 JSON…", self._export_json)
        more_menu.addSeparator()
        more_menu.addAction("导入源包…", self._import_source_pack)
        more_menu.addAction("导出源包…", self._export_source_pack)
        more_menu.addSeparator()
        self._sync_feed_action = more_menu.addAction("同步订阅…", self._sync_remote_feed)
        more_menu.addSeparator()
        more_menu.addAction("恢复默认", self._reset_defaults)
        self.more_actions_btn.setMenu(more_menu)

        # Keep hidden compatibility button attribute for any callers inspecting sync_feed_btn
        self.sync_feed_btn = QPushButton("同步订阅…", self)
        self.sync_feed_btn.setToolTip("合并公开 JSON 订阅的直连源")
        self.sync_feed_btn.clicked.connect(self._sync_remote_feed)
        self.sync_feed_btn.hide()

        left_actions.addWidget(self.add_source_btn)
        left_actions.addWidget(self.quick_test_btn)
        left_actions.addWidget(self.delete_btn)
        left_actions.addStretch(1)
        left_actions.addWidget(self.more_actions_btn)
        llay.addLayout(left_actions)

        # Right editor form
        right = QWidget(split)
        rlay = QVBoxLayout(right)
        rlay.setContentsMargins(8, 0, 0, 0)
        form = QFormLayout()
        form.setSpacing(8)

        self.ed_name = QLineEdit(right)
        self.cb_kind = QComboBox(right)
        for k in SOURCE_KINDS:
            self.cb_kind.addItem(_KIND_LABELS.get(k, k), k)
        self.cb_enabled = QCheckBox("启用此搜索源", right)
        self.cb_proxy = QCheckBox("请求走 Clash / 搜索代理（本机 127.0.0.1 始终直连）", right)
        self.ed_endpoint = QLineEdit(right)
        self.ed_token = QLineEdit(right)
        self.ed_token.setToolTip("可选 Bearer 或 GitHub 令牌")
        self.ed_channels = QPlainTextEdit(right)
        self.ed_channels.setToolTip("每行一个或逗号分隔，不含 @")
        self.ed_channels.setFixedHeight(96)
        self.ed_note = QLineEdit(right)

        form.addRow("名称：", self.ed_name)
        form.addRow("协议类型：", self.cb_kind)
        form.addRow("", self.cb_enabled)
        form.addRow("", self.cb_proxy)
        form.addRow("接口地址：", self.ed_endpoint)
        form.addRow("频道清单：", self.ed_channels)
        form.addRow("访问令牌：", self.ed_token)
        form.addRow("备注说明：", self.ed_note)
        rlay.addLayout(form)

        test_row = QHBoxLayout()
        test_row.setSpacing(6)
        self.cb_status_badge = StatusBadge("健康", "ok", right)
        test_row.addWidget(self.cb_status_badge)
        self.test_conn_btn = QPushButton("测试连接", right)
        self.test_conn_btn.setProperty("tier", "subtle")
        self.test_conn_btn.setFixedHeight(28)
        self.test_conn_btn.setCursor(Qt.PointingHandCursor)
        self.test_conn_btn.clicked.connect(self._test_current_source)
        self.force_probe_btn = QPushButton("立即重试", right)
        self.force_probe_btn.setProperty("tier", "subtle")
        self.force_probe_btn.setFixedHeight(28)
        self.force_probe_btn.setCursor(Qt.PointingHandCursor)
        self.force_probe_btn.setToolTip("跳过故障冷却，立即测试")
        self.force_probe_btn.clicked.connect(lambda: self._test_current_source(explicit_retry=True))
        self.reset_cool_btn = QPushButton("清除冷却", right)
        self.reset_cool_btn.setProperty("chrome", "tool")
        self.reset_cool_btn.setProperty("tier", "ghost")
        self.reset_cool_btn.setFixedHeight(28)
        self.reset_cool_btn.setCursor(Qt.PointingHandCursor)
        self.reset_cool_btn.clicked.connect(self._clear_current_cooldown)
        self.test_res_lbl = QLabel("", right)
        self.test_res_lbl.setProperty("role", "muted")
        self.test_res_lbl.setWordWrap(True)
        test_row.addWidget(self.test_conn_btn)
        test_row.addWidget(self.force_probe_btn)
        test_row.addWidget(self.reset_cool_btn)
        test_row.addWidget(self.test_res_lbl, 1)
        rlay.addLayout(test_row)
        rlay.addStretch(1)

        split.setSizes([290, 490])

        for w in (self.ed_name, self.ed_endpoint, self.ed_token, self.ed_note):
            w.textEdited.connect(self._commit_current)
        self.cb_kind.currentIndexChanged.connect(self._commit_current)
        self.cb_enabled.toggled.connect(self._commit_current)
        self.cb_proxy.toggled.connect(self._commit_current)
        self.ed_channels.textChanged.connect(self._commit_current)

        btns = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel, self)
        save_btn = btns.button(QDialogButtonBox.Save)
        cancel_btn = btns.button(QDialogButtonBox.Cancel)
        if save_btn is not None:
            save_btn.setText("保存配置")
        if cancel_btn is not None:
            cancel_btn.setText("取消")
        style_dialog_buttons(primary=(save_btn,), ghost=(cancel_btn,))
        btns.accepted.connect(self._on_save)
        btns.rejected.connect(self.reject)
        root.addWidget(btns)

        self._refresh_list()
        if self._sources:
            self.list_widget.setCurrentRow(0)
        self._bind_theme_refresh()

    def _bind_theme_refresh(self) -> None:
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
            dlg = ref()
            if dlg is None:
                _unbind()
                return
            try:
                for row, src in enumerate(dlg._sources):
                    it = dlg.list_widget.item(row)
                    if it is not None:
                        dlg._apply_source_item(it, src)
            except RuntimeError:
                _unbind()

        studio_theme.theme_changed.connect(_on_theme)
        try:
            self.destroyed.connect(_unbind)
        except (AttributeError, RuntimeError, TypeError):
            pass

    def _sync_cb_badge(self, source_id: str) -> None:
        st = self._circuit_breaker.status(source_id)
        lbl, role = _CB_BADGE.get(st, ("健康", "ok"))
        self.cb_status_badge.set_badge(lbl, role)

    def _apply_source_item(self, item: QListWidgetItem, src: NetdiskSource) -> None:
        cb_st = self._circuit_breaker.status(src.id)
        if src.enabled:
            icon_name, color_role = _CB_ICON_SPEC.get(cb_st, ("check", "ok"))
            item.setIcon(studio_theme.icon(icon_name, color_role, 14))
            item.setForeground(studio_theme.color("text"))
        else:
            item.setIcon(studio_theme.icon("pause", "subtle", 14))
            item.setForeground(studio_theme.color("muted"))
        item.setText(f"{src.name}  [{_KIND_LABELS.get(src.kind, src.kind)}]")

    def _refresh_list(self) -> None:
        self.list_widget.blockSignals(True)
        self.list_widget.clear()
        for src in self._sources:
            item = QListWidgetItem()
            self._apply_source_item(item, src)
            self.list_widget.addItem(item)
        self.list_widget.blockSignals(False)

    def _on_row_selected(self, row: int) -> None:
        self._current_idx = row
        if not 0 <= row < len(self._sources):
            return
        src = self._sources[row]
        self._loading = True
        try:
            self.ed_name.setText(src.name)
            idx = self.cb_kind.findData(src.kind)
            if idx >= 0:
                self.cb_kind.setCurrentIndex(idx)
            self.cb_enabled.setChecked(src.enabled)
            self.cb_proxy.setChecked(src.needs_proxy)
            self.ed_endpoint.setText(src.endpoint)
            self.ed_channels.setPlainText("\n".join(src.channels))
            self.ed_token.setText(src.token)
            self.ed_note.setText(src.note)
            self._sync_cb_badge(src.id)
            self.test_res_lbl.setText(f"健康度：{self._health.summary_text(src.id)}")
        finally:
            self._loading = False

    def _commit_current(self, *_args) -> None:
        if self._loading or not 0 <= self._current_idx < len(self._sources):
            return
        prev = self._sources[self._current_idx]
        kind = str(self.cb_kind.currentData() or prev.kind)
        raw_ch = self.ed_channels.toPlainText()
        channels = tuple(c.strip().lstrip("@") for c in raw_ch.replace(",", "\n").splitlines() if c.strip())
        updated = NetdiskSource(
            id=prev.id,
            name=self.ed_name.text().strip() or prev.name,
            kind=kind,
            endpoint=self.ed_endpoint.text().strip(),
            channels=channels,
            platforms=ALL_SEARCH_PLATFORMS if kind == "pansou_api" else prev.platforms,
            enabled=self.cb_enabled.isChecked(),
            needs_proxy=self.cb_proxy.isChecked(),
            token=self.ed_token.text().strip(),
            note=self.ed_note.text().strip(),
        )
        self._sources[self._current_idx] = updated
        it = self.list_widget.item(self._current_idx)
        if it is not None:
            self._apply_source_item(it, updated)

    def _add_preset(self, kind: str) -> None:
        sid = f"{kind}_{uuid.uuid4().hex[:6]}"
        if kind == "pansou_api":
            src = NetdiskSource(
                id=sid,
                name="自定义 PanSou API",
                kind="pansou_api",
                endpoint="http://127.0.0.1:8888/api/search",
                platforms=ALL_SEARCH_PLATFORMS,
                enabled=True,
                needs_proxy=False,
                note="自建 PanSou / PanSeek 接口",
            )
        elif kind == "wp_json":
            src = NetdiskSource(
                id=sid,
                name="自定义 WordPress 软件/资源站",
                kind="wp_json",
                endpoint="https://example.com/wp-json/wp/v2/posts",
                platforms=ALL_NETDISK_FILTER_PLATFORMS,
                enabled=True,
                needs_proxy=False,
                note="标准 WordPress REST 文章接口，自动提取文章中的各网盘链接与提取码",
            )
        elif kind == "html_detail_web":
            src = NetdiskSource(
                id=sid,
                name="自定义网页直连资源站",
                kind="html_detail_web",
                endpoint="https://example.com/?s={keyword}",
                platforms=ALL_NETDISK_FILTER_PLATFORMS,
                enabled=True,
                needs_proxy=False,
                note="搜索页自动抓取前 3 篇同源详情页中的各网盘分享链接与提取码",
            )
        else:
            src = NetdiskSource(
                id=sid,
                name="自定义 TG 公开频道组",
                kind="tg_web",
                endpoint="https://t.me/s/",
                channels=("Quark_Movies",),
                platforms=ALL_NETDISK_FILTER_PLATFORMS,
                enabled=True,
                needs_proxy=True,
                note="通过 t.me/s 抓取公开频道中的网盘分享链接",
            )
        self._sources.append(src)
        self._refresh_list()
        self.list_widget.setCurrentRow(len(self._sources) - 1)

    def _add_curated_preset(self) -> None:
        existing_ids = {s.id for s in self._sources}
        presets = [p for p in curated_netdisk_source_presets() if p.id not in existing_ids]
        if not presets:
            presets = list(curated_netdisk_source_presets())
        menu = QMenu(self)
        for preset in presets:
            menu.addAction(
                preset.name,
                lambda _c=False, p=preset: (
                    self._sources.append(p if p.id not in existing_ids else NetdiskSource(
                        id=f"{p.id}_{uuid.uuid4().hex[:6]}",
                        name=p.name,
                        kind=p.kind,
                        endpoint=p.endpoint,
                        channels=p.channels,
                        platforms=p.platforms,
                        enabled=p.enabled,
                        needs_proxy=p.needs_proxy,
                        token=p.token,
                        note=p.note,
                    )),
                    self._refresh_list(),
                    self.list_widget.setCurrentRow(len(self._sources) - 1),
                ),
            )
        menu.exec(self.cursor().pos())

    def _delete_current(self) -> None:
        rows = sorted({idx.row() for idx in self.list_widget.selectionModel().selectedIndexes()}, reverse=True)
        if not rows and 0 <= self._current_idx < len(self._sources):
            rows = [self._current_idx]
        if not rows:
            return
        for row in rows:
            if 0 <= row < len(self._sources):
                self._sources.pop(row)
        self._current_idx = -1
        self._refresh_list()
        if self._sources:
            self.list_widget.setCurrentRow(0)

    def _import_json(self) -> None:
        fn, _ = QFileDialog.getOpenFileName(self, "导入网盘源配置 JSON", "", "JSON (*.json);;所有文件 (*)")
        if not fn:
            return
        try:
            with open(fn, encoding="utf-8") as f:
                imported = NetdiskSourceStore.import_json(f.read())
            self._sources = list(imported)
            self._refresh_list()
            if self._sources:
                self.list_widget.setCurrentRow(0)
        except Exception as exc:
            studio_alert(self, "导入失败", str(exc), level="error")

    def _export_json(self) -> None:
        fn, _ = QFileDialog.getSaveFileName(self, "导出网盘源配置 JSON", "netdisk_sources.json", "JSON (*.json)")
        if not fn:
            return
        try:
            self._commit_current()
            with open(fn, "w", encoding="utf-8") as f:
                f.write(NetdiskSourceStore.export_json(self._sources))
        except Exception as exc:
            studio_alert(self, "导出失败", str(exc), level="error")

    def _import_source_pack(self) -> None:
        fn, _ = QFileDialog.getOpenFileName(self, "导入校验分享源包", "", "源包 JSON (*.json);;所有文件 (*)")
        if not fn:
            return
        try:
            self._commit_current()
            with open(fn, encoding="utf-8") as f:
                res = import_source_pack(f.read(), existing=self._sources)
            self._sources = list(res.merged)
            self._refresh_list()
            if self._sources:
                self.list_widget.setCurrentRow(0)
            self.test_res_lbl.setText(
                f"校验导入完成：合并 +{res.added_count} 个新源，跳过重复 {res.skipped_count} 项"
            )
        except Exception as exc:
            studio_alert(self, "源包校验失败", str(exc), level="error")

    def _export_source_pack(self) -> None:
        fn, _ = QFileDialog.getSaveFileName(
            self,
            "导出 SHA-256 校验网盘源包",
            "cozone_netdisk_source_pack.json",
            "JSON (*.json)",
        )
        if not fn:
            return
        try:
            self._commit_current()
            payload = export_source_pack(self._sources)
            with open(fn, "w", encoding="utf-8") as f:
                f.write(payload)
            self.test_res_lbl.setText(f"已导出脱敏校验源包到：{fn}")
        except Exception as exc:
            studio_alert(self, "导出源包失败", str(exc), level="error")

    def _reset_defaults(self) -> None:
        self._sources = list(self._store.reset_defaults())
        self._refresh_list()
        if self._sources:
            self.list_widget.setCurrentRow(0)

    def _clear_current_cooldown(self) -> None:
        if not 0 <= self._current_idx < len(self._sources):
            return
        src = self._sources[self._current_idx]
        self._health.reset_source(src.id)
        self._circuit_breaker.reset(src.id)
        self._sync_cb_badge(src.id)
        self._refresh_list()
        self.list_widget.setCurrentRow(self._current_idx)
        self.test_res_lbl.setText(f"已清除熔断与冷却 · 健康度：{self._health.summary_text(src.id)}")

    def _sync_remote_feed(self) -> None:
        url, ok = studio_prompt(
            self,
            "同步远程网盘源订阅",
            "输入公开 JSON 网盘源订阅链接（http/https）：",
            placeholder="https://example.com/netdisk_sources.json",
        )
        if not ok or not url.strip():
            return
        self.sync_feed_btn.setEnabled(False)
        self._sync_feed_action.setEnabled(False)
        self.test_res_lbl.setText("正在拉取远程订阅源…")
        snap = tuple(self._sources)
        feed_url = url.strip()

        def _work(_stop):
            return sync_remote_netdisk_feed(feed_url, snap)

        w = FnWorker(_work)
        self._workers.add(w)
        QObject.connect(
            w,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, wk=w: self._on_sync_feed_done(wk, res, err),
            Qt.QueuedConnection,
        )
        w.start()

    def _on_sync_feed_done(self, worker: FnWorker, res, err) -> None:
        self._workers.discard(worker)
        release(worker)
        if self._shut:
            return
        try:
            self.sync_feed_btn.setEnabled(True)
            self._sync_feed_action.setEnabled(True)
            if err or not res:
                self.test_res_lbl.setText(f"同步失败：{err}")
                return
            merged, added = res
            self._sources = list(merged)
            self._refresh_list()
            self.test_res_lbl.setText(f"同步完成：新增 {added} 个网盘源（当前共 {len(self._sources)} 个）")
        except RuntimeError:
            pass

    def _on_save(self) -> None:
        self._commit_current()
        self._store.save(self._sources)
        self.accept()

    def _test_current_source(self, *, explicit_retry: bool = False) -> None:
        self._commit_current()
        if not 0 <= self._current_idx < len(self._sources):
            return
        src = self._sources[self._current_idx]
        if src.kind == "tg_web" and not src.channels:
            self.test_res_lbl.setText("在频道清单中填写至少一个公开频道名")
            return
        self.test_conn_btn.setEnabled(False)
        self.quick_test_btn.setEnabled(False)
        self.force_probe_btn.setEnabled(False)
        self.test_res_lbl.setText("正在重新连接" if explicit_retry else "正在测试连接…")
        import time as _time
        from dataclasses import replace as _replace

        probe_src = _replace(src, enabled=True)
        cb = self._circuit_breaker

        def _work(stop):
            t0 = _time.monotonic()
            hits, states = search_netdisk_sources(
                [probe_src],
                "potplayer",
                stop=stop,
                timeout=15.0,
                circuit_breaker=cb,
                explicit_retry=explicit_retry,
            )
            ms = int((_time.monotonic() - t0) * 1000)
            return len(hits), states.get(probe_src.id) or {}, ms, probe_src.id

        w = FnWorker(_work)
        self._workers.add(w)
        QObject.connect(
            w,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, wk=w: self._on_test_done(wk, res, err),
            Qt.QueuedConnection,
        )
        w.start()

    def _on_test_done(self, worker: FnWorker, res, err) -> None:
        self._workers.discard(worker)
        release(worker)
        if self._shut:
            return
        try:
            self.test_conn_btn.setEnabled(True)
            self.quick_test_btn.setEnabled(True)
            self.force_probe_btn.setEnabled(True)
            if err or not res:
                self.test_res_lbl.setText(f"连接失败：{err}")
                return
            n, st, ms, sid = res
            self._sync_cb_badge(sid)
            self._refresh_list()
            if 0 <= self._current_idx < len(self._sources):
                self.list_widget.setCurrentRow(self._current_idx)
            state = st.get("state")
            if state == "ok":
                self.test_res_lbl.setText(f"连接正常（{ms} ms，示例返回 {n} 条）")
            elif state == "open_circuit":
                self.test_res_lbl.setText("来源仍在故障冷却期，可立即重试")
            elif state == "needs_proxy":
                self.test_res_lbl.setText("此源需要代理，启动搜索代理后重试")
            else:
                self.test_res_lbl.setText(f"暂不可达：{st.get('error') or state}")
        except RuntimeError:
            pass

    def shutdown(self) -> None:
        if self._shut:
            return
        self._shut = True
        for w in list(self._workers):
            w.cancel()
            disconnect_all(w.done)
            release(w)
        self._workers.clear()

    def done(self, result: int) -> None:  # noqa: N802
        self.shutdown()
        super().done(result)

    def closeEvent(self, event) -> None:  # noqa: N802
        self.shutdown()
        super().closeEvent(event)
