"""Explicit, staged source imports. Remote configuration is data, never code."""
from __future__ import annotations

import copy
from dataclasses import dataclass
import html
import json
from pathlib import Path
import time
from urllib.parse import urlsplit
import uuid

import shiboken6
from PySide6.QtCore import QEvent, Qt, Signal, Slot
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QPlainTextEdit, QPushButton, QScrollArea,
    QTableWidget, QTableWidgetItem, QTabWidget, QVBoxLayout, QWidget,
)

from .studio.theme import studio_theme
from .studio.widgets import _bind_theme_changed
from ..core import aggregation_sources as sources
from . import theme
from .qthreads import FnWorker, disconnect_all, release

MAX_IMPORT_BYTES = 512 * 1024
_STATUS = {"ready": "已配置", "needs_config": "需配置"}
_PROVIDER = {
    "commons_music": "公开音频", "archive_music": "公开音频", "archive_books": "公开书库",
    "gutenberg": "公开经典书库", "standard_ebooks": "公开书目", "zlibrary": "站点书目",
    "wikisource": "公开中文书库",
    "incompetech_music": "公开完整音乐", "openstax_books": "公开教材",
    "bilibili_music": "公开视频音轨", "netease_music": "公开免费音乐",
    "ccmixter_music": "公开混音音乐", "podcast_rss": "公开播客音频",
    "shuge": "公开古籍",
    "doab_books": "公开学术图书", "arxiv_books": "公开论文预印本",
    "json": "JSON 接口", "opds": "OPDS 书目", "qingmusic": "来源说明",
}
_FALLBACK_MUSIC_URLS = (
    "https://13413.kstore.vip/QingMusic/music.json",
    "https://musicapi.haitangw.net/music.json",
)


def _label(text: str, parent: QWidget | None = None) -> QLabel:
    label = QLabel(parent)
    label.setTextFormat(Qt.PlainText)
    label.setText(text)
    label.setWordWrap(True)
    return label


def _key(entry: dict) -> tuple[str, str]:
    return str(entry.get("kind", "")), str(entry.get("id", ""))


def _row_key(item) -> tuple[str, str] | None:
    value = item.data(Qt.UserRole) if item is not None else None
    return tuple(value) if isinstance(value, (tuple, list)) and len(value) == 2 else None


