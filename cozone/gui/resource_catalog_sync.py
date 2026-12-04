"""Public-rule catalog sync for the resource-search workbench (pure-move leaf module).

Carries the catalog-sync method cluster of ResourceSearchWidget as a mixin plus the
two pure catalog-state helpers. No import starts a controller, network operation,
browser, subscription reader or transfer session; background HTTP functions receive
only plain values and a stop callable, and results cross a queued signal before
touching any widget.
"""
from __future__ import annotations

import threading
import time

from PySide6.QtCore import Qt, Slot
from PySide6.QtWidgets import QDialog

from ..core.resource_models import MAX_SOURCES, Catalog


def resource_catalog_state(store):
    """Only explicitly legacy stores may omit both provenance operations.

    Production marker errors must propagate: falling back to sources() there
    would discard the user's confirmed public rules without an explanation.
    """
    reader, writer = getattr(store, "catalog_state", None), getattr(store, "save_catalog", None)
    if reader is None and writer is None:
        return tuple(store.sources()), None
    if not callable(reader) or not callable(writer):
        raise TypeError("资源目录存储接口不完整")
    return reader()


def save_resource_catalog_state(store, sources, provenance):
    reader, writer = getattr(store, "catalog_state", None), getattr(store, "save_catalog", None)
    if reader is None and writer is None:
        # Compatibility for explicit legacy adapters/test stores. They cannot
        # claim to have persisted a provenance marker.
        store.save_sources(sources)
        return None
    if not callable(reader) or not callable(writer):
        raise TypeError("资源目录存储接口不完整")
    writer(sources, provenance)
    return provenance


