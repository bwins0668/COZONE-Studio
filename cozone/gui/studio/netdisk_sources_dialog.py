"""Netdisk virtual table model & Circuit-Breaker source manager dialog."""
from __future__ import annotations

from dataclasses import dataclass, replace as _dc_replace
import time
import uuid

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

from ...core.netdisk_search_adapters import extract_share_code, normalize_share_code, search_netdisk_sources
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
    SourceImportPreflightResult,
    curated_netdisk_source_presets,
    default_netdisk_sources,
    export_source_pack_to_file,
    export_sources_json_to_file,
    format_write_error,
    import_source_pack,
    preflight_merge_sources_json,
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
    _bind_theme_changed,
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

def _srgb_luminance(color: QColor) -> float:
    rgb = (color.red() / 255.0, color.green() / 255.0, color.blue() / 255.0)
    lin = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def _wcag_contrast(fg: QColor, bg: QColor) -> float:
    l1, l2 = _srgb_luminance(fg), _srgb_luminance(bg)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def _theme_table_bg_hexes() -> tuple[str, ...]:
    return (
        studio_theme.token("surface"),
        studio_theme.token("card"),
        studio_theme.token("card2"),
    )


def _ensure_wcag_fg(fg_hex: str, bg_hexes: tuple[str, ...] | None = None, *, min_ratio: float = 4.6) -> QColor:
    """Calibrate *fg_hex* toward theme primary text only when needed to satisfy WCAG AA >= 4.5:1."""
    fg = QColor(fg_hex)
    bgs = [QColor(b) for b in (bg_hexes if bg_hexes is not None else _theme_table_bg_hexes()) if b]
    if not bgs or all(_wcag_contrast(fg, bg) >= min_ratio for bg in bgs):
        return fg
    anchor = QColor(studio_theme.token("text"))
    lo, hi = 0.0, 1.0
    best = anchor
    for _ in range(12):
        mid = (lo + hi) * 0.5
        cand = QColor(
            int(round(fg.red() + (anchor.red() - fg.red()) * mid)),
            int(round(fg.green() + (anchor.green() - fg.green()) * mid)),
            int(round(fg.blue() + (anchor.blue() - fg.blue()) * mid)),
        )
        if all(_wcag_contrast(cand, bg) >= min_ratio for bg in bgs):
            best = cand
            hi = mid
        else:
            lo = mid
    return best


def _resolved_hit_code(hit: NetdiskHit) -> str:
    return normalize_share_code(hit.password) or extract_share_code(hit.url, hit.title)


def _validity_color(validity: str) -> str | None:
    role = {
        VALIDITY_VALID: "ok",
        VALIDITY_EXPIRED: "err",
        VALIDITY_CHALLENGE: "warn",
    }.get(validity)
    if not role:
        return None
    return _ensure_wcag_fg(studio_theme.token(role)).name()


