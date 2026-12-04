"""Native search-only Clash subscription manager. No background refresh or tests."""
from __future__ import annotations

import threading
from PySide6.QtCore import QThread, QTimer, Signal, Slot, Qt
from shiboken6 import isValid
from PySide6.QtWidgets import (QAbstractItemView, QComboBox, QDialog,
                               QFormLayout, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
                               QMessageBox, QPushButton, QTableWidget,
                               QTableWidgetItem, QTextEdit, QVBoxLayout)

from ..core.proxy_core import ProxyManager, ProxyCoreError
from ..core.proxy_store import ProxyStoreError
from ..core.proxy_subscriptions import ProxySubscriptionError
from .studio.widgets import polish_studio_dialog, style_dialog_buttons

# Unparented workers survive hiding/destroying the dialog. A UI cancel only makes
# their result stale; the physical fetch owns its proxy lease until it really exits.
_LIVE_WORKERS = set()


class _Operation(QThread):
    result = Signal(object)
    failed = Signal(str)

    def __init__(self, function, success=None, failure=None, finished=None):
        super().__init__(None)
        self.function = function
        self._success, self._failure, self._finished_callback = success, failure, finished
        # This QThread QObject lives in the creating GUI thread. Explicit queued
        # QObject slots keep arbitrary Python closures out of the worker thread.
        self.result.connect(self._accept_result, Qt.QueuedConnection)
        self.failed.connect(self._accept_failure, Qt.QueuedConnection)
        self.finished.connect(self._complete, Qt.QueuedConnection)

    @Slot(object)
    def _accept_result(self, result):
        if self._success is not None:
            self._success(result)

    @Slot(str)
    def _accept_failure(self, message):
        if self._failure is not None:
            self._failure(message)

    @Slot()
    def _complete(self):
        try:
            if self._finished_callback is not None:
                self._finished_callback()
        finally:
            self._success = self._failure = self._finished_callback = None
            _LIVE_WORKERS.discard(self)
            self.deleteLater()

    def run(self):
        try:
            self.result.emit(self.function())
        except (ProxyCoreError, ProxyStoreError, ProxySubscriptionError) as error:
            self.failed.emit(str(error))
        except Exception:
            self.failed.emit("代理操作未完成，未应用本次更改。请检查本地内核、订阅格式及存储权限。")
        finally:
            self.function = None


def _run_owned(function, success=None, failure=None, finished=None):
    worker = _Operation(function, success, failure, finished)
    _LIVE_WORKERS.add(worker)
    worker.start()
    return worker


