"""Embedded manager for login-free Cinema VOD / Catalog sources v2.1.

Adds:
- Role filter pills (All / Catalog Sites / VOD Resolvers).
- Speed & health status filter pills (All Status / High-Speed <1s / Available / Timeout Cooldown).
- WCAG >= 4.5:1 4-theme health & latency indicators across obsidian, midnight, alabaster & paper.
- Speed sorting & dead-source disabling.
- Atomic source-pack import/export including `maccms_xml` & `maccms_json` + remote JSON subscription sync.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
import json
from pathlib import Path
import re
import threading
import time

from PySide6.QtCore import SIGNAL, QEvent, QObject, QSignalBlocker, Qt, Signal
from PySide6.QtGui import QColor, QIcon
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ...core.cinema_models import CINEMA_SOURCE_KIND_LABELS, CINEMA_SOURCE_KINDS, CinemaSource
from ...core.cinema_providers import (
    clear_cinema_caches,
    collect_cinema_diagnostics,
    get_source_health,
    probe_cinema_source,
)
from ...core.cinema_sources import (
    LATENCY_STATE_CACHED,
    LATENCY_STATE_MEASURED,
    LATENCY_STATE_UNAVAILABLE,
    LATENCY_STATE_UNTESTED,
    CinemaSourceStore,
    SourceLatencyRecord,
    classify_source_latency,
    default_cinema_sources,
    fetch_remote_vod_subscription,
    format_source_latency,
    load_cached_source_latencies,
    parse_imported_vod_json,
    summarize_source_latencies,
    validate_cinema_endpoint,
)
from ...core.settings import app_dir
from ..qthreads import FnWorker, disconnect_all, release
from .cinema_poster_wall import _ensure_wcag_contrast
from .qt_utils import is_qt_valid as _qt_valid
from .theme import TOKENS, resolved_tokens, studio_theme
from .widgets import StudioCard, _bind_theme_changed
from .widgets_dialogs import exec_and_cleanup_dialog, exec_and_cleanup_menu

_MAX_CONCURRENT_PROBES = 6
FAST_LATENCY_THRESHOLD_MS = 1000

HEALTH_FILTER_OPTIONS: tuple[tuple[str, str], ...] = (
    ("all", "全部状态"),
    ("fast", "高速(<1s)"),
    ("available", "可用"),
    ("cooldown", "超时冷却"),
)

_ROLE_FILTER_TOOLTIPS: dict[str, str] = {
    "all": "显示全部片源",
    "catalog": "仅看片单发现站",
    "vod": "仅看视频播放源",
}

_HEALTH_FILTER_TOOLTIPS: dict[str, str] = {
    "all": "显示全部状态片源",
    "fast": "仅看延迟低于1秒片源",
    "available": "仅看当前可用片源",
    "cooldown": "仅看超时或冷却片源",
}


def _build_dialog_source_kinds() -> tuple[str, ...]:
    kinds = list(CINEMA_SOURCE_KINDS)
    if "maccms_xml" not in kinds:
        if "maccms_json" in kinds:
            kinds.insert(kinds.index("maccms_json") + 1, "maccms_xml")
        else:
            kinds.append("maccms_xml")
    return tuple(kinds)


SUPPORTED_DIALOG_SOURCE_KINDS: tuple[str, ...] = _build_dialog_source_kinds()
DIALOG_SOURCE_KIND_LABELS: dict[str, str] = {
    **CINEMA_SOURCE_KIND_LABELS,
    "maccms_xml": CINEMA_SOURCE_KIND_LABELS.get("maccms_xml", "标准 XML 播源（免登快线）"),
}


def _looks_like_maccms_xml_endpoint(endpoint: str) -> bool:
    low = str(endpoint or "").strip().lower()
    return bool(low and ("/at/xml" in low or "at=xml" in low or low.endswith(".xml") or ".xml?" in low))


def _extract_xml_endpoint_keys_from_raw(raw_text: str) -> tuple[set[str], set[str]]:
    """Return ``(xml_ids, xml_norm_endpoints)`` declared as ``maccms_xml`` inside raw JSON pack text."""
    try:
        data = json.loads(str(raw_text or "").strip())
    except Exception:
        return set(), set()

    candidates: list[dict] = []
    if isinstance(data, list):
        candidates = [x for x in data if isinstance(x, dict)]
    elif isinstance(data, dict):
        if isinstance(data.get("sources"), list):
            candidates = [x for x in data["sources"] if isinstance(x, dict)]
        elif isinstance(data.get("sites"), list):
            candidates = [x for x in data["sites"] if isinstance(x, dict)]
        elif isinstance(data.get("api_site"), dict):
            for key, cfg in data["api_site"].items():
                if isinstance(cfg, dict):
                    merged_cfg = dict(cfg)
                    merged_cfg.setdefault("id", str(key))
                    candidates.append(merged_cfg)
        elif data.get("endpoint") or data.get("api"):
            candidates = [data]

    xml_ids: set[str] = set()
    xml_eps: set[str] = set()
    for entry in candidates:
        raw_kind = str(entry.get("kind") or "").strip().lower()
        raw_fmt = str(entry.get("format") or entry.get("type_name") or "").strip().lower()
        ep = str(entry.get("endpoint") or entry.get("api") or "").strip()
        is_xml = raw_kind == "maccms_xml" or raw_fmt == "xml" or (not raw_kind and _looks_like_maccms_xml_endpoint(ep))
        if is_xml:
            sid = str(entry.get("id") or entry.get("key") or "").strip()
            if sid:
                xml_ids.add(sid)
            if ep:
                xml_eps.add(ep.rstrip("/").lower())
    return xml_ids, xml_eps


def parse_source_pack_preserving_xml(raw_text: str) -> tuple[list[CinemaSource], list[str]]:
    """Parse VOD source JSON packs while preserving ``maccms_xml`` protocol entries."""
    imported, errs = parse_imported_vod_json(raw_text)
    if not imported:
        return imported, errs
    xml_ids, xml_eps = _extract_xml_endpoint_keys_from_raw(raw_text)
    if not xml_ids and not xml_eps:
        return imported, errs
    upgraded: list[CinemaSource] = []
    for src in imported:
        ep_norm = src.endpoint.rstrip("/").lower()
        if src.kind != "maccms_xml" and (src.id in xml_ids or ep_norm in xml_eps):
            upgraded.append(replace(src, kind="maccms_xml"))
        else:
            upgraded.append(src)
    return upgraded, errs


def _load_store_preserving_xml(store: CinemaSourceStore) -> list[CinemaSource]:
    loaded = store.load()
    if "maccms_xml" in CINEMA_SOURCE_KINDS or not store.path.is_file():
        return loaded
    try:
        raw_text = store.path.read_text(encoding="utf-8")
    except OSError:
        return loaded
    xml_ids, xml_eps = _extract_xml_endpoint_keys_from_raw(raw_text)
    if not xml_ids and not xml_eps:
        return loaded
    return [
        replace(s, kind="maccms_xml")
        if s.kind != "maccms_xml" and (s.id in xml_ids or s.endpoint.rstrip("/").lower() in xml_eps)
        else s
        for s in loaded
    ]


def resolve_sources_panel_palette(theme_name: str | None = None) -> dict[str, QColor]:
    """Resolve WCAG >= 4.5:1 foreground & surface colors for CinemaSourcesPanel across all 4 Studio themes."""
    th = str(theme_name or studio_theme.name or "obsidian")
    if th not in TOKENS:
        th = "obsidian"
    toks = resolved_tokens(th, studio_theme.accent_key if th == studio_theme.name else "cobalt")
    bg = QColor(toks["bg"])
    surface = QColor(toks["surface"])
    card = QColor(toks["card"])
    card2 = QColor(toks["card2"])
    hover = QColor(toks["hover"])
    sel = QColor(toks["sel"])
    border = QColor(toks["border"])
    border_strong = QColor(toks["border_strong"])
    bgs = (bg, surface, card, hover, sel)
    return {
        "bg": bg,
        "surface": surface,
        "card": card,
        "card2": card2,
        "hover": hover,
        "sel": sel,
        "border": border,
        "border_strong": border_strong,
        "text_fg": _ensure_wcag_contrast(QColor(toks["text"]), bgs, min_ratio=4.55),
        "muted_fg": _ensure_wcag_contrast(QColor(toks["muted"]), bgs, min_ratio=4.55),
        "ok_fg": _ensure_wcag_contrast(QColor(toks["ok"]), bgs, min_ratio=4.55),
        "warn_fg": _ensure_wcag_contrast(QColor(toks["warn"]), bgs, min_ratio=4.55),
        "err_fg": _ensure_wcag_contrast(QColor(toks["err"]), bgs, min_ratio=4.55),
        "empty_fg": _ensure_wcag_contrast(QColor(toks["muted"]), (bg, surface, card, card2), min_ratio=4.55),
    }


class CinemaSourcesPanel(QWidget):
    """Inline management view for adding, toggling, testing, ranking & subscribing login-free VOD sources."""

    sources_changed = Signal()
    toast_requested = Signal(str)

    def __init__(self, host_obj, parent: QWidget | None = None):
        super().__init__(parent)
        self._host = host_obj
        self._store = CinemaSourceStore(app_dir())
        self._sources: list[CinemaSource] = _load_store_preserving_xml(self._store)
        self._subscriptions: list[str] = self._store.load_subscriptions()
        self._probe_workers: list[FnWorker] = []
        self._probe_results: dict[str, tuple[bool, int, str]] = {}
        self._probe_records: dict[str, SourceLatencyRecord] = {}
        self._cached_latencies: dict[str, int] = load_cached_source_latencies(self._store._dir)
        self._cooldown_overrides: dict[str, bool] = {}
        self._batch_probing = False
        self._batch_gen = 0
        self._batch_cancel_event: threading.Event | None = None
        self._batch_queue: list[str] = []
        self._batch_pending_ids: set[str] = set()
        self._batch_total = 0
        self._batch_done = 0
        self._inflight_probe_ids: set[str] = set()
        self._role_filter = "all"    # all | catalog | vod
        self._health_filter = "all"  # all | fast | available | cooldown
        self._keyword_filter = ""
        self._shut = False

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(10)

        # Header + toolbar
        hdr = QHBoxLayout()
        hdr.setSpacing(6)
        t_lbl = QLabel("片源与测速", self)
        t_lbl.setProperty("role", "title")
        hdr.addWidget(t_lbl, 1)

        self.probe_btn = QPushButton("全部测速", self)
        self.probe_btn.setProperty("tier", "primary")
        self.probe_btn.setCursor(Qt.PointingHandCursor)
        self.probe_btn.setToolTip("并发探测已启用片源")
        self.probe_btn.clicked.connect(self._probe_all)
        hdr.addWidget(self.probe_btn)

        self.cancel_probe_btn = QPushButton("取消测速", self)
        self.cancel_probe_btn.setProperty("pill", True)
        self.cancel_probe_btn.setCursor(Qt.PointingHandCursor)
        self.cancel_probe_btn.setToolTip("停止当前批量测速")
        self.cancel_probe_btn.clicked.connect(self.cancel_probe)
        self.cancel_probe_btn.hide()
        hdr.addWidget(self.cancel_probe_btn)

        self.sort_speed_btn = QPushButton("按速度排序", self)
        self.sort_speed_btn.setProperty("pill", True)
        self.sort_speed_btn.setCursor(Qt.PointingHandCursor)
        self.sort_speed_btn.setToolTip("按响应延迟从快到慢排")
        self.sort_speed_btn.clicked.connect(self._sort_by_speed)
        hdr.addWidget(self.sort_speed_btn)

        self.import_pack_btn = QPushButton("导入片源包", self)
        self.import_pack_btn.setProperty("pill", True)
        self.import_pack_btn.setCursor(Qt.PointingHandCursor)
        self.import_pack_btn.setToolTip("导入片源包 JSON")
        self.import_pack_btn.clicked.connect(self._import_from_file)
        hdr.addWidget(self.import_pack_btn)

        self.export_pack_btn = QPushButton("导出片源包", self)
        self.export_pack_btn.setProperty("pill", True)
        self.export_pack_btn.setCursor(Qt.PointingHandCursor)
        self.export_pack_btn.setToolTip("原子导出片源包 JSON")
        self.export_pack_btn.clicked.connect(self._export_to_file)
        hdr.addWidget(self.export_pack_btn)

        self.toggle_add_btn = QPushButton("添加 / 订阅", self)
        self.toggle_add_btn.setProperty("pill", True)
        self.toggle_add_btn.setCheckable(True)
        self.toggle_add_btn.setCursor(Qt.PointingHandCursor)
        self.toggle_add_btn.setToolTip("展开手动添加与订阅")
        self.toggle_add_btn.toggled.connect(self._toggle_add_drawer)
        hdr.addWidget(self.toggle_add_btn)

        self.more_btn = QPushButton("更多", self)
        self.more_btn.setIcon(studio_theme.icon("chevron_down", "muted", 13))
        self.more_btn.setProperty("pill", True)
        self.more_btn.setCursor(Qt.PointingHandCursor)
        self.more_btn.setToolTip("禁用失效源与健康诊断")
        self.more_btn.clicked.connect(self._open_more_menu)
        hdr.addWidget(self.more_btn)
        root.addLayout(hdr)

        # Role + Health/Speed filter bar
        flt_row = QHBoxLayout()
        flt_row.setSpacing(6)
        self._filter_btns: dict[str, QPushButton] = {}
        for key, label in (("all", "全部片源"), ("catalog", "片单站"), ("vod", "播放源")):
            b = QPushButton(label, self)
            b.setProperty("pill", True)
            b.setCheckable(True)
            b.setChecked(key == "all")
            b.setCursor(Qt.PointingHandCursor)
            b.setToolTip(_ROLE_FILTER_TOOLTIPS.get(key, ""))
            b.clicked.connect(lambda _c=False, k=key: self._set_role_filter(k))
            self._filter_btns[key] = b
            flt_row.addWidget(b)

        sep = QFrame(self)
        sep.setFrameShape(QFrame.VLine)
        sep.setFixedWidth(1)
        sep.setFixedHeight(18)
        self._flt_sep = sep
        flt_row.addWidget(sep)

        self._health_filter_btns: dict[str, QPushButton] = {}
        for hkey, hlabel in HEALTH_FILTER_OPTIONS:
            hb = QPushButton(hlabel, self)
            hb.setProperty("pill", True)
            hb.setCheckable(True)
            hb.setChecked(hkey == "all")
            hb.setCursor(Qt.PointingHandCursor)
            hb.setToolTip(_HEALTH_FILTER_TOOLTIPS.get(hkey, ""))
            hb.clicked.connect(lambda _c=False, hk=hkey: self.set_health_filter(hk))
            self._health_filter_btns[hkey] = hb
            flt_row.addWidget(hb)

        flt_row.addStretch(1)
        self.reset_filter_btn = QPushButton("重置筛选", self)
        self.reset_filter_btn.setProperty("pill", True)
        self.reset_filter_btn.setCursor(Qt.PointingHandCursor)
        self.reset_filter_btn.setToolTip("清空全部筛选条件")
        self.reset_filter_btn.clicked.connect(self.reset_filters)
        self.reset_filter_btn.hide()
        flt_row.addWidget(self.reset_filter_btn)
        root.addLayout(flt_row)

        # Quick keyword filter + live status summary row
        search_row = QHBoxLayout()
        search_row.setSpacing(8)
        self.filter_edit = QLineEdit(self)
        self.filter_edit.setPlaceholderText("")
        self.filter_edit.setAccessibleName("筛选片源名称、协议或地址")
        self.filter_edit.setClearButtonEnabled(True)
        self.filter_edit.setToolTip("按名称、协议或地址筛选")
        self.filter_edit.setMinimumWidth(180)
        self.filter_edit.setMaximumWidth(320)
        self._filter_search_action = self.filter_edit.addAction(
            studio_theme.icon("search", "subtle", 15), QLineEdit.LeadingPosition
        )
        self.filter_edit.textChanged.connect(self._on_keyword_filter_changed)
        self.filter_edit.installEventFilter(self)
        search_row.addWidget(self.filter_edit)
        search_row.addStretch(1)
        self.summary_lbl = QLabel("", self)
        self.summary_lbl.setProperty("role", "muted")
        self.summary_lbl.setTextFormat(Qt.PlainText)
        search_row.addWidget(self.summary_lbl)
        root.addLayout(search_row)

        self.empty_filter_lbl = QLabel("无匹配片源，可清空关键词或重置筛选", self)
        self.empty_filter_lbl.setTextFormat(Qt.PlainText)
        self.empty_filter_lbl.setAlignment(Qt.AlignCenter)
        self.empty_filter_lbl.hide()
        root.addWidget(self.empty_filter_lbl)

        # Source table
        self.table = QTableWidget(0, 6, self)
        self.table.setHorizontalHeaderLabels(["启用", "片源名称", "协议类型", "接口地址", "状态 / 延迟", "操作"])
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(36)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        hh = self.table.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(1, QHeaderView.Interactive)
        hh.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(3, QHeaderView.Stretch)
        hh.setSectionResizeMode(4, QHeaderView.Interactive)
        hh.setSectionResizeMode(5, QHeaderView.Interactive)
        self.table.setColumnWidth(1, 220)
        self.table.setColumnWidth(4, 220)
        self.table.setColumnWidth(5, 118)
        root.addWidget(self.table, 1)

        # Collapsible Add / Subscription / Paste JSON drawer (hidden by default to keep UI spacious & clear)
        add_card = StudioCard(self, padding=(12, 10, 12, 10), spacing=8)
        self._add_card = add_card
        al = add_card.body_layout()

        # Remote subscription URL sync row
        sub_row = QHBoxLayout()
        sub_row.setSpacing(8)
        self.sub_url_edit = QLineEdit(add_card)
        self.sub_url_edit.setAccessibleName("远程片源 JSON 订阅地址")
        self._sub_paste_action = self.sub_url_edit.addAction(
            studio_theme.icon("paste", "subtle", 15), QLineEdit.LeadingPosition
        )
        if self._subscriptions:
            self.sub_url_edit.setText(self._subscriptions[0])
        self.sync_sub_btn = QPushButton("同步远程订阅", add_card)
        self.sync_sub_btn.setProperty("tier", "primary")
        self.sync_sub_btn.setCursor(Qt.PointingHandCursor)
        self.sync_sub_btn.clicked.connect(self._sync_remote_subscription)
        sub_row.addWidget(QLabel("远程订阅", add_card))
        sub_row.addWidget(self.sub_url_edit, 1)
        sub_row.addWidget(self.sync_sub_btn)
        al.addLayout(sub_row)

        # Single source add row
        row1 = QHBoxLayout()
        row1.setSpacing(8)
        self.name_edit = QLineEdit(add_card)
        self.name_edit.setAccessibleName("片源名称")
        self.name_edit.setPlaceholderText("片源名称")
        self.kind_combo = QComboBox(add_card)
        for k in SUPPORTED_DIALOG_SOURCE_KINDS:
            self.kind_combo.addItem(DIALOG_SOURCE_KIND_LABELS.get(k, k), k)
        self.endpoint_edit = QLineEdit(add_card)
        self.endpoint_edit.setAccessibleName("片源接口地址")
        self.endpoint_edit.setPlaceholderText("接口地址（HTTP(S)）")
        self.proxy_chk = QCheckBox("走代理", add_card)
        add_btn = QPushButton("添加并启用", add_card)
        add_btn.setProperty("pill", True)
        add_btn.setCursor(Qt.PointingHandCursor)
        add_btn.clicked.connect(self._add_single_source)
        row1.addWidget(self.name_edit, 2)
        row1.addWidget(self.kind_combo, 2)
        row1.addWidget(self.endpoint_edit, 4)
        row1.addWidget(self.proxy_chk)
        row1.addWidget(add_btn)
        al.addLayout(row1)

        # Quick paste JSON batch import
        row2 = QHBoxLayout()
        row2.setSpacing(8)
        self.json_edit = QPlainTextEdit(add_card)
        self.json_edit.setAccessibleName("粘贴片源 JSON")
        self.json_edit.setAccessibleDescription("支持 sources、sites、api_site、maccms_xml 和数组格式")
        self.json_edit.setFixedHeight(54)
        self._imp_paste_btn = QPushButton("粘贴导入 JSON", add_card)
        self._imp_paste_btn.setIcon(studio_theme.icon("paste", "subtle", 15))
        self._imp_paste_btn.setProperty("pill", True)
        self._imp_paste_btn.setCursor(Qt.PointingHandCursor)
        self._imp_paste_btn.clicked.connect(self._import_from_paste)
        row2.addWidget(self.json_edit, 1)
        row2.addWidget(self._imp_paste_btn)
        al.addLayout(row2)
        add_card.hide()
        root.addWidget(add_card)

        self._table_rendered_once = False
        self._table_theme_dirty = False
        _bind_theme_changed(self, "apply_theme")
        self.apply_theme()

    @property
    def is_batch_probing(self) -> bool:
        return bool(self._batch_probing)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if getattr(self, "_table_theme_dirty", False) and not getattr(self, "_shut", False):
            self._table_theme_dirty = False
            self._render_table()

    def apply_theme(self, *_args) -> None:
        if getattr(self, "_shut", False):
            return
        try:
            pal = resolve_sources_panel_palette()
            self.more_btn.setIcon(studio_theme.icon("chevron_down", "muted", 13))
            self._filter_search_action.setIcon(studio_theme.icon("search", "subtle", 15))
            self._sub_paste_action.setIcon(studio_theme.icon("paste", "subtle", 15))
            self._imp_paste_btn.setIcon(studio_theme.icon("paste", "subtle", 15))
            self._flt_sep.setStyleSheet(f"background: {pal['border'].name()}; border: none;")
            self.summary_lbl.setStyleSheet(f"color: {pal['muted_fg'].name()}; background: transparent;")
            self.empty_filter_lbl.setStyleSheet(
                f"color: {pal['empty_fg'].name()}; background: {pal['card2'].name()}; "
                f"border: 1px solid {pal['border'].name()}; border-radius: 8px; padding: 8px 12px;"
            )
            win = self.window()
            if (
                self._table_rendered_once
                and not self.isVisible()
                and win is not None
                and win is not self
                and win.isVisible()
            ):
                self._table_theme_dirty = True
                return
            self._table_theme_dirty = False
            self._table_rendered_once = True
            self._render_table()
        except RuntimeError:
            unbind = getattr(self, "_unbind_theme", None)
            if callable(unbind):
                unbind()

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        if (
            obj is getattr(self, "filter_edit", None)
            and event is not None
            and event.type() == QEvent.KeyPress
            and event.key() == Qt.Key_Escape
            and bool(self.filter_edit.text())
        ):
            self.set_keyword_filter("")
            return True
        return super().eventFilter(obj, event)

    def _on_theme_changed(self, *_args) -> None:
        self.apply_theme(*_args)

    def _toggle_add_drawer(self, checked: bool) -> None:
        self._add_card.setVisible(bool(checked))

    def _open_more_menu(self) -> None:
        if getattr(self, "_shut", False) or not _qt_valid(self):
            return
        from PySide6.QtCore import QPoint
        from PySide6.QtWidgets import QMenu

        menu = QMenu(self)
        menu.setAttribute(Qt.WA_DeleteOnClose, True)
        menu.addAction("导入 JSON 文件…").triggered.connect(self._import_from_file)
        menu.addAction("导出片源订阅包…").triggered.connect(self._export_to_file)
        menu.addSeparator()
        menu.addAction("禁用失效片源").triggered.connect(self._disable_dead_sources)
        menu.addAction("影院诊断与清理缓存").triggered.connect(self._open_diagnostics)
        menu.addSeparator()
        menu.addAction("恢复默认片源").triggered.connect(self._reset_defaults)
        exec_and_cleanup_menu(menu, self.more_btn.mapToGlobal(QPoint(0, self.more_btn.height())))

    def current_sources(self) -> list[CinemaSource]:
        return list(self._sources)

    def reload(self) -> None:
        self._sources = _load_store_preserving_xml(self._store)
        self._subscriptions = self._store.load_subscriptions()
        self._cached_latencies = load_cached_source_latencies(self._store._dir)
        self._render_table()

    def _save_and_notify(self) -> None:
        self._store.save(self._sources, subscriptions=self._subscriptions)
        self.sources_changed.emit()

    def set_role_filter(self, key: str) -> None:
        self._set_role_filter(key)

    def _set_role_filter(self, key: str) -> None:
        eff = key if key in ("all", "catalog", "vod") else "all"
        self._role_filter = eff
        for k, b in self._filter_btns.items():
            b.setChecked(k == eff)
        self._render_table()

    def set_health_filter(self, key: str) -> None:
        valid_keys = {k for k, _ in HEALTH_FILTER_OPTIONS}
        eff = key if key in valid_keys else "all"
        self._health_filter = eff
        for k, b in self._health_filter_btns.items():
            b.setChecked(k == eff)
        self._render_table()

    _set_health_filter = set_health_filter

    def keyword_filter(self) -> str:
        return self._keyword_filter

    def set_keyword_filter(self, keyword: str) -> None:
        clean = str(keyword or "")
        if self.filter_edit.text() != clean:
            with QSignalBlocker(self.filter_edit):
                self.filter_edit.setText(clean)
        self._keyword_filter = clean.strip()
        self._render_table()

    def _on_keyword_filter_changed(self, text: str) -> None:
        self._keyword_filter = str(text or "").strip()
        self._render_table()

    def reset_filters(self) -> None:
        self._role_filter = "all"
        self._health_filter = "all"
        self._keyword_filter = ""
        for k, b in self._filter_btns.items():
            b.setChecked(k == "all")
        for k, b in self._health_filter_btns.items():
            b.setChecked(k == "all")
        with QSignalBlocker(self.filter_edit):
            self.filter_edit.clear()
        self._render_table()

    def mark_source_cooldown(self, sid: str, active: bool = True) -> None:
        if active:
            self._cooldown_overrides[str(sid)] = True
        else:
            self._cooldown_overrides.pop(str(sid), None)
        self._render_table()

    def is_source_in_cooldown(self, sid: str) -> bool:
        if self._cooldown_overrides.get(sid):
            return True
        st = get_source_health(sid)
        if not st:
            return False
        now = time.monotonic()
        return bool(float(st.get("cooldown_until") or 0.0) > now or float(st.get("consec_fail") or 0.0) >= 3.0)

    def _matches_keyword_filter(self, src: CinemaSource) -> bool:
        kw = self._keyword_filter.lower()
        if not kw:
            return True
        tokens = [tok for tok in kw.split() if tok]
        if not tokens:
            return True
        kind_lbl = DIALOG_SOURCE_KIND_LABELS.get(src.kind, src.kind)
        haystack = " ".join((src.name, src.id, src.kind, kind_lbl, src.endpoint, src.note)).lower()
        return all(tok in haystack for tok in tokens)

    def _matches_health_value(self, src: CinemaSource, flt: str) -> bool:
        if flt == "all":
            return True
        rec = self._latency_record_for(src.id)
        in_cd = self.is_source_in_cooldown(src.id)
        if flt == "fast":
            return (
                not in_cd
                and rec.state in (LATENCY_STATE_MEASURED, LATENCY_STATE_CACHED)
                and rec.latency_ms is not None
                and 0 <= int(rec.latency_ms) < FAST_LATENCY_THRESHOLD_MS
            )
        if flt == "available":
            return not in_cd and rec.state in (LATENCY_STATE_MEASURED, LATENCY_STATE_CACHED)
        if flt == "cooldown":
            return in_cd or rec.state == LATENCY_STATE_UNAVAILABLE
        return True

    def _matches_health_filter(self, src: CinemaSource) -> bool:
        return self._matches_health_value(src, self._health_filter)

    def _role_and_keyword_pool(self) -> list[CinemaSource]:
        if self._role_filter == "catalog":
            pool = [s for s in self._sources if s.role == "catalog"]
        elif self._role_filter == "vod":
            pool = [s for s in self._sources if s.role in ("resolver", "both")]
        else:
            pool = list(self._sources)
        if not self._keyword_filter:
            return pool
        return [s for s in pool if self._matches_keyword_filter(s)]

    def health_filter_counts(self) -> dict[str, int]:
        """Count sources matching each status pill within the active role & keyword slice."""
        pool = self._role_and_keyword_pool()
        return {
            hkey: sum(1 for s in pool if self._matches_health_value(s, hkey))
            for hkey, _ in HEALTH_FILTER_OPTIONS
        }

    def _update_filter_controls(self) -> None:
        counts = self.health_filter_counts()
        for hkey, base_label in HEALTH_FILTER_OPTIONS:
            btn = self._health_filter_btns.get(hkey)
            if btn is None:
                continue
            cnt = counts.get(hkey, 0)
            btn.setText(f"{base_label} ({cnt})" if cnt > 0 else base_label)
        has_active_filter = (
            self._role_filter != "all"
            or self._health_filter != "all"
            or bool(self._keyword_filter)
        )
        self.reset_filter_btn.setVisible(has_active_filter)

    def _visible_sources(self) -> list[CinemaSource]:
        return [s for s in self._role_and_keyword_pool() if self._matches_health_filter(s)]

    def _latency_record_for(
        self,
        sid: str,
        *,
        fallback_cached_ms: int | None = None,
    ) -> SourceLatencyRecord:
        rec = self._probe_records.get(sid)
        if rec is not None:
            return rec
        pr = self._probe_results.get(sid)
        if pr is not None:
            return classify_source_latency(probe_result=pr)
        cached_ms = self._cached_latencies.get(sid)
        if not cached_ms and fallback_cached_ms is not None and int(fallback_cached_ms) > 0:
            cached_ms = int(fallback_cached_ms)
        return classify_source_latency(cached_latency_ms=cached_ms)

    def _effective_latency_records(self) -> dict[str, SourceLatencyRecord]:
        return {s.id: self._latency_record_for(s.id) for s in self._sources}

    def latency_summary(self) -> dict[str, int]:
        return summarize_source_latencies(self._sources, self._effective_latency_records())

    def _update_summary_label(self, *, visible_count: int | None = None) -> None:
        counts = self.latency_summary()
        if self._batch_probing:
            self.summary_lbl.setText(
                f"测速中 {self._batch_done}/{self._batch_total} · "
                f"本机实测 {counts['measured']} · 缓存 {counts['cached']} · "
                f"不可用 {counts['unavailable']} · 未实测 {counts['untested']}"
            )
            return
        vis_cnt = len(self._visible_sources()) if visible_count is None else int(visible_count)
        is_filtered = (
            self._role_filter != "all"
            or self._health_filter != "all"
            or bool(self._keyword_filter)
        )
        prefix = (
            f"显示 {vis_cnt}/{counts['total']} 源（启用 {counts['enabled']}）"
            if is_filtered
            else f"共 {counts['total']} 源（启用 {counts['enabled']}）"
        )
        self.summary_lbl.setText(
            f"{prefix}· "
            f"本机实测 {counts['measured']} · 缓存 {counts['cached']} · "
            f"不可用 {counts['unavailable']} · 未实测 {counts['untested']}"
        )

    def _apply_status_cell_style(
        self,
        cell: QTableWidgetItem,
        src: CinemaSource,
        *,
        pal: dict[str, QColor] | None = None,
    ) -> None:
        if pal is None:
            pal = resolve_sources_panel_palette()
        if src.id in self._inflight_probe_ids:
            cell.setText("测速中…")
            cell.setIcon(QIcon())
            cell.setForeground(pal["muted_fg"])
            cell.setToolTip("")
            return
        rec = self._latency_record_for(src.id)
        label = format_source_latency(rec)
        cell.setText(label)
        cell.setToolTip(rec.detail[:20] if rec.detail else "")
        if self.is_source_in_cooldown(src.id) and rec.state != LATENCY_STATE_MEASURED:
            cell.setIcon(studio_theme.icon("alert", "err", 13))
            cell.setForeground(pal["err_fg"])
        elif rec.state == LATENCY_STATE_MEASURED:
            ms = int(rec.latency_ms or 0)
            if ms < FAST_LATENCY_THRESHOLD_MS:
                cell.setIcon(studio_theme.icon("check", "ok", 13))
                cell.setForeground(pal["ok_fg"])
            elif ms < 2500:
                cell.setIcon(studio_theme.icon("check", "warn", 13))
                cell.setForeground(pal["warn_fg"])
            else:
                cell.setIcon(studio_theme.icon("info", "muted", 13))
                cell.setForeground(pal["muted_fg"])
        elif rec.state == LATENCY_STATE_CACHED:
            cell.setIcon(studio_theme.icon("history", "warn", 13))
            cell.setForeground(pal["warn_fg"])
        elif rec.state == LATENCY_STATE_UNAVAILABLE:
            cell.setIcon(studio_theme.icon("alert", "err", 13))
            cell.setForeground(pal["err_fg"])
        else:
            cell.setIcon(QIcon())
            cell.setForeground(pal["muted_fg"])

    def _clear_table_cell_widgets(self) -> None:
        for r in range(self.table.rowCount()):
            for c in (0, 5):
                cw = self.table.cellWidget(r, c)
                if cw is not None:
                    cw.hide()
                    self.table.removeCellWidget(r, c)
                    cw.deleteLater()

    def _render_table(self) -> None:
        pal = resolve_sources_panel_palette()
        vis = self._visible_sources()
        self._update_filter_controls()
        self._update_summary_label(visible_count=len(vis))
        self.empty_filter_lbl.setVisible(bool(self._sources) and not vis)
        self._clear_table_cell_widgets()
        self.table.setRowCount(0)
        for idx, src in enumerate(vis):
            self.table.insertRow(idx)
            chk = QCheckBox(self.table)
            chk.setChecked(bool(src.enabled))
            chk.toggled.connect(lambda checked, sid=src.id: self._toggle_source(sid, checked))
            wrap = QWidget(self.table)
            wl = QHBoxLayout(wrap)
            wl.setContentsMargins(8, 0, 8, 0)
            wl.setAlignment(Qt.AlignCenter)
            wl.addWidget(chk)
            self.table.setCellWidget(idx, 0, wrap)

            name_it = QTableWidgetItem(src.name)
            name_it.setForeground(pal["text_fg"])
            name_it.setToolTip((src.note or src.name)[:20])
            self.table.setItem(idx, 1, name_it)

            kind_lbl = DIALOG_SOURCE_KIND_LABELS.get(src.kind, src.kind).split("（")[0]
            kind_it = QTableWidgetItem(kind_lbl)
            kind_it.setForeground(pal["muted_fg"])
            self.table.setItem(idx, 2, kind_it)

            ep_it = QTableWidgetItem(src.endpoint)
            ep_it.setForeground(pal["text_fg"])
            self.table.setItem(idx, 3, ep_it)

            st_it = QTableWidgetItem()
            self._apply_status_cell_style(st_it, src, pal=pal)
            self.table.setItem(idx, 4, st_it)

            act_w = QWidget(self.table)
            al = QHBoxLayout(act_w)
            al.setContentsMargins(4, 2, 4, 2)
            al.setSpacing(4)
            test_b = QPushButton("测速", act_w)
            test_b.setProperty("tier", "ghost")
            test_b.setMinimumWidth(48)
            test_b.setFixedHeight(26)
            test_b.setCursor(Qt.PointingHandCursor)
            test_b.clicked.connect(lambda _c=False, sid=src.id: self._probe_one(sid))
            al.addWidget(test_b)
            if not src.is_builtin:
                del_b = QPushButton("删除", act_w)
                del_b.setProperty("tier", "ghost")
                del_b.setMinimumWidth(48)
                del_b.setFixedHeight(26)
                del_b.setCursor(Qt.PointingHandCursor)
                del_b.clicked.connect(lambda _c=False, sid=src.id: self._delete_source(sid))
                al.addWidget(del_b)
            al.addStretch(1)
            self.table.setCellWidget(idx, 5, act_w)
            self.table.setRowHeight(idx, 36)

    def _toggle_source(self, sid: str, enabled: bool) -> None:
        for i, src in enumerate(self._sources):
            if src.id == sid:
                self._sources[i] = replace(src, enabled=bool(enabled))
                break
        self._save_and_notify()
        self._render_table()

    def _delete_source(self, sid: str) -> None:
        self._sources = [s for s in self._sources if s.id != sid]
        self._probe_results.pop(sid, None)
        self._probe_records.pop(sid, None)
        self._cached_latencies.pop(sid, None)
        self._cooldown_overrides.pop(sid, None)
        self._save_and_notify()
        self._render_table()
        self.toast_requested.emit("已移除片源")

    def _add_single_source(self) -> None:
        name = self.name_edit.text().strip()
        endpoint = self.endpoint_edit.text().strip()
        kind = str(self.kind_combo.currentData() or "maccms_json")
        if kind not in SUPPORTED_DIALOG_SOURCE_KINDS:
            kind = "maccms_json"
        ok, why = validate_cinema_endpoint(endpoint)
        if not ok:
            self.toast_requested.emit(f"添加失败：{why}")
            return
        if not name:
            name = endpoint.split("//", 1)[-1].split("/", 1)[0]
        slug = re.sub(r"[^A-Za-z0-9_.-]+", "_", name).strip("_")[:28] or "vod"
        sid = f"user_{slug}_{abs(hash(endpoint)) % 100000}"
        new_src = CinemaSource(
            id=sid,
            name=name,
            kind=kind,
            endpoint=endpoint,
            enabled=True,
            needs_proxy=self.proxy_chk.isChecked(),
            note="用户手动添加",
            is_builtin=False,
        )
        self._sources = [s for s in self._sources if s.id != sid] + [new_src]
        self.name_edit.clear()
        self.endpoint_edit.clear()
        self._save_and_notify()
        self._render_table()
        self.toast_requested.emit(f"已添加并启用片源：{name}")

    def _merge_imported(self, imported: list[CinemaSource], errs: list[str]) -> int:
        if not imported:
            self.toast_requested.emit(errs[0] if errs else "未解析到可用片源")
            return 0
        existing_eps = {s.endpoint.rstrip("/").lower() for s in self._sources}
        added = 0
        for src in imported:
            ep_k = src.endpoint.rstrip("/").lower()
            if ep_k in existing_eps:
                continue
            existing_eps.add(ep_k)
            self._sources.append(src)
            added += 1
        self._save_and_notify()
        self._render_table()
        msg = f"成功导入 {added} 个片源" + (f"（跳过 {len(errs)} 条无效项）" if errs else "")
        self.toast_requested.emit(msg)
        return added

    def import_pack_text(self, raw_text: str) -> int:
        """Parse and merge a JSON source pack (including ``maccms_xml`` entries) atomically."""
        imported, errs = parse_source_pack_preserving_xml(raw_text)
        return self._merge_imported(imported, errs)

    def import_pack_from_file(self, path: str | Path) -> int:
        """Read a UTF-8 JSON source pack file and merge valid sources atomically."""
        raw = Path(path).read_text(encoding="utf-8")
        return self.import_pack_text(raw)

    def export_pack_to_path(self, dest_path: str | Path, sources: Sequence[CinemaSource] | None = None) -> Path:
        """Atomically export sources (preserving ``maccms_xml``) via temp file + fsync + os.replace."""
        target_sources = list(sources) if sources is not None else list(self._sources)
        return self._store.export_pack_to_file(dest_path, target_sources)

    def _sync_remote_subscription(self) -> None:
        url = self.sub_url_edit.text().strip()
        ok, why = validate_cinema_endpoint(url)
        if not ok:
            self.toast_requested.emit(f"订阅同步失败：{why}")
            return
        if url not in self._subscriptions:
            self._subscriptions.insert(0, url)
            self._subscriptions = self._subscriptions[:10]
            self._store.save(self._sources, subscriptions=self._subscriptions)
        proxy = self._proxy_addr()
        self.sync_sub_btn.setEnabled(False)
        self.toast_requested.emit("正在拉取远程片源订阅…")
        w = FnWorker(
            lambda _stop: fetch_remote_vod_subscription(url, proxy=proxy, timeout=10.0),
            abandon=True,
        )
        self._probe_workers.append(w)

        def _done(res, err, wk=w):
            if wk in self._probe_workers:
                self._probe_workers.remove(wk)
            release(wk)
            if getattr(self, "_shut", False) or not _qt_valid(self):
                return
            self.sync_sub_btn.setEnabled(True)
            if err or res is None:
                self.toast_requested.emit(f"订阅拉取失败：{err}")
                return
            imported, errs = res
            self._merge_imported(imported, errs)

        QObject.connect(w, SIGNAL("done(PyObject,PyObject)"), self, _done, Qt.QueuedConnection)
        w.start()

    def _import_from_paste(self) -> None:
        raw = self.json_edit.toPlainText().strip()
        added = self.import_pack_text(raw)
        if added > 0:
            self.json_edit.clear()

    def _import_from_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "选择片源 JSON 文件", "", "JSON 文件 (*.json);;所有文件 (*)")
        if not path:
            return
        try:
            self.import_pack_from_file(path)
        except Exception as exc:
            self.toast_requested.emit(f"读取文件失败：{exc}")

    def _export_to_file(self) -> None:
        path, _ = QFileDialog.getSaveFileName(self, "导出片源订阅包", "cozone-cinema-sources.json", "JSON 文件 (*.json)")
        if not path:
            return
        try:
            self.export_pack_to_path(path)
            self.toast_requested.emit("片源订阅包已导出")
        except Exception as exc:
            self.toast_requested.emit(f"导出失败：{exc}")

    def _format_diagnostics_body(self, diag: dict[str, object]) -> str:
        top_nodes = diag.get("top_nodes") or ()
        top_lines: list[str] = []
        for n in top_nodes:
            if not isinstance(n, dict):
                continue
            nid = str(n.get("id") or "")
            name = str(n.get("name") or nid)
            raw_ms = n.get("latency_ms")
            try:
                cached_ms = int(raw_ms) if raw_ms is not None else 0
            except (TypeError, ValueError):
                cached_ms = 0
            rec = self._latency_record_for(nid, fallback_cached_ms=cached_ms if cached_ms > 0 else None)
            top_lines.append(f"  · {name}：{format_source_latency(rec)}")
        counts = self.latency_summary()
        return (
            f"已启用片源：{diag['enabled_sources']} / {diag['total_sources']}\n"
            f"测速统计：本机实测 {counts['measured']} · 缓存 {counts['cached']} · "
            f"不可用 {counts['unavailable']} · 未实测 {counts['untested']}\n"
            f"海报磁盘缓存：{diag['poster_files']} 张（{diag['poster_mb']} MB）\n"
            f"片单解析缓存：{diag['resolve_kb']} KB\n"
            f"追剧与历史库：{diag['db_kb']} KB（SQLite WAL）\n\n"
            "当前健康度前 6 播放节点：\n" + ("\n".join(top_lines) if top_lines else "  （暂无）")
        )

    def _open_diagnostics(self) -> None:
        if getattr(self, "_shut", False) or not _qt_valid(self):
            return
        from .widgets import StatusBadge, polish_studio_dialog, style_dialog_buttons

        diag = collect_cinema_diagnostics(self._sources, self._store._dir)
        body = self._format_diagnostics_body(diag)
        dlg = QDialog(self)
        dlg.setObjectName("ogStudioModal")
        dlg.setAttribute(Qt.WA_DeleteOnClose, True)
        dlg.setWindowTitle("在线影院健康诊断")
        dlg.setMinimumWidth(440)
        dlg.setMaximumWidth(560)
        lay = QVBoxLayout(dlg)
        hdr = polish_studio_dialog(
            dlg,
            lay,
            "在线影院健康诊断",
            f"已启用 {diag['enabled_sources']} / {diag['total_sources']} 个片源",
            margins=(20, 18, 20, 18),
            spacing=12,
        )
        hdr.add_action(StatusBadge("诊断", "accent", hdr))

        info_lbl = QLabel(body, dlg)
        info_lbl.setTextFormat(Qt.PlainText)
        info_lbl.setWordWrap(True)
        info_lbl.setProperty("role", "muted")
        lay.addWidget(info_lbl)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        btn_row.addStretch(1)
        clear_requested = [False]
        clear_btn = QPushButton("清理海报与解析缓存", dlg)
        clear_btn.clicked.connect(lambda: (clear_requested.__setitem__(0, True), dlg.accept()))
        close_btn = QPushButton("关闭", dlg)
        close_btn.setDefault(True)
        close_btn.clicked.connect(dlg.reject)
        style_dialog_buttons(pill=(clear_btn,), primary=(close_btn,))
        btn_row.addWidget(clear_btn)
        btn_row.addWidget(close_btn)
        lay.addLayout(btn_row)
        exec_and_cleanup_dialog(dlg)
        if clear_requested[0]:
            cnt, freed = clear_cinema_caches(self._store._dir)
            self._cached_latencies.clear()
            self._cooldown_overrides.clear()
            self._render_table()
            self.toast_requested.emit(f"已清理 {cnt} 个缓存文件，释放 {freed:.2f} MB 磁盘空间")

    def _reset_defaults(self) -> None:
        self.cancel_probe(silent=True)
        self._sources = list(default_cinema_sources())
        self._probe_results.clear()
        self._probe_records.clear()
        self._cooldown_overrides.clear()
        self._cached_latencies = load_cached_source_latencies(self._store._dir)
        self._save_and_notify()
        self._render_table()
        self.toast_requested.emit("已恢复默认片源")

    def sort_by_speed(self) -> list[CinemaSource]:
        """Sort sources fastest-first (measured < cached < untested < timeout/cooldown) and save atomically."""
        records = self._effective_latency_records()
        has_latency = any(
            rec.state in (LATENCY_STATE_MEASURED, LATENCY_STATE_CACHED, LATENCY_STATE_UNAVAILABLE)
            or self.is_source_in_cooldown(sid)
            for sid, rec in records.items()
        )
        if not has_latency:
            self.toast_requested.emit("完成全部测速后可排序")
            return list(self._sources)

        def _sort_key(pair: tuple[int, CinemaSource]) -> tuple[int, int, int]:
            idx, s = pair
            if s.id == "rrdynb_catalog":
                return (0, 0, idx)
            if s.kind == "hot_aggregator":
                return (0, 1, idx)
            rec = records.get(s.id)
            if self.is_source_in_cooldown(s.id) or (rec is not None and rec.state == LATENCY_STATE_UNAVAILABLE):
                return (4, int((rec.latency_ms if rec is not None else 0) or 99999), idx)
            if rec is None or rec.state == LATENCY_STATE_UNTESTED:
                return (3, 99999, idx)
            if rec.state == LATENCY_STATE_MEASURED:
                return (1, int(rec.latency_ms or 0), idx)
            if rec.state == LATENCY_STATE_CACHED:
                return (2, int(rec.latency_ms or 99999), idx)
            return (4, 99999, idx)

        self._sources = [s for _i, s in sorted(enumerate(self._sources), key=_sort_key)]
        self._save_and_notify()
        self._render_table()
        self.toast_requested.emit("已按测速延迟从快到慢重新排序")
        return list(self._sources)

    def _sort_by_speed(self) -> None:
        self.sort_by_speed()

    def _disable_dead_sources(self) -> None:
        if not self._probe_records and not self._cooldown_overrides:
            self.toast_requested.emit("完成全部测速后可禁用失效片源")
            return
        disabled = 0
        updated: list[CinemaSource] = []
        for s in self._sources:
            rec = self._probe_records.get(s.id)
            is_dead = (rec is not None and rec.state == LATENCY_STATE_UNAVAILABLE) or self.is_source_in_cooldown(s.id)
            if is_dead and s.enabled and s.id != "rrdynb_catalog":
                updated.append(replace(s, enabled=False))
                disabled += 1
            else:
                updated.append(s)
        self._sources = updated
        if disabled > 0:
            self._save_and_notify()
            self._render_table()
            self.toast_requested.emit(f"已自动禁用 {disabled} 个当前不可用片源")
        else:
            self.toast_requested.emit("未发现需要禁用的失效片源")

    def _proxy_addr(self) -> str | None:
        if self._host is not None and hasattr(self._host, "s"):
            try:
                return self._host.s.proxy_for("sites") or None
            except Exception:
                return None
        return None

    def _refresh_status_cell_for(self, sid: str) -> None:
        vis_now = self._visible_sources()
        for r_idx, s_obj in enumerate(vis_now):
            if s_obj.id == sid:
                cell = self.table.item(r_idx, 4)
                if cell is not None:
                    self._apply_status_cell_style(cell, s_obj)
                break

    def _probe_one(
        self,
        sid: str,
        *,
        batch_gen: int = 0,
        cancel_event: threading.Event | None = None,
    ) -> None:
        src = next((s for s in self._sources if s.id == sid), None)
        if src is None:
            return
        self._inflight_probe_ids.add(sid)
        self._refresh_status_cell_for(sid)
        proxy = self._proxy_addr()

        def _run_probe(stop_fn, s=src, p=proxy, cev=cancel_event):
            if stop_fn() or (cev is not None and cev.is_set()):
                return None
            res = probe_cinema_source(s, proxy=p, timeout=8.0)
            if stop_fn() or (cev is not None and cev.is_set()):
                return None
            return res

        w = FnWorker(_run_probe, abandon=True)
        self._probe_workers.append(w)

        def _done(res, err, wk=w, target_sid=sid, bgen=batch_gen, cev=cancel_event):
            if wk in self._probe_workers:
                self._probe_workers.remove(wk)
            release(wk)
            self._inflight_probe_ids.discard(target_sid)
            if getattr(self, "_shut", False) or not _qt_valid(self):
                return
            is_stale_batch = (
                bgen != 0
                and (
                    bgen != self._batch_gen
                    or not self._batch_probing
                    or (cev is not None and cev.is_set())
                )
            )
            if is_stale_batch or (res is None and err is None):
                self._refresh_status_cell_for(target_sid)
                self._update_summary_label()
                return
            if err or res is None:
                norm_res = (False, 0, f"超时/失败：{str(err)[:40]}")
            else:
                norm_res = res
            self._probe_results[target_sid] = norm_res
            self._probe_records[target_sid] = classify_source_latency(probe_result=norm_res)
            if norm_res[0]:
                self._cooldown_overrides.pop(target_sid, None)
            if self._health_filter != "all":
                self._render_table()
            else:
                self._refresh_status_cell_for(target_sid)
                self._update_filter_controls()
            if bgen != 0 and bgen == self._batch_gen and self._batch_probing:
                self._batch_pending_ids.discard(target_sid)
                self._batch_done += 1
                self._pump_batch_probe(bgen, cev)
                if not self._batch_pending_ids and not self._batch_queue:
                    self._finish_batch_probe(cancelled=False)
                    return
            self._update_summary_label()

        QObject.connect(w, SIGNAL("done(PyObject,PyObject)"), self, _done, Qt.QueuedConnection)
        w.start()

    def _pump_batch_probe(self, bgen: int, cancel_ev: threading.Event | None) -> None:
        if not self._batch_probing or bgen != self._batch_gen:
            return
        if cancel_ev is not None and cancel_ev.is_set():
            return
        while self._batch_queue and len(self._inflight_probe_ids) < _MAX_CONCURRENT_PROBES:
            next_sid = self._batch_queue.pop(0)
            self._probe_one(next_sid, batch_gen=bgen, cancel_event=cancel_ev)

    def _finish_batch_probe(self, *, cancelled: bool) -> None:
        self._batch_probing = False
        self._batch_queue.clear()
        self._batch_pending_ids.clear()
        self.probe_btn.setText("全部测速")
        self.probe_btn.setEnabled(True)
        self.cancel_probe_btn.hide()
        self._update_summary_label()
        if cancelled:
            self.toast_requested.emit("已取消批量测速")
        else:
            counts = self.latency_summary()
            self.toast_requested.emit(
                f"测速完成：本机实测 {counts['measured']} 个，不可用 {counts['unavailable']} 个"
            )

    def _probe_all(self) -> None:
        if self._batch_probing:
            return
        targets = [src.id for src in self._sources if src.enabled]
        if not targets:
            self.toast_requested.emit("暂无已启用片源可测速")
            return
        self._batch_gen += 1
        cancel_ev = threading.Event()
        self._batch_cancel_event = cancel_ev
        self._batch_probing = True
        self._batch_total = len(targets)
        self._batch_done = 0
        self._batch_queue = list(targets)
        self._batch_pending_ids = set(targets)
        self.probe_btn.setText("测速中…")
        self.probe_btn.setEnabled(False)
        self.cancel_probe_btn.show()
        self._update_summary_label()
        self._pump_batch_probe(self._batch_gen, cancel_ev)

    def cancel_probe(self, *, silent: bool = False) -> None:
        was_probing = self._batch_probing
        if not was_probing and not self._probe_workers and not self._inflight_probe_ids:
            return
        self._batch_gen += 1
        if self._batch_cancel_event is not None:
            self._batch_cancel_event.set()
            self._batch_cancel_event = None
        affected = set(self._batch_pending_ids) | set(self._inflight_probe_ids)
        self._batch_probing = False
        self._batch_queue.clear()
        self._batch_pending_ids.clear()
        self._inflight_probe_ids.clear()
        for w in list(self._probe_workers):
            if _qt_valid(w):
                try:
                    w.cancel()
                except (RuntimeError, AttributeError):
                    pass
                try:
                    disconnect_all(w.done)
                except (RuntimeError, TypeError, AttributeError):
                    pass
            release(w)
        self._probe_workers.clear()
        self.probe_btn.setText("全部测速")
        self.probe_btn.setEnabled(True)
        self.cancel_probe_btn.hide()
        for sid in affected:
            self._refresh_status_cell_for(sid)
        self._update_summary_label()
        if was_probing and not silent:
            self.toast_requested.emit("已取消批量测速")

    def shutdown(self) -> None:
        self._shut = True
        self._batch_gen += 1
        self._batch_probing = False
        self._batch_queue.clear()
        self._batch_pending_ids.clear()
        self._inflight_probe_ids.clear()
        if self._batch_cancel_event is not None:
            self._batch_cancel_event.set()
            self._batch_cancel_event = None
        unbind = getattr(self, "_unbind_theme", None)
        if callable(unbind):
            unbind()
        for w in list(self._probe_workers):
            if _qt_valid(w):
                try:
                    w.cancel()
                except (RuntimeError, AttributeError):
                    pass
                try:
                    disconnect_all(w.done)
                except (RuntimeError, TypeError, AttributeError):
                    pass
            release(w)
        self._probe_workers.clear()
        self._clear_table_cell_widgets()


class CinemaSourcesDialog(QDialog):
    """Modal dialog host for :class:`CinemaSourcesPanel` with ``WA_DeleteOnClose`` hygiene."""

    sources_changed = Signal()
    toast_requested = Signal(str)

    def __init__(self, host_obj=None, parent: QWidget | None = None) -> None:
        from .widgets import style_dialog_buttons

        super().__init__(parent)
        self.setObjectName("ogStudioModal")
        self.setProperty("studioModal", True)
        self.setWindowTitle("片源与测速")
        self.setAttribute(Qt.WA_DeleteOnClose, True)
        self.setMinimumSize(820, 520)
        self._shut = False

        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(10)

        self.panel = CinemaSourcesPanel(host_obj, self)
        self.panel.sources_changed.connect(self.sources_changed.emit)
        self.panel.toast_requested.connect(self.toast_requested.emit)
        lay.addWidget(self.panel, 1)

        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 2, 0, 0)
        btn_row.setSpacing(8)
        btn_row.addStretch(1)
        self.close_btn = QPushButton("关闭", self)
        self.close_btn.setDefault(True)
        self.close_btn.setToolTip("关闭片源管理窗口")
        self.close_btn.clicked.connect(self.accept)
        style_dialog_buttons(primary=(self.close_btn,))
        btn_row.addWidget(self.close_btn)
        lay.addLayout(btn_row)

    def apply_theme(self, *_args) -> None:
        if not self._shut and _qt_valid(self) and _qt_valid(self.panel):
            self.panel.apply_theme(*_args)

    def shutdown(self) -> None:
        if self._shut:
            return
        self._shut = True
        panel = getattr(self, "panel", None)
        if panel is not None and _qt_valid(panel):
            panel.shutdown()

    def done(self, result: int) -> None:
        self.shutdown()
        super().done(result)

    def closeEvent(self, event) -> None:  # noqa: N802
        self.shutdown()
        super().closeEvent(event)
