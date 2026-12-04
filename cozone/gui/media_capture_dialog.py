"""Explicit media discovery and selection, separate from resource/magnet search.

Construction never starts discovery, a browser or a download. The dialog emits
only confirmed current candidate values; the main window owns task admission.
"""
from __future__ import annotations

import csv
from html import escape
import io
from itertools import islice
import json
from pathlib import Path
import re
from urllib.parse import unquote, urlsplit

from PySide6.QtCore import (QAbstractTableModel, QEvent, QIODevice,
                            QSaveFile, QSize, Qt, Signal)
from PySide6.QtGui import QColor, QFont, QKeySequence, QShortcut
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QComboBox, QDialog,
    QDialogButtonBox, QFileDialog, QFrame, QHBoxLayout, QHeaderView, QLabel,
    QLineEdit, QMessageBox, QProgressBar, QPushButton, QSizePolicy, QSplitter,
    QStackedWidget, QStyle, QTableView, QToolButton, QVBoxLayout, QWidget)

from ..core.media_discovery import MAX_CANDIDATES, MAX_OBSERVATIONS, MediaCandidate
from . import theme
from .studio.theme import studio_theme

_KIND_LABELS = {"video": "视频", "audio": "音频", "image": "图片", "subtitle": "字幕",
                "document": "文档", "hls": "HLS 清单", "dash": "DASH 清单", "unknown": "待识别"}
_CANDIDATE_ROLE = Qt.UserRole + 1
_VQQ_PAGE = re.compile(r"/x/page/[A-Za-z0-9]{11}\.html\Z")


def _label(text, parent=None):
    label = QLabel(text, parent)
    label.setTextFormat(Qt.PlainText)
    return label


def _status(candidate):
    if candidate.redacted:
        return "已脱敏，仅供查看"
    if candidate.drm:
        return "受保护，不支持保存"
    if candidate.live:
        return "直播资源，暂不保存"
    if candidate.requires_resolution:
        if _platform_url(candidate):
            return "可用平台解析"
        return "需要进一步解析"
    if not candidate.downloadable:
        return "类型待验证"
    if candidate.kind in ("video", "audio", "hls", "dash"):
        from ..core.media_sniff_probe import is_preview
        if is_preview(candidate.duration, candidate.size_bytes):
            return "预览片段 · 下载未验证"
    return "可提交保存 · 下载未验证"


def _platform_url(candidate):
    """The single canonical page emitted for observed Tencent iframe videos."""
    if (candidate.kind != "video" or not candidate.requires_resolution
            or candidate.drm or candidate.live or candidate.redacted):
        return None
    parsed = urlsplit(candidate.url)
    if (parsed.scheme != "https" or parsed.netloc != "v.qq.com"
            or parsed.query or parsed.fragment or not _VQQ_PAGE.fullmatch(parsed.path)):
        return None
    canonical = "https://v.qq.com" + parsed.path
    return canonical if candidate.url == canonical else None


def _size(size):
    if size is None:
        return "未知"
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{int(value)} B" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return "未知"


def _source(candidate):
    return urlsplit(candidate.source_url or candidate.url).hostname or "直接链接"


def _duration(seconds):
    if not seconds or seconds <= 0:
        return ""
    total = int(seconds)
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def _format(candidate):
    suffix = Path(unquote(urlsplit(candidate.url).path)).suffix.lstrip(".").upper()
    media_format = suffix or candidate.mime or _KIND_LABELS[candidate.kind]
    quality = candidate.quality
    if not quality and candidate.width and candidate.height:
        quality = f"{candidate.width}×{candidate.height}"
    elif not quality and candidate.height:
        quality = f"{candidate.height}p"
    duration = _duration(candidate.duration)
    return " · ".join(part for part in (media_format, quality, duration, candidate.language) if part)


def _fingerprint(candidate):
    # MediaCandidate validates every field to immutable bounded values. Keeping
    # the value avoids serializing every row on each browser observation batch.
    return candidate


def _selection_identity(candidate):
    return (candidate.url, candidate.kind, candidate.mime, candidate.drm, candidate.live,
            candidate.requires_resolution, candidate.redacted)


def _page_url(value):
    """Only validate syntax here. The transport/browser owns network policy."""
    value = str(value).strip()
    if not value or len(value.encode("utf-8")) > 8192 or any(char.isspace() for char in value) or "\\" in value:
        raise ValueError("请填写有效的 HTTP 或 HTTPS 页面链接。")
    try:
        parsed = urlsplit(value)
        if (parsed.scheme.lower() not in ("http", "https") or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or (parsed.port is not None and not 1 <= parsed.port <= 65535)):
            raise ValueError
    except (ValueError, UnicodeError) as exc:
        raise ValueError("请填写有效的 HTTP 或 HTTPS 页面链接，不包含账号凭据。") from exc
    return value


def _candidate_role_color(candidate, column: int) -> QColor | None:
    role = ""
    if column == 1:
        role = {
            "video": "accent",
            "hls": "accent",
            "dash": "accent",
            "audio": "ok",
            "image": "warn",
            "subtitle": "muted",
            "document": "muted",
        }.get(candidate.kind, "")
    elif column == 6:
        if candidate.drm or candidate.live or candidate.redacted:
            role = "err"
        elif candidate.requires_resolution:
            role = "warn"
        elif candidate.downloadable:
            role = "ok"
    if not role:
        return None
    try:
        from .studio.theme import studio_theme

        return studio_theme.color(role)
    except Exception:
        return None


