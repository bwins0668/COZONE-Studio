"""Native catalog editor/status table. The catalog is data, never an executable plugin."""
from __future__ import annotations

from dataclasses import replace
from html import escape
import importlib.util
from pathlib import Path
import sys

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QObject, Qt, SIGNAL
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout,
    QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMessageBox, QPlainTextEdit, QPushButton, QTableView, QVBoxLayout)

from ..core.resource_models import MAX_SOURCES, ResourceSource, source_id
from .resource_search_model import source_state_text

SOURCE_ROLE = int(Qt.UserRole)


def dynamic_source_capability() -> tuple[bool, str]:
    """Read build marker/module specs only; never import WebEngine or make a profile."""
    if getattr(sys, "frozen", False):
        root = getattr(sys, "_MEIPASS", None)
        variant = "unknown"
        if root:
            try:
                with Path(root, "cozone_variant.txt").open(encoding="utf-8") as stream:
                    marker = stream.read(33)
                variant = marker.strip().lower() if len(marker) <= 32 else "unknown"
            except (OSError, UnicodeError):
                pass
        if variant == "lite":
            return False, "暂不支持：lite 构建不含动态资源浏览器，请使用 full 构建"
        if variant != "full":
            return False, "暂不支持：构建标记缺失或未知，动态资源浏览器未确认可用"
    try:
        available = all(importlib.util.find_spec(name) is not None for name in (
            "PySide6.QtWebEngineCore", "PySide6.QtWebEngineWidgets"))
    except (ImportError, ValueError, AttributeError):
        available = False
    if not available:
        return False, "暂不支持：未找到 QtWebEngine 动态资源浏览器组件"
    return True, "动态浏览器解析；仅明确启用并开始查询后创建临时隔离会话，不继承日常浏览器资料"


def unsupported_reason(source: ResourceSource, *, capability=None) -> str:
    if source.browser_required:
        available, reason = capability if capability is not None else dynamic_source_capability()
        if not available:
            return reason
    if source.is_api and source.api is None:
        return "暂不支持：缺少 API 字段映射"
    if source.encoding not in ("UrlEncode", "Base64UrlSafe", "Hex"):
        return "暂不支持：不支持的关键词编码"
    return ""


class ResourceSourcesModel(QAbstractTableModel):
    def __init__(self, sources=(), parent=None, *, editable=False):
        super().__init__(parent)
        self._sources = tuple(sources)
        self._states = {}
        self.capability = dynamic_source_capability()
        self.editable = editable

    @property
    def sources(self):
        return self._sources

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self._sources)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else 3

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if orientation == Qt.Horizontal and role == Qt.DisplayRole:
            return ("资源库", "状态", "代理")[section] if 0 <= section < 3 else None
        return None

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid() or not 0 <= index.row() < len(self._sources):
            return None
        source = self._sources[index.row()]
        state = self._states.get(source.id, {})
        if isinstance(state, str):
            state = {"state": state}
        reason = unsupported_reason(source, capability=self.capability)
        status = ("unsupported" if reason else "disabled" if not source.enabled else
                  str(state.get("state", state.get("status", "enabled"))))
        error = str(state.get("error", ""))
        if role == SOURCE_ROLE:
            return source
        if role == Qt.CheckStateRole and index.column() == 0 and self.editable:
            return Qt.Checked if source.enabled else Qt.Unchecked
        if role in (Qt.DisplayRole, Qt.AccessibleTextRole):
            return (source.name, source_state_text(status) + ("：" + error if error else ""),
                    "需要" if source.needs_proxy else "直连")[index.column()]
        if role == Qt.ToolTipRole:
            page_note = f"第 {state.get('page', 0)} 页；已加载 {state.get('count', 0)} 条"
            text = (f"{source.name}\n状态：{source_state_text(status)}（{status}）\n{reason}\n{page_note}\n{error}\n{source.note}\n"
                    "公开规则已导入不代表当前在线可用；仅在开始搜索后请求。")
            return "<qt>" + escape(text).replace("\n", "<br>") + "</qt>"
        return None

    def flags(self, index):
        if not index.isValid():
            return Qt.NoItemFlags
        flags = Qt.ItemIsEnabled | Qt.ItemIsSelectable
        if self.editable and index.column() == 0 and not unsupported_reason(self._sources[index.row()], capability=self.capability):
            flags |= Qt.ItemIsUserCheckable
        return flags

    def setData(self, index, value, role=Qt.EditRole):
        if (role != Qt.CheckStateRole or not index.isValid() or index.column() != 0
                or not self.flags(index) & Qt.ItemIsUserCheckable):
            return False
        rows = list(self._sources)
        rows[index.row()] = replace(rows[index.row()], enabled=value in (Qt.Checked, Qt.Checked.value))
        self._sources = tuple(rows)
        self.dataChanged.emit(index, self.index(index.row(), 2))
        return True

    def set_sources(self, sources):
        self.beginResetModel()
        self._sources = tuple(sources)
        self.endResetModel()

    def set_states(self, states):
        self._states = dict(states or {})
        if self._sources:
            self.dataChanged.emit(self.index(0, 0), self.index(len(self._sources) - 1, 2))

    def set_all_enabled(self, enabled):
        self.set_sources(tuple(replace(s, enabled=bool(enabled)) if not unsupported_reason(s, capability=self.capability) else s
                               for s in self._sources))


