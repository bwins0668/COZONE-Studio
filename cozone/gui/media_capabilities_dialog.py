"""Read-only capability directory; opening, filtering and copying perform no probes."""
from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from html import escape

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont, QTextCursor
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QComboBox, QDialog, QHBoxLayout,
                               QHeaderView, QLabel, QLineEdit, QPlainTextEdit, QPushButton,
                               QSplitter, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

from . import icons
from .guards import settle_default
from .studio.widgets import StudioDialogHeader, apply_studio_chrome, style_dialog_buttons

MEDIA_NAMES = {
    "image": "图片", "video": "视频", "audio": "音频", "subtitle": "字幕", "document": "文档",
    "hls": "HLS 流媒体", "dash": "DASH 流媒体", "rss": "播客 / RSS",
}
MODE_NAMES = {
    "adapter": "内核适配", "public_page": "公开页面", "conditional_capture": "条件嗅探",
    "restricted": "当前受限",
}
VERIFICATION_NAMES = {
    "not_verified": "尚未验证", "offline_rule_match": "离线路由核对",
    "anonymous_public_metadata": "公开页元数据", "anonymous_probe_blocked": "公开访问受阻",
    "local_fixture": "本机夹具验证", "anonymous_runtime": "匿名运行验证",
}
IMPLEMENTATION_NAMES = {
    "existing_adapter": "现有内核适配", "integration_pending": "集成待验证", "implemented": "已实现",
}
EVIDENCE_STATUS_NAMES = {
    "rule_match": "规则匹配", "source_reviewed": "源码核对", "not_run": "未执行",
    "public_metadata": "公开元数据", "blocked": "访问受阻", "fixture_verified": "本机夹具通过",
    "anonymous_verified": "匿名运行通过",
}
_BOUNDARY = "目录说明支持方式与验证依据；具体页面能否保存，仍取决于授权、登录和媒体保护状态。"


def _get(value, key, default=None):
    return value.get(key, default) if isinstance(value, Mapping) else getattr(value, key, default)


def _text(value):
    return "" if value is None else str(value)


def _items(value):
    if isinstance(value, str):
        return (value,) if value else ()
    return tuple(value) if isinstance(value, (tuple, list)) else ()


def _label(values, key, fallback="未提供"):
    return values.get(key, key or fallback)


def _tooltip(text):
    return "<qt>" + escape(text).replace("\n", "<br>") + "</qt>"


def _load_catalog():
    # Import only when the viewer is opened. This module does not initialize a
    # kernel, browse a website, load Settings or inspect the user's profile.
    from ..core.platform_capabilities import load_platform_capabilities

    return load_platform_capabilities()