class _CandidatesModel(QAbstractTableModel):
    checked_changed = Signal()
    _HEADERS = ("选择", "类型", "名称", "格式 / 质量", "大小", "来源", "当前状态")

    def __init__(self, parent=None):
        super().__init__(parent)
        self.candidates = ()
        self.visible = ()
        self.checked = set()
        self.kind = ""
        self.query = ""

    def rowCount(self, parent=None):  # noqa: N802
        return 0 if parent is not None and parent.isValid() else len(self.visible)

    def columnCount(self, parent=None):  # noqa: N802
        return 0 if parent is not None and parent.isValid() else len(self._HEADERS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):  # noqa: N802
        if role == Qt.DisplayRole and orientation == Qt.Horizontal and 0 <= section < len(self._HEADERS):
            return self._HEADERS[section]
        return None

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid() or not 0 <= index.row() < len(self.visible):
            return None
        candidate = self.visible[index.row()]
        if role == _CANDIDATE_ROLE:
            return candidate
        if role == Qt.CheckStateRole and index.column() == 0:
            return Qt.Checked if candidate.key in self.checked else Qt.Unchecked
        if role == Qt.DisplayRole:
            return ("", _KIND_LABELS[candidate.kind], candidate.title or "未命名媒体", _format(candidate),
                    _size(candidate.size_bytes), _source(candidate), _status(candidate))[index.column()]
        if role == Qt.ToolTipRole:
            redacted = candidate.to_dict(redact=True)
            parts = [redacted["title"] or "未命名媒体", _status(candidate),
                     "资源：" + redacted["url"]]
            if candidate.source_url:
                parts.append("来源：" + redacted["source_url"])
            if candidate.mime:
                parts.append("格式：" + candidate.mime)
            if candidate.note:
                # Candidate export also redacts URLs embedded in free text.
                parts.append(redacted["note"])
            if candidate.evidence:
                parts.append("发现依据：" + "、".join(redacted["evidence"]))
            # QToolTip auto-detects rich text. Escape all page-derived values
            # before adding our own line breaks; never interpret page markup.
            return "<qt>" + "<br/>".join(escape(part).replace("\n", "<br/>") for part in parts) + "</qt>"
        if role == Qt.TextAlignmentRole and index.column() in (0, 1, 4):
            return int(Qt.AlignVCenter | (Qt.AlignRight if index.column() == 4 else Qt.AlignHCenter))
        if role == Qt.ForegroundRole and index.column() in (1, 6):
            return _candidate_role_color(candidate, index.column())
        return None

    def flags(self, index):
        if not index.isValid():
            return Qt.NoItemFlags
        result = Qt.ItemIsEnabled | Qt.ItemIsSelectable
        if index.column() == 0:
            result |= Qt.ItemIsUserCheckable
        return result

    def setData(self, index, value, role=Qt.EditRole):  # noqa: N802
        if (role != Qt.CheckStateRole or not index.isValid() or index.column() != 0
                or not 0 <= index.row() < len(self.visible)):
            return False
        key = self.visible[index.row()].key
        checked = value in (Qt.Checked, Qt.Checked.value)
        if checked == (key in self.checked):
            return False
        if checked:
            self.checked.add(key)
        else:
            self.checked.discard(key)
        self.dataChanged.emit(index, index, [Qt.CheckStateRole])
        self.checked_changed.emit()
        return True

    def _filtered(self):
        needle = self.query.casefold()
        return tuple(candidate for candidate in self.candidates if
            (not self.kind or candidate.kind == self.kind) and
            (not needle or needle in " ".join((candidate.title, candidate.mime, candidate.quality,
                                               candidate.language, _source(candidate))).casefold()))

    def set_candidates(self, candidates):
        old = {candidate.key: _selection_identity(candidate) for candidate in self.candidates}
        unique = {}
        for candidate in islice(candidates, MAX_OBSERVATIONS):
            if not isinstance(candidate, MediaCandidate):
                continue
            key = candidate.key
            if key not in unique and len(unique) >= MAX_CANDIDATES:
                break
            unique[key] = candidate
        current = tuple(unique.values())
        self.beginResetModel()
        self.candidates = current
        self.checked = {candidate.key for candidate in current if candidate.key in self.checked
                        and old.get(candidate.key) == _selection_identity(candidate)}
        self.visible = self._filtered()
        self.checked.intersection_update(candidate.key for candidate in self.visible)
        self.endResetModel()
        self.checked_changed.emit()

    def set_filter(self, kind, query):
        self.beginResetModel()
        self.kind, self.query = str(kind), str(query).strip()
        self.checked.clear()
        self.visible = self._filtered()
        self.endResetModel()
        self.checked_changed.emit()

    def select_available(self):
        self.checked = {candidate.key for candidate in self.visible if candidate.downloadable}
        self._checked_reset()

    def select_all(self):
        self.checked = {candidate.key for candidate in self.visible}
        self._checked_reset()

    def remove_checked(self) -> int:
        if not self.checked:
            return 0
        before = len(self.candidates)
        drop = set(self.checked)
        self.beginResetModel()
        self.candidates = tuple(c for c in self.candidates if c.key not in drop)
        self.checked.clear()
        self.visible = self._filtered()
        self.endResetModel()
        self.checked_changed.emit()
        return before - len(self.candidates)

    def clear_checked(self):
        self.checked.clear()
        self._checked_reset()

    def _checked_reset(self):
        if self.visible:
            self.dataChanged.emit(self.index(0, 0), self.index(len(self.visible) - 1, 0), [Qt.CheckStateRole])
        self.checked_changed.emit()

    def selected(self):
        return tuple(candidate for candidate in self.visible if candidate.key in self.checked)