class ProxyManagerDialog(QDialog):
    def __init__(self, parent=None, manager=None):
        super().__init__(parent)
        self.manager = manager or ProxyManager()
        self._owns_manager = manager is None
        self._worker = None
        self._cancel = threading.Event()
        self._preview = None
        self._generation = 0
        self._shutdown = False
        self._nodes = ()
        self.setWindowTitle("搜索代理 · Clash 订阅")
        self.setModal(False)
        self.resize(820, 640)
        layout = QVBoxLayout(self)
        polish_studio_dialog(
            self,
            layout,
            "搜索代理 · Clash 订阅",
            "仅用于明确选择的搜索、详情与订阅请求；内核默认停止，凭据使用 DPAPI 加密保护",
        )
        description = QLabel("仅用于明确选择代理的资源搜索、详情及订阅请求；不会更改系统代理。\n"
                             "内核默认停止；不自动刷新、不测速、不上传订阅。凭据仅以本机当前用户 DPAPI 保护保存。\n"
                             "首次读取 HTTPS 订阅可明确选择匿名直连；选择搜索代理后，失效不会自动改为直连。")
        description.setWordWrap(True)
        description.setTextFormat(Qt.PlainText)
        description.setProperty("role", "muted")
        layout.addWidget(description)
        form = QFormLayout()
        self.source_mode = QComboBox()
        self.source_mode.addItems(["粘贴 Clash YAML / URI / base64 订阅", "读取 HTTPS 订阅地址"])
        self.name_edit = QLineEdit("我的订阅")
        self.name_edit.setMaxLength(128)
        self.name_edit.setAccessibleName("订阅名称")
        self.url_edit = QLineEdit()
        self.url_edit.setEchoMode(QLineEdit.Password)
        self.url_edit.setMaxLength(4096)
        self.url_edit.setAccessibleDescription("仅明确点预览时读取")
        self.url_edit.setAccessibleName("私密订阅地址")
        self.route_combo = QComboBox()
        self.route_combo.addItem("搜索代理（需先启动；失效不直连）", "proxy")
        self.route_combo.addItem("匿名直连（不经过搜索代理）", "direct")
        self.route_combo.setAccessibleName("订阅读取路由")
        self.route_combo.setToolTip("仅用于预览和刷新，粘贴不联网")
        form.addRow("导入方式", self.source_mode)
        form.addRow("订阅名称", self.name_edit)
        form.addRow("订阅地址", self.url_edit)
        form.addRow("读取路由", self.route_combo)
        layout.addLayout(form)
        self.yaml_edit = QTextEdit()
        self.yaml_edit.setAcceptRichText(False)
        self.yaml_edit.setAccessibleName("Clash 节点 YAML 输入")
        self.yaml_edit.setAccessibleDescription("支持 YAML、URI 或 base64 订阅，完整配置仅提取节点")
        self.yaml_edit.setMaximumHeight(150)
        layout.addWidget(self.yaml_edit)
        self.source_mode.currentIndexChanged.connect(self._source_changed)
        self._source_changed()
        actions = QHBoxLayout()
        self.preview_button = QPushButton("预览（不保存）")
        self.confirm_button = QPushButton("确认导入")
        self.confirm_button.setEnabled(False)
        self.cancel_button = QPushButton("取消读取")
        self.cancel_button.setEnabled(False)
        for button in (self.preview_button, self.confirm_button, self.cancel_button):
            button.setAutoDefault(False)
            actions.addWidget(button)
        actions.addStretch()
        layout.addLayout(actions)
        self.preview_label = QLabel("尚未预览。支持常见 Clash YAML、URI/base64 订阅及 TCP/WS/gRPC/Reality；证书校验不可关闭。")
        self.preview_label.setWordWrap(True)
        self.preview_label.setTextFormat(Qt.PlainText)
        layout.addWidget(self.preview_label)
        self.diagnostics_view = QTextEdit()
        self.diagnostics_view.setReadOnly(True)
        self.diagnostics_view.setAccessibleName("订阅导入警告和逐节点诊断")
        self.diagnostics_view.setMaximumHeight(100)
        self.diagnostics_view.hide()
        layout.addWidget(self.diagnostics_view)
        saved = QHBoxLayout()
        self.subscription_combo = QComboBox()
        self.subscription_combo.setAccessibleName("已保存订阅")
        self.refresh_button = QPushButton("刷新并预览")
        self.remove_button = QPushButton("移除订阅")
        saved.addWidget(QLabel("已保存"))
        saved.addWidget(self.subscription_combo, 1)
        saved.addWidget(self.refresh_button)
        saved.addWidget(self.remove_button)
        layout.addLayout(saved)
        self.table = QTableWidget(0, 2)
        self.table.setHorizontalHeaderLabels(["节点名称", "协议"])
        self.table.setAccessibleName("节点选择及导入预览")
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.table.verticalHeader().hide()
        layout.addWidget(self.table, 1)
        self.status_label = QLabel()
        self.status_label.setWordWrap(True)
        self.status_label.setTextFormat(Qt.PlainText)
        self.status_label.setAccessibleName("搜索代理状态")
        layout.addWidget(self.status_label)
        bottom = QHBoxLayout()
        self.start_button = QPushButton("选择节点并启动")
        self.stop_button = QPushButton("停止搜索代理")
        self.close_button = QPushButton("关闭")
        for button in (self.start_button, self.stop_button, self.close_button):
            button.setAutoDefault(False)
            bottom.addWidget(button)
        layout.addLayout(bottom)
        style_dialog_buttons(
            primary=(self.confirm_button, self.start_button),
            danger=(self.stop_button,),
            pill=(self.preview_button, self.cancel_button, self.refresh_button, self.remove_button, self.close_button),
        )
        self.preview_button.clicked.connect(self._preview_import)
        self.confirm_button.clicked.connect(self._confirm)
        self.cancel_button.clicked.connect(self._cancel_operation)
        self.refresh_button.clicked.connect(self._refresh)
        self.remove_button.clicked.connect(self._remove)
        self.start_button.clicked.connect(self._start)
        self.stop_button.clicked.connect(lambda: self._operate(self.manager.stop, lambda _: self._reload()))
        self.close_button.clicked.connect(self.close)
        self.subscription_combo.currentIndexChanged.connect(self._show_saved)
        for label in (description, self.preview_label, self.status_label):
            label.setTextFormat(Qt.PlainText)
        self.timer = QTimer(self)
        self.timer.setInterval(400)
        self.timer.timeout.connect(self._status)
        self.timer.start()
        self._reload()

    def _source_changed(self):
        remote = bool(self.source_mode.currentIndex())
        self.url_edit.setEnabled(remote)
        self.yaml_edit.setEnabled(not remote)

    def _busy(self, value, cancellable=False):
        for widget in (self.source_mode, self.name_edit, self.preview_button, self.subscription_combo,
                        self.refresh_button, self.remove_button, self.start_button, self.stop_button):
            widget.setEnabled(not value)
        self.confirm_button.setEnabled(not value and bool(self._preview and self._preview.nodes))
        self.cancel_button.setEnabled(value and cancellable)
        self.yaml_edit.setEnabled(not value and not self.source_mode.currentIndex())
        self.url_edit.setEnabled(not value and bool(self.source_mode.currentIndex()))
        self.route_combo.setEnabled(not value)

    def _operate(self, function, success, *, cancellable=False):
        if self._worker is not None or self._shutdown:
            return
        self._cancel = threading.Event()
        generation = self._generation
        self._busy(True, cancellable)
        def accept(result):
            if isValid(self) and generation == self._generation and not self._cancel.is_set() and not self._shutdown:
                success(result)
        def fail(message):
            if isValid(self) and generation == self._generation and not self._shutdown:
                self.preview_label.setText(message)
        def done():
            self._worker = None
            if isValid(self) and not self._shutdown:
                self._busy(False)
                self._status()
        self._worker = _run_owned(function, accept, fail, done)

    def _preview_import(self):
        self._preview = None
        self.confirm_button.setEnabled(False)
        name = self.name_edit.text().strip()
        if self.source_mode.currentIndex():
            url = self.url_edit.text()
            route = self.route_combo.currentData()
            self._operate(lambda: self.manager.preview_url(url, name=name, stop=self._cancel, route=route), self._show_preview, cancellable=True)
        else:
            text = self.yaml_edit.toPlainText()
            self._operate(lambda: self.manager.store.preview(text, name=name), self._show_preview)

    def _show_preview(self, preview):
        self._preview = preview
        self._nodes = preview.nodes
        self.preview_label.setText(preview.summary + " 确认后才覆盖已保存订阅；原运行节点保持到你手动切换。")
        diagnostics = tuple(preview.warnings) + tuple(preview.diagnostics)
        self.diagnostics_view.setPlainText("\n".join(diagnostics))
        self.diagnostics_view.setVisible(bool(diagnostics))
        self._fill_nodes()
        self.confirm_button.setEnabled(bool(preview.nodes))

    def _confirm(self):
        preview = self._preview
        if preview is None or not preview.nodes:
            return
        def saved(_):
            self._preview = None
            self.url_edit.clear()
            self.yaml_edit.clear()
            self.preview_label.setText("已加密保存节点。请选择节点并启动，或保持停止。")
            self._reload()
        self._operate(lambda: self.manager.store.confirm(preview), saved)

    def _reload(self):
        try:
            previous = self.subscription_combo.currentData()
            snapshot = self.manager.store.snapshot(previous)
            entries = snapshot["subscriptions"]
            self.subscription_combo.blockSignals(True)
            self.subscription_combo.clear()
            for item in entries:
                self.subscription_combo.addItem(f"{item['name']}（{item['count']}）", item["id"])
            index = self.subscription_combo.findData(snapshot["subscription_id"])
            if index >= 0:
                self.subscription_combo.setCurrentIndex(index)
            self.subscription_combo.blockSignals(False)
            self._show_saved(snapshot=snapshot)
        except (ProxyStoreError, ProxySubscriptionError) as error:
            self.subscription_combo.blockSignals(False)
            self.preview_label.setText(str(error))
        self._status()

    def _show_saved(self, _index=None, *, snapshot=None):
        if self._preview is not None:
            return
        ident = self.subscription_combo.currentData()
        try:
            snapshot = snapshot if snapshot is not None else self.manager.store.snapshot(ident)
            self._nodes = snapshot["nodes"] if ident else ()
            self._fill_nodes(snapshot["selected_id"])
        except ProxyStoreError as error:
            self.preview_label.setText(str(error))

    def _fill_nodes(self, selected=None):
        self.table.setRowCount(len(self._nodes))
        if selected is None:
            selected = self.manager.store.selected_id
        for row, node in enumerate(self._nodes):
            self.table.setItem(row, 0, QTableWidgetItem(node.name))
            self.table.setItem(row, 1, QTableWidgetItem(node.protocol))
            if node.id == selected:
                self.table.selectRow(row)
        if self._nodes and self.table.currentRow() < 0:
            self.table.selectRow(0)

    def _refresh(self):
        ident = self.subscription_combo.currentData()
        if ident:
            self._preview = None
            route = self.route_combo.currentData()
            self._operate(lambda: self.manager.preview_refresh(ident, stop=self._cancel, route=route), self._show_preview, cancellable=True)

    def _remove(self):
        ident = self.subscription_combo.currentData()
        if ident and QMessageBox.question(self, "移除订阅", "移除本机保存的订阅和节点？运行中的代理不会因此切换。") == QMessageBox.Yes:
            self._preview = None
            self._operate(lambda: self.manager.store.remove(ident), lambda _: self._reload())

    def _start(self):
        if self._preview is not None:
            self.preview_label.setText("请先确认导入，再启动已保存节点。")
            return
        row = self.table.currentRow()
        if not 0 <= row < len(self._nodes):
            self.preview_label.setText("请先预览并确认导入订阅，然后选择一个节点。")
            return
        node = self._nodes[row]
        self._operate(lambda: self.manager.select(node), lambda _: self._status())

    def _cancel_operation(self):
        self._generation += 1
        self._cancel.set()
        self.preview_label.setText("已取消接收本次结果；后台真实调用仍在收尾，完成前不会释放搜索租约。")
        self.cancel_button.setEnabled(False)

    def _status(self):
        try:
            status = self.manager.status
            state = {"stopped": "已停止", "starting": "正在启动", "running": "运行中", "draining": "等待在途搜索收尾", "failed": "启动或运行失败"}.get(status["state"], "未知")
            selected = status.get("selected_name") or "未选择"
            self.status_label.setText(f"搜索代理：{state}；节点：{selected}；在途请求 {status['active_leases']}；自有内核 {status['core_count']}/2。"
                                      + (" " + status["error"] if status["error"] else ""))
        except ProxyCoreError:
            self.status_label.setText("代理收尾未完成；凭据临时文件仍保留用于安全清理。")

    def shutdown(self):
        if self._shutdown:
            return
        self._shutdown = True
        self._generation += 1
        self._cancel.set()
        self.timer.stop()
        self.url_edit.clear()
        self.yaml_edit.clear()
        if self._owns_manager:
            _run_owned(self.manager.shutdown)

    def showEvent(self, event):
        if not self._shutdown:
            self._reload()
        super().showEvent(event)

    def closeEvent(self, event):
        # Shared manager remains available to searches; main-window shutdown owns it.
        self._cancel_operation()
        self.url_edit.clear()
        self.yaml_edit.clear()
        self._preview = None
        self._nodes = ()
        self.route_combo.setCurrentIndex(0)
        self.table.setRowCount(0)
        self.diagnostics_view.clear()
        self.diagnostics_view.hide()
        self.confirm_button.setEnabled(False)
        if self._owns_manager:
            self.shutdown()
        super().closeEvent(event)