def _fingerprint(entries, kind: str) -> str:
    selected = [copy.deepcopy(entry) for entry in entries if entry.get("kind") == kind]
    for entry in selected:
        entry.pop("issue", None)  # Derived diagnostics are not an external user edit.
    selected.sort(key=_key)
    return json.dumps(selected, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _origin(value: object) -> str:
    """Display no query, fragment, credentials or local file path."""
    try:
        parsed = urlsplit(str(value or ""))
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return ""
        return f"{parsed.scheme}://{parsed.hostname}" + (f":{parsed.port}" if parsed.port else "")
    except (ValueError, TypeError):
        return ""


def _tooltip(value: object) -> str:
    return "<qt>" + html.escape(str(value or "")[:2000]).replace("\n", "<br>") + "</qt>"


class _PreviewLifetime:
    """A destruction callback must not capture or call the deleted dialog."""

    def __init__(self):
        self.closed = False
        self.worker = None
        self.retired = []

    def close(self):
        if self.closed:
            return
        self.closed = True
        worker, self.worker = self.worker, None
        if worker is not None:
            disconnect_all(worker.done, worker.finished)
            worker.cancel()
            self.retired.append(worker)
            release(worker)

    def active_count(self):
        active = 0
        for worker in [self.worker, *self.retired]:
            if worker is not None:
                try:
                    active += int(worker.isRunning())
                except RuntimeError:
                    pass
        return active


def _destroy_preview(lifetime):
    return lambda *_unused: lifetime.close()


@dataclass(frozen=True)
class _SourceCheck:
    provider_id: str
    query: str
    search_ok: bool = False
    search_count: int = 0
    detail_count: int = 0
    downloadable_count: int = 0
    authorization_count: int = 0
    protected_count: int = 0
    stage: str = "configuration"
    messages: tuple[str, ...] = ()
    latency_ms: int | None = None
    timed_out: bool = False

    @property
    def summary(self):
        return "\n".join(self.messages)


def _is_timeout_error(error: BaseException) -> bool:
    if isinstance(error, TimeoutError):
        return True
    low = str(error or "").lower()
    return "超时" in low or "timeout" in low or "timed out" in low


def format_latency_badge(check: _SourceCheck | None) -> tuple[str, str]:
    """Return ``(badge_text, tone)`` for a source probe result: 未实测 / XX ms / 超时."""
    if check is None:
        return "未实测", "muted"
    if check.timed_out:
        return "超时", "danger"
    if check.latency_ms is not None and check.latency_ms >= 0:
        ms = int(check.latency_ms)
        if not check.search_ok:
            return f"{ms} ms", "danger"
        return f"{ms} ms", ("ok" if ms <= 1500 else "warn")
    return "未实测", "muted"


def _probe_source(entry, query, *, fetch=None, proxy=None, cancel=None, timeout=25):
    """Use the actual provider protocol; never turn an HTTP status into a verdict."""
    provider_id = str(entry.get("id", ""))
    deadline = time.monotonic() + timeout

    def budget():
        if cancel is not None and cancel():
            raise ValueError("检查已取消")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError("检查已超时")
        return remaining

    try:
        candidate = sources.validate_source(copy.deepcopy(entry), kind=entry.get("kind"))
        if candidate["status"] != "ready" or candidate.get("deleted"):
            return _SourceCheck(provider_id, query, messages=("接口未连接，补全来源配置后重试。",))
        candidate["enabled"] = True
        registry = sources.SourceRegistry(candidate["kind"], sources=(candidate,), fetch=fetch)
        providers = registry.providers()
        if len(providers) != 1:
            diagnostics = getattr(registry, "diagnostics", lambda: ())()
            message = "; ".join(str(row.get("message", "")) for row in diagnostics)
            raise ValueError(message or "无法按此配置创建来源适配器")
        provider = providers[0]
        if provider.info.id != provider_id or provider.info.kind != candidate["kind"]:
            raise ValueError("来源适配器身份与配置不匹配")
    except Exception as error:
        return _SourceCheck(provider_id, query, messages=(f"配置未通过：{str(error)[:400]}",))
    probe_started = time.monotonic()
    try:
        page = provider.search(query, limit=3, cursor="", cancel=cancel, timeout=budget(), proxy=proxy)
        if page.provider_id != provider_id or not isinstance(page.items, tuple):
            raise ValueError("来源返回了不匹配的检索结果")
    except Exception as error:
        elapsed_ms = max(1, int(round((time.monotonic() - probe_started) * 1000.0)))
        timed_out = _is_timeout_error(error)
        return _SourceCheck(
            provider_id,
            query,
            stage="search",
            messages=(f"检索失败：{str(error)[:400]}",),
            latency_ms=elapsed_ms,
            timed_out=timed_out,
        )
    search_elapsed_ms = max(1, int(round((time.monotonic() - probe_started) * 1000.0)))
    warnings = tuple(f"来源提示：{str(value)[:240]}" for value in page.warnings[:4])
    if page.truncated:
        warnings += ("本次只检查有限结果，尚未遍历完整目录。",)
    if not page.items:
        if warnings:
            return _SourceCheck(provider_id, query, stage="limited",
                                messages=("来源返回限制或数据问题，检索可用性尚未确认。", *warnings),
                                latency_ms=search_elapsed_ms)
        return _SourceCheck(provider_id, query, search_ok=True, stage="empty",
                            messages=("检索方法已返回，此关键词没有结果。可更换关键词后再次检查。",),
                            latency_ms=search_elapsed_ms)
    details = downloads = authorization = protected = 0
    detail_timed_out = False
    messages = [f"检索成功：返回 {len(page.items)} 项，正在检查前 {min(3, len(page.items))} 项详情。", *warnings]
    for item in page.items[:3]:
        try:
            options = provider.detail(item, cancel=cancel, timeout=budget(), proxy=proxy)
            if not isinstance(options, tuple) or len(options) > 64:
                raise ValueError("来源详情格式无效")
            item_downloads = item_authorization = item_protected = 0
            for option in options:
                if option.provider_id != provider_id or option.item_id != item.item_id:
                    raise ValueError("详情文件与所选作品不匹配")
                item_downloads += int(option.downloadable)
                item_authorization += int(option.availability == "needs_auth")
                item_protected += int(option.availability == "protected" or option.drm)
            details += 1
            downloads += item_downloads
            authorization += item_authorization
            protected += item_protected
        except Exception as error:
            if _is_timeout_error(error):
                detail_timed_out = True
            messages.append(f"详情解析失败：{str(error)[:240]}")
    if cancel is not None and cancel():
        raise ValueError("检查已取消")
    total_elapsed_ms = max(1, int(round((time.monotonic() - probe_started) * 1000.0)))
    stage = "files" if downloads else "authorization" if authorization else "detail"
    if downloads:
        messages.append(f"已解析 {downloads} 个公开文件地址。实际文件与音质仍在下载时校验。")
    elif authorization:
        messages.append("详情要求账号授权，当前没有可直接保存的公开文件。")
    elif protected:
        messages.append("详情包含受保护条目，当前没有可直接保存的公开文件。")
    else:
        messages.append("检索可用，但未解析到可保存的文件；请检查详情与文件字段设置。")
    return _SourceCheck(provider_id, query, True, len(page.items), details, downloads,
                        authorization, protected, stage, tuple(messages),
                        latency_ms=total_elapsed_ms, timed_out=(detail_timed_out and details == 0))


class _SourceForm(QDialog):
    """Human-readable fields produce the same validated declaration as an import."""

    _ITEM_FIELDS = (("item_id", "作品标识字段", "id"), ("title", "标题字段", "title"),
                    ("creators", "作者／歌手字段", "creators"))
    _OPTION_FIELDS = (("option_id", "文件标识字段", "id"), ("url", "文件地址字段", "url"),
                      ("format", "文件格式字段", "format"), ("mime", "MIME 字段", "mime"),
                      ("availability", "访问状态字段", "availability"))

    def __init__(self, parent, *, kind, source=None):
        super().__init__(parent)
        self.setObjectName("ogStudioModal")
        self.setProperty("studioDialogKind", "aggregationSourceForm")
        title_txt = "接入来源" if source and source.get("provider") == "qingmusic" else "来源设置"
        self.setWindowTitle(title_txt)
        self.kind, self._original = kind, copy.deepcopy(source or {})
        self._candidate = None
        self.check_requested = False
        self.setMinimumSize(620, 460)
        self.resize(760, 680)
        outer = QVBoxLayout(self)
        from .studio.widgets import polish_studio_dialog
        polish_studio_dialog(
            self,
            outer,
            title_txt,
            "填写公开 JSON 检索接口或 OPDS 目录地址，免手写复杂配置文件",
        )
        self.intro_label = _label("填写来源的公开接口或目录地址，响应字段用表单选择，不需要手写 JSON。", self)
        if self._original.get("provider") == "qingmusic":
            self.intro_label.setText("青听线路需要配套检索和下载接口。"
                                     "也可启用推荐来源。")
        outer.addWidget(self.intro_label)
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        body = QWidget(scroll)
        form = QFormLayout(body)
        self._lines = []

        def line(name, value="", maximum=4096):
            edit = QLineEdit(str(value), body)
            edit.setObjectName(name)
            edit.setMaxLength(maximum)
            edit.installEventFilter(self)
            self._lines.append(edit)
            return edit

        self.name_edit = line("sourceFormName", self._original.get("name", ""), 128)
        form.addRow("来源名称", self.name_edit)
        default_id = f"custom_{kind}_" + uuid.uuid4().hex[:10]
        self.id_edit = line("sourceFormId", self._original.get("id", default_id), 64)
        self.type_combo = QComboBox(body)
        self.type_combo.setObjectName("sourceFormType")
        original_provider = self._original.get("provider", "")
        custom = original_provider in ("", "json", "opds", "qingmusic")
        if custom:
            self.type_combo.addItem("公开 JSON 检索接口", "json")
            if kind == "ebooks":
                self.type_combo.addItem("OPDS 电子书目录", "opds")
            wanted = "opds" if original_provider == "opds" or not source and kind == "ebooks" else "json"
            self.type_combo.setCurrentIndex(max(0, self.type_combo.findData(wanted)))
        else:
            self.type_combo.addItem(self._original.get("name", "内置来源"), original_provider)
            self.type_combo.setEnabled(False)
            self.name_edit.setReadOnly(True)
            self.id_edit.setReadOnly(True)
        form.addRow("接入方式", self.type_combo)
        form.addRow("来源标识", self.id_edit)
        self.id_edit.setToolTip("小写字母开头，改名保留旧记录")
        self.enabled_check = QCheckBox("保存并应用后启用此来源", body)
        self.enabled_check.setChecked(bool(self._original.get("enabled", True)) or original_provider == "qingmusic")
        form.addRow(self.enabled_check)
        config = self._original.get("config", {}) if original_provider != "qingmusic" else {}
        self.contact_edit = line("sourceContact", config.get("contact", ""), 512)
        self.contact_label = _label("联系邮箱／网页", body)
        form.addRow(self.contact_label, self.contact_edit)
        self.feed_url_edit = line("sourceFeedUrl", config.get("feed_url", ""))
        self.feed_label = _label("目录地址", body)
        form.addRow(self.feed_label, self.feed_url_edit)
        self.search_url_edit = line("sourceSearchUrl", config.get("search_url", ""))
        self.search_label = _label("检索接口", body)
        form.addRow(self.search_label, self.search_url_edit)
        self.detail_url_edit = line("sourceDetailUrl", config.get("detail_url", ""))
        self.detail_url_edit.setToolTip("可留空，独立详情接口支持 {id}。")
        self.detail_label = _label("详情接口", body)
        form.addRow(self.detail_label, self.detail_url_edit)
        self.public_check = QCheckBox("此接口／目录提供公开完整文件", body)
        self.public_check.setObjectName("sourcePublicAcquisition")
        self.public_check.setChecked(config.get("public_acquisition") is True)
        self.public_check.setToolTip("仅补充未标注的访问状态，不覆盖已有权限。")
        form.addRow(self.public_check)
        self.mapping_button = QPushButton("显示响应字段设置（高级）", body)
        self.mapping_button.setCheckable(True)
        form.addRow(self.mapping_button)
        self.mapping_widget = QWidget(body)
        mappings = QFormLayout(self.mapping_widget)
        mappings.setContentsMargins(0, 0, 0, 0)
        self.items_path_edit = line("sourceItemsPath", config.get("items_path", "items"), 256)
        self.options_path_edit = line("sourceOptionsPath", config.get("options_path", "options"), 256)
        mappings.addRow("作品列表位置", self.items_path_edit)
        mappings.addRow("每项的文件列表位置", self.options_path_edit)
        self._item_edits, self._option_edits = {}, {}
        for key, title, default in self._ITEM_FIELDS:
            edit = line("sourceItem_" + key, config.get("item_fields", {}).get(key, default), 256)
            self._item_edits[key] = edit
            mappings.addRow(title, edit)
        for key, title, default in self._OPTION_FIELDS:
            edit = line("sourceFile_" + key, config.get("option_fields", {}).get(key, default), 256)
            self._option_edits[key] = edit
            mappings.addRow(title, edit)
        quality_field = config.get("quality_fields", {}).get("lossless", "quality.lossless")
        self.lossless_edit = line("sourceLosslessField", quality_field, 256)
        mappings.addRow("无损标记字段（音乐）", self.lossless_edit)
        form.addRow(self.mapping_widget)
        self.mapping_widget.hide()
        self.mapping_button.toggled.connect(self.mapping_widget.setVisible)
        self.item_id_edit = self._item_edits["item_id"]
        self.title_edit = self._item_edits["title"]
        self.creators_edit = self._item_edits["creators"]
        self.option_id_edit = self._option_edits["option_id"]
        self.file_url_edit = self._option_edits["url"]
        self.format_edit = self._option_edits["format"]
        self.mime_edit = self._option_edits["mime"]
        self.availability_edit = self._option_edits["availability"]
        scroll.setWidget(body)
        outer.addWidget(scroll, 1)
        self.error_label = _label("", self)
        self.error_label.setObjectName("sourceFormError")
        outer.addWidget(self.error_label)
        buttons = QDialogButtonBox(self)
        self.apply_button = buttons.addButton("加入待保存列表", QDialogButtonBox.ActionRole)
        self.check_apply_button = buttons.addButton("加入并检查", QDialogButtonBox.ActionRole)
        self.cancel_button = buttons.addButton("取消", QDialogButtonBox.RejectRole)
        self.apply_button.setObjectName("sourceFormApply")
        self.check_apply_button.setObjectName("sourceFormApplyAndCheck")
        self.cancel_button.setObjectName("sourceFormCancel")
        self.apply_button.clicked.connect(lambda: self._apply(False))
        self.check_apply_button.clicked.connect(lambda: self._apply(True))
        self.cancel_button.clicked.connect(self.reject)
        for button in (self.apply_button, self.check_apply_button, self.cancel_button):
            button.setAutoDefault(False)
        from .studio.widgets import style_dialog_buttons
        style_dialog_buttons(primary=(self.check_apply_button,), pill=(self.apply_button,), ghost=(self.cancel_button,))
        theme.set_tier(self.check_apply_button, "primary")
        outer.addWidget(buttons)
        for label in self.findChildren(QLabel):
            label.setTextFormat(Qt.PlainText)
        self.type_combo.currentIndexChanged.connect(self._change_type)
        self._change_type()

    @property
    def form_candidate(self):
        return copy.deepcopy(self._candidate)

    candidate = form_candidate

    def _change_type(self):
        provider = self.type_combo.currentData()
        for widget in (self.search_label, self.search_url_edit, self.detail_label, self.detail_url_edit,
                       self.mapping_button):
            widget.setVisible(provider == "json")
        self.mapping_widget.setVisible(provider == "json" and self.mapping_button.isChecked())
        for widget in (self.feed_label, self.feed_url_edit):
            widget.setVisible(provider == "opds")
        for widget in (self.contact_label, self.contact_edit):
            widget.setVisible(provider in ("opds", "gutenberg"))
        self.public_check.setVisible(provider in ("json", "opds"))

    def _build_candidate(self):
        provider = self.type_combo.currentData()
        candidate = copy.deepcopy(self._original)
        candidate.pop("issue", None)
        candidate.update(id=self.id_edit.text().strip(), name=self.name_edit.text().strip(), kind=self.kind,
                         provider=provider, enabled=self.enabled_check.isChecked(), deleted=False)
        if provider == "json":
            existing = self._original.get("config", {}) if self._original.get("provider") == "json" else {}
            config = copy.deepcopy(existing)
            config.update(search_url=self.search_url_edit.text().strip(),
                          detail_url=self.detail_url_edit.text().strip(),
                          items_path=self.items_path_edit.text().strip(),
                          options_path=self.options_path_edit.text().strip())
            for group, edits in (("item_fields", self._item_edits), ("option_fields", self._option_edits)):
                values = copy.deepcopy(existing.get(group, {}))
                values.update({key: edit.text().strip() for key, edit in edits.items() if edit.text().strip()})
                for key, edit in edits.items():
                    if not edit.text().strip():
                        values.pop(key, None)
                config[group] = values
            quality = copy.deepcopy(existing.get("quality_fields", {}))
            if self.lossless_edit.text().strip():
                quality["lossless"] = self.lossless_edit.text().strip()
            else:
                quality.pop("lossless", None)
            config["quality_fields"] = quality
            if self.public_check.isChecked() or "public_acquisition" in existing:
                config["public_acquisition"] = self.public_check.isChecked()
            candidate["config"] = config
            candidate["homepage"] = _origin(config["search_url"])
        elif provider == "opds":
            previous = self._original.get("config", {}) if self._original.get("provider") == "opds" else {}
            candidate["config"] = dict(feed_url=self.feed_url_edit.text().strip(),
                                       contact=self.contact_edit.text().strip(),
                                       search_template=previous.get("search_template", ""),
                                       public_acquisition=self.public_check.isChecked())
            candidate["homepage"] = _origin(candidate["config"]["feed_url"])
        elif provider == "gutenberg":
            candidate["config"] = {"contact": self.contact_edit.text().strip()}
        canonical = sources.validate_source(candidate, kind=self.kind)
        if canonical["status"] != "ready":
            raise ValueError("填写此来源的接口或联系地址。")
        construction = copy.deepcopy(canonical)
        construction["enabled"] = True
        registry = sources.SourceRegistry(self.kind, sources=(construction,))
        if len(registry.providers()) != 1:
            diagnostics = getattr(registry, "diagnostics", lambda: ())()
            raise ValueError("；".join(str(row.get("message", "")) for row in diagnostics) or "此配置不能创建来源")
        return canonical

    def _apply(self, check):
        try:
            self._candidate = self._build_candidate()
        except Exception as error:
            self.error_label.setText(f"未加入列表：{str(error)[:500]}")
            return
        self.check_requested = check
        super().accept()

    def accept(self):
        self._apply(False)

    def eventFilter(self, watched, event):  # noqa: N802
        if (watched in self._lines and event.type() in (QEvent.ShortcutOverride, QEvent.KeyPress)
                and event.key() in (Qt.Key_Return, Qt.Key_Enter)):
            event.accept()
            if event.type() == QEvent.KeyPress:
                self.focusNextChild()
            return True
        return super().eventFilter(watched, event)


class AggregationSourcesDialog(QDialog):
    """Preview -> local draft -> one explicit save, with one owned worker at most."""

    preview_ready = Signal(object)
    check_finished = Signal(object)
    sources_saved = Signal(object)
    connect_source_requested = Signal(str)
    zlib_login_requested = Signal()

    def __init__(self, parent=None, *, kind: str, store, proxy=None, fetch=None, connection_presets=(),
                 restrict_music_to_qing=False):
        if kind not in ("music", "ebooks"):
            raise ValueError("来源类型无效")
        super().__init__(parent)
        self.setObjectName("aggregationSourcesDialog")
        self.setWindowTitle("音乐来源" if kind == "music" else "电子书来源")
        self.setMinimumSize(720, 520)
        self.kind, self.store, self.proxy, self.fetch = kind, store, proxy, fetch
        self._restrict_music_to_qing = bool(restrict_music_to_qing and kind == "music")
        self.connection_presets = tuple(connection_presets)
        self._life = _PreviewLifetime()
        self._generation = 0
        self._worker_generation = -1
        self._active_kind = ""
        self._active_url = ""
        self._preview_kind = ""
        self._preview_input_url = ""
        self._saved = False
        self._editing = False
        self._config_dialog = None
        self._saved_sources = ()
        self._pending_preview = None
        self._dirty = False
        self._checks = {}
        self._check_targets = {}
        self._active_check_key = None
        self._active_probe_query = ""
        self._populating = False
        self._load_error = ""
        self._initial = ()
        self._draft = []
        self.destroyed.connect(_destroy_preview(self._life))
        if parent is not None:
            parent.destroyed.connect(_destroy_preview(self._life))
        self._build_ui()
        try:
            initial = tuple(copy.deepcopy(store.load()))
            if self._restrict_music_to_qing:
                initial = tuple(row for row in initial if row.get("provider") == "qingmusic")
            self._initial = initial
            self._draft = list(copy.deepcopy(self._initial))
        except Exception as error:  # a corrupt source file must never be replaced by defaults
            self._load_error = f"原配置无法读取，保存已禁用。请修复后重新打开。\n{str(error)[:400]}"
            self.load_error_label.setText(self._load_error)
            self.load_error_label.show()
            self.repair_button.show()
        self._baseline = _fingerprint(self._initial, self.kind)
        self._populate_sources()
        self._update_controls()
        self._unbind_theme = _bind_theme_changed(self, "_refresh_latency_badges")
        available = self.screen().availableGeometry() if self.screen() is not None else None
        width = min(1000, max(720, available.width() - 48)) if available else 1000
        height = min(740, max(520, available.height() - 64)) if available else 720
        self.resize(width, height)

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)
        from .studio.theme import apply_windows_titlebar
        from .studio.widgets import StudioDialogHeader

        hdr_title = "管理音乐来源" if self.kind == "music" else "管理电子书来源"
        self._studio_header = StudioDialogHeader(
            hdr_title,
            "",
            self,
        )
        layout.addWidget(self._studio_header)
        apply_windows_titlebar(self)
        title = _label(hdr_title, self)
        title.hide()
        self.load_error_label = _label("", self)
        self.load_error_label.setObjectName("sourceLoadError")
        self.load_error_label.hide()
        layout.addWidget(self.load_error_label)
        self.repair_button = QPushButton("备份并修复来源配置", self)
        self.repair_button.setObjectName("sourceRepairStore")
        self.repair_button.setToolTip("保留损坏文件，从备份恢复或重建内置来源。")
        self.repair_button.clicked.connect(self._repair_store)
        self.repair_button.hide()
        layout.addWidget(self.repair_button)

        quick = QHBoxLayout()
        self.recommended_button = QPushButton("启用推荐来源", self)
        self.recommended_button.setObjectName("sourceEnableRecommended")
        theme.set_tier(self.recommended_button, "primary")
        self.recommended_button.clicked.connect(self.enable_recommended)
        self.check_recommended_button = QPushButton("检查推荐来源", self)
        self.check_recommended_button.setObjectName("sourceCheckRecommended")
        self.check_recommended_button.clicked.connect(self.check_recommended)
        self.add_button = QPushButton("添加自定义来源…", self)
        self.add_button.setObjectName("sourceAddForm")
        self.add_button.clicked.connect(self.add_source)
        quick.addWidget(self.recommended_button)
        quick.addWidget(self.check_recommended_button)
        quick.addWidget(self.add_button)
        self.connect_button = QPushButton("账号来源…", self)
        self.connect_button.setObjectName("sourceConnectAccount")
        self.connect_button.setToolTip("公开来源默认无需登录，账号在主窗口管理。")
        self.connect_button.clicked.connect(self.request_connection)
        self.connect_button.setVisible(bool(self.connection_presets))
        quick.addWidget(self.connect_button)
        self.zlib_login_button = QPushButton("Z-Library 登录…", self)
        self.zlib_login_button.setObjectName("sourceZlibLogin")
        self.zlib_login_button.setToolTip("登录本人账号后可下载已授权书籍。")
        self.zlib_login_button.clicked.connect(lambda: self.zlib_login_requested.emit())
        self.zlib_login_button.setVisible(self.kind == "ebooks")
        quick.addWidget(self.zlib_login_button)
        quick.addStretch(1)
        layout.addLayout(quick)

        self.tabs = QTabWidget(self)
        self.tabs.setObjectName("sourceManagementTabs")
        import_controls = QWidget(self.tabs)
        import_layout = QVBoxLayout(import_controls)
        import_layout.setContentsMargins(0, 0, 0, 0)
        address = QHBoxLayout()
        self.url_edit = QLineEdit(self)
        self.url_edit.setObjectName("sourceImportUrl")
        self.url_edit.setAccessibleName("来源配置地址")
        self.url_edit.addAction(studio_theme.icon("link", "muted", 14), QLineEdit.LeadingPosition)
        self.url_edit.setMaxLength(4096)
        self.url_edit.textChanged.connect(self._url_changed)
        self.url_edit.returnPressed.connect(self.load_url)
        self.url_edit.installEventFilter(self)
        address.addWidget(self.url_edit, 1)
        self.fetch_button = QPushButton("读取预览", self)
        self.fetch_button.setObjectName("sourceFetchPreview")
        self.fetch_button.clicked.connect(self.load_url)
        address.addWidget(self.fetch_button)
        self.stop_button = QPushButton("停止", self)
        self.stop_button.setObjectName("sourceStopPreview")
        self.stop_button.clicked.connect(self.cancel_preview)
        address.addWidget(self.stop_button)
        import_layout.addLayout(address)
        imports = QHBoxLayout()
        self.file_button = QPushButton("选择配置文件…", self)
        self.file_button.setObjectName("sourceImportFile")
        self.file_button.clicked.connect(lambda: self.load_file())
        imports.addWidget(self.file_button)
        self.primary_button = QPushButton("青听主地址（来源说明）", self)
        self.backup_button = QPushButton("备用地址（来源说明）", self)
        urls = tuple(getattr(sources, "MUSIC_SOURCE_URLS", _FALLBACK_MUSIC_URLS))
        self.primary_button.clicked.connect(lambda: self._fill_metadata_url(urls[0]))
        self.backup_button.clicked.connect(lambda: self._fill_metadata_url(urls[1]))
        self.primary_button.setVisible(self.kind == "music")
        self.backup_button.setVisible(self.kind == "music")
        imports.addWidget(self.primary_button)
        imports.addWidget(self.backup_button)
        imports.addStretch(1)
        import_layout.addLayout(imports)

        current = QWidget(self.tabs)
        self._source_panel = current
        current_layout = QVBoxLayout(current)
        current_layout.setContentsMargins(0, 0, 0, 0)
        current_layout.setSpacing(6)
        self.source_count_label = _label("来源列表", current)
        current_layout.addWidget(self.source_count_label)
        self.source_table = self._table(current, columns=6)
        self.source_table.setObjectName("aggregationSourceTable")
        self.source_table.setHorizontalHeaderLabels(("启用", "来源", "方式", "状态", "来源站点", "延迟"))
        self.source_table.itemChanged.connect(self._enabled_changed)
        self.source_table.itemSelectionChanged.connect(self._selection_changed)
        current_layout.addWidget(self.source_table, 1)
        edit = QHBoxLayout()
        self.delete_button = QPushButton("删除所选", current)
        self.restore_button = QPushButton("恢复所选", current)
        self.configure_button = QPushButton("配置所选…", current)
        self.check_button = QPushButton("检查检索与解析", current)
        self.check_button.setObjectName("sourceCheckSelected")
        self.delete_button.clicked.connect(self._delete_selected)
        self.restore_button.clicked.connect(self._restore_selected)
        self.configure_button.clicked.connect(self.configure_selected)
        self.check_button.clicked.connect(self.check_selected)
        edit.addWidget(self.configure_button)
        edit.addWidget(self.check_button)
        edit.addWidget(self.delete_button)
        edit.addWidget(self.restore_button)
        edit.addStretch(1)
        current_layout.addLayout(edit)
        self.selection_help_label = _label("选择来源可查看用法，并检查实际检索和文件解析。", current)
        self.selection_help_label.setObjectName("sourceSelectionHelp")
        self.selection_help_label.setMaximumHeight(self.selection_help_label.fontMetrics().lineSpacing() * 4 + 8)
        current_layout.addWidget(self.selection_help_label)
        probe = QHBoxLayout()
        probe.addWidget(_label("检查关键词", current))
        self.probe_query_edit = QLineEdit("piano" if self.kind == "music" else "Pride and Prejudice", current)
        self.probe_query_edit.setObjectName("sourceProbeQuery")
        self.probe_query_edit.setMaxLength(512)
        self.probe_query_edit.installEventFilter(self)
        self.probe_query_edit.textChanged.connect(self._probe_query_changed)
        probe.addWidget(self.probe_query_edit, 1)
        current_layout.addLayout(probe)
        preview = QWidget(self.tabs)
        self._preview_panel = preview
        preview_layout = QVBoxLayout(preview)
        preview_layout.setContentsMargins(0, 0, 0, 0)
        preview_layout.setSpacing(6)
        preview_layout.addWidget(import_controls)
        self.preview_label = _label("导入预览 · 尚未读取", preview)
        preview_layout.addWidget(self.preview_label)
        self.preview_table = self._table(preview)
        self.preview_table.setObjectName("aggregationSourcePreview")
        self.preview_table.setHorizontalHeaderLabels(("启用", "来源", "方式", "状态", "来源站点"))
        self.preview_table.setSelectionMode(QAbstractItemView.NoSelection)
        preview_layout.addWidget(self.preview_table, 1)
        self.warning_text = QPlainTextEdit(preview)
        self.warning_text.setObjectName("sourcePreviewWarnings")
        self.warning_text.setAccessibleName("来源预览说明")
        self.warning_text.setReadOnly(True)
        warning_height = max(42, self.warning_text.fontMetrics().lineSpacing() * 2 + 10)
        self.warning_text.setMinimumHeight(warning_height)
        self.warning_text.setMaximumHeight(max(68, warning_height))
        self.warning_text.hide()
        preview_layout.addWidget(self.warning_text)
        self.apply_preview_button = QPushButton("加入待保存列表", preview)
        self.apply_preview_button.setObjectName("sourceApplyPreview")
        self.apply_preview_button.clicked.connect(self.apply_preview)
        preview_layout.addWidget(self.apply_preview_button, 0, Qt.AlignRight)
        self.tabs.addTab(current, "来源管理")
        self.tabs.addTab(preview, "导入 JSON／OPDS")
        layout.addWidget(self.tabs, 1)
        self.status_label = _label("尚未修改。读取与预览不会保存配置。", self)
        self.status_label.setObjectName("sourceImportStatus")
        layout.addWidget(self.status_label)
        footer = QDialogButtonBox(self)
        self.save_button = footer.addButton("保存并应用", QDialogButtonBox.AcceptRole)
        self.cancel_button = footer.addButton("取消", QDialogButtonBox.RejectRole)
        self.save_button.setObjectName("sourceConfirmSave")
        self.cancel_button.setObjectName("sourceCancel")
        theme.set_tier(self.save_button, "primary")
        self.save_button.setDefault(True)
        self.save_button.clicked.connect(self.accept)
        self.cancel_button.clicked.connect(self.reject)
        layout.addWidget(footer)

    @staticmethod
    def _table(parent, columns: int = 5):
        table = QTableWidget(0, columns, parent)
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.setWordWrap(False)
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        table.setAlternatingRowColors(True)
        table.verticalHeader().hide()
        table.verticalHeader().setDefaultSectionSize(max(30, table.fontMetrics().height() + 12))
        header = table.horizontalHeader()
        fixed_cols = (0, 2, 3, 5) if columns >= 6 else (0, 2, 3)
        for column in fixed_cols:
            header.setSectionResizeMode(column, QHeaderView.Fixed)
        header.setSectionResizeMode(1, QHeaderView.Stretch)
        header.setSectionResizeMode(4, QHeaderView.Stretch)
        table.setMinimumHeight(header.sizeHint().height() + table.verticalHeader().defaultSectionSize()
                               + table.frameWidth() * 2 + 4)
        return table

    @property
    def _closed(self):
        return self._life.closed

    @property
    def _worker(self):
        return self._life.worker

    @_worker.setter
    def _worker(self, value):
        self._life.worker = value

    @property
    def physical_active_count(self) -> int:
        return self._life.active_count()

    @property
    def has_unsaved_changes(self) -> bool:
        return self._dirty

    @property
    def pending_preview(self):
        return self._pending_preview

    @property
    def saved_sources(self):
        return tuple(copy.deepcopy(self._saved_sources))

    def _rows(self):
        recommended = {entry["id"] for entry in sources.builtin_sources(self.kind)
                       if entry.get("enabled") and entry.get("status") == "ready"}
        rows = [entry for entry in self._draft if entry.get("kind") == self.kind]
        return sorted(rows, key=lambda entry: (bool(entry.get("deleted")),
                                               entry.get("id") not in recommended,
                                               entry.get("status") != "ready"))

    def _apply_latency_cell(self, item: QTableWidgetItem, key: tuple[str, str]) -> None:
        checked = self._checks.get(key)
        badge_text, tone = format_latency_badge(checked)
        item.setText(badge_text)
        item.setTextAlignment(Qt.AlignCenter)
        item.setData(Qt.UserRole, key)
        if tone == "ok":
            item.setForeground(QBrush(QColor(studio_theme.token("ok"))))
            item.setBackground(QBrush(QColor(studio_theme.token("ok_bg"))))
            item.setToolTip("最近实测响应正常")
        elif tone == "warn":
            item.setForeground(QBrush(QColor(studio_theme.token("warn"))))
            item.setBackground(QBrush(QColor(studio_theme.token("warn_bg"))))
            item.setToolTip("最近实测响应偏慢")
        elif tone == "danger":
            item.setForeground(QBrush(QColor(studio_theme.token("err"))))
            item.setBackground(QBrush(QColor(studio_theme.token("err_bg"))))
            item.setToolTip("最近实测超时或失败")
        else:
            item.setForeground(QBrush(QColor(studio_theme.token("muted"))))
            item.setBackground(QBrush())
            item.setToolTip("点击检查可实测延迟")

    def _refresh_latency_badges(self) -> None:
        if self._closed or not shiboken6.isValid(self) or not hasattr(self, "source_table"):
            return
        if self.source_table.columnCount() < 6:
            return
        self._populating = True
        try:
            for row in range(self.source_table.rowCount()):
                key = _row_key(self.source_table.item(row, 0))
                if key is None:
                    continue
                item = self.source_table.item(row, 5)
                if item is None:
                    item = QTableWidgetItem()
                    self.source_table.setItem(row, 5, item)
                self._apply_latency_cell(item, key)
            metrics = self.source_table.fontMetrics()
            width = metrics.horizontalAdvance(self.source_table.horizontalHeaderItem(5).text())
            width = max(
                [width, metrics.horizontalAdvance("未实测"), metrics.horizontalAdvance("9999 ms")]
                + [
                    metrics.horizontalAdvance(self.source_table.item(r, 5).text())
                    for r in range(self.source_table.rowCount())
                    if self.source_table.item(r, 5) is not None
                ]
            )
            self.source_table.setColumnWidth(5, width + 24)
        finally:
            self._populating = False

    def latency_badge_for(self, source_id: str) -> str:
        """Return the current latency probe badge text (`未实测` / `XX ms` / `超时`) for *source_id*."""
        badge_text, _tone = format_latency_badge(self._checks.get((self.kind, str(source_id or ""))))
        return badge_text

    def _populate(self, table, entries, *, editable=False):
        table.setRowCount(0)
        has_latency = table.columnCount() >= 6
        for row, entry in enumerate(entries):
            table.insertRow(row)
            entry_key = _key(entry)
            active = bool(entry.get("enabled")) and not entry.get("deleted") and entry.get("status") == "ready"
            toggle = QTableWidgetItem()
            toggle.setData(Qt.UserRole, entry_key)
            toggle.setFlags(Qt.ItemIsSelectable | Qt.ItemIsEnabled)
            if editable and not entry.get("deleted") and entry.get("status") == "ready":
                toggle.setFlags(toggle.flags() | Qt.ItemIsUserCheckable)
            toggle.setCheckState(Qt.Checked if active else Qt.Unchecked)
            table.setItem(row, 0, toggle)
            state = "已删除" if entry.get("deleted") else _STATUS.get(entry.get("status"), "需配置")
            if not entry.get("deleted") and entry.get("status") == "needs_config":
                state = ("需联系地址" if entry.get("provider") == "gutenberg"
                         else "仅来源说明" if entry.get("provider") == "qingmusic" else "需修正配置")
            config = entry.get("config", {})
            actual_endpoint = (config.get("search_url") if entry.get("provider") == "json"
                               else config.get("feed_url") if entry.get("provider") == "opds" else "")
            values = (str(entry.get("name", entry.get("id", ""))),
                      _PROVIDER.get(entry.get("provider"), "来源"), state,
                      _origin(actual_endpoint or entry.get("homepage") or entry.get("source_url")))
            for column, value in enumerate(values, 1):
                item = QTableWidgetItem(value)
                item.setData(Qt.UserRole, entry_key)
                description = str(entry.get("issue") or entry.get("description", ""))
                provenance = _origin(entry.get("source_url"))
                if provenance:
                    description += f"\n配置来自：{provenance}"
                item.setToolTip(_tooltip(value + ("\n" + description if description else "")))
                table.setItem(row, column, item)
            if has_latency:
                lat_item = QTableWidgetItem()
                self._apply_latency_cell(lat_item, entry_key)
                table.setItem(row, 5, lat_item)
        metrics = table.fontMetrics()
        fixed_cols = (0, 2, 3, 5) if has_latency else (0, 2, 3)
        for column in fixed_cols:
            width = metrics.horizontalAdvance(table.horizontalHeaderItem(column).text())
            if column == 5:
                width = max(width, metrics.horizontalAdvance("未实测"), metrics.horizontalAdvance("9999 ms"))
            width = max([width] + [metrics.horizontalAdvance(table.item(row, column).text())
                                   for row in range(table.rowCount())
                                   if table.item(row, column) is not None])
            table.setColumnWidth(column, width + (24 if column == 5 else 32))
        header = table.horizontalHeader()
        header_height = max(header.sizeHint().height(), header.height() if table.isVisible() else 0)
        table.setMinimumHeight(header_height + table.verticalHeader().defaultSectionSize()
                               + table.frameWidth() * 2 + 4)

    def _populate_sources(self):
        self._populating = True
        try:
            self._populate(self.source_table, self._rows(), editable=True)
        finally:
            self._populating = False
        self._update_count()

    def _update_count(self):
        rows = self._rows()
        ready = sum(not row.get("deleted") and row.get("status") == "ready" for row in rows)
        enabled = sum(row.get("enabled") is True and not row.get("deleted")
                      and row.get("status") == "ready" for row in rows)
        state = "待保存列表" if self._dirty else "当前来源"
        self.source_count_label.setText(f"{state} · 已启用 {enabled} / 已配置 {ready} · 共 {len(rows)} 项")

    def _repair_store(self):
        if self._worker is not None or self._editing or self._closed:
            return
        try:
            self.store.repair()
        except Exception as error:  # noqa: BLE001 - repair is an explicit user action
            self.load_error_label.setText(f"修复失败：{str(error)[:300]}")
            return
        self._load_error = ""
        self.load_error_label.hide()
        self.repair_button.hide()
        try:
            initial = tuple(copy.deepcopy(self.store.load()))
            if self._restrict_music_to_qing:
                initial = tuple(row for row in initial if row.get("provider") == "qingmusic")
            self._initial = initial
            self._draft = list(copy.deepcopy(initial))
        except Exception as error:  # noqa: BLE001
            self._load_error = f"原配置无法读取，保存已禁用。请修复后重新打开。\n{str(error)[:400]}"
            self.load_error_label.setText(self._load_error)
            self.load_error_label.show()
            self.repair_button.show()
        self._baseline = _fingerprint(self._initial, self.kind)
        self._populate_sources()
        self._update_controls()

    def _update_controls(self):
        if self._closed:
            return
        busy = self._worker is not None or self._editing
        editable = not busy and not self._load_error
        self.fetch_button.setEnabled(not busy and bool(self.url_edit.text().strip()))
        self.file_button.setEnabled(not busy)
        self.primary_button.setEnabled(not busy)
        self.backup_button.setEnabled(not busy)
        self.url_edit.setEnabled(not busy)
        self.stop_button.setEnabled(self._worker is not None)
        self.source_table.setEnabled(editable)
        selected = self.source_table.selectionModel().hasSelection()
        self.delete_button.setEnabled(editable and selected)
        self.restore_button.setEnabled(editable and selected)
        selected_keys = self._selected_keys()
        configurable = [entry for entry in self._rows() if _key(entry) in selected_keys]
        one = len(configurable) == 1 and not configurable[0].get("deleted")
        self.configure_button.setEnabled(editable and one)
        is_metadata = one and configurable[0].get("provider") == "qingmusic"
        self.configure_button.setText("接入实际接口…" if is_metadata else "设置所选…")
        self.check_button.setEnabled(editable and one and configurable[0].get("status") == "ready"
                                     and bool(self.probe_query_edit.text().strip()))
        self.probe_query_edit.setEnabled(not busy)
        for button in (self.add_button, self.recommended_button, self.check_recommended_button, self.connect_button):
            button.setEnabled(editable)
        if one:
            entry = configurable[0]
            checked = self._checks.get(_key(entry))
            if checked is not None:
                badge_text, _tone = format_latency_badge(checked)
                full = f"上次检查“{checked.query}”（延迟：{badge_text}）：\n{checked.summary}"
                self.selection_help_label.setText(full[:480] + ("…（悬停查看完整结果）" if len(full) > 480 else ""))
                self.selection_help_label.setToolTip(_tooltip(full))
            elif is_metadata:
                self.selection_help_label.setToolTip("")
                self.selection_help_label.setText("青听线路尚未接入检索和下载接口。"
                                                  "可接入接口或启用推荐来源。")
            elif entry.get("issue"):
                self.selection_help_label.setToolTip(_tooltip(entry["issue"]))
                self.selection_help_label.setText(str(entry["issue"])[:700])
            else:
                self.selection_help_label.setToolTip(_tooltip(entry.get("description", "")))
                self.selection_help_label.setText(str(entry.get("description", ""))[:700]
                                                  or "点击“检查检索与解析”可验证实际来源协议。")
        else:
            self.selection_help_label.setToolTip("")
            self.selection_help_label.setText("公开来源默认无需登录。")
        self.apply_preview_button.setEnabled(editable and self._pending_preview is not None)
        self.save_button.setEnabled(editable and self._dirty)
        self.save_button.setText("保存并应用（有未保存改动）" if self._dirty else "保存并应用")

    def _mark_dirty(self):
        self._dirty = _fingerprint(self._draft, self.kind) != self._baseline
        self._update_count()
        self.status_label.setText("改动仅在待保存列表中。点击“保存并应用”后才用于音乐／电子书检索。" if self._dirty
                                  else "尚未修改。读取与预览不会保存配置。")
        self._update_controls()

    @Slot(QTableWidgetItem)
    def _enabled_changed(self, item):
        if self._populating or self._closed or item.column() != 0:
            return
        key = _row_key(item)
        for entry in self._draft:
            if _key(entry) == key:
                if self._worker is not None or self._editing:
                    self._populating = True
                    item.setCheckState(Qt.Checked if entry.get("enabled") else Qt.Unchecked)
                    self._populating = False
                    return
                allowed = not self._load_error and not entry.get("deleted") and entry.get("status") == "ready"
                entry["enabled"] = bool(allowed and item.checkState() == Qt.Checked)
                if not allowed and item.checkState() != Qt.Unchecked:
                    self._populating = True
                    item.setCheckState(Qt.Unchecked)
                    self._populating = False
                break
        self._mark_dirty()

    def _selected_keys(self):
        return {key for index in self.source_table.selectionModel().selectedRows()
                if (key := _row_key(self.source_table.item(index.row(), 0))) is not None}

    def _set_deleted(self, deleted: bool):
        if self._closed or self._worker is not None or self._editing or self._load_error:
            return
        selected = self._selected_keys()
        for entry in self._draft:
            if _key(entry) in selected and entry.get("kind") == self.kind:
                entry["deleted"] = deleted
                entry["enabled"] = False
        self._populate_sources()
        self._mark_dirty()

    def _delete_selected(self):
        self._set_deleted(True)

    def _restore_selected(self):
        self._set_deleted(False)

    def _select_key(self, key):
        for row in range(self.source_table.rowCount()):
            if _row_key(self.source_table.item(row, 0)) == key:
                self.source_table.selectRow(row)
                return

    def _selected_entry(self):
        keys = self._selected_keys()
        rows = [entry for entry in self._rows() if _key(entry) in keys]
        return rows[0] if len(rows) == 1 else None

    def _selection_changed(self):
        if self._populating or self._closed:
            return
        if (self._worker is not None and self._active_kind == "check" and self._active_check_key is not None
                and self._selected_keys() != {self._active_check_key}):
            self.cancel_preview()
        self._update_controls()

    def _probe_query_changed(self, text):
        if self._closed:
            return
        if (self._worker is not None and self._active_kind.startswith("check")
                and text.strip() != self._active_probe_query):
            self.cancel_preview()
        self._update_controls()

    def _fill_metadata_url(self, url):
        self.url_edit.setText(url)
        self.status_label.setText("青听配置包含线路与音质信息，下载需要解析服务。"
                                  "也可直接启用推荐来源。")

    def enable_recommended(self):
        if self._closed or self._worker is not None or self._editing or self._load_error:
            return
        defaults = sources.builtin_sources(self.kind)
        recommended = {entry["id"]: entry for entry in defaults if entry.get("enabled")
                       and entry.get("status") == "ready" and not entry.get("requires_account")}
        present = {entry["id"] for entry in self._rows()}
        for entry in self._draft:
            if entry.get("kind") == self.kind and entry.get("id") in recommended:
                entry["deleted"] = False
                entry["enabled"] = entry.get("status") == "ready"
        capacity_reached = False
        for identifier, entry in recommended.items():
            if identifier not in present:
                if len(self._draft) >= sources.MAX_SOURCES:
                    capacity_reached = True
                    break
                self._draft.append(copy.deepcopy(entry))
        self._populate_sources()
        self._mark_dirty()
        message = ("推荐公开来源已加入待启用列表。可先检查，再点“保存并应用”。" if self._dirty
                   else "推荐公开来源已启用，无需保存。可直接检查或开始检索。")
        self.status_label.setText(("来源数量已满，未移除任何已有来源。" if capacity_reached else "") + message)

    def request_connection(self):
        if self._closed or self._worker is not None or self._editing:
            return
        if self._dirty:
            self.status_label.setText("保存改动后可连接账号来源。当前改动已保留。")
            return
        self.reject()
        if shiboken6.isValid(self):
            self.connect_source_requested.emit("")  # The main window owns the fixed preset picker.

    def check_selected(self):
        entry = self._selected_entry()
        if entry is None:
            if not self._closed:
                self.status_label.setText("选择要操作的来源。")
            return
        self._start_checks((entry,), selected_key=_key(entry))

    def check_recommended(self):
        defaults = sources.builtin_sources(self.kind)
        ids = {entry["id"] for entry in defaults if entry.get("enabled") and entry.get("status") == "ready"
               and not entry.get("requires_account")}
        entries = tuple(entry for entry in self._rows() if entry.get("id") in ids and not entry.get("deleted"))
        if not entries:
            self.status_label.setText("启用推荐来源后可检查。")
            return
        self._start_checks(entries, selected_key=None)

    def _start_checks(self, entries, *, selected_key):
        if self._closed or self._worker is not None or self._editing or self._load_error:
            return
        query = self.probe_query_edit.text().strip()
        if not query:
            self.status_label.setText("请输入用于实际检索的检查关键词。")
            return
        snapshot = tuple(copy.deepcopy(entries[:8]))
        self._generation += 1
        self._worker_generation = self._generation
        self._active_kind = "check" if selected_key is not None else "check_many"
        self._active_check_key = selected_key
        self._active_probe_query = query
        self._check_targets = {_key(entry): json.dumps(entry, sort_keys=True, ensure_ascii=False) for entry in snapshot}
        fetch, proxy = self.fetch, self.proxy

        def work(stop):
            results = []
            deadline = time.monotonic() + min(60, max(25, len(snapshot) * 20))
            for entry in snapshot:
                if stop():
                    raise ValueError("检查已取消")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                result = _probe_source(entry, query, fetch=fetch, proxy=proxy, cancel=stop,
                                       timeout=min(25, remaining))
                results.append((_key(entry), result))
            return tuple(results)

        self.status_label.setText("正在实际检索并解析详情；检查不会保存配置或下载文件。")
        worker = FnWorker(work, abandon=False)
        self._worker = worker
        worker.done.connect(self._preview_done)
        worker.finished.connect(self._preview_finished)
        self._update_controls()
        worker.start()

    def _checks_done(self, results, error):
        if (self._active_probe_query != self.probe_query_edit.text().strip()
                or self._active_kind == "check" and self._selected_keys() != {self._active_check_key}):
            return
        if error:
            self.status_label.setText(f"检查未完成：{str(error)[:500]}")
            return
        accepted = []
        for key, checked in results:
            entry = next((entry for entry in self._rows() if _key(entry) == tuple(key)), None)
            if (entry is None or self._check_targets.get(tuple(key))
                    != json.dumps(entry, sort_keys=True, ensure_ascii=False)):
                continue
            self._checks[tuple(key)] = checked
            accepted.append(checked)
        self._refresh_latency_badges()
        self._update_controls()
        if accepted:
            searchable = sum(result.search_ok for result in accepted)
            files = sum(result.downloadable_count > 0 for result in accepted)
            timed_out = sum(result.timed_out for result in accepted)
            timeout_note = f"，{timed_out} 个超时" if timed_out else ""
            self.status_label.setText(f"已检查 {len(accepted)} 个来源：{searchable} 个检索协议响应，"
                                      f"{files} 个解析到公开文件{timeout_note}。选择来源可查看检查详情。")
            for checked in accepted:
                if self._closed or not shiboken6.isValid(self):
                    break
                self.check_finished.emit(checked)

    def add_source(self):
        self._edit_source(None)

    def configure_selected(self):
        if self._closed or self._worker is not None or self._editing or self._load_error:
            return
        keys = self._selected_keys()
        entries = [entry for entry in self._rows() if _key(entry) in keys]
        if len(entries) != 1 or entries[0].get("deleted"):
            return
        self._edit_source(entries[0])

    def _edit_source(self, source):
        if self._closed or self._worker is not None or self._editing or self._load_error:
            return
        original = copy.deepcopy(source) if source is not None else None
        generation = self._generation
        baseline = _fingerprint(self._draft, self.kind)
        editor = _SourceForm(self, kind=self.kind, source=original)
        self._config_dialog = editor
        self._editing = True
        self._update_controls()
        candidate = None
        check_requested = False
        try:
            result = editor.exec()
            if (self._closed or self._worker is not None or self._generation != generation
                    or _fingerprint(self._draft, self.kind) != baseline or result != QDialog.Accepted):
                return
            candidate = editor.form_candidate
            if candidate is None:
                return
            candidate = sources.validate_source(candidate, kind=self.kind)
            check_requested = editor.check_requested
            if original is None:
                if len(self._draft) >= sources.MAX_SOURCES or any(_key(row) == _key(candidate) for row in self._draft):
                    raise ValueError("来源数量已满或标识重复，未覆盖已有来源。")
                self._draft.append(candidate)
            else:
                for index, entry in enumerate(self._draft):
                    if _key(entry) == _key(original):
                        if _key(candidate) != _key(original):
                            if any(_key(row) == _key(candidate) for row in self._draft):
                                raise ValueError("新标识已被其他来源使用，未覆盖任何已有来源。")
                            if len(self._draft) >= sources.MAX_SOURCES:
                                raise ValueError("来源数量已满，无法保留旧记录并创建新标识。")
                            self._draft[index]["enabled"] = False
                            self._draft[index]["deleted"] = True
                            self._draft.append(candidate)
                        else:
                            self._draft[index] = candidate
                        break
            self._checks.pop(_key(candidate), None)
            self._populate_sources()
            self._select_key(_key(candidate))
            self._mark_dirty()
            self.status_label.setText("来源已加入待保存列表。可检查实际检索与解析，再点击“保存并应用”。")
        except Exception as error:
            if not self._closed:
                self.status_label.setText(f"未更改此来源的配置。\n{str(error)[:500]}")
        finally:
            self._config_dialog = None
            self._editing = False
            if shiboken6.isValid(editor):
                editor.close()
                editor.deleteLater()
            self._update_controls()
        if candidate is not None and check_requested and not self._closed:
            self.check_selected()

    @Slot(str)
    def _url_changed(self, value):
        if self._closed:
            return
        if self._worker is not None and self._active_kind == "url" and value.strip() != self._active_url:
            self.cancel_preview()
        elif (self._pending_preview is not None and self._preview_kind == "url"
              and value.strip() != self._preview_input_url):
            self._generation += 1
            self._pending_preview = None
            self.preview_label.setText("导入预览 · 地址已更改，请重新读取")
            self.preview_table.setRowCount(0)
            self.warning_text.clear()
            self.warning_text.hide()
        self._update_controls()

    @Slot()
    def load_url(self):
        if self._closed or self._worker is not None or self._editing:
            return
        url = self.url_edit.text().strip()
        if not url:
            self.status_label.setText("请输入要预览的来源配置地址。")
            return
        kind, proxy, fetch = self.kind, self.proxy, self.fetch

        def work(stop):
            return sources.fetch_source_preview(url, kind=kind, fetch=fetch, cancel=stop,
                                                timeout=25, proxy=proxy)

        self._start_preview(work, "url", url)

    def load_file(self, path=None):
        if self._closed or self._worker is not None or self._editing:
            return
        generation = self._generation
        if path is None:
            path, _ = QFileDialog.getOpenFileName(self, "导入来源配置", "", "来源配置 (*.json *.txt);;所有文件 (*)")
        if self._closed or self._worker is not None or self._editing or generation != self._generation or not path:
            return
        filename, kind = str(path), self.kind

        def work(stop):
            if stop():
                raise ValueError("已取消读取")
            with Path(filename).open("rb") as stream:
                raw = stream.read(MAX_IMPORT_BYTES + 1)
            if len(raw) > MAX_IMPORT_BYTES:
                raise ValueError("配置文件超过 512 KiB，未导入")
            if stop():
                raise ValueError("已取消读取")
            return sources.parse_source_preview(raw, kind=kind)

        self._start_preview(work, "file", "")

    def _start_preview(self, work, operation, url):
        if self._closed or self._worker is not None or self._editing:
            return
        self.tabs.setCurrentWidget(self._preview_panel)
        if self._closed or not shiboken6.isValid(self):
            return
        self._generation += 1
        self._worker_generation = self._generation
        self._active_kind, self._active_url = operation, url
        self._pending_preview = None
        self.preview_table.setRowCount(0)
        self.warning_text.clear()
        self.warning_text.hide()
        self.preview_label.setText("导入预览 · 正在读取，尚未保存")
        self.status_label.setText("正在读取来源配置；可停止，原配置不会改变。")
        worker = FnWorker(work, abandon=False)
        self._worker = worker
        worker.done.connect(self._preview_done)
        worker.finished.connect(self._preview_finished)
        self._update_controls()
        worker.start()

    @Slot(object, object)
    def _preview_done(self, result, error):
        if self._closed:
            return
        worker = self.sender()
        if (self._closed or worker is not self._worker
                or self._worker_generation != self._generation):
            return
        if self._active_kind.startswith("check"):
            self._checks_done(result, error)
            return
        if error:
            self.preview_label.setText("导入预览 · 未取得可用配置")
            self.status_label.setText(f"读取失败，原配置未改变。\n{str(error)[:600]}")
            return
        try:
            entries = tuple(copy.deepcopy(result.sources))
            if any(entry.get("kind") != self.kind for entry in entries):
                raise ValueError("预览包含其他类型来源")
            self._pending_preview = result
            self._preview_kind, self._preview_input_url = self._active_kind, self._active_url
            self._populate(self.preview_table, entries)
            warning = "\n".join(str(value) for value in result.warnings)
            self.warning_text.setPlainText(warning[:8000])
            self.warning_text.setVisible(bool(warning))
            address = _origin(result.source_url)
            if getattr(result, "format", "") == "qingmusic_metadata":
                ready_n = sum(1 for row in entries if row.get("status") == "ready")
                pending_n = len(entries) - ready_n
                self.preview_label.setText(
                    f"青听 music.json 预览 · {len(entries)} 条线路（已接通 {ready_n} / 需配置 {pending_n}）· 尚未保存"
                    + (f" · {address}" if address else "")
                )
                self.status_label.setText(
                    f"已解析青听 music.json：共 {len(entries)} 条线路（{ready_n} 条已接通，{pending_n} 条需配置接口）；"
                    "请检查状态后再加入待保存列表。"
                )
            else:
                self.preview_label.setText(f"导入预览 · {len(entries)} 项 · 尚未保存"
                                           + (f" · {address}" if address else ""))
                self.status_label.setText("请检查来源状态，再加入待保存列表；仅名称或音质声明不代表可以下载。")
            self.preview_ready.emit(result)
        except Exception as error:
            self._pending_preview = None
            self.preview_label.setText("导入预览 · 配置无效")
            self.status_label.setText(f"无法显示此配置，原配置未改变。\n{str(error)[:400]}")

    @Slot()
    def _preview_finished(self):
        if self._closed:
            return
        worker = self.sender()
        if worker is not self._worker:
            return
        cancelled = self._worker_generation != self._generation
        self._worker = None
        self._active_kind, self._active_url = "", ""
        release(worker)
        if cancelled:
            self.status_label.setText("读取已取消，原配置未改变。")
        self._update_controls()

    @Slot()
    def cancel_preview(self):
        if self._closed:
            return
        self._generation += 1
        self._pending_preview = None
        if self._worker is not None:
            self._worker.cancel()
            if self._active_kind.startswith("check"):
                self.status_label.setText("正在结束来源检查，原配置未改变。")
            else:
                self.preview_label.setText("导入预览 · 已取消")
                self.status_label.setText("正在结束读取请求，原配置未改变。")
        self._update_controls()

    @Slot()
    def apply_preview(self):
        if (self._closed or self._worker is not None or self._editing or self._load_error
                or self._pending_preview is None):
            return
        try:
            preview_obj = self._pending_preview
            is_qing_preview = getattr(preview_obj, "format", "") == "qingmusic_metadata"
            preview_total = len(getattr(preview_obj, "sources", ()) or ())
            previous_count = len(self._draft)
            merged = sources.merge_sources(tuple(self._draft), preview_obj.sources)
            self._draft = list(copy.deepcopy(merged))
            self._pending_preview = None
            self._populate_sources()
            self.tabs.setCurrentWidget(self._source_panel)
            if self._closed or not shiboken6.isValid(self):
                return
            added_count = len(self._draft) - previous_count
            skipped_count = max(0, preview_total - added_count)
            self.preview_label.setText("导入预览 · 已加入待保存列表，尚未保存")
            self._mark_dirty()
            if added_count == 0:
                self.preview_label.setText(
                    "青听 music.json · 没有新增线路" if is_qing_preview else "导入预览 · 没有新增来源"
                )
                self.status_label.setText(
                    "青听 music.json 线路均已存在，已保留现有启停与配置；未覆盖重复来源。"
                    if is_qing_preview
                    else "已保留现有来源的启停、删除状态和配置；未覆盖重复来源。"
                )
            elif is_qing_preview:
                skip_note = f"，跳过重复 {skipped_count} 条" if skipped_count > 0 else ""
                self.preview_label.setText(f"青听 music.json · 已加入 {added_count} 条线路{skip_note}，尚未保存")
                self.status_label.setText(
                    f"已从青听 music.json 加入 {added_count} 条线路到待保存列表{skip_note}；点击“保存并应用”生效。"
                )
        except Exception as error:
            self.status_label.setText(f"未加入列表，原配置未改变。\n{str(error)[:500]}")
            self._update_controls()

    def accept(self):
        if self._closed or self._worker is not None or self._editing or self._load_error:
            return
        if not self._dirty:
            self.reject()
            return
        try:
            current = tuple(copy.deepcopy(self.store.load()))
            if self._restrict_music_to_qing:
                current = tuple(row for row in current if row.get("provider") == "qingmusic")
            if _fingerprint(current, self.kind) != self._baseline:
                raise ValueError("此类来源已在其他窗口更改。为保留那些改动，请重新打开来源管理。")
            own_entries = [copy.deepcopy(entry) for entry in self._draft if entry.get("kind") == self.kind]
            for entry in own_entries:
                if entry.get("deleted") or entry.get("status") != "ready":
                    entry["enabled"] = False
            inventory = tuple(entry for entry in current if entry.get("kind") != self.kind) + tuple(own_entries)
            saved = self.store.save(inventory)
            self._saved_sources = tuple(copy.deepcopy(saved if saved is not None else inventory))
        except Exception as error:
            self.status_label.setText(f"未保存配置。\n{str(error)[:600]}")
            return
        self._saved = True
        self._dirty = False
        self.shutdown()
        super().accept()
        if shiboken6.isValid(self) and self.result() == QDialog.Accepted:
            self.sources_saved.emit(self.saved_sources)

    def shutdown(self, *_):
        if self._closed:
            return
        self._generation += 1
        self._pending_preview = None
        unbind = getattr(self, "_unbind_theme", None)
        if callable(unbind):
            try:
                unbind()
            except Exception:  # noqa: BLE001
                pass
            self._unbind_theme = None
        if self._config_dialog is not None and shiboken6.isValid(self._config_dialog):
            self._config_dialog.reject()
        self._life.close()

    def reject(self):
        self.shutdown()
        super().reject()

    def done(self, result):
        if result == QDialog.Accepted and not self._saved:
            result = QDialog.Rejected
        self.shutdown()
        super().done(result)

    def closeEvent(self, event):  # noqa: N802
        self.shutdown()
        super().closeEvent(event)

    def event(self, event):
        if event.type() == QEvent.DeferredDelete:
            self.shutdown()
        return super().event(event)

    def eventFilter(self, watched, event):  # noqa: N802
        if (watched in (getattr(self, "url_edit", None), getattr(self, "probe_query_edit", None))
                and event.type() in (QEvent.ShortcutOverride, QEvent.KeyPress)
                and event.key() in (Qt.Key_Return, Qt.Key_Enter)):
            # Return in the address field means "read preview", never the
            # dialog's default Save action or an ancestor's download shortcut.
            event.accept()
            if event.type() == QEvent.KeyPress and not self._closed:
                self.load_url() if watched is self.url_edit else self.check_selected()
            return True
        return super().eventFilter(watched, event)


SourceDialog = AggregationSourcesDialog

__all__ = ["AggregationSourcesDialog", "SourceDialog", "MAX_IMPORT_BYTES", "format_latency_badge"]