class MediaCapabilitiesDialog(QDialog):
    """Search local statements and their evidence, without starting any work."""

    def __init__(self, parent=None, *, capabilities=None):
        super().__init__(parent)
        self.setWindowTitle("支持范围")
        self.setObjectName("mediaCapabilitiesDialog")
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.resize(1040, 680)
        self.setMinimumSize(600, 440)
        self._capabilities = ()
        self._visible = ()
        self._load_error = False

        header = StudioDialogHeader("支持范围", "按平台、内容类型与支持方式查看本地能力目录。", self)
        self.title = header.title_lbl
        self.subtitle = header.sub_lbl
        self.boundary = self._label(_BOUNDARY)
        self.boundary.setObjectName("muted")
        self.boundary.setProperty("role", "muted")

        self.search = QLineEdit()
        self.search.setClearButtonEnabled(True)
        self.search.setAccessibleName("搜索支持范围")
        self.search.addAction(icons.icon("search", role="muted"), QLineEdit.LeadingPosition)
        search_label = self._label("搜索")
        search_label.setBuddy(self.search)
        search_row = QHBoxLayout()
        search_row.addWidget(search_label)
        search_row.addWidget(self.search, 1)

        self.media_filter = QComboBox()
        self.media_filter.addItem("全部内容", "")
        for key, label in MEDIA_NAMES.items():
            self.media_filter.addItem(label, key)
        self.media_filter.setAccessibleName("按内容类型筛选支持范围")
        media_label = self._label("内容")
        media_label.setBuddy(self.media_filter)
        self.mode_filter = QComboBox()
        self.mode_filter.addItem("全部方式", "")
        for key, label in MODE_NAMES.items():
            self.mode_filter.addItem(label, key)
        self.mode_filter.setAccessibleName("按支持方式筛选支持范围")
        mode_label = self._label("方式")
        mode_label.setBuddy(self.mode_filter)
        self.summary = self._label()
        self.summary.setObjectName("muted")
        self.summary.setProperty("role", "muted")
        self.summary.setAccessibleName("能力目录筛选结果数量")
        filters = QHBoxLayout()
        filters.addWidget(media_label)
        filters.addWidget(self.media_filter)
        filters.addSpacing(12)
        filters.addWidget(mode_label)
        filters.addWidget(self.mode_filter)
        filters.addStretch(1)
        filters.addWidget(self.summary)

        self.table = QTableWidget(0, 4)
        self.table.setObjectName("mediaCapabilitiesTable")
        self.table.setHorizontalHeaderLabels(["平台 / 网站", "内容", "支持方式", "验证记录"])
        self.table.verticalHeader().hide()
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setShowGrid(False)
        self.table.setWordWrap(False)
        self.table.setTextElideMode(Qt.ElideRight)
        self.table.setAccessibleName("本地平台与媒体支持目录")
        self.table.setAccessibleDescription("选择条目查看完整说明；目录记录不代表当前网站一定可下载。")
        header = self.table.horizontalHeader()
        header.setMinimumSectionSize(72)
        header.setSectionResizeMode(QHeaderView.Interactive)
        header.setSectionResizeMode(0, QHeaderView.Stretch)
        header.resizeSection(1, 150)
        header.resizeSection(2, 120)
        header.resizeSection(3, 180)
        self.table.verticalHeader().setDefaultSectionSize(32)

        self.details_title = self._label("选择一项查看说明")
        details_font = QFont(self.font())
        details_font.setWeight(QFont.DemiBold)
        self.details_title.setFont(details_font)
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        self.details.setTabChangesFocus(True)
        self.details.setAccessibleName("所选能力的完整说明与验证依据")
        self.details.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard)
        self.details.setMinimumHeight(110)
        details_panel = QWidget()
        details_layout = QVBoxLayout(details_panel)
        details_layout.setContentsMargins(0, 0, 0, 0)
        details_layout.setSpacing(6)
        details_layout.addWidget(self.details_title)
        details_layout.addWidget(self.details)
        self.splitter = QSplitter(Qt.Vertical)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.addWidget(self.table)
        self.splitter.addWidget(details_panel)
        self.splitter.setStretchFactor(0, 3)
        self.splitter.setStretchFactor(1, 2)
        self.splitter.setSizes([300, 200])

        self.copy_button = self._button("复制所选说明", self._copy_selected)
        self.close_button = self._button("关闭", self.close)
        style_dialog_buttons(pill=(self.copy_button, self.close_button))
        footer = QHBoxLayout()
        footer.addWidget(self.copy_button)
        footer.addStretch(1)
        footer.addWidget(self.close_button)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(10)
        layout.addWidget(header)
        layout.addLayout(search_row)
        layout.addLayout(filters)
        layout.addWidget(self.splitter, 1)
        layout.addWidget(self.boundary)
        layout.addLayout(footer)
        apply_studio_chrome(self)

        self.search.textChanged.connect(self._apply_filters)
        self.media_filter.currentIndexChanged.connect(self._apply_filters)
        self.mode_filter.currentIndexChanged.connect(self._apply_filters)
        self.table.itemSelectionChanged.connect(self._show_current)
        for first, second in zip((self.search, self.media_filter, self.mode_filter, self.table,
                                  self.details, self.copy_button),
                                 (self.media_filter, self.mode_filter, self.table, self.details,
                                  self.copy_button, self.close_button), strict=True):
            self.setTabOrder(first, second)
        settle_default(self, None)
        if capabilities is None:
            try:
                capabilities = _load_catalog()
            except (ImportError, OSError, ValueError, TypeError):
                self._load_error = True
                capabilities = ()
        self.set_capabilities(capabilities, load_error=self._load_error)
        self.search.setFocus(Qt.OtherFocusReason)

    @staticmethod
    def _label(text=""):
        label = QLabel(text)
        label.setTextFormat(Qt.PlainText)
        label.setWordWrap(True)
        return label

    @staticmethod
    def _button(text, callback):
        button = QPushButton(text)
        button.setAccessibleName(text)
        button.setAutoDefault(False)
        button.clicked.connect(callback)
        return button

    def set_capabilities(self, capabilities, *, load_error=False):
        """Replace local metadata only; preserve selection when its id remains visible."""
        self._capabilities = tuple(deepcopy(tuple(capabilities)))
        self._load_error = bool(load_error)
        self._apply_filters()

    @property
    def selected_id(self):
        row = self.table.currentRow()
        item = self.table.item(row, 0) if row >= 0 else None
        return _text(item.data(Qt.UserRole)) if item else ""

    def _search_text(self, capability):
        media = _items(_get(capability, "media_types", ()))
        mode = _text(_get(capability, "mode", ""))
        verification = _text(_get(capability, "verification_level", ""))
        values = [_get(capability, "id", ""), _get(capability, "name", ""),
                  _get(capability, "adapter", ""), mode, _label(MODE_NAMES, mode),
                  verification, _label(VERIFICATION_NAMES, verification)]
        values += list(media) + [_label(MEDIA_NAMES, kind) for kind in media]
        for key in ("hosts", "constraints"):
            values += list(_items(_get(capability, key, ())))
        return "\n".join(_text(value) for value in values).casefold()

    def _apply_filters(self, *_args):
        selected = self.selected_id
        query = self.search.text().strip().casefold()
        media_type = self.media_filter.currentData()
        mode = self.mode_filter.currentData()
        visible = tuple(item for item in self._capabilities
                        if (not media_type or media_type in _items(_get(item, "media_types", ())))
                        and (not mode or mode == _get(item, "mode", ""))
                        and (not query or query in self._search_text(item)))
        self._visible = visible
        self.table.blockSignals(True)
        try:
            self.table.clearContents()
            self.table.setRowCount(len(visible))
            selected_row = 0
            for row, capability in enumerate(visible):
                ident = _text(_get(capability, "id", ""))
                if ident == selected:
                    selected_row = row
                media = "、".join(_label(MEDIA_NAMES, kind)
                                 for kind in _items(_get(capability, "media_types", ()))) or "未提供"
                values = (_text(_get(capability, "name", ident)), media,
                          _label(MODE_NAMES, _text(_get(capability, "mode", ""))),
                          _label(VERIFICATION_NAMES, _text(_get(capability, "verification_level", ""))))
                for column, text in enumerate(values):
                    cell = QTableWidgetItem(text)
                    cell.setData(Qt.UserRole, ident)
                    cell.setToolTip(_tooltip(text))
                    self.table.setItem(row, column, cell)
            if visible:
                self.table.setCurrentCell(selected_row, 0)
                self.table.selectRow(selected_row)
                self.table.scrollToItem(self.table.item(selected_row, 0), QAbstractItemView.EnsureVisible)
            else:
                self.table.setCurrentCell(-1, -1)
        finally:
            self.table.blockSignals(False)
        self.summary.setText(f"显示 {len(visible)} / {len(self._capabilities)} 项能力")
        self._show_current()

    @staticmethod
    def _details_text(capability):
        media = "、".join(_label(MEDIA_NAMES, kind)
                         for kind in _items(_get(capability, "media_types", ()))) or "未提供"
        mode = _label(MODE_NAMES, _text(_get(capability, "mode", "")))
        verification = _label(VERIFICATION_NAMES, _text(_get(capability, "verification_level", "")))
        implementation = _label(IMPLEMENTATION_NAMES, _text(_get(capability, "implementation_status", "")))
        lines = [f"支持内容：{media}", f"使用方式：{mode}", f"验证记录：{verification}"]
        lines.extend(("", "使用条件与限制"))
        constraints = _items(_get(capability, "constraints", ()))
        lines.extend("• " + _text(value) for value in constraints)
        if not constraints:
            lines.append("尚未提供完整条件；不据此判断当前页面可下载。")
        lines.extend(("", "实现与适配", f"实现状态：{implementation}"))
        adapter = _text(_get(capability, "adapter", ""))
        if adapter:
            lines.append(f"内核适配：{adapter}")
        hosts = _items(_get(capability, "hosts", ()))
        if hosts:
            lines.append("对应站点：" + "、".join(_text(value) for value in hosts))
        lines.extend(("", "验证依据"))
        evidence = _items(_get(capability, "evidence", ()))
        for record in evidence:
            category = {"offline": "离线资料", "anonymous": "匿名公共元数据", "runtime": "运行记录"}.get(
                _get(record, "kind", ""), "证据记录")
            status = _label(EVIDENCE_STATUS_NAMES, _text(_get(record, "status", "")))
            checked_at = _text(_get(record, "checked_at", ""))
            note = _text(_get(record, "note", ""))
            lines.append(" · ".join(value for value in (category, status, checked_at) if value))
            if note:
                lines.append(note)
            lines.extend(_text(value) for value in _items(_get(record, "source_refs", ())))
        if not evidence:
            lines.append("暂无运行证据；目录描述本身不构成下载验证。")
        refs = _items(_get(capability, "source_refs", ()))
        if refs:
            lines.extend(("", "资料来源（仅显示，不会自动打开）"))
            lines.extend(_text(value) for value in refs)
        return "\n".join(lines)

    def _show_current(self):
        row = self.table.currentRow()
        capability = self._visible[row] if 0 <= row < len(self._visible) else None
        self.copy_button.setEnabled(capability is not None)
        if capability is None:
            text = ("本地能力目录暂不可用，请确认程序文件完整后重试。" if self._load_error
                    else "没有符合条件的条目。可清空搜索或切换筛选条件。")
            self.details_title.setText("未找到条目")
            self.details.setPlainText(text)
            return
        self.details_title.setText(_text(_get(capability, "name", _get(capability, "id", ""))))
        self.details.setPlainText(self._details_text(capability))
        self.details.moveCursor(QTextCursor.Start)

    def complete_text(self):
        row = self.table.currentRow()
        if not 0 <= row < len(self._visible):
            return ""
        capability = self._visible[row]
        return "\n".join((_text(_get(capability, "name", "")) + " · 支持范围", _BOUNDARY,
                           "", self._details_text(capability)))

    def _copy_selected(self):
        text = self.complete_text()
        if text:
            QApplication.clipboard().setText(text)