class ResourceSourcesDialog(QDialog):
    """Edits enabled flags only; owner persists ``sources`` after Accepted."""
    def __init__(self, sources, parent=None, *, metadata=None, states=None, previous_sources=None, warnings=()):
        super().__init__(parent)
        self.setWindowTitle("资源库管理")
        self.resize(700, 480)
        self.setMinimumSize(400, 320)
        self._previous_sources = None if previous_sources is None else {s.id: s for s in previous_sources}
        self._candidate_warnings = tuple(warnings)
        self._workers: set = set()
        self._shut: bool = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)
        from .studio.theme import apply_windows_titlebar
        from .studio.widgets import StudioDialogHeader

        self._studio_header = StudioDialogHeader(
            "BTSOU 公开规则同步预览" if self._previous_sources is not None else "资源库管理",
            f"共 {len(sources)} 条公开规则 · 勾选即启用，“暂不支持”表示当前解析能力未覆盖",
            self,
        )
        layout.addWidget(self._studio_header)
        apply_windows_titlebar(self)
        self.summary = QLabel(f"公开规则：{len(sources)} 条；勾选即启用，“暂不支持”表示当前解析能力未覆盖。")
        self.summary.hide()
        self.summary.setTextFormat(Qt.PlainText)
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)
        self.diff_summary = None
        if self._previous_sources is not None:
            candidate = {s.id: s for s in sources}
            previous = self._previous_sources
            added = candidate.keys() - previous.keys()
            removed = previous.keys() - candidate.keys()
            changed = {key for key in candidate.keys() & previous.keys() if candidate[key] != previous[key]}
            self.diff_summary = QLabel(
                f"同步候选（尚未应用）：新增 {len(added)}、移除 {len(removed)}、规则变化 {len(changed)}。"
                "保存后才应用并停止当前查询，不影响已提交下载或抓取输入。", self)
            self.diff_summary.setTextFormat(Qt.PlainText)
            self.diff_summary.setWordWrap(True)
            difference = ("新增：" + "、".join(candidate[k].name for k in sorted(added)) +
                "\n移除：" + "、".join(previous[k].name for k in sorted(removed)) +
                "\n变化：" + "、".join(candidate[k].name for k in sorted(changed)))
            self.diff_summary.setToolTip("<qt>" + escape(difference).replace("\n", "<br>") + "</qt>")
            layout.addWidget(self.diff_summary)
            self.setWindowTitle("BTSOU 公开规则同步预览（尚未应用）")
        self.model = ResourceSourcesModel(sources, self, editable=True)
        self.model.set_states(states)
        self.table = QTableView(self)
        self.table.setAccessibleName("资源库启用列表")
        self.table.setModel(self.model)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setTabKeyNavigation(False)
        self.table.verticalHeader().hide()
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.table.setColumnWidth(1, 180)
        self.table.setColumnWidth(2, 60)
        layout.addWidget(self.table, 1)
        self.details = QPlainTextEdit(self)
        self.details.setReadOnly(True)
        self.details.setAccessibleName("选中资源库规则详情")
        self.details.setMaximumHeight(100)
        layout.addWidget(self.details)
        row = QHBoxLayout()
        enable = QPushButton("启用支持的库(&E)")
        disable = QPushButton("停用支持的库(&D)")
        enable.clicked.connect(lambda: self.model.set_all_enabled(True))
        disable.clicked.connect(lambda: self.model.set_all_enabled(False))
        row.addWidget(enable)
        row.addWidget(disable)
        if self._previous_sources is None:
            add_feed = QPushButton("+ 添加 Torznab / RSS 源…")
            add_feed.clicked.connect(self._add_feed_source)
            row.addWidget(add_feed)
            self.probe_btn = QPushButton("国内直连测速优选")
            self.probe_btn.setToolTip("直连检测，自动停用超时或受限来源。")
            self.probe_btn.clicked.connect(self._probe_direct_sources)
            row.addWidget(self.probe_btn)
        row.addStretch()
        layout.addLayout(row)
        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        save_btn = buttons.button(QDialogButtonBox.Save)
        cancel_btn = buttons.button(QDialogButtonBox.Cancel)
        if save_btn is not None:
            save_btn.setText("保存并应用")
            save_btn.setProperty("tier", "primary")
        if cancel_btn is not None:
            cancel_btn.setText("取消")
            cancel_btn.setProperty("pill", True)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._metadata = metadata or {}
        self.table.selectionModel().currentRowChanged.connect(self._details)
        if self.model.rowCount():
            self.table.setCurrentIndex(self.model.index(0, 0))

    @property
    def sources(self) -> tuple[ResourceSource, ...]:
        return self.model.sources

    def _details(self, current, previous):
        source = self.model.data(current, SOURCE_ROLE)
        if source is None:
            self.details.clear()
            return
        # Literal text, including untrusted rules. No navigation / browser launch.
        mode = (self.model.capability[1] if source.browser_required else "HTTP 解析；不启动动态浏览器")
        extra = ""
        if self._previous_sources is not None:
            old = self._previous_sources.get(source.id)
            if old is None:
                extra += "\n候选差异：新增资源库"
            else:
                changes = [key for key, value in source.to_dict().items() if old.to_dict().get(key) != value]
                extra += "\n候选差异：" + ("、".join(changes) if changes else "规则未变化")
            extra += (f"\n公开来源：{self._metadata.get('respool_url', '未知')}"
                      f"\nAPI 映射来源：{self._metadata.get('api_mapping_url', '未知')}"
                      f"\nResPool SHA-256：{self._metadata.get('respool_sha256', '未知')}"
                      f"\nApiMapping SHA-256：{self._metadata.get('api_mapping_sha256', '未知')}")
            if self._candidate_warnings:
                extra += "\n解析警告：" + "；".join(self._candidate_warnings)
        self.details.setPlainText(f"{source.name}\n{source.search_url}\n"
            f"{unsupported_reason(source, capability=self.model.capability) or mode}\n{source.note}\n"
            f"catalog 版本：{self._metadata.get('version', '未知')}；在线可用性未验证{extra}")

    def _add_feed_source(self) -> None:
        if len(self.model.sources) >= MAX_SOURCES:
            QMessageBox.warning(self, "已达上限", f"资源库数量已达到上限（{MAX_SOURCES}）。")
            return
        dlg = _AddBtFeedDialog(self)
        if dlg.exec() != QDialog.Accepted:
            dlg.deleteLater()
            return
        src = dlg.build_source()
        dlg.deleteLater()
        if src is None:
            return
        existing = list(self.model.sources)
        if any(s.id == src.id for s in existing):
            QMessageBox.warning(self, "重复名称", f"已存在同名资源库「{src.name}」，请换一个名称。")
            return
        existing.append(src)
        self.model.set_sources(existing)
        self.summary.setText(f"公开规则：{len(existing)} 条；勾选即启用，“暂不支持”表示当前解析能力未覆盖。")
        self.table.setCurrentIndex(self.model.index(len(existing) - 1, 0))

    def _probe_direct_sources(self) -> None:
        from ..core.bt_source_health import apply_probe_selection, probe_bt_sources
        from .qthreads import FnWorker

        if hasattr(self, "probe_btn"):
            self.probe_btn.setEnabled(False)
            self.probe_btn.setText("正在测速…")
        sources_snap = self.model.sources

        def _work(stop):
            res = probe_bt_sources(sources_snap, timeout=4.0, stop=stop)
            return apply_probe_selection(sources_snap, res)

        w = FnWorker(_work)
        self._workers.add(w)
        QObject.connect(
            w,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, wk=w: self._on_probe_done(wk, res, err),
            Qt.QueuedConnection,
        )
        w.start()

    def _on_probe_done(self, worker, res, err) -> None:
        from .qthreads import release

        self._workers.discard(worker)
        release(worker)
        if self._shut:
            return
        try:
            if hasattr(self, "probe_btn"):
                self.probe_btn.setEnabled(True)
                self.probe_btn.setText("国内直连测速优选")
            if err or not res:
                self.summary.setText(f"直连测速失败：{err}")
                return
            updated, en_n, dis_n = res
            self.model.set_sources(updated)
            self.summary.setText(f"国内直连测速完成：已启用 {en_n} 个可达源，自动停用 {dis_n} 个超时/不可达源（点保存生效）")
        except RuntimeError:
            pass

    def shutdown(self) -> None:
        if self._shut:
            return
        self._shut = True
        from .qthreads import disconnect_all, release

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