class ResourceCatalogSyncMixin:
    """Catalog-sync methods mixed into ResourceSearchWidget.

    Only methods live here; every instance attribute they use is initialized in
    ResourceSearchWidget.__init__. ResourceSourcesDialog is looked up lazily from
    resource_search_dialog so the tests' monkeypatch seam keeps working.

    The two queued slots (_catalog_done/_catalog_finished) are additionally
    re-declared on ResourceSearchWidget as thin pass-throughs: PySide6 6.12 drops
    self.sender() for mixin-inherited queued slots after the instance meta-object
    is rebuilt by signal connects. Bodies here remain the single implementation.
    """

    def _catalog_owner(self):
        return (getattr(self.controller, "generation", self._generation), self._accept_keyword)

    @property
    def catalog_pending(self):
        return any(kind == "catalog" and not completed.is_set()
                   for kind, worker, stopped, completed in self._aux_calls)

    def sync_public_catalog(self, *, fetcher=None):
        """Explicit action only. ``fetcher`` is an offline-test seam, never a URL override."""
        if self._closed:
            return
        if self._controller_fault or getattr(self.controller, "state", None) == "fault":
            self._message("清理未确认，已停止；规则同步未开始，请重启应用后重试。")
            return
        if self.property("resourceStoreError"):
            self._message("目录或来源不可读，修复后可同步。原文件已保留。")
            return
        if self.property("resourceSourcesOmitted"):
            self._message("目录超出显示上限，无法替换规则。整理后可重试，原自定义源已保留。")
            return
        if self._catalog_worker is not None or self.catalog_pending:
            self._message("公开规则同步仍在后台收尾，请等待实际请求退出后再试。")
            return
        try:
            from ..core.resource_catalog_update import refresh_catalog
            from .qthreads import FnWorker
        except ImportError:
            self._message("公开规则同步模块未就绪；原有资源库未改动。")
            return
        self._invalidate_catalog_sync()
        serial, owner = self._catalog_serial, self._catalog_owner()
        stopped, completed = threading.Event(), threading.Event()
        def work(cancelled):
            try:
                candidate = refresh_catalog(stop=lambda: stopped.is_set() or cancelled(),
                    deadline=time.monotonic() + 15.0, fetcher=fetcher)
                return serial, owner, candidate
            finally:
                # Actual network/parse function has returned (including fetch child
                # reap), not merely the Qt worker wrapper's finished notification.
                completed.set()
        worker = FnWorker(work, abandon=False)
        self._catalog_worker, self._catalog_stop = worker, stopped
        self._aux_calls.append(("catalog", worker, stopped, completed))
        worker.done.connect(self._catalog_done, Qt.QueuedConnection)
        worker.finished.connect(self._catalog_finished, Qt.QueuedConnection)
        self._message("正在读取两份 BTSOU HTTPS 规则。仅生成预览，保留当前查询。")
        self._update_actions()
        worker.start()

    def _invalidate_catalog_sync(self):
        self._catalog_serial += 1
        if self._catalog_stop is not None:
            self._catalog_stop.set()
        if self._catalog_worker is not None:
            self._catalog_worker.cancel()
        preview, self._catalog_preview = self._catalog_preview, None
        if preview is not None:
            preview.close()

    def cancel_catalog_sync(self):
        if self._closed:
            return
        self._invalidate_catalog_sync()
        self._message("已取消公开规则同步/候选预览；原有源与视频抓取输入保持不变。")
        self._update_actions()

    @Slot(object, object)
    def _catalog_done(self, envelope, error):
        worker = self.sender()
        if (self._closed or worker is not self._catalog_worker
                or self._catalog_stop is None or self._catalog_stop.is_set()):
            return
        if error:
            self._message(f"公开规则同步失败：{error}；原有资源库未改动。")
            return
        if not isinstance(envelope, tuple) or len(envelope) != 3:
            self._message("公开规则同步未返回有效候选；原有资源库未改动。")
            return
        serial, owner, candidate = envelope
        if serial != self._catalog_serial or owner != self._catalog_owner():
            self._message("查询代次已变化，已丢弃旧的规则同步候选；原有资源库未改动。")
            return
        if not isinstance(candidate, Catalog) or not candidate.sources:
            self._message("公开规则同步候选为空或类型无效；原有资源库未改动。")
            return
        old_sources = self.source_model.sources
        old_catalog = self._catalog
        old_provenance = self._source_provenance
        from ..core.resource_rules import additional_source_ids, load_builtin_catalog
        from ..core.resource_store import stage_public_catalog_sources
        # Late-bound patch seam: tests monkeypatch resource_search_dialog.ResourceSourcesDialog.
        from .resource_search_dialog import ResourceSourcesDialog

        builtin_sources = load_builtin_catalog().sources
        candidate_ids = {source.id for source in candidate.sources}
        try:
            staged = stage_public_catalog_sources(old_sources, candidate.sources, builtin_sources, old_provenance,
                                                   additional_ids=additional_source_ids())
        except ValueError as error:
            self._message(f"公开规则候选不能应用：{error}；原目录未改写。")
            return
        if len(staged) > MAX_SOURCES:
            self._message(f"公开候选与保留的自定义源共{len(staged)}项，超过{MAX_SOURCES}项上限；原目录未改写，请先整理自定义源。")
            return
        preview = ResourceSourcesDialog(staged, self, metadata=candidate.metadata,
            previous_sources=old_sources, warnings=candidate.warnings)
        preview.setAttribute(Qt.WA_DeleteOnClose)
        self._catalog_preview = preview
        self._child_dialogs.append(preview)
        def finish(code):
            valid = (not self._closed and serial == self._catalog_serial
                     and owner == self._catalog_owner() and self._catalog_preview is preview)
            if self._catalog_preview is preview:
                self._catalog_preview = None
            self._forget_dialog(preview)
            if not valid:
                if not self._closed:
                    self._message("查询代次或同步意图已变化，旧规则候选未应用。")
                    self._update_actions()
                return
            if code != QDialog.Accepted:
                self._message("已放弃公开规则候选；原有资源库未改动。")
                self._update_actions()
                return
            persisted = False
            try:
                if self._store is None:
                    raise RuntimeError("资源存储未就绪")
                sources = preview.sources
                from ..core.resource_store import make_catalog_provenance
                old_saved, old_saved_provenance = resource_catalog_state(self._store)
                public_sources = tuple(source for source in sources if source.id in candidate_ids)
                marker = make_catalog_provenance(public_sources, builtin_sources, candidate.metadata,
                                                 additional_ids=additional_source_ids())
                self._source_provenance = save_resource_catalog_state(self._store, sources, marker)
                persisted = True
                self._clear_pending_details()
                if self.controller is not None:
                    self.controller.set_sources(sources)
                self._catalog = Catalog(sources, dict(candidate.metadata), candidate.warnings)
                self.source_model.set_sources(sources)
                self._source_states = {}
                self.source_model.set_states({})
                self.catalog_label.setText(f"资源库状态（{len(sources)}）")
                self._catalog_serial += 1
                self._generation_floor = getattr(self.controller, "generation", self._generation)
                self._message(f"已确认并应用 {len(sources)} 条公开资源规则；保留已有来源，未自动开始查询。")
            except Exception as exc:
                rollback_errors = []
                if persisted:
                    try:
                        save_resource_catalog_state(self._store, old_saved, old_saved_provenance)
                    except Exception as rollback:
                        rollback_errors.append(str(rollback))
                    try:
                        if self.controller is not None:
                            self.controller.set_sources(old_sources)
                    except Exception as rollback:
                        rollback_errors.append(str(rollback))
                self._catalog = old_catalog
                self._source_provenance = old_provenance
                self.source_model.set_sources(old_sources)
                self.catalog_label.setText(f"资源库状态（{len(old_sources)}）")
                suffix = "已保留原有源。" if not rollback_errors else "回退未完成：" + "；".join(rollback_errors)
                self._message(f"公开规则候选应用失败：{exc}；{suffix}")
            self._update_actions()
        preview.finished.connect(finish)
        preview.show()  # no modal/busy overlay: current table and navigation remain usable
        self._message("公开规则候选已就绪，尚未保存；请查看增删变化和来源摘要后明确保存。")
        self._update_actions()

    @Slot()
    def _catalog_finished(self):
        worker = self.sender()
        if worker is self._catalog_worker:
            self._catalog_worker = None
            self._catalog_stop = None
        if worker is not None:
            worker.deleteLater()
        if not self._closed:
            self._update_actions()