@dataclass(frozen=True)
class SourceProbeRecord:
    """Explicit real local probe status separated from preset source configuration."""

    state: str = "unprobed"  # "unprobed" | "ok" | "failed"
    latency_ms: int = 0
    hit_count: int = 0
    reason: str = ""
    probed_at: float = 0.0

    def formatted_time(self) -> str:
        if self.probed_at <= 0.0:
            return ""
        try:
            return time.strftime("%m-%d %H:%M:%S", time.localtime(self.probed_at))
        except Exception:
            return ""

    def badge_spec(self) -> tuple[str, str]:
        if self.state == "ok":
            return f"本机实测 {max(1, int(self.latency_ms))} ms", "ok"
        if self.state == "failed":
            return "验证失败", "err"
        return "未实测", "muted"

    def list_tag(self) -> str:
        if self.state == "ok":
            return f"实测 {max(1, int(self.latency_ms))} ms"
        if self.state == "failed":
            return "验证失败"
        return "未实测"

    def detail_text(self) -> str:
        ts = self.formatted_time()
        if self.state == "ok":
            parts = []
            if self.reason:
                parts.append(self.reason)
            elif self.hit_count > 0:
                parts.append(f"示例返回 {self.hit_count} 条")
            if ts:
                parts.append(f"实测时间 {ts}")
            return " · ".join(parts) if parts else f"本机实测 {max(1, int(self.latency_ms))} ms"
        if self.state == "failed":
            reason = self.reason or "连接异常"
            return f"原因：{reason} · 实测时间 {ts}" if ts else f"原因：{reason}"
        return "尚未本机实测（预设状态不代表本机可达）"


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
            best_code = _resolved_hit_code(best)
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
                    best_code or "—",
                    f"{len(grp.hits)} 盘镜像 · 点此对比" if len(grp.hits) > 1 else best.source_name,
                    best.date_text or "—",
                    _VALIDITY_LABELS.get(best.validity, best.validity),
                    best.display_size,
                    best.display_formats,
                    AVAILABILITY_TIER_LABELS.get(best.availability_tier, best.availability_tier or "—"),
                )[col]
            if role == Qt.ToolTipRole:
                if col == 1:
                    return "\n".join(f"[{h.platform_label}] {h.url} (码:{_resolved_hit_code(h) or '无'})" for h in grp.hits[:6])
                if col == 2 and best_code:
                    return "单击立即复制提取码"
                if col == 3 and len(grp.hits) > 1:
                    return "单击在右侧抽屉对比并选下同组所有镜像"
                if col in (5, 8) and best.validity_reason:
                    return best.validity_reason
            if role == Qt.ForegroundRole:
                if col == 0:
                    base_hex = studio_theme.token("ok") if grp.has_login_free else platform_accent(best.platform, studio_theme.name)
                    return _ensure_wcag_fg(base_hex)
                if col == 2:
                    return _ensure_wcag_fg(studio_theme.token("accent" if best_code else "muted"))
                if col == 3 and len(grp.hits) > 1:
                    return _ensure_wcag_fg(studio_theme.token("accent"))
                if col == 5:
                    vc = _validity_color(best.validity)
                    return QColor(vc) if vc else None
                if col == 8:
                    trole = {"L1": "ok", "L2": "accent", "L3": "warn", "L4": "err"}.get(best.availability_tier)
                    return _ensure_wcag_fg(studio_theme.token(trole)) if trole else None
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
        hit_code = _resolved_hit_code(hit)
        if role == Qt.UserRole and col == 0:
            return hit
        is_free = hit.platform in LOGIN_FREE_PLATFORMS
        if role == Qt.DisplayRole:
            plat_txt = f"★ {hit.platform_label} · 免登" if is_free else hit.platform_label
            return (
                plat_txt,
                hit.title,
                hit_code or "—",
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
                return f"{hit.url}\n提取码：{hit_code or '无'}"
            if col == 2 and hit_code:
                return "单击立即复制提取码"
            if col in (5, 8) and hit.validity_reason:
                return hit.validity_reason
        if role == Qt.ForegroundRole:
            if col == 0:
                base_hex = studio_theme.token("ok") if is_free else platform_accent(hit.platform, studio_theme.name)
                return _ensure_wcag_fg(base_hex)
            if col == 2:
                return _ensure_wcag_fg(studio_theme.token("accent" if hit_code else "muted"))
            if col == 5:
                vc = _validity_color(hit.validity)
                return QColor(vc) if vc else None
            if col == 8:
                trole = {"L1": "ok", "L2": "accent", "L3": "warn", "L4": "err"}.get(hit.availability_tier)
                return _ensure_wcag_fg(studio_theme.token(trole)) if trole else None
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
        fetcher=None,
    ):
        super().__init__(parent)
        self.setObjectName("ogStudioModal")
        self.setWindowTitle("网盘源管理")
        self.resize(880, 580)
        self._store = store
        self._health = NetdiskSourceHealth(store._dir)
        self._circuit_breaker = circuit_breaker or NetdiskSourceCircuitBreaker(health=self._health)
        self._fetcher = fetcher
        self._builtin_ids: frozenset[str] = frozenset(s.id for s in default_netdisk_sources())
        self._probe_records: dict[str, SourceProbeRecord] = {}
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
        add_menu.addAction("RSS / Atom 订阅源", lambda: self._add_preset("rss_atom_web"))
        add_menu.addAction("Discourse 社区 JSON", lambda: self._add_preset("discourse_api"))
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

        probe_row = QHBoxLayout()
        probe_row.setSpacing(6)
        self.preset_state_badge = StatusBadge("内置预设 · 已启用", "accent", right)
        self.preset_state_badge.setToolTip("预设配置与启用状态")
        self.probe_status_badge = StatusBadge("未实测", "muted", right)
        self.probe_status_badge.setToolTip("本机连接实测结果")
        self.probe_detail_lbl = QLabel("尚未本机实测（预设状态不代表本机可达）", right)
        self.probe_detail_lbl.setProperty("role", "muted")
        self.probe_detail_lbl.setWordWrap(True)
        probe_row.addWidget(self.preset_state_badge)
        probe_row.addWidget(self.probe_status_badge)
        probe_row.addWidget(self.probe_detail_lbl, 1)
        rlay.addLayout(probe_row)

        test_row = QHBoxLayout()
        test_row.setSpacing(6)
        self.cb_status_badge = StatusBadge("健康", "ok", right)
        self.cb_status_badge.setToolTip("熔断器运行状态")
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

        split.setSizes([310, 490])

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
        _bind_theme_changed(self, "apply_theme")
        self.apply_theme()

    def apply_theme(self, _name: str = "") -> None:
        if self._shut:
            return
        try:
            for row, src in enumerate(self._sources):
                it = self.list_widget.item(row)
                if it is not None:
                    self._apply_source_item(it, src)
            if 0 <= self._current_idx < len(self._sources):
                self._sync_status_badges(self._sources[self._current_idx])
        except RuntimeError:
            pass

    def _resolve_probe_record(self, source_id: str) -> SourceProbeRecord:
        rec = self._probe_records.get(source_id)
        if rec is not None:
            return rec
        with self._health._lock:
            entry = dict(self._health._data.get(source_id) or {})
        if not entry:
            return SourceProbeRecord(state="unprobed")
        ok_n = int(entry.get("ok") or 0)
        fail_n = int(entry.get("fail") or 0)
        streak = int(entry.get("streak") or 0)
        avg_ms = int(round(float(entry.get("avg_ms") or 0.0)))
        last_ok = float(entry.get("last_ok") or 0.0)
        last_fail = float(entry.get("last_fail") or 0.0)
        last_err = str(entry.get("last_error") or "").strip()
        if ok_n <= 0 and fail_n <= 0:
            return SourceProbeRecord(state="unprobed")
        if streak > 0 or (fail_n > 0 and ok_n == 0):
            return SourceProbeRecord(
                state="failed",
                latency_ms=avg_ms,
                reason=last_err or "最近请求失败",
                probed_at=last_fail or last_ok,
            )
        return SourceProbeRecord(
            state="ok",
            latency_ms=max(1, avg_ms),
            reason=self._health.summary_text(source_id),
            probed_at=last_ok,
        )

    def _preset_badge_spec(self, src: NetdiskSource) -> tuple[str, str]:
        origin = "内置预设" if src.id in self._builtin_ids else "自定义源"
        if not src.enabled:
            return f"{origin} · 未启用", "muted"
        if src.needs_proxy:
            return f"{origin} · 需代理", "warn"
        return f"{origin} · 已启用", "accent"

    def _sync_cb_badge(self, source_id: str) -> None:
        st = self._circuit_breaker.status(source_id)
        lbl, role = _CB_BADGE.get(st, ("健康", "ok"))
        self.cb_status_badge.set_badge(lbl, role)

    def _sync_status_badges(self, src: NetdiskSource) -> None:
        p_lbl, p_role = self._preset_badge_spec(src)
        self.preset_state_badge.set_badge(p_lbl, p_role)
        rec = self._resolve_probe_record(src.id)
        pr_lbl, pr_role = rec.badge_spec()
        self.probe_status_badge.set_badge(pr_lbl, pr_role)
        self.probe_detail_lbl.setText(rec.detail_text())
        self._sync_cb_badge(src.id)

    def _apply_source_item(self, item: QListWidgetItem, src: NetdiskSource) -> None:
        cb_st = self._circuit_breaker.status(src.id)
        rec = self._resolve_probe_record(src.id)
        list_bgs = (studio_theme.token("surface"), studio_theme.token("card"))
        if src.enabled:
            if rec.state == "failed" or cb_st == "open_circuit":
                icon_name, color_role = ("alert", "err")
            elif rec.state == "ok":
                icon_name, color_role = ("check", "ok")
            elif cb_st == "degraded":
                icon_name, color_role = ("alert", "warn")
            else:
                icon_name, color_role = ("info", "muted")
            item.setIcon(studio_theme.icon(icon_name, color_role, 14))
            item.setForeground(_ensure_wcag_fg(studio_theme.token("text"), list_bgs))
        else:
            item.setIcon(studio_theme.icon("pause", "muted", 14))
            item.setForeground(_ensure_wcag_fg(studio_theme.token("muted"), list_bgs))
        item.setText(f"[{rec.list_tag()}] {src.name}  [{_KIND_LABELS.get(src.kind, src.kind)}]")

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
            self._sync_status_badges(src)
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
        self._sync_status_badges(updated)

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
        elif kind == "rss_atom_web":
            src = NetdiskSource(
                id=sid,
                name="自定义 RSS / Atom 订阅源",
                kind="rss_atom_web",
                endpoint="https://example.com/feed",
                platforms=ALL_SEARCH_PLATFORMS,
                enabled=True,
                needs_proxy=False,
                note="支持软件站、影视站、无损音乐站与开源仓库的 RSS/Atom XML 检索",
            )
        elif kind == "discourse_api":
            src = NetdiskSource(
                id=sid,
                name="自定义 Discourse 社区源",
                kind="discourse_api",
                endpoint="https://discourse.example/search.json?q={keyword}",
                platforms=ALL_SEARCH_PLATFORMS,
                enabled=True,
                needs_proxy=False,
                note="填写 Discourse 社区 /search.json?q={keyword} 接口以提取分享帖",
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

    def import_json_text(
        self,
        raw_text: str | bytes,
        *,
        allow_private: bool = False,
    ) -> SourceImportPreflightResult:
        """Preflight-validate and idempotently merge JSON sources without corrupting existing sources."""
        self._commit_current()
        res = preflight_merge_sources_json(
            raw_text,
            existing=self._sources,
            allow_private=allow_private,
        )
        self._sources = list(res.merged)
        prev_row = self._current_idx
        self._refresh_list()
        if self._sources:
            self.list_widget.setCurrentRow(prev_row if 0 <= prev_row < len(self._sources) else 0)
        summary = f"导入完成：{res.summary_text}"
        if res.rejected_reasons:
            summary = f"{summary}（首个原因：{res.rejected_reasons[0]}）"
        self.test_res_lbl.setText(summary)
        return res

    def _import_json(self) -> None:
        fn, _ = QFileDialog.getOpenFileName(self, "导入网盘源配置 JSON", "", "JSON (*.json);;所有文件 (*)")
        if not fn:
            return
        try:
            with open(fn, "rb") as f:
                raw = f.read()
            self.import_json_text(raw)
        except Exception as exc:
            studio_alert(self, "导入失败", str(exc), level="error")

    def _export_json(self) -> None:
        fn, _ = QFileDialog.getSaveFileName(self, "导出网盘源配置 JSON", "netdisk_sources.json", "JSON (*.json)")
        if not fn:
            return
        try:
            self._commit_current()
            export_sources_json_to_file(
                self._sources,
                fn,
                protected_paths=(self._store.path, self._health.path),
            )
            self.test_res_lbl.setText(f"已导出网盘源配置到：{fn}")
        except Exception as exc:
            msg = format_write_error(exc)
            self.test_res_lbl.setText(msg)
            studio_alert(self, "导出失败", msg, level="error")

    def _import_source_pack(self) -> None:
        fn, _ = QFileDialog.getOpenFileName(self, "导入校验分享源包", "", "源包 JSON (*.json);;所有文件 (*)")
        if not fn:
            return
        try:
            self._commit_current()
            with open(fn, "rb") as f:
                raw = f.read()
            res = import_source_pack(raw, existing=self._sources, strict=False)
            self._sources = list(res.sources)
            prev_row = self._current_idx
            self._refresh_list()
            if self._sources:
                self.list_widget.setCurrentRow(prev_row if 0 <= prev_row < len(self._sources) else 0)
            rejected_n = len(res.warnings)
            self.test_res_lbl.setText(
                f"源包校验导入完成：新增 {res.added} / 更新 0 / 拒绝非法 {rejected_n}（跳过重复 {max(0, res.skipped - rejected_n)} 项）"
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
            export_source_pack_to_file(
                self._sources,
                fn,
                protected_paths=(self._store.path, self._health.path),
            )
            self.test_res_lbl.setText(f"已导出脱敏校验源包到：{fn}")
        except Exception as exc:
            msg = format_write_error(exc)
            self.test_res_lbl.setText(msg)
            studio_alert(self, "导出源包失败", msg, level="error")

    def _reset_defaults(self) -> None:
        self._sources = list(self._store.reset_defaults())
        self._probe_records.clear()
        self._refresh_list()
        if self._sources:
            self.list_widget.setCurrentRow(0)

    def _clear_current_cooldown(self) -> None:
        if not 0 <= self._current_idx < len(self._sources):
            return
        src = self._sources[self._current_idx]
        self._health.reset_source(src.id)
        self._circuit_breaker.reset(src.id)
        self._probe_records.pop(src.id, None)
        self._sync_status_badges(src)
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
        if not self._store.save(self._sources):
            msg = self._store.last_error or "无法保存网盘源配置，原配置已保持完整"
            self.test_res_lbl.setText(msg)
            studio_alert(self, "保存失败", msg, level="error")
            return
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
        self.test_res_lbl.setText("正在重新实测…" if explicit_retry else "正在本机实测…")

        probe_src = _dc_replace(src, enabled=True)
        cb = self._circuit_breaker
        fetcher = self._fetcher

        def _work(stop):
            t0 = time.monotonic()
            extra = {"fetcher": fetcher} if fetcher is not None else {}
            hits, states = search_netdisk_sources(
                [probe_src],
                "potplayer",
                stop=stop,
                timeout=15.0,
                circuit_breaker=cb,
                explicit_retry=explicit_retry,
                **extra,
            )
            ms = max(1, int(round((time.monotonic() - t0) * 1000)))
            return len(hits), states.get(probe_src.id) or {}, ms, probe_src.id, time.time()

        w = FnWorker(_work)
        self._workers.add(w)
        QObject.connect(
            w,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, wk=w, sid=probe_src.id: self._on_test_done(wk, res, err, fallback_sid=sid),
            Qt.QueuedConnection,
        )
        w.start()

    def _on_test_done(self, worker: FnWorker, res, err, *, fallback_sid: str = "") -> None:
        self._workers.discard(worker)
        release(worker)
        if self._shut:
            return
        try:
            self.test_conn_btn.setEnabled(True)
            self.quick_test_btn.setEnabled(True)
            self.force_probe_btn.setEnabled(True)
            now = time.time()
            if err or not res:
                sid = fallback_sid
                reason = str(err or "连接无响应")[:120]
                rec = SourceProbeRecord(state="failed", latency_ms=0, hit_count=0, reason=reason, probed_at=now)
                if sid:
                    self._probe_records[sid] = rec
                self._refresh_list()
                if 0 <= self._current_idx < len(self._sources):
                    self.list_widget.setCurrentRow(self._current_idx)
                    self._sync_status_badges(self._sources[self._current_idx])
                ts = rec.formatted_time()
                self.test_res_lbl.setText(f"验证失败：{reason}（{ts}）" if ts else f"验证失败：{reason}")
                return
            if len(res) >= 5:
                n, st, ms, sid, probed_at = res[0], res[1], res[2], res[3], float(res[4])
            else:
                n, st, ms, sid = res
                probed_at = now
            state = st.get("state")
            if state == "ok":
                rec = SourceProbeRecord(
                    state="ok",
                    latency_ms=max(1, int(ms)),
                    hit_count=int(n),
                    reason=f"示例返回 {int(n)} 条",
                    probed_at=probed_at,
                )
            elif state == "open_circuit":
                rec = SourceProbeRecord(
                    state="failed",
                    latency_ms=int(ms),
                    hit_count=0,
                    reason="来源仍在故障冷却期，可立即重试",
                    probed_at=probed_at,
                )
            elif state == "needs_proxy":
                rec = SourceProbeRecord(
                    state="failed",
                    latency_ms=int(ms),
                    hit_count=0,
                    reason="此源需要代理，启动搜索代理后重试",
                    probed_at=probed_at,
                )
            else:
                err_txt = str(st.get("error") or state or "暂不可达")[:120]
                rec = SourceProbeRecord(
                    state="failed",
                    latency_ms=int(ms),
                    hit_count=0,
                    reason=err_txt,
                    probed_at=probed_at,
                )
            self._probe_records[sid] = rec
            self._refresh_list()
            if 0 <= self._current_idx < len(self._sources):
                self.list_widget.setCurrentRow(self._current_idx)
                self._sync_status_badges(self._sources[self._current_idx])
            ts = rec.formatted_time()
            if rec.state == "ok":
                self.test_res_lbl.setText(f"本机实测 {rec.latency_ms} ms（示例返回 {rec.hit_count} 条 · {ts}）")
            else:
                self.test_res_lbl.setText(f"验证失败：{rec.reason}（{ts}）")
        except RuntimeError:
            pass

    def shutdown(self) -> None:
        if self._shut:
            return
        self._shut = True
        unbind = getattr(self, "_unbind_theme", None)
        if callable(unbind):
            try:
                unbind()
            except Exception:
                pass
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
