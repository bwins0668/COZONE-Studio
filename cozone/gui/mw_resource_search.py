"""Main-window resource workspace integration, without borrowing the capture editor."""
from __future__ import annotations

import json
from pathlib import Path
import sys

from PySide6.QtCore import Qt



class ResourceSearchMixin:
    def _create_resource_search_widget(self, parent):
        from ..core.resource_rules import load_builtin_catalog
        from ..core.resource_store import ResourceStore
        from .resource_search_controller import ResourceSearchController
        from .resource_search_dialog import ResourceSearchWidget, reconcile_resource_sources, resource_catalog_state

        store = ResourceStore()
        store_error = False
        try:
            saved, provenance = resource_catalog_state(store)
            sources, _omitted = reconcile_resource_sources(load_builtin_catalog().sources, saved, provenance)
        except Exception:
            # Keep the read error visible; never replace a damaged user's store.
            store_error = True
            sources = load_builtin_catalog().sources
        # Construct the inert manager on the GUI thread before a backend may ask
        # for a lease. No core/process or private subscription starts here.
        self._resource_proxy_manager_obj()
        controller = ResourceSearchController(sources, parent=parent,
                                               proxy_provider=self._resource_proxy_lease)
        widget = ResourceSearchWidget(parent, store=store, controller=controller)
        widget.proxy_requested.connect(self._open_resource_proxy_manager)
        widget.download_requested.connect(
            lambda hits, cap: self._resource_search_download(hits, cap))
        widget.external_open_selected.connect(self._resource_handoff)
        self._resource_search_widget = widget
        self._resource_store = store
        if store_error:
            widget.setProperty("resourceStoreError", True)
            widget.status.setText("资源设置暂不可读，当前使用内置规则；原文件未改写，请稍后重试。")
        return widget

    def _resource_proxy_manager_obj(self):
        manager = getattr(self, "_resource_proxy_manager", None)
        if manager is None:
            from ..core.proxy_core import ProxyManager
            from ..core.settings import app_dir

            core_path = None
            if not getattr(sys, "frozen", False):
                lock = Path(__file__).resolve().parents[2] / "assets/native/mihomo/selfbuild-candidate.json"
                if lock.is_file():
                    try:
                        manifest = json.loads(lock.read_text("utf-8"))
                        # The core owner verifies the pinned executable SHA before execution.
                        candidate = manifest.get("executable_cache_path")
                        if candidate:
                            core_path = Path(candidate)
                    except (ValueError, OSError, TypeError):
                        pass
            manager = ProxyManager(parent=self, core_path=core_path,
                                   work_dir=app_dir() / "resource-proxy")
            self._resource_proxy_manager = manager
        return manager

    def _resource_proxy_lease(self):
        # Called by the physical backend, not released by a GUI callback.
        manager = getattr(self, "_resource_proxy_manager", None)
        if manager is None:
            raise RuntimeError("搜索代理尚未初始化，不会在后台创建第二个内核管理器")
        return manager.acquire()

    def _open_resource_proxy_manager(self):
        from .proxy_manager_dialog import ProxyManagerDialog

        dialog = getattr(self, "_resource_proxy_dialog", None)
        if dialog is None:
            dialog = ProxyManagerDialog(self, manager=self._resource_proxy_manager_obj())
            self._resource_proxy_dialog = dialog
            dialog.destroyed.connect(lambda *_: setattr(self, "_resource_proxy_dialog", None))
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()









    def _resource_search_download(self, hits, cap_kib=256):
        """One explicit confirmation, then ordinary BT admission; the scheduler owns the queue."""
        from types import SimpleNamespace
        import uuid

        from ..core import bt_policy
        from . import bt_notice
        from .resource_download_controller import admit_hits

        hits = tuple(hits or ())
        if not hits or getattr(self, "_quitting", False):
            return
        if not bt_policy.bt_enabled():
            self.notify(bt_policy.BT_REMOVED_MESSAGE, level="warn")
            return
        if bt_notice.need_notice(self.s):
            choice = bt_notice.ask_notice(self, self.s)
            if choice == bt_notice.SETTINGS:
                self.notify("可在资源搜索页「更多 → 启用内置 BT 下载」切换内置 BT，或使用「用外部 BT 客户端打开」。",
                            level="info")
                return
            if choice != bt_notice.GO:
                return
        if len(hits) > 1:
            from PySide6.QtWidgets import QMessageBox

            box = QMessageBox(self)
            box.setWindowTitle("确认资源下载")
            box.setTextFormat(Qt.PlainText)
            box.setText(f"将 {len(hits)} 条磁链加入内置 BT 下载队列？")
            speed_note = f"单资源限速 {cap_kib} KiB/s。" if cap_kib else "不限速。"
            box.setInformativeText(f"保存位置：{self.s.bt_root()}\n{speed_note}"
                                   "死群可能无速度；可用「用外部 BT 客户端打开」兜底。")
            box.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
            box.setDefaultButton(QMessageBox.No)
            if box.exec() != QMessageBox.Yes:
                return
        summary = admit_hits(self.sched, self.s, hits, cap_kib=cap_kib,
                             intent_id="resource:" + uuid.uuid4().hex[:12])
        self._last_resource_admissions = tuple(SimpleNamespace(**item) for item in summary["items"])
        if summary["status"] != "ok":
            self.notify(summary["reason"] or "资源下载未加入。", level="warn")
            return
        parts = []
        if summary["added"]:
            parts.append(f"已加入 {summary['added']} 条资源下载")
        if summary["already_queued"]:
            parts.append(f"{summary['already_queued']} 条已有任务，沿用原任务")
        if summary["invalid"]:
            parts.append(f"{summary['invalid']} 条无有效磁链，未加入")
        self.notify("；".join(parts) or "资源下载未加入。",
                    level="info" if summary["added"] or summary["already_queued"] else "warn")

    def _resource_handoff(self, hit):
        from PySide6.QtWidgets import QMessageBox

        from ..core.resource_handoff import open_external

        magnet = getattr(hit, "magnet", "")
        if not magnet:
            self.notify("选中结果尚无有效磁链。", level="warn")
            return
        box = QMessageBox(self)
        box.setWindowTitle("交给外部 BT 客户端")
        box.setTextFormat(Qt.PlainText)
        box.setText("用系统默认 BT 客户端打开这条磁链？")
        box.setInformativeText(str(getattr(hit, "title", ""))[:120])
        box.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
        box.setDefaultButton(QMessageBox.No)
        if box.exec() != QMessageBox.Yes:
            return
        error = open_external(magnet)
        if error:
            self.notify(f"外部客户端打开失败：{error}；可复制磁链手动添加。", level="warn")
        else:
            self.notify("已交给系统默认 BT 客户端。", level="info")

    def _shutdown_resource_search(self):
        failures = []

        def finish(name, action):
            try:
                result = action()
                if result is False:
                    failures.append(name)
            except Exception:
                failures.append(name)

        widget = getattr(self, "_resource_search_widget", None)
        shell = getattr(self, "workspace_shell", None)
        if shell is not None:
            finish("工作区", shell.shutdown)
        elif widget is not None:
            finish("搜索工作台", widget.shutdown)
        if widget is not None:
            controller = getattr(widget, "controller", None)
            shutdown = getattr(controller, "shutdown", None)
            if callable(shutdown):
                finish("搜索物理调用", lambda: shutdown(3000))
            wait = getattr(widget, "wait_for_shutdown", None)
            if callable(wait):
                finish("来源规则调用", lambda: wait(3000))
        manager = getattr(self, "_resource_proxy_manager", None)
        if manager is not None:
            finish("搜索代理", manager.shutdown)
        store = getattr(self, "_resource_store", None)
        if store is not None:
            finish("资源存储", store.close)
        if failures:
            raise RuntimeError("资源退出尚未完整确认：" + "、".join(failures))