class MediaCapturePanel(QWidget):
    download_requested = Signal(object)
    browser_download_requested = Signal(object)
    platform_requested = Signal(str)
    close_requested = Signal()

    def __init__(self, parent=None, *, initial_url="", controller=None, browser_factory=None,
                 browser_supported=None, proxy=None, embedded_in_sniff=False):
        super().__init__(parent)
        self._embedded = bool(embedded_in_sniff)
        self.setObjectName("mediaCapturePanel")
        self._closed = False
        self._busy = False
        self._confirming = False
        self._revision = 0
        self._browser_owner = None
        self._browser_url = ""
        self._browser = None
        self._connections = []
        self._input_dirty = False
        self._browser_factory = browser_factory
        if controller is None:
            from .media_capture_controller import MediaCaptureController
            kwargs = {"parent": self}
            if proxy:
                kwargs["proxy"] = proxy
            controller = MediaCaptureController(**kwargs)
        self.controller = controller
        if browser_supported is None:
            if browser_factory is not None:
                browser_supported = True
            else:
                try:
                    from .media_capture_browser import browser_available
                    browser_supported = browser_available()
                except ImportError:
                    browser_supported = False
        self._browser_supported = bool(browser_supported)
        self._build_ui(str(initial_url)[:8192])
        for signal, slot in ((controller.candidates_changed, self._on_candidates),
                             (controller.status_changed, self._message),
                             (controller.busy_changed, self._set_busy),
                             (controller.error, self._on_error)):
            signal.connect(slot)
            self._connections.append((signal, slot))
        if parent is not None:
            parent.destroyed.connect(self._shutdown)
        self._update_controls()

    @property
    def generation(self):
        return self._revision

    @property
    def busy(self):
        return self._busy

    @property
    def closed(self):
        return self._closed

    def sizeHint(self):  # noqa: N802
        return QSize(1080, 740)

    def _build_ui(self, initial_url):
        layout = QVBoxLayout(self)
        self._main_layout = layout
        layout.setContentsMargins(20, 18, 20, 14)
        layout.setSpacing(10)
        header = _label("先播放，再勾选保存", self)
        self._header_label = header
        header.setObjectName("mediaCaptureTitle")
        font = QFont(header.font())
        font.setPointSizeF(font.pointSizeF() + 4)
        font.setWeight(QFont.DemiBold)
        header.setFont(font)
        layout.addWidget(header)
        description = _label("打开页面并播放后勾选媒体。"
                             "地址无法读取时可录制。", self)
        self._description_label = description
        description.setWordWrap(True)
        layout.addWidget(description)
        self.network_label = _label("静态分析和保存遵循应用代理，浏览器使用系统网络。", self)
        self.network_label.setObjectName("mediaCaptureNetworkNote")
        self.network_label.setAccessibleName("媒体嗅探网络方式")
        self.network_label.setWordWrap(True)
        layout.addWidget(self.network_label)
        row = QHBoxLayout()
        self.url_edit = QLineEdit(initial_url, self)
        self.url_edit.setObjectName("mediaCaptureUrl")
        self.url_edit.setAccessibleName("要分析的页面或媒体链接")
        self.url_edit.addAction(studio_theme.icon("link", "muted", 14), QLineEdit.LeadingPosition)
        self.url_edit.setMaxLength(8192)
        self.url_edit.returnPressed.connect(self.start_analysis)
        self.url_edit.textEdited.connect(self._input_edited)
        row.addWidget(self.url_edit, 1)
        self.analyze_button = QPushButton("分析页面", self)
        self.analyze_button.setObjectName("mediaCaptureAnalyze")
        self.analyze_button.setIcon(self.style().standardIcon(QStyle.SP_BrowserReload))
        self.analyze_button.clicked.connect(self.start_analysis)
        row.addWidget(self.analyze_button)
        self.cancel_button = QPushButton("停止", self)
        self.cancel_button.clicked.connect(self.cancel_capture)
        row.addWidget(self.cancel_button)
        layout.addLayout(row)
        self.progress = QProgressBar(self)
        self.progress.setObjectName("mediaCaptureProgress")
        self.progress.setRange(0, 0)
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(3)
        self.progress.hide()
        layout.addWidget(self.progress)
        tools = QHBoxLayout()
        self.browser_toggle = QToolButton(self)
        self.browser_toggle.setText("浏览器嗅探（系统网络）")
        self.browser_toggle.setCheckable(True)
        self.browser_toggle.setEnabled(self._browser_supported)
        self.browser_toggle.toggled.connect(self._toggle_browser)
        self.browser_toggle.setToolTip("隔离浏览，不读取日常浏览器资料。"
            if self._browser_supported else "缺少浏览器组件，可分析静态页面和清单。")
        tools.addWidget(self.browser_toggle)
        self.kind_filter = QComboBox(self)
        self.kind_filter.setAccessibleName("媒体类型筛选")
        self.kind_filter.addItem("全部类型", "")
        for kind in ("video", "audio", "image", "subtitle", "document", "hls", "dash", "unknown"):
            self.kind_filter.addItem(_KIND_LABELS[kind], kind)
        self.kind_filter.currentIndexChanged.connect(self._apply_filter)
        tools.addWidget(self.kind_filter)
        self.search_edit = QLineEdit(self)
        self.search_edit.addAction(studio_theme.icon("search", "muted", 14), QLineEdit.LeadingPosition)
        self.search_edit.setAccessibleName("筛选已发现的媒体")
        self.search_edit.textChanged.connect(self._apply_filter)
        tools.addWidget(self.search_edit, 1)
        layout.addLayout(tools)
        self.splitter = QSplitter(Qt.Vertical, self)
        self.browser_frame = QFrame(self)
        browser_layout = QVBoxLayout(self.browser_frame)
        browser_layout.setContentsMargins(0, 0, 0, 0)
        browser_actions = QHBoxLayout()
        browser_note = _label("浏览器使用系统网络，仅观察当前浏览会话，不接管系统或微信流量。", self.browser_frame)
        browser_note.setWordWrap(True)
        browser_actions.addWidget(browser_note, 1)
        self.open_browser_button = QPushButton("打开当前链接", self.browser_frame)
        self.open_browser_button.clicked.connect(self.open_in_browser)
        browser_actions.addWidget(self.open_browser_button)
        self.refresh_browser_button = QPushButton("再次采集", self.browser_frame)
        self.refresh_browser_button.clicked.connect(self._refresh_browser)
        browser_actions.addWidget(self.refresh_browser_button)
        self.record_button = QPushButton("录制播放", self.browser_frame)
        self.record_button.setObjectName("mediaCaptureRecord")
        self.record_button.setToolTip("仅合成本地已接收的音视频，不绕过 DRM。")
        self.record_button.clicked.connect(self._toggle_recording)
        browser_actions.addWidget(self.record_button)
        browser_layout.addLayout(browser_actions)
        self.browser_host = QWidget(self.browser_frame)
        self.browser_host_layout = QVBoxLayout(self.browser_host)
        self.browser_host_layout.setContentsMargins(0, 0, 0, 0)
        browser_layout.addWidget(self.browser_host, 1)
        self.splitter.addWidget(self.browser_frame)
        self.browser_frame.hide()
        self.result_stack = QStackedWidget(self)
        self.empty_label = _label("尚未分析\n粘贴页面链接后点击“分析页面”，或在浏览器中主动打开页面。", self)
        self.empty_label.setObjectName("mediaCaptureEmpty")
        self.empty_label.setAlignment(Qt.AlignCenter)
        self.empty_label.setWordWrap(True)
        self.empty_label.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.result_stack.addWidget(self.empty_label)
        self.table = QTableView(self)
        self.table.setObjectName("mediaCaptureCandidates")
        self.model = _CandidatesModel(self)
        self.model.checked_changed.connect(self._selection_changed)
        self.table.setModel(self.model)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setTextElideMode(Qt.ElideRight)
        self.table.setWordWrap(False)
        self.table.setAlternatingRowColors(True)
        self.table.viewport().installEventFilter(self)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(max(32, self.fontMetrics().height() + 12))
        self.table.horizontalHeader().setSectionsMovable(False)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Interactive)
        for index, width in enumerate((40, 80, 240, 145, 85, 150, 190)):
            self.table.setColumnWidth(index, width)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.table.selectionModel().currentChanged.connect(lambda *_: self._update_controls())
        self.result_stack.addWidget(self.table)
        self.splitter.addWidget(self.result_stack)
        self.splitter.setStretchFactor(0, 1)
        self.splitter.setStretchFactor(1, 2)
        layout.addWidget(self.splitter, 1)
        selection_parent = QFrame(self) if self._embedded else self
        self._action_dock = selection_parent if self._embedded else None
        selection = QHBoxLayout()
        self.selection_label = _label("尚未发现媒体", selection_parent)
        self.selection_label.setWordWrap(True)
        selection.addWidget(self.selection_label, 1)
        self.select_available_button = QPushButton("勾选可提交项", selection_parent)
        self.select_available_button.setToolTip("勾选可提交资源，下载权限由服务端决定。")
        self.select_available_button.clicked.connect(self.model.select_available)
        selection.addWidget(self.select_available_button)
        self.select_all_button = QPushButton("全选当前", selection_parent)
        self.select_all_button.setToolTip("勾选全部可见条目，含待分析项")
        self.select_all_button.clicked.connect(self.model.select_all)
        selection.addWidget(self.select_all_button)
        self.remove_checked_button = QPushButton("移除所勾", selection_parent)
        self.remove_checked_button.setToolTip("从列表移除已勾选项 (Del)")
        self.remove_checked_button.clicked.connect(self._remove_checked_candidates)
        selection.addWidget(self.remove_checked_button)
        self.clear_button = QPushButton("清除勾选", selection_parent)
        self.clear_button.clicked.connect(self.model.clear_checked)
        selection.addWidget(self.clear_button)
        actions = QHBoxLayout()
        self.copy_button = QPushButton("复制链接", selection_parent)
        self.copy_button.clicked.connect(self.copy_selected)
        actions.addWidget(self.copy_button)
        self.export_button = QPushButton("导出…", selection_parent)
        self.export_button.setToolTip("脱敏导出，不含可用签名地址。")
        self.export_button.clicked.connect(self.export_selected)
        actions.addWidget(self.export_button)
        self.probe_button = QPushButton("探测大小/时长", selection_parent)
        self.probe_button.setObjectName("mediaCaptureProbe")
        self.probe_button.setToolTip("读取大小、时长和分辨率，不下载。")
        self.probe_button.clicked.connect(self.probe_candidates)
        actions.addWidget(self.probe_button)
        self.expand_button = QPushButton("展开清单", selection_parent)
        self.expand_button.setToolTip("读取版本、音轨和字幕，不下载。")
        self.expand_button.clicked.connect(self.expand_selected)
        actions.addWidget(self.expand_button)
        self.platform_button = QPushButton("用平台解析", selection_parent)
        self.platform_button.setObjectName("mediaCapturePlatformParse")
        self.platform_button.setToolTip("解析所选腾讯视频页面，不下载。")
        self.platform_button.clicked.connect(self.request_platform_parse)
        actions.addWidget(self.platform_button)
        actions.addStretch(1)
        self.download_button = QPushButton("保存所选…", selection_parent)
        self.download_button.setObjectName("mediaCaptureSave")
        theme.set_tier(self.download_button, "primary")
        self.download_button.clicked.connect(self.request_download)
        actions.addWidget(self.download_button)
        close = QDialogButtonBox(QDialogButtonBox.Close, selection_parent)
        self._close_buttons = close
        close.button(QDialogButtonBox.Close).setText("关闭")
        close.rejected.connect(self.close_requested)
        actions.addWidget(close)
        if self._embedded and self._action_dock is not None:
            self._action_dock.setObjectName("studioFloatingDock")
            dock_lay = QVBoxLayout(self._action_dock)
            dock_lay.setContentsMargins(12, 8, 12, 8)
            dock_lay.setSpacing(6)
            dock_lay.addLayout(selection)
            dock_lay.addLayout(actions)
            layout.addWidget(self._action_dock)
        else:
            layout.addLayout(selection)
            layout.addLayout(actions)
        self.status_label = _label("准备就绪。观察到媒体并不代表已经验证可下载。", self)
        self.status_label.setObjectName("mediaCaptureStatus")
        self.status_label.setWordWrap(True)
        self.status_label.setAccessibleName("媒体发现状态")
        layout.addWidget(self.status_label)
        if not self._browser_supported:
            self.status_label.setText("当前版本不含浏览器组件，可分析静态页面、音频、文档及媒体清单。")
        if self._embedded:
            self._apply_embedded_studio_chrome()
        self._shortcuts = []
        for sequence, callback in ((QKeySequence.Copy, self.copy_selected),
                                   (QKeySequence.Delete, self._remove_checked_candidates),
                                   ("Ctrl+L", self._focus_url),
                                   ("Ctrl+Return", self.start_analysis)):
            shortcut = QShortcut(sequence, self)
            shortcut.setContext(Qt.WidgetWithChildrenShortcut)
            shortcut.activated.connect(callback)
            self._shortcuts.append(shortcut)

    def _adapt_columns(self):
        if not hasattr(self, "table") or getattr(self, "_adapting_columns", False):
            return
        self._adapting_columns = True
        try:
            width = self.table.viewport().width()
            self.table.setColumnHidden(5, width < 900)
            self.table.setColumnHidden(4, width < 760)
            self.table.setColumnWidth(0, 36 if width < 760 else 40)
            self.table.setColumnWidth(1, 72 if width < 760 else 80)
            self.table.setColumnWidth(3, 120 if width < 760 else 145)
            self.table.setColumnWidth(6, 180 if width < 760 else 190)
        finally:
            self._adapting_columns = False

    def eventFilter(self, watched, event):  # noqa: N802
        if (hasattr(self, "table") and watched is self.table.viewport()
                and event.type() == QEvent.Resize):
            self._adapt_columns()
        return super().eventFilter(watched, event)

    def _focus_url(self):
        self.url_edit.setFocus(Qt.ShortcutFocusReason)
        self.url_edit.selectAll()

    def _remove_checked_candidates(self):
        if self._closed or self._confirming:
            return
        removed = self.model.remove_checked()
        if not removed:
            idx = self.table.currentIndex()
            if idx.isValid() and 0 <= idx.row() < len(self.model.visible):
                cand = self.model.visible[idx.row()]
                self.model.checked.add(cand.key)
                removed = self.model.remove_checked()
        if removed:
            self._refresh_results()
            self._message(f"已从当前嗅探候选列表移除 {removed} 项。")

    def _message(self, text):
        if not self._closed:
            self.status_label.setText(str(text)[:2048])

    def _on_error(self, text):
        if self._closed:
            return
        self._message(text)
        if not self.model.visible:
            self.empty_label.setText("未取得可显示的媒体\n可检查链接后重试，或使用浏览器嗅探观察动态页面。")

    def _selection_changed(self):
        if not self._closed:
            self._revision += 1
            self._update_controls()

    def _apply_filter(self, *_):
        if self._closed:
            return
        self.model.set_filter(self.kind_filter.currentData(), self.search_edit.text())
        self._refresh_results()

    def _input_edited(self, *_):
        if self._closed:
            return
        self._browser_owner = None
        self._input_dirty = True
        self.controller.cancel()
        if self._browser is not None:
            self._browser.stop()
        self.model.set_candidates(())
        self.empty_label.setText("链接已变更\n点击“分析页面”或“打开当前链接”开始新一轮发现。")
        self._refresh_results()

    def _on_candidates(self, candidates):
        if self._closed or self._input_dirty:
            return
        self._revision += 1
        self.model.set_candidates(candidates)
        self._refresh_results()

    def _refresh_results(self):
        if self._closed:
            return
        self.result_stack.setCurrentWidget(self.table if self.model.visible else self.empty_label)
        if self.model.candidates and not self.model.visible:
            self.empty_label.setText("当前筛选没有匹配项\n可切换媒体类型或清空筛选文字。")
        self._update_controls()

    def _set_busy(self, busy):
        if self._closed:
            return
        self._busy = bool(busy)
        self.progress.setVisible(self._busy)
        if self._busy and not self.model.visible:
            self.empty_label.setText("正在分析当前页面…\n可随时停止；不会自动开始下载。")
        self._update_controls()

    def _current_manifest(self):
        selected = self.model.selected()
        candidate = selected[0] if len(selected) == 1 else None
        if candidate is None and not selected:
            index = self.table.currentIndex()
            if index.isValid() and 0 <= index.row() < len(self.model.visible):
                candidate = self.model.visible[index.row()]
        return candidate if candidate is not None and candidate.kind in ("hls", "dash") else None

    def _current_platform_candidate(self):
        selected = self.model.selected()
        if len(selected) == 1 and _platform_url(selected[0]):
            return selected[0]
        return None

    def _update_controls(self):
        if self._closed:
            return
        selected = self.model.selected()
        available = sum(candidate.downloadable for candidate in selected)
        visible = len(self.model.visible)
        total = len(self.model.candidates)
        self.selection_label.setText(f"发现 {total} 项 · 当前显示 {visible} 项 · 已勾选 {len(selected)} 项"
                                    + (f"（{available} 项可提交保存）" if selected else ""))
        ready = bool(selected) and not self._busy and not self._confirming and not self._input_dirty
        self.copy_button.setEnabled(bool(selected) and not self._confirming)
        self.export_button.setEnabled(bool(selected) and not self._confirming)
        self.clear_button.setEnabled(bool(selected) and not self._confirming)
        self.remove_checked_button.setEnabled(bool(selected) and not self._confirming)
        self.select_all_button.setEnabled(bool(visible) and not self._confirming)
        self.select_available_button.setEnabled(bool(visible) and not self._confirming)
        self.download_button.setEnabled(ready and available == len(selected))
        if self._embedded:
            self.download_button.setText(f"保存所选 ({len(selected)})…" if selected else "保存所选…")
        self.download_button.setToolTip("将已勾选资源加入下载"
            if available == len(selected) else "取消勾选受限和待解析项后再保存。")
        self.expand_button.setEnabled(self._current_manifest() is not None and not self._busy and not self._confirming)
        self.platform_button.setEnabled(ready and self._current_platform_candidate() is not None)
        self.analyze_button.setEnabled(bool(self.url_edit.text().strip()) and not self._busy and not self._confirming)
        self.cancel_button.setEnabled(self._busy or self._browser_owner is not None)
        self.open_browser_button.setEnabled(self._browser_supported and not self._confirming)
        self.refresh_browser_button.setEnabled(self._browser is not None and self._browser_owner is not None)
        self.probe_button.setEnabled(bool(total) and not self._busy and not self._confirming and not self._input_dirty)
        self._sync_record_button()

    def start_analysis(self):
        if self._closed or self._confirming:
            return
        try:
            url = _page_url(self.url_edit.text())
        except ValueError as exc:
            self._on_error(str(exc))
            return
        self._revision += 1
        self._input_dirty = False
        self._browser_owner = None
        if self._browser is not None:
            self._browser.stop()
        self.model.set_candidates(())
        self._refresh_results()
        self.controller.start(url)

    def cancel_capture(self):
        if self._closed:
            return
        self._revision += 1
        self._browser_owner = None
        self.controller.cancel()
        if self._browser is not None:
            self._browser.stop()
        self.model.clear_checked()
        self._message("已停止本轮发现，保留当前结果；保存前请重新勾选。")
        self._update_controls()

    def _toggle_browser(self, checked):
        if self._closed:
            return
        self.browser_frame.setVisible(bool(checked))
        if not checked:
            self._browser_owner = None
            if self._browser is not None:
                self._browser.stop()
            self._update_controls()

    def _ensure_browser(self):
        if self._browser is not None:
            return True
        if not self._browser_supported:
            self._message("当前版本不含浏览器组件；可继续使用静态分析。")
            return False
        try:
            factory = self._browser_factory
            if factory is None:
                from .media_capture_browser import MediaCaptureBrowser
                factory = MediaCaptureBrowser
            browser = factory(parent=self.browser_host)
            if not browser.available:
                browser.close_capture()
                browser.deleteLater()
                raise RuntimeError("浏览器组件未就绪")
        except (ImportError, RuntimeError) as exc:
            self._browser_supported = False
            self.browser_toggle.setChecked(False)
            self.browser_toggle.setEnabled(False)
            self._message(f"{exc}；仍可使用静态页面分析。")
            return False
        self._browser = browser
        self.browser_host_layout.addWidget(browser)
        for signal, slot in ((browser.candidates_found, self._on_browser_candidates),
                             (browser.warning, self._message), (browser.page_changed, self._on_browser_page)):
            signal.connect(slot)
            self._connections.append((signal, slot))
        for name, slot in (("recording_progress", self._on_recording_progress),
                           ("recording_saved", self._on_recording_saved),
                           ("browser_download_requested", self.browser_download_requested.emit)):
            signal = getattr(browser, name, None)
            if signal is not None:
                signal.connect(slot)
                self._connections.append((signal, slot))
        return True

    def _browser_session(self, url):
        self._revision += 1
        self._input_dirty = False
        self.model.set_candidates(())
        self._refresh_results()
        generation = self.controller.reset(url)
        self._browser_owner = generation
        if generation is None:
            if self._browser is not None:
                self._browser.stop()
            self._message("分析服务的后台清理尚未确认，浏览器嗅探未启动；请重新启动应用后重试。")
            self._update_controls()
            return None
        self._browser_url = url
        self._update_controls()
        return generation

    def open_in_browser(self):
        if self._closed or self._confirming:
            return
        try:
            url = _page_url(self.url_edit.text())
        except ValueError as exc:
            self._on_error(str(exc))
            return
        if not self._ensure_browser():
            return
        self.browser_toggle.setChecked(True)
        if self._browser_session(url) is not None:
            self._browser.navigate(url)

    def _on_browser_page(self, url):
        if self._closed or self._browser_owner is None:
            return
        try:
            url = _page_url(url)
        except ValueError:
            return
        self.url_edit.setText(url)
        if url != self._browser_url:
            self._browser_session(url)

    def _on_browser_candidates(self, candidates):
        if self._closed or self._browser_owner is None or self._input_dirty:
            return
        self.controller.add_candidates(candidates, generation=self._browser_owner)

    def _refresh_browser(self):
        if self._browser is not None and self._browser_owner is not None and not self._closed:
            self._browser.refresh_capture()

    def probe_candidates(self):
        if self._closed or self._busy or self._confirming or self._input_dirty:
            return
        self.controller.start_probe()

    def _sync_record_button(self):
        recording = self._browser is not None and getattr(self._browser, "recording", False)
        capable = self._browser is not None and hasattr(self._browser, "start_recording")
        self.record_button.setText("停止录制" if recording else "录制播放")
        self.record_button.setEnabled(self._browser_supported and capable
                                      and self._browser_owner is not None and not self._confirming)

    def _toggle_recording(self):
        if self._closed or self._confirming or self._browser is None or self._browser_owner is None:
            return
        if not hasattr(self._browser, "start_recording"):
            self._message("当前浏览器组件不支持 MSE 录制。")
            return
        if self._browser.recording:
            self._browser.stop_recording()
            self._message("已停止录制，正在合成可播放文件…")
        elif not self._browser.start_recording():
            self._message("录制尚未就绪，打开页面并开始播放。")
        else:
            self._message("正在录制 MSE 播放段；再次点击停止并合成。仅捕获本地已接收字节，DRM 内容无法录制。")
        self._sync_record_button()

    def _on_recording_progress(self, info):
        if self._closed or not isinstance(info, dict):
            return
        self.status_label.setText(f"录制中：已接收 {_size(info.get('bytes') or 0)} · "
                                  f"{info.get('tracks') or 0} 条轨道"
                                  + ("（已达 2GB 上限）" if info.get("capped") else ""))
        self._sync_record_button()

    def _on_recording_saved(self, paths):
        if self._closed:
            return
        self._sync_record_button()
        paths = [p for p in (paths or []) if getattr(p, "exists", lambda: False)()]
        if not paths:
            return
        import shutil
        target = QFileDialog.getExistingDirectory(self, "选择录制文件的保存目录")
        if not target:
            self._message(f"已合成 {len(paths)} 个录制文件（暂存于临时目录）；未选择保存目录。")
            return
        saved, failed = 0, 0
        for source in paths:
            try:
                shutil.copy2(source, Path(target) / source.name)
                saved += 1
            except OSError:
                failed += 1
        self._message(f"录制完成：已保存 {saved} 个文件到所选目录"
                      + (f"，{failed} 个失败。" if failed else "。"))

    def expand_selected(self):
        if self._closed or self._busy or self._confirming:
            return
        candidate = self._current_manifest()
        if candidate is not None:
            self.controller.expand(candidate)

    def copy_selected(self):
        if self._closed or self._confirming:
            return 0
        selected = self.model.selected()
        if not selected:
            return 0
        QApplication.clipboard().setText("\n".join(candidate.url for candidate in selected))
        self._message(f"已复制 {len(selected)} 个原始链接；签名地址可能随时间失效。")
        return len(selected)

    def _ask_download(self, count):
        host = getattr(self, "_dialog_host", None)
        if host is not None and host is not self:
            return host._ask_download(count)
        return QMessageBox.question(self, "确认保存媒体", f"将勾选的 {count} 项资源交给下载队列？\n"
            "观察到媒体不代表下载已验证，实际结果以下载任务为准。",
            QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel) == QMessageBox.Yes

    def _ask_platform_parse(self):
        host = getattr(self, "_dialog_host", None)
        if host is not None and host is not self:
            return host._ask_platform_parse()
        return QMessageBox.question(self, "用平台解析", "将勾选的腾讯视频链接交回主界面继续解析？\n"
            "原有输入会保留，不会自动开始下载。",
            QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel) == QMessageBox.Yes

    def request_platform_parse(self):
        if self._closed or self._busy or self._confirming or self._input_dirty:
            return False
        candidate = self._current_platform_candidate()
        if candidate is None:
            self._message("请仅勾选一项可用平台解析的腾讯视频页面。")
            return False
        revision = self._revision
        self._confirming = True
        self._update_controls()
        try:
            confirmed = self._ask_platform_parse()
        finally:
            self._confirming = False
        if self._closed:
            return False
        current = self._current_platform_candidate()
        if (not confirmed or self._revision != revision or self._busy or self._input_dirty
                or current != candidate):
            self._update_controls()
            if confirmed:
                self._message("发现结果或选择已变化，请重新检查后确认平台解析。")
            return False
        url = _platform_url(current)
        if not url:
            self._update_controls()
            return False
        self.model.clear_checked()
        self._message("已请求平台解析；请在主界面确认后开始下载。")
        # The main-window consumer may close/delete this dialog synchronously.
        self.platform_requested.emit(url)
        return True

    def request_download(self):
        if self._closed or self._busy or self._confirming or self._input_dirty:
            return False
        selected = self.model.selected()
        if not selected or not all(candidate.downloadable for candidate in selected):
            self._message("勾选可保存资源。受限和待解析项无法直接保存。")
            return False
        revision = self._revision
        snapshot = tuple((candidate.key, _fingerprint(candidate)) for candidate in selected)
        self._confirming = True
        self._update_controls()
        try:
            confirmed = self._ask_download(len(selected))
        finally:
            self._confirming = False
        if self._closed:
            return False
        current = self.model.selected()
        if (not confirmed or self._revision != revision or self._busy or self._input_dirty
                or tuple((candidate.key, _fingerprint(candidate)) for candidate in current) != snapshot
                or not all(candidate.downloadable for candidate in current)):
            self._update_controls()
            if confirmed:
                self._message("发现结果或选择已变化，请重新检查后确认保存。")
            return False
        self.model.clear_checked()
        self._message(f"已请求保存 {len(current)} 项；请在下载页确认实际结果。")
        # A synchronous consumer may close/delete this dialog. Emit last.
        self.download_requested.emit(current)
        return True

    def export_selected(self, path=None):
        if self._closed or self._confirming:
            return False
        selected = self.model.selected()
        if not selected:
            return False
        revision = self._revision
        snapshot = tuple((candidate.key, _fingerprint(candidate)) for candidate in selected)
        if isinstance(path, bool):  # QPushButton.clicked(bool), not a filename.
            path = None
        if path is None:
            path, _ = QFileDialog.getSaveFileName(self, "导出勾选媒体（默认脱敏）", "媒体发现.json",
                "JSON (*.json);;CSV (*.csv)")
        if not path or self._closed:
            return False
        if (revision != self._revision or tuple((candidate.key, _fingerprint(candidate))
                for candidate in self.model.selected()) != snapshot):
            self._message("发现结果或选择已变化，未写入导出文件。")
            return False
        rows = [candidate.to_dict(redact=True) for candidate in selected]
        if str(path).lower().endswith(".csv"):
            output = io.StringIO(newline="")
            writer = csv.writer(output)
            writer.writerow(("类型", "名称", "资源链接（已脱敏）", "来源页面（已脱敏）", "格式", "质量", "语言",
                             "大小（字节）", "状态", "说明", "发现依据"))
            for candidate, row in zip(selected, rows, strict=True):
                values = (_KIND_LABELS[row["kind"]], row["title"], row["url"], row["source_url"], row["mime"],
                          row["quality"], row["language"], row["size_bytes"], _status(candidate), row["note"],
                          "、".join(row["evidence"]))
                writer.writerow(["'" + str(value) if str(value).lstrip().startswith(("=", "+", "-", "@"))
                                 or str(value).startswith(("\t", "\r", "\n"))
                                 else "" if value is None else str(value) for value in values])
            raw = output.getvalue().encode("utf-8-sig")
        else:
            raw = (json.dumps({"schema": "cozone.media-capture-export.v1", "links_redacted": True,
                "scope": "observed_candidates_not_download_verification", "candidates": rows},
                ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        target = QSaveFile(str(path))
        if not target.open(QIODevice.WriteOnly):
            self._message("导出失败，请检查目标目录权限。")
            return False
        if target.write(raw) != len(raw) or not target.commit():
            target.cancelWriting()
            self._message("导出未完成，原文件未被部分内容替换。")
            return False
        self._message(f"已脱敏导出 {len(rows)} 项，导出地址不能作为原始下载链接。")
        return True

    def _shutdown(self, *_):
        if self._closed:
            return
        self._closed = True
        self._revision += 1
        self._browser_owner = None
        for signal, slot in self._connections:
            try:
                signal.disconnect(slot)
            except (RuntimeError, TypeError):
                pass
        self._connections.clear()
        self.controller.close()
        if self._browser is not None:
            self._browser.close_capture()

    def close_capture(self):
        self._shutdown()

    def reject(self):
        if not self._embedded:
            self.close_requested.emit()

    def done(self, _res=0):
        if not self._embedded:
            self.close_requested.emit()

    def _apply_embedded_studio_chrome(self):
        """Strip standalone dialog headers/mnemonics and align controls with Studio tokens."""
        from .studio.theme import studio_theme as _st

        if getattr(self, "_main_layout", None) is not None:
            self._main_layout.setContentsMargins(4, 2, 4, 2)
            self._main_layout.setSpacing(8)
        for w in (
            getattr(self, "_header_label", None),
            getattr(self, "_description_label", None),
            getattr(self, "_close_buttons", None),
        ):
            if w is not None:
                w.hide()
        self.url_edit.setFixedHeight(36)
        self.search_edit.setFixedHeight(32)
        self.analyze_button.setFixedHeight(36)
        self.analyze_button.setProperty("tier", "primary")
        self.analyze_button.setIcon(_st.icon("search", "accent_fg", 14))
        self.download_button.setProperty("tier", "primary")
        self.record_button.setProperty("tier", "danger")
        for lbl in (self.network_label, self.selection_label, self.status_label, self.empty_label):
            lbl.setProperty("role", "muted")
        for btn in (
            self.browser_toggle,
            self.cancel_button,
            self.open_browser_button,
            self.refresh_browser_button,
            self.select_available_button,
            self.select_all_button,
            self.remove_checked_button,
            self.clear_button,
            self.copy_button,
            self.export_button,
            self.probe_button,
            self.expand_button,
            self.platform_button,
        ):
            btn.setProperty("pill", True)
        for w in (
            self.analyze_button,
            self.download_button,
            self.record_button,
            self.network_label,
            self.selection_label,
            self.status_label,
            self.empty_label,
            self.browser_toggle,
            self.cancel_button,
            self.open_browser_button,
            self.refresh_browser_button,
            self.select_available_button,
            self.select_all_button,
            self.remove_checked_button,
            self.clear_button,
            self.copy_button,
            self.export_button,
            self.probe_button,
            self.expand_button,
            self.platform_button,
        ):
            w.style().unpolish(w)
            w.style().polish(w)

    def closeEvent(self, event):  # noqa: N802
        self._shutdown()
        super().closeEvent(event)

    def event(self, event):
        if event.type() == QEvent.DeferredDelete and hasattr(self, "_closed"):
            self._shutdown()
        return super().event(event)


class MediaCaptureDialog(QDialog):
    """Thin QDialog shell around MediaCapturePanel preserving all dialog contracts & signals."""

    download_requested = Signal(object)
    browser_download_requested = Signal(object)
    platform_requested = Signal(str)

    def __init__(self, parent=None, *, initial_url="", controller=None, browser_factory=None,
                 browser_supported=None, proxy=None, embedded_in_sniff=False):
        super().__init__(parent)
        self._panel_ready = False
        self.setObjectName("mediaCaptureDialog")
        self.setWindowTitle("网页里的视频")
        self.setAttribute(Qt.WA_DeleteOnClose, True)
        self.setMinimumSize(640, 500)
        self.resize(1080, 740)
        self.panel = MediaCapturePanel(
            self,
            initial_url=initial_url,
            controller=controller,
            browser_factory=browser_factory,
            browser_supported=browser_supported,
            proxy=proxy,
            embedded_in_sniff=embedded_in_sniff,
        )
        self.panel._dialog_host = self
        self._panel_ready = True
        self.panel.download_requested.connect(self.download_requested)
        self.panel.browser_download_requested.connect(self.browser_download_requested)
        self.panel.platform_requested.connect(self.platform_requested)
        self.panel.close_requested.connect(self.reject)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        lay.addWidget(self.panel, 1)

    def __getattr__(self, name):
        if name != "panel" and getattr(self, "_panel_ready", False):
            return getattr(self.panel, name)
        raise AttributeError(name)

    def _ask_download(self, count):
        return QMessageBox.question(self, "确认保存媒体", f"将勾选的 {count} 项资源交给下载队列？\n"
            "观察到媒体不代表下载已验证，实际结果以下载任务为准。",
            QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel) == QMessageBox.Yes

    def _ask_platform_parse(self):
        return QMessageBox.question(self, "用平台解析", "将勾选的腾讯视频链接交回主界面继续解析？\n"
            "原有输入会保留，不会自动开始下载。",
            QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel) == QMessageBox.Yes

    def close_capture(self):
        if getattr(self, "_panel_ready", False):
            self.panel.close_capture()

    def closeEvent(self, event):  # noqa: N802
        if getattr(self, "_panel_ready", False):
            self.panel._shutdown()
        super().closeEvent(event)

    def done(self, result):
        if getattr(self, "_panel_ready", False):
            self.panel._shutdown()
        super().done(result)

    def event(self, event):
        if event.type() == QEvent.DeferredDelete and getattr(self, "_panel_ready", False):
            self.panel._shutdown()
        return super().event(event)