_BT_FEED_PRESETS: tuple[tuple[str, str, str, bool, str], ...] = (
    (
        "Prowlarr / Jackett (Torznab)",
        "http://127.0.0.1:9696/1/api?t=search&apikey=YOUR_KEY&q={keyword}",
        "__torznab__",
        False,
        "自建 Torznab 接口，需填写实际端口与 API 密钥。",
    ),
    (
        "蜜柑计划 Mikan (动漫 RSS)",
        "https://mikanani.me/RSS/Search?searchstr={keyword}",
        "__rss__",
        True,
        "中文动漫 RSS，从种子链接提取 40 位哈希。",
    ),
    (
        "动漫花园 DMHY (动漫 RSS)",
        "https://share.dmhy.org/topics/rss/rss.xml?keyword={keyword}",
        "__rss__",
        True,
        "中文动漫 BT RSS 搜索源（建议开启 Clash 搜索代理）",
    ),
    (
        "AcgnX / 末日动漫 (RSS)",
        "https://share.acgnx.se/rss.xml?keyword={keyword}",
        "__rss__",
        True,
        "中文动漫 BT RSS 搜索源（建议开启 Clash 搜索代理）",
    ),
)


class _AddBtFeedDialog(QDialog):
    """Compact dialog to add a Torznab (Prowlarr/Jackett) or Anime BT RSS source."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("ogStudioModal")
        self.setWindowTitle("添加 Torznab / RSS 磁力源")
        self.resize(560, 320)
        lay = QVBoxLayout(self)
        from .studio.widgets import polish_studio_dialog, style_dialog_buttons
        polish_studio_dialog(
            self,
            lay,
            "添加 Torznab / RSS 磁力源",
            "",
        )
        form = QFormLayout()

        self.preset_cb = QComboBox(self)
        for name, *_rest in _BT_FEED_PRESETS:
            self.preset_cb.addItem(name)
        self.preset_cb.currentIndexChanged.connect(self._apply_preset)
        form.addRow("快捷预设：", self.preset_cb)

        self.name_edit = QLineEdit(self)
        self.url_edit = QLineEdit(self)
        self.kind_cb = QComboBox(self)
        self.kind_cb.addItem("Torznab XML (Prowlarr / Jackett)", "__torznab__")
        self.kind_cb.addItem("标准 BT / 动漫 RSS XML", "__rss__")
        self.proxy_cb = QCheckBox("需要 Clash / 搜索代理（本机 Prowlarr 请勿勾选）", self)
        self.note_edit = QLineEdit(self)

        form.addRow("源名称：", self.name_edit)
        form.addRow("搜索 URL：", self.url_edit)
        form.addRow("协议类型：", self.kind_cb)
        form.addRow("", self.proxy_cb)
        form.addRow("备注：", self.note_edit)
        lay.addLayout(form)

        btns = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel, self)
        btns.button(QDialogButtonBox.Ok).setText("添加到列表")
        btns.button(QDialogButtonBox.Cancel).setText("取消")
        style_dialog_buttons(
            primary=(btns.button(QDialogButtonBox.Ok),),
            ghost=(btns.button(QDialogButtonBox.Cancel),),
        )
        btns.accepted.connect(self._validate_and_accept)
        btns.rejected.connect(self.reject)
        lay.addWidget(btns)
        self._apply_preset(0)

    def _apply_preset(self, idx: int) -> None:
        if not 0 <= idx < len(_BT_FEED_PRESETS):
            return
        name, url, div, needs_proxy, note = _BT_FEED_PRESETS[idx]
        self.name_edit.setText(name)
        self.url_edit.setText(url)
        ki = self.kind_cb.findData(div)
        if ki >= 0:
            self.kind_cb.setCurrentIndex(ki)
        self.proxy_cb.setChecked(needs_proxy)
        self.note_edit.setText(note)

    def _validate_and_accept(self) -> None:
        name = self.name_edit.text().strip()
        url = self.url_edit.text().strip()
        if not name or not url.startswith(("http://", "https://")) or "{keyword}" not in url:
            QMessageBox.warning(self, "参数不完整", "填写名称和含 {keyword} 的 HTTP(S) 搜索地址。")
            return
        self.accept()

    def build_source(self) -> ResourceSource | None:
        name = self.name_edit.text().strip()
        url = self.url_edit.text().strip()
        if not name or "{keyword}" not in url:
            return None
        div = str(self.kind_cb.currentData() or "__rss__")
        return ResourceSource(
            id=source_id(name),
            name=name,
            search_url=url,
            enabled=True,
            needs_proxy=self.proxy_cb.isChecked(),
            division=div,
            next_page="只有一页",
            web2="FALSE",
            encoding="UrlEncode",
            is_api=False,
            note=self.note_edit.text().strip(),
        )
