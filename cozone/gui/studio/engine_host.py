"""Clean headless backend host for COZONE Studio (decoupled from legacy MainWindow mixins)."""
from __future__ import annotations

import copy
import csv
import importlib
import json
import logging
import os
import sqlite3
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from PySide6.QtCore import QObject, QTimer, Qt, Signal

from ...core import durable
from ...core import health as H
from ...core import platforms as PF
from ...core import router as _router
from ...core.bt_policy import BT_REMOVED_MESSAGE, bt_enabled
from ...core.library import AsyncIndexer, Library, library_file
from ...core.models import LONG_PLATFORMS, LinkKind, Platform, TaskOptions, TaskSpec
from ...core.netdisk_pwd import pwd_from_query, text_pwd
from ...core.scheduler import (
    BT_STOP_GRACE,
    CANCELED,
    DONE,
    FAILED,
    NEED_LOGIN,
    NEED_VERIFY,
    PRIORITY_AUTO,
    PRIORITY_NORMAL,
    QUEUED,
    RUNNING,
    Scheduler,
    TaskAdmission,
    TaskState,
)
from ...core.settings import (
    PLATFORMS,
    Settings,
    app_dir,
    scheduler_state_file,
    tasks_file,
)
from ...core.platform_groups import ALL_NETDISK_SET
from ...core.subscriptions import SubscriptionStore, sub_backoff_active
from urllib.parse import quote

from .qt_utils import safe_disconnect as _safe_disconnect

if TYPE_CHECKING:
    from ...core import torrent_meta as TM
    from ...core.bulk_dispatch import BulkDispatcher
    from ...core.bulk_queue import BulkQueue
    from ...core.notify_policy import NotifyPolicy
    from ..health_dialog import HealthWorker
    from .queue_persistence import QueueRecoveryResult

_log = logging.getLogger("cozone.studio")

ARCHIVE_DAYS_DEFAULT = 30
ARCHIVE_KEEP_DEFAULT = 2000
MAX_SAVED_TASKS = 2000
_TASKS_DELTA_FILE = "tasks_readonly_delta.json"

_LAZY_EXPORTS: dict[str, tuple[str, str | None]] = {
    "HealthWorker": ("..health_dialog", "HealthWorker"),
    "damaged_library": ("..library_restore", "damaged_library"),
    "torrent_meta": ("...core.torrent_meta", None),
    "TM": ("...core.torrent_meta", None),
    "_sites": ("...core.sites", None),
    "link_key": ("..bulk_input", "link_key"),
    "task_archive": ("..task_archive", None),
    "append_archive": ("..task_archive", "append_archive"),
    "archive_split": ("..task_archive", "archive_split"),
    "archived_task_ids": ("..task_archive", "archived_task_ids"),
    "delete_archive_entries": ("..task_archive", "delete_archive_entries"),
    "clear_archive": ("..task_archive", "clear_archive"),
    "BulkDispatcher": ("...core.bulk_dispatch", "BulkDispatcher"),
    "BulkQueue": ("...core.bulk_queue", "BulkQueue"),
    "input_analysis": ("...core.input_analysis", None),
    "analyse_input": ("...core.input_analysis", "analyse_input"),
    "apply_netdisk_code": ("...core.input_analysis", "apply_netdisk_code"),
    "candidates_from_text": ("...core.input_analysis", "candidates_from_text"),
    "NotifyPolicy": ("...core.notify_policy", "NotifyPolicy"),
    "userdata": ("...core.userdata", None),
    "QueueRecoveryResult": (".queue_persistence", "QueueRecoveryResult"),
    "clear_delta_files": (".queue_persistence", "clear_delta_files"),
    "filter_already_archived": (".queue_persistence", "filter_already_archived"),
    "merge_base_and_delta": (".queue_persistence", "merge_base_and_delta"),
    "read_delta_records": (".queue_persistence", "read_delta_records"),
    "record_task_id": (".queue_persistence", "record_task_id"),
    "tasks_delta_path": (".queue_persistence", "tasks_delta_path"),
    "write_delta_records": (".queue_persistence", "write_delta_records"),
}


def _resolve_lazy_export(name: str) -> Any:
    g = globals()
    if name in g and g[name] is not None:
        return g[name]
    spec = _LAZY_EXPORTS.get(name)
    if spec is not None:
        mod_name, attr_name = spec
        mod = importlib.import_module(mod_name, __package__)
        val = getattr(mod, attr_name) if attr_name else mod
        g[name] = val
        return val
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __getattr__(name: str) -> Any:
    return _resolve_lazy_export(name)


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_LAZY_EXPORTS))


def compact_magnet(info: TM.TorrentInfo) -> str:
    """Compact magnet URI for a stored .torrent (hashes + display name only)."""
    parts = [f"xt=urn:btih:{info.btih}"] if info.btih else []
    if info.btmh:
        parts.append(f"xt=urn:btmh:{info.btmh}")
    if info.name:
        parts.append("dn=" + quote(info.name, safe=""))
    return "magnet:?" + "&".join(parts)


@dataclass
class StudioNotice:
    id: int
    title: str
    text: str
    level: str = "info"
    created_at: float = field(default_factory=time.time)
    read: bool = False
    actions: list[tuple[str, Callable[[], None]]] = field(default_factory=list)
    key: str = ""


class _Bridge(QObject):
    changed = Signal(object)
    update_info = Signal(object)
    notice = Signal(str, str)
    local = Signal(str, str)
    local_over = Signal(str, str)
    local_text = Signal(str, str)
    engines_updated = Signal(str)
    platform_state = Signal(str)
    bulk_summary = Signal(object)
    health = Signal(str, str)
    library_changed = Signal()
    toast = Signal(str)


class StudioHost(QObject):
    """Owns Scheduler, Library, Subscriptions, BulkQueue, Health, Persistence, and Notices."""

    _STATUS_ACTIVE_INTERVAL_MS = 1_000
    _STATUS_IDLE_INTERVAL_MS = 30_000
    _SAVE_ACTIVE_INTERVAL_MS = 3_000
    _SAVE_IDLE_INTERVAL_MS = 30_000
    _MAINTENANCE_ACTIVE_INTERVAL_MS = 60_000
    _MAINTENANCE_IDLE_INTERVAL_MS = 300_000

    tasks_updated = Signal()
    task_changed = Signal(object)
    notices_changed = Signal()
    status_changed = Signal()
    engine_updates_changed = Signal(object)
    bulk_changed = Signal()
    library_changed = Signal()
    subscriptions_changed = Signal()
    update_action_requested = Signal()
    toast_requested = Signal(str)
    persistence_state_changed = Signal(dict)

    def __init__(self, settings: Settings, *, start_in_tray: bool = False, resume_restored: bool = False,
                 parent: QObject | None = None):
        super().__init__(parent)
        self.s = settings
        self.unattended = bool(start_in_tray)
        self._resume_restored = bool(resume_restored)
        self._exit_saved = False
        self._shut = False
        self._tasks_dirty_flag = False
        self._progress_dirty_flag = False
        self._last_save_at = 0.0
        self._tasks_readonly = False
        self._tasks_lock_error = ""
        self._archive_error = ""
        self._save_error = ""
        self._saved_text: str | None = None
        self._sub_lock = threading.RLock()
        self._auto_ids: set[str] = set()
        self._auto_rule_done: set[str] = set()
        self._new_src_of: dict[str, str] = {}
        self._sub_done: set[str] = set()
        self._update_info: dict | None = None
        self._notifications: list[StudioNotice] = []
        self._unread_notice_count_cache: int | None = 0
        self._next_notice_id = 1
        self._bulk_store: BulkQueue | None = None
        self._bulk_dispatcher: BulkDispatcher | None = None
        self._bulk_init_attempted = False
        self._bulk_summary_data: dict = {}
        self._health_thread: HealthWorker | None = None
        self._proxy_manager = None
        self._started_at = time.time()
        self._npolicy: NotifyPolicy | None = None
        self._idle_status_settled_flag = False
        self._last_task_statuses: dict[str, str] = {}
        self._tasks_updated_pending = False
        self._settings_save_pending = False

        self._tasks_updated_timer = QTimer(self)
        self._tasks_updated_timer.setSingleShot(True)
        self._tasks_updated_timer.setInterval(180)
        self._tasks_updated_timer.timeout.connect(self._flush_tasks_updated)

        self._settings_save_timer = QTimer(self)
        self._settings_save_timer.setSingleShot(True)
        self._settings_save_timer.setInterval(300)
        self._settings_save_timer.timeout.connect(self._flush_debounced_settings)

        self.bridge = _Bridge(self)
        self.bridge.changed.connect(self._on_task_changed, Qt.QueuedConnection)
        self.bridge.update_info.connect(self._on_update_info, Qt.QueuedConnection)
        self.bridge.notice.connect(self._on_sched_notice, Qt.QueuedConnection)
        self.bridge.local.connect(self._on_local_problem, Qt.QueuedConnection)
        self.bridge.local_over.connect(self._on_local_over, Qt.QueuedConnection)
        self.bridge.engines_updated.connect(self._on_engines_updated, Qt.QueuedConnection)
        self.bridge.platform_state.connect(self._on_platform_state, Qt.QueuedConnection)
        self.bridge.bulk_summary.connect(self._on_bulk_summary, Qt.QueuedConnection)
        self.bridge.health.connect(self._on_sched_health, Qt.QueuedConnection)
        self.bridge.library_changed.connect(self._on_bridge_library_changed, Qt.QueuedConnection)
        self.bridge.toast.connect(self._on_bridge_toast, Qt.QueuedConnection)

        # Library + AsyncIndexer
        self.library: Library | None = None
        self._indexer: AsyncIndexer | None = None
        self._lib_problem = ""
        self._init_library()

        # Scheduler
        self.sched = Scheduler(
            lambda: (self.s.max_tasks, self.s.limits),
            self.bridge.changed.emit,
            auto_retry=lambda: self.s.auto_retry,
            on_file=self._on_file_saved,
        )
        self.sched.get_download_policy = self.s.download_policy
        self.sched.get_window = lambda: (
            (str(self.s.window_start or "00:00"), str(self.s.window_end or "00:00"))
            if getattr(self.s, "window_enabled", False) else None
        )
        self.sched.check_updates = lambda: bool(getattr(self.s, "auto_update_kernel", False))
        self.sched.on_notice = self.bridge.notice.emit
        self.sched.on_engines_updated = self.bridge.engines_updated.emit
        self.sched.on_local = self.bridge.local.emit
        self.sched.on_local_over = self.bridge.local_over.emit
        self.sched.on_local_text = self.bridge.local_text.emit
        self.sched.get_reserve_gb = lambda: self.s.reserve_gb()
        self.sched.get_out_dir = lambda: str(self.s.out_dir or "")
        self.sched.refresh_spec = self.refresh_spec
        self.sched.get_pacing = lambda p: self.s.ig_pacing_config() if p == Platform.INSTAGRAM.value else None
        self.sched.on_platform_state = self.bridge.platform_state.emit
        self.sched.on_health = self.bridge.health.emit
        self.sched.restore_platform_pauses(self.s.paused_platforms)

        # Subscriptions & Health
        self.subs = SubscriptionStore.load()
        self.health = H.HealthStore.load()
        H.cleanup_probe_dir()

        # Bulk Queue
        self._init_bulk()

        # Restore persisted waits and tasks
        self._saved_waits = self._load_waits()
        if self.s.restore_tasks:
            self._restore_tasks()

        # Background timers (coalesced & backed off when scheduler has 0 running/queued tasks)
        self._status_timer = QTimer(self)
        self._status_timer.setTimerType(Qt.CoarseTimer)
        self._status_timer.setInterval(self._STATUS_ACTIVE_INTERVAL_MS)
        self._status_timer.timeout.connect(self._on_status_tick)

        self._save_timer = QTimer(self)
        self._save_timer.setTimerType(Qt.CoarseTimer)
        self._save_timer.setInterval(self._SAVE_ACTIVE_INTERVAL_MS)
        self._save_timer.timeout.connect(self._save_tasks)

        # Coalesce subscription auto-refresh into _health_timer's maintenance tick while keeping
        # _auto_timer as a dormant QTimer attribute for backwards compatibility.
        self._auto_timer = QTimer(self)
        self._auto_timer.setTimerType(Qt.VeryCoarseTimer)
        self._auto_timer.setInterval(self._MAINTENANCE_IDLE_INTERVAL_MS)
        self._auto_timer.timeout.connect(self._auto_sub_tick)

        self._health_timer = QTimer(self)
        self._health_timer.setTimerType(Qt.VeryCoarseTimer)
        self._health_timer.setInterval(self._MAINTENANCE_ACTIVE_INTERVAL_MS)
        self._health_timer.timeout.connect(self._on_maintenance_tick)

        self._update_timer = QTimer(self)
        self._update_timer.setSingleShot(True)
        self._update_timer.setInterval(2500)
        self._update_timer.timeout.connect(self.check_engine_updates)
        if self.s.check_updates:
            self._update_timer.start()

        has_running, has_queued = self._scheduler_activity_flags()
        sched_paused = bool(getattr(getattr(self, "sched", None), "paused", False))
        if not has_running and not (has_queued and not sched_paused):
            self._idle_status_settled_flag = True
        self._sync_polling_cadence(has_running=has_running, has_queued=has_queued)

    # ------------------------------------------------------------------ timer cadence & dirty flags
    @property
    def _tasks_dirty(self) -> bool:
        return self._tasks_dirty_flag

    @_tasks_dirty.setter
    def _tasks_dirty(self, value: bool) -> None:
        flag = bool(value)
        self._tasks_dirty_flag = flag
        if flag and not self._exit_saved and not self._shut:
            self._arm_save_timer()

    @property
    def _progress_dirty(self) -> bool:
        return self._progress_dirty_flag

    @_progress_dirty.setter
    def _progress_dirty(self, value: bool) -> None:
        flag = bool(value)
        self._progress_dirty_flag = flag
        if flag and not self._exit_saved and not self._shut:
            self._arm_save_timer()

    @property
    def _idle_status_settled(self) -> bool:
        return self._idle_status_settled_flag

    @_idle_status_settled.setter
    def _idle_status_settled(self, value: bool) -> None:
        flag = bool(value)
        self._idle_status_settled_flag = flag
        if not flag and not self._exit_saved and not self._shut:
            self._arm_status_timer()

    def _all_timers(self) -> tuple[QTimer, ...]:
        timers: list[QTimer] = []
        for attr in (
            "_status_timer",
            "_save_timer",
            "_auto_timer",
            "_health_timer",
            "_update_timer",
            "_tasks_updated_timer",
            "_settings_save_timer",
        ):
            tmr = getattr(self, attr, None)
            if tmr is not None:
                timers.append(tmr)
        return tuple(timers)

    def _stop_all_timers(self) -> None:
        for t in self._all_timers():
            try:
                if t.isActive():
                    t.stop()
            except (RuntimeError, TypeError):
                _log.debug("停止后台定时器失败", exc_info=True)

    def _scheduler_activity_flags(self) -> tuple[bool, bool]:
        sched = getattr(self, "sched", None)
        tasks = getattr(sched, "tasks", None) if sched is not None else None
        if not tasks:
            return False, False
        has_running = False
        has_queued = False
        for t in list(tasks.values()):
            st = getattr(t, "status", "")
            if st == RUNNING:
                has_running = True
                if has_queued:
                    break
            elif st == QUEUED:
                has_queued = True
                if has_running:
                    break
        return has_running, has_queued

    def _has_active_or_unpaused_tasks(self) -> bool:
        sched = getattr(self, "sched", None)
        tasks = getattr(sched, "tasks", None) if sched is not None else None
        if not tasks:
            return False
        sched_paused = bool(getattr(sched, "paused", False))
        paused_plats: set[str] = set()
        paused_fn = getattr(sched, "paused_platforms", None)
        if callable(paused_fn):
            try:
                raw_pp = paused_fn()
                if isinstance(raw_pp, dict):
                    paused_plats = {str(k) for k, v in raw_pp.items() if v}
                elif isinstance(raw_pp, (set, list, tuple, frozenset)):
                    paused_plats = {str(k) for k in raw_pp if k}
            except Exception:
                paused_plats = set()
        for t in list(tasks.values()):
            st = getattr(t, "status", "")
            if st == RUNNING:
                return True
            if st == QUEUED and not sched_paused:
                plat = str(getattr(getattr(t, "spec", None), "platform", "") or "")
                if plat not in paused_plats:
                    return True
        return False

    def _wake_status_if_active(self) -> None:
        status_tmr = getattr(self, "_status_timer", None)
        tmr_active = False
        if status_tmr is not None:
            try:
                tmr_active = bool(status_tmr.isActive())
            except (RuntimeError, TypeError):
                tmr_active = False
        if self._has_active_or_unpaused_tasks() or tmr_active:
            self._idle_status_settled = False

    def _has_scheduled_subscriptions(self) -> bool:
        subs = getattr(self, "subs", None)
        if not subs:
            return False
        global_hours = int(getattr(self.s, "sub_auto_hours", 0) or 0)
        for s in list(subs):
            if getattr(s, "paused", False):
                continue
            hours = int(getattr(s, "interval_hours", 0) or global_hours or 0)
            if hours > 0:
                return True
        return False

    def _arm_status_timer(self) -> None:
        tmr = getattr(self, "_status_timer", None)
        if tmr is None or self._shut or self._exit_saved:
            return
        try:
            if tmr.interval() != self._STATUS_ACTIVE_INTERVAL_MS:
                tmr.setInterval(self._STATUS_ACTIVE_INTERVAL_MS)
            if not tmr.isActive():
                tmr.start()
        except (RuntimeError, TypeError):
            pass

    def _arm_save_timer(self) -> None:
        tmr = getattr(self, "_save_timer", None)
        if tmr is None or self._shut or self._exit_saved:
            return
        try:
            if tmr.interval() != self._SAVE_ACTIVE_INTERVAL_MS:
                tmr.setInterval(self._SAVE_ACTIVE_INTERVAL_MS)
            if not tmr.isActive():
                tmr.start()
        except (RuntimeError, TypeError):
            pass

    def _sync_polling_cadence(
        self,
        *,
        has_running: bool | None = None,
        has_queued: bool | None = None,
    ) -> None:
        if self._shut or self._exit_saved:
            self._stop_all_timers()
            return
        if has_running is None or has_queued is None:
            has_running, has_queued = self._scheduler_activity_flags()
        has_active = bool(has_running or has_queued)
        sched_paused = bool(getattr(getattr(self, "sched", None), "paused", False))
        status_active = bool(has_running or (has_queued and not sched_paused))

        status_tmr = getattr(self, "_status_timer", None)
        if status_tmr is not None:
            try:
                if status_active or not self._idle_status_settled_flag:
                    if status_tmr.interval() != self._STATUS_ACTIVE_INTERVAL_MS:
                        status_tmr.setInterval(self._STATUS_ACTIVE_INTERVAL_MS)
                    if not status_tmr.isActive():
                        status_tmr.start()
                else:
                    if status_tmr.isActive():
                        status_tmr.stop()
                    if status_tmr.interval() != self._STATUS_IDLE_INTERVAL_MS:
                        status_tmr.setInterval(self._STATUS_IDLE_INTERVAL_MS)
            except (RuntimeError, TypeError):
                pass

        save_tmr = getattr(self, "_save_timer", None)
        if save_tmr is not None:
            try:
                if has_active or self._tasks_dirty_flag or self._progress_dirty_flag:
                    if save_tmr.interval() != self._SAVE_ACTIVE_INTERVAL_MS:
                        save_tmr.setInterval(self._SAVE_ACTIVE_INTERVAL_MS)
                    if not save_tmr.isActive():
                        save_tmr.start()
                else:
                    if save_tmr.isActive():
                        save_tmr.stop()
                    if save_tmr.interval() != self._SAVE_IDLE_INTERVAL_MS:
                        save_tmr.setInterval(self._SAVE_IDLE_INTERVAL_MS)
            except (RuntimeError, TypeError):
                pass

        auto_tmr = getattr(self, "_auto_timer", None)
        if auto_tmr is not None:
            try:
                if auto_tmr.isActive():
                    auto_tmr.stop()
                if auto_tmr.interval() != self._MAINTENANCE_IDLE_INTERVAL_MS:
                    auto_tmr.setInterval(self._MAINTENANCE_IDLE_INTERVAL_MS)
            except (RuntimeError, TypeError):
                pass

        health_tmr = getattr(self, "_health_timer", None)
        if health_tmr is not None:
            try:
                maint_ms = (
                    self._MAINTENANCE_ACTIVE_INTERVAL_MS
                    if (has_active or self._has_scheduled_subscriptions())
                    else self._MAINTENANCE_IDLE_INTERVAL_MS
                )
                if health_tmr.interval() != maint_ms:
                    health_tmr.setInterval(maint_ms)
                if not health_tmr.isActive():
                    health_tmr.start()
            except (RuntimeError, TypeError):
                pass

    # ------------------------------------------------------------------ library
    def _init_library(self) -> None:
        try:
            lib_path = library_file()
            lib_existed = lib_path.exists()
            self.library = Library(lib_path)
            if lib_existed:
                ud_mod = _resolve_lazy_export("userdata")
                if ud_mod.check_due():
                    bad = self.library.quick_check()
                    if bad not in ("ok", ""):
                        raise sqlite3.DatabaseError(bad)
                    if bad == "ok":
                        ud_mod.check_passed()
            self._indexer = AsyncIndexer(self.library, root=lambda: self.s.out_dir)
        except (sqlite3.Error, OSError, ValueError, KeyError, TypeError, RuntimeError):
            _log.debug("初始化媒体库失败", exc_info=True)
            if self.library is not None:
                try:
                    close_fn = getattr(self.library, "close_all", None) or self.library.close
                    close_fn()
                except (sqlite3.Error, OSError, RuntimeError):
                    _log.debug("关闭异常媒体库句柄失败", exc_info=True)
            self.library = None
            self._lib_problem = _resolve_lazy_export("damaged_library")(library_file())

    def adopt_library(self, lib: Library) -> None:
        self.library = lib
        self._indexer = AsyncIndexer(lib, root=lambda: self.s.out_dir)
        self._lib_problem = ""
        self.library_changed.emit()

    def _on_bridge_library_changed(self) -> None:
        if self._shut or self._exit_saved:
            return
        self.library_changed.emit()

    def _on_bridge_toast(self, text: str) -> None:
        if self._shut or self._exit_saved:
            return
        self.toast_requested.emit(text)

    def _on_file_saved(self, st: TaskState, status: str, path: str) -> None:
        if self._shut or self._exit_saved or self._indexer is None or st.spec.platform in LONG_PLATFORMS:
            return
        with self._sub_lock:
            is_auto = st.id in self._auto_ids
            src = self._new_src_of.get(st.id, "") if is_auto else ""
        if status == "ok" and is_auto:
            self._indexer.push(path, new=True, src=src)
        else:
            self._indexer.push(path)
        if not self._shut and not self._exit_saved:
            try:
                self.bridge.library_changed.emit()
            except RuntimeError:
                pass

    # ------------------------------------------------------------------ bulk queue
    @staticmethod
    def _bulk_db_path() -> Path:
        return app_dir() / "bulk_queue.sqlite3"

    def _init_bulk(self) -> None:
        if self._bulk_db_path().exists():
            self._ensure_bulk()

    def _ensure_bulk(self) -> BulkQueue | None:
        if self._bulk_store is not None:
            return self._bulk_store
        if self._shut or self._exit_saved or self._bulk_init_attempted:
            return None
        self._bulk_init_attempted = True
        try:
            bq_cls = _resolve_lazy_export("BulkQueue")
            bd_cls = _resolve_lazy_export("BulkDispatcher")
            self._bulk_store = bq_cls()
            self._bulk_dispatcher = bd_cls(
                self._bulk_store,
                self.sched,
                on_summary=self.bridge.bulk_summary.emit,
                pacing=lambda p: getattr(self.s, "bulk_pacing", {}).get(p),
            )
            self._bulk_dispatcher.start()
        except (sqlite3.Error, OSError, ValueError, KeyError, TypeError, RuntimeError):
            _log.exception("初始化 BulkDispatcher 失败")
            if self._bulk_store is not None:
                try:
                    self._bulk_store.close()
                except (sqlite3.Error, OSError, RuntimeError):
                    _log.debug("清理失败的批量队列连接失败", exc_info=True)
            self._bulk_store = None
            self._bulk_dispatcher = None
        return self._bulk_store

    @property
    def bulk_queue(self) -> BulkQueue | None:
        return self._ensure_bulk()

    @property
    def bulk_dispatcher(self) -> BulkDispatcher | None:
        self._ensure_bulk()
        return self._bulk_dispatcher

    def bulk_batches(self) -> list[dict]:
        if self._bulk_store is None:
            if not self._bulk_db_path().exists():
                return []
            if self._ensure_bulk() is None:
                return []
        try:
            return self._bulk_store.list_batches(limit=100, offset=0)
        except (sqlite3.Error, OSError, ValueError, RuntimeError):
            _log.debug("读取批量队列批次失败", exc_info=True)
            return []

    def import_bulk_files(self, paths: list[str]) -> int:
        if not paths:
            return 0
        if self._ensure_bulk() is None:
            return 0
        count = 0
        for path in paths:
            try:
                self._bulk_store.import_file(path, name=Path(path).name)
                count += 1
            except (OSError, sqlite3.Error, csv.Error, ValueError, KeyError, TypeError, RuntimeError) as exc:
                self.notify(f"导入 {Path(path).name} 失败：{exc}", title="批量导入", level="warn")
        if count:
            self.bulk_changed.emit()
            if self._bulk_dispatcher is not None:
                self._bulk_dispatcher.wake()
            self.notify(f"已添加 {count} 个批量链接文件到后台整理队列", title="批量导入")
        return count

    def pause_bulk_batch(self, batch_id: str) -> None:
        if self._bulk_store is None and (not self._bulk_db_path().exists() or self._ensure_bulk() is None):
            return
        try:
            tids = self._bulk_store.pause_batch(batch_id) or ()
            for tid in tids:
                self.sched.pause(tid)
            if self._bulk_dispatcher is not None:
                self._bulk_dispatcher.action(batch_id, "pause")
            self._idle_status_settled = False
            self.bulk_changed.emit()
            self.tasks_updated.emit()
        except (sqlite3.Error, OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
            self.toast_requested.emit(f"暂停批次失败：{exc}")

    def resume_bulk_batch(self, batch_id: str) -> None:
        if self._bulk_store is None and (not self._bulk_db_path().exists() or self._ensure_bulk() is None):
            return
        try:
            tids = self._bulk_store.resume_batch(batch_id) or ()
            for tid in tids:
                self.sched.resume(tid)
            if self._bulk_dispatcher is not None:
                self._bulk_dispatcher.action(batch_id, "resume")
            self._idle_status_settled = False
            self.bulk_changed.emit()
            self.tasks_updated.emit()
        except (sqlite3.Error, OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
            self.toast_requested.emit(f"恢复批次失败：{exc}")

    def retry_bulk_batch(self, batch_id: str) -> int:
        if self._bulk_store is None and (not self._bulk_db_path().exists() or self._ensure_bulk() is None):
            return 0
        try:
            n = int(self._bulk_store.retry_failed(batch_id) or 0)
            self._bulk_store.resume_batch(batch_id)
            if self._bulk_dispatcher is not None:
                self._bulk_dispatcher.action(batch_id, "retry")
            self._idle_status_settled = False
            self.bulk_changed.emit()
            self.toast_requested.emit(f"已重新排队批次内 {n} 个失败链接" if n else "该批次暂无失败记录")
            return n
        except (sqlite3.Error, OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
            self.toast_requested.emit(f"重试批次失败：{exc}")
            return 0

    def cancel_bulk_batch(self, batch_id: str) -> None:
        if self._bulk_store is None and (not self._bulk_db_path().exists() or self._ensure_bulk() is None):
            return
        try:
            if self._bulk_dispatcher is not None:
                self._bulk_dispatcher.action(batch_id, "cancel")
            tids = self._bulk_store.cancel_batch(batch_id) or ()
            for tid in tids:
                self.sched.cancel(tid)
            self._idle_status_settled = False
            self.bulk_changed.emit()
            self.tasks_updated.emit()
        except (sqlite3.Error, OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
            self.toast_requested.emit(f"取消批次失败：{exc}")

    def delete_bulk_batch(self, batch_id: str) -> bool:
        if self._bulk_store is None and (not self._bulk_db_path().exists() or self._ensure_bulk() is None):
            return False
        try:
            batch = self._bulk_store.get_batch(batch_id)
            if batch is None:
                return False
            if int(batch.get("claimed", 0) or 0) > 0 or batch.get("status") in ("importing", "ready"):
                self.cancel_bulk_batch(batch_id)
                self.toast_requested.emit("批次尚有活跃条目，已发起取消；待条目结算完成后即可删除批次")
                return False
            ok = bool(self._bulk_store.delete_batch(batch_id))
            if ok:
                self._idle_status_settled = False
                self.bulk_changed.emit()
                self.tasks_updated.emit()
            return ok
        except (sqlite3.Error, OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
            self.toast_requested.emit(f"删除批次失败：{exc}")
            return False

    def remove_tasks(self, task_ids: list[str]) -> None:
        ids = list(task_ids or ())
        if not ids:
            return
        if self._bulk_dispatcher is not None:
            try:
                self._bulk_dispatcher.release_rows(ids)
            except (sqlite3.Error, OSError, ValueError, RuntimeError):
                _log.debug("释放批量队列条目失败", exc_info=True)
        for tid in ids:
            self.sched.remove(tid)
            self._last_task_statuses.pop(tid, None)
        self._tasks_dirty = True
        if self._tasks_readonly:
            self._stage_readonly_delta()
        self._wake_status_if_active()
        self._emit_tasks_updated_now()
        self.status_changed.emit()

    def cancel_bulk_batches(self, batch_ids: list[str]) -> int:
        if self._bulk_store is None and (not self._bulk_db_path().exists() or self._ensure_bulk() is None):
            return 0
        cnt = 0
        for bid in list(batch_ids or ()):
            batch = self._bulk_store.get_batch(bid)
            if batch is None or batch.get("status") not in ("importing", "ready", "paused"):
                continue
            self.cancel_bulk_batch(bid)
            cnt += 1
        return cnt

    def delete_bulk_batches(self, batch_ids: list[str]) -> tuple[int, int]:
        """Delete finished/canceled batches and cancel active ones. Returns (deleted, canceled_pending)."""
        if self._bulk_store is None and (not self._bulk_db_path().exists() or self._ensure_bulk() is None):
            return 0, 0
        deleted, canceled_pending = 0, 0
        for bid in list(batch_ids or ()):
            batch = self._bulk_store.get_batch(bid)
            if batch is None:
                continue
            if int(batch.get("claimed", 0) or 0) > 0 or batch.get("status") in ("importing", "ready"):
                self.cancel_bulk_batch(bid)
                canceled_pending += 1
                continue
            if self._bulk_store.delete_batch(bid):
                deleted += 1
        if deleted or canceled_pending:
            self.bulk_changed.emit()
            self.tasks_updated.emit()
        return deleted, canceled_pending

    def delete_archive_records(self, keys: list[str]) -> int:
        n = _resolve_lazy_export("delete_archive_entries")(keys)
        if n:
            self.tasks_updated.emit()
        return n

    def clear_archive_records(self) -> int:
        n = _resolve_lazy_export("clear_archive")()
        if n:
            self.tasks_updated.emit()
        return n

    # ------------------------------------------------------------------ task admission
    def analyse_text(self, text: str) -> dict:
        """Analyze raw user input locally (zero network calls) for live preview."""
        raw = str(text or "").strip()
        if not raw:
            return {
                "count": 0, "candidates": [], "platforms": [],
                "needs_netdisk_code": False, "has_bt": False,
                "unpack_passwords": (), "ed2k_links": (), "restored_count": 0,
            }
        from ...core.share_extract import extract_ed2k_links

        candidates = _resolve_lazy_export("candidates_from_text")(raw, revision=1)
        analysis = _resolve_lazy_export("analyse_input")(candidates, ())
        platforms = []
        needs_code = False
        has_bt = False
        unpack_pwds: list[str] = []
        restored_cnt = 0
        for c in candidates:
            if c.platform not in platforms:
                platforms.append(c.platform)
            if c.platform in ALL_NETDISK_SET:
                needs_code = True
            if c.platform == "bt":
                has_bt = True
            upwd = getattr(c, "unpack_password", "")
            if upwd and upwd not in unpack_pwds:
                unpack_pwds.append(upwd)
            if getattr(c, "restored_from", ""):
                restored_cnt += 1
        ed2k = extract_ed2k_links(raw)
        from ...core.url_semantics import parse_url_semantics
        sem_notes: list[str] = []
        for c in candidates[:3]:
            sem = parse_url_semantics(c.raw_url or c.url)
            if not sem.summary and c.url:
                sem = parse_url_semantics(c.url)
            if sem.summary and sem.summary not in sem_notes:
                sem_notes.append(sem.summary)
        return {
            "count": len(candidates),
            "analysis": analysis,
            "candidates": candidates,
            "platforms": platforms,
            "needs_netdisk_code": needs_code,
            "has_bt": has_bt,
            "unpack_passwords": tuple(unpack_pwds),
            "ed2k_links": ed2k,
            "restored_count": restored_cnt,
            "semantic_summary": " · ".join(sem_notes[:2]),
        }

    def admit_text(self, text: str, *, images: bool = True, videos: bool = True, audios: bool = False,
                   documents: bool = False, captions: bool = False, stop_on_existing: int = 0,
                   max_items: int = 0, max_height: int | None = None, access_code: str = "",
                   bt_speed_cap_kb: int = 0, youtube_subtitles: dict | None = None,
                   selected_fids: list[str] | None = None,
                   admissions: list[TaskAdmission] | None = None) -> tuple[int, int, list[str]]:
        """Parse input text/URLs and enqueue valid tasks into Scheduler.

        Preserves per-block multi-line access codes & unpack passwords on mixed netdisk inputs.
        Returns (added_count, duplicate_count, errors). When requested, append the
        scheduler's atomic ownership observations for callers that offer task navigation.
        """
        rep = self.admit_text_detailed(
            text,
            images=images,
            videos=videos,
            audios=audios,
            documents=documents,
            captions=captions,
            stop_on_existing=stop_on_existing,
            max_items=max_items,
            max_height=max_height,
            access_code=access_code,
            bt_speed_cap_kb=bt_speed_cap_kb,
            youtube_subtitles=youtube_subtitles,
            selected_fids=selected_fids,
            admissions=admissions,
        )
        return int(rep["added"]), int(rep["duplicates"]), list(rep["errors"])

    @staticmethod
    def redact_capture_error(message: str) -> str:
        """Mask tokens, passwords, extraction codes, and URL userinfo inside user-facing capture errors."""
        import re as _re

        s = str(message or "")
        if not s:
            return ""
        s = _re.sub(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^/\s:@]+:[^/\s@]+)@", r"\1***@", s)
        s = _re.sub(
            r"(?i)([?&#])(token|access_token|refresh_token|auth|authorization|api_key|apikey|key|secret|sig|signature|cookie|session|pwd|pass|passcode|password|code)=([^&\s#]+)",
            r"\1\2=***",
            s,
        )
        s = _re.sub(
            r"(?i)(提取码|访问码|密码|解压码|解压密码|口令|passcode|password|token|secret)\s*([:：=])\s*([^\s,，;；\)\]]+)",
            r"\1\2***",
            s,
        )
        return s

    def admit_text_detailed(
        self,
        text: str,
        *,
        images: bool = True,
        videos: bool = True,
        audios: bool = False,
        documents: bool = False,
        captions: bool = False,
        stop_on_existing: int = 0,
        max_items: int = 0,
        max_height: int | None = None,
        access_code: str = "",
        bt_speed_cap_kb: int = 0,
        youtube_subtitles: dict | None = None,
        selected_fids: list[str] | None = None,
        admissions: list[TaskAdmission] | None = None,
    ) -> dict:
        """Structured line-by-line capture admission report (B05) backed by atomic Scheduler.admit."""
        import re as _re

        orig_text = str(text or "")
        raw = orig_text.strip()
        if not raw:
            return {
                "added": 0,
                "duplicates": 0,
                "failed": 0,
                "errors": [],
                "line_receipts": [],
                "failed_blocks": [],
                "no_valid_url": True,
            }
        from ...core.share_extract import _NETDISK_PLATFORMS, deobfuscate_share_text, extract_ed2k_links
        from ...core.url_semantics import normalize_mirror_and_clean_url, parse_url_semantics
        from ...engines.netdisk import text_unpack_pwd

        scheme_re = _re.compile(r"(?:[a-zA-Z][a-zA-Z0-9+.-]*://|magnet:\?)", _re.I)
        netdisk_plats = _NETDISK_PLATFORMS
        norm_for_lines = deobfuscate_share_text(orig_text)
        orig_lines = orig_text.splitlines()
        norm_lines = norm_for_lines.splitlines()
        work_lines = orig_lines if len(orig_lines) == len(norm_lines) and orig_lines else (norm_lines or [raw])

        candidates = list(_resolve_lazy_export("candidates_from_text")(orig_text, revision=1))
        cand_items: list[tuple[int, str, str, str, str, str]] = []
        if candidates:
            for c in candidates:
                ln1 = int(getattr(c.source, "physical_lines", (1, 1))[0] or 1)
                cand_items.append(
                    (
                        ln1,
                        c.url or c.raw_url,
                        c.raw_url,
                        getattr(c.source, "excerpt", "") or "",
                        getattr(c, "unpack_password", "") or "",
                        c.platform,
                    )
                )
        else:
            urls = _router.extract_urls(orig_text)
            if not urls and "magnet:?" in orig_text.lower():
                urls = [line.strip() for line in work_lines if "magnet:?" in line.lower()]
            for u in urls:
                ln1 = next((idx + 1 for idx, ln in enumerate(work_lines) if u in ln), 1)
                cand_items.append((ln1, u, u, u, "", ""))

        cand_line_set: set[int] = {
            max(0, min(len(work_lines) - 1, ln1 - 1)) for ln1, *_rest in cand_items
        }
        claimed_lines: set[int] = set()
        cand_blocks: list[str] = []
        for ln1, _eu, _ru, _ex, _up, cplat in cand_items:
            ln0 = max(0, min(len(work_lines) - 1, ln1 - 1))
            b_idxs: list[int] = [ln0]
            claimed_lines.add(ln0)
            if (
                ln0 > 0
                and (ln0 - 1) not in cand_line_set
                and (ln0 - 1) not in claimed_lines
                and work_lines[ln0 - 1].strip()
                and not scheme_re.search(work_lines[ln0 - 1])
                and (
                    text_pwd(work_lines[ln0 - 1])
                    or text_unpack_pwd(work_lines[ln0 - 1])
                    or (
                        cplat in netdisk_plats
                        and any(k in work_lines[ln0 - 1] for k in ("分享", "网盘", "链接", "复制这段"))
                    )
                )
            ):
                b_idxs.insert(0, ln0 - 1)
                claimed_lines.add(ln0 - 1)
            for step in (1, 2):
                nxt = ln0 + step
                if (
                    nxt < len(work_lines)
                    and nxt not in cand_line_set
                    and nxt not in claimed_lines
                    and work_lines[nxt].strip()
                    and not scheme_re.search(work_lines[nxt])
                    and (text_pwd(work_lines[nxt]) or text_unpack_pwd(work_lines[nxt]))
                ):
                    b_idxs.append(nxt)
                    claimed_lines.add(nxt)
                else:
                    break
            cand_blocks.append("\n".join(work_lines[k] for k in b_idxs))

        netdisk_count = sum(1 for c in candidates if c.platform in netdisk_plats)
        manual_code = (access_code or "").strip()
        single_fallback_code = text_pwd(raw) if netdisk_count <= 1 and len(cand_items) == 1 else ""

        added, dup = 0, 0
        errors: list[str] = []
        receipts_with_order: list[tuple[int, dict]] = []
        failed_blocks: list[str] = []
        seen_keys: set[str] = set()

        def _record_fail(line_no_1: int, block_text: str, raw_reason: str, plat_tag: str = "invalid") -> None:
            safe_reason = self.redact_capture_error(raw_reason)
            errors.append(safe_reason)
            if block_text.strip():
                failed_blocks.append(block_text)
            receipts_with_order.append(
                (
                    line_no_1,
                    {
                        "line_no": line_no_1,
                        "status": "failed",
                        "platform": plat_tag,
                        "task_id": "",
                        "reason": safe_reason,
                        "raw_block": block_text,
                    },
                )
            )

        for idx, (ln1, eff_url, raw_url, excerpt, unpack_pwd, _cplat) in enumerate(cand_items):
            block_text = cand_blocks[idx]
            unwrapped = normalize_mirror_and_clean_url(_router.unwrap_share_url(eff_url or raw_url))
            raw_clean = normalize_mirror_and_clean_url(_router.unwrap_share_url(raw_url or eff_url))
            sem_raw = parse_url_semantics(raw_clean)
            sem_unw = parse_url_semantics(unwrapped)
            bili_part = sem_unw.bili_part or sem_raw.bili_part
            yt_start_s = sem_unw.yt_start_seconds or sem_raw.yt_start_seconds
            r = _router.safe_classify(unwrapped)
            if r.platform == Platform.BT and not bt_enabled():
                _record_fail(ln1, block_text, BT_REMOVED_MESSAGE, "bt")
                continue
            if r.platform == Platform.UNKNOWN:
                if unwrapped != raw_url and not (eff_url or "").startswith("magnet:"):
                    _record_fail(
                        ln1,
                        block_text,
                        f"该二维码/跳转链接未指向受支持的有效网址：{self.redact_capture_error(unwrapped)[:72]}",
                        "unknown",
                    )
                    continue
                low_u = unwrapped.lower()
                if not low_u.startswith(("http://", "https://")):
                    _record_fail(
                        ln1,
                        block_text,
                        f"无法识别的链接：{self.redact_capture_error(unwrapped)[:72]}",
                        "unknown",
                    )
                    continue
                cached = _resolve_lazy_export("_sites").match_cached(unwrapped)
                if cached is not None and cached.verdict in ("unsupported", "broken", "login", "owned"):
                    _record_fail(
                        ln1,
                        block_text,
                        cached.reason or f"不支持的网站：{self.redact_capture_error(unwrapped)[:72]}",
                        "sites",
                    )
                    continue
                plat = "sites"
                kind = "single"
                target_url = unwrapped
            else:
                plat = r.platform.value
                kind = r.kind.value
                target_url = r.url or unwrapped
                if plat in netdisk_plats:
                    from urllib.parse import parse_qsl, urlsplit

                    line_code = (
                        pwd_from_query(unwrapped)
                        or pwd_from_query(raw_url)
                        or text_pwd(block_text)
                        or text_pwd(excerpt)
                    )
                    existing_q_pwd = next(
                        (
                            v.strip()
                            for k, v in parse_qsl(urlsplit(target_url).query, keep_blank_values=False)
                            if k.lower() in ("pwd", "pass", "passcode", "password", "code") and v.strip()
                        ),
                        "",
                    )
                    if manual_code:
                        if manual_code != existing_q_pwd:
                            target_url = _resolve_lazy_export("apply_netdisk_code")(target_url, manual_code)
                    else:
                        eff_code = line_code or single_fallback_code
                        if eff_code and not existing_q_pwd:
                            target_url = _resolve_lazy_export("apply_netdisk_code")(target_url, eff_code)

            key = _resolve_lazy_export("link_key")(target_url)
            if admissions is None and (key in seen_keys or self.sched.find_active(target_url) is not None):
                dup += 1
                existing_st = self.sched.find_active(target_url)
                receipts_with_order.append(
                    (
                        ln1,
                        {
                            "line_no": ln1,
                            "status": "duplicate",
                            "platform": plat,
                            "task_id": existing_st.spec.id if existing_st is not None else "",
                            "reason": "已在队列中",
                            "raw_block": block_text,
                        },
                    )
                )
                continue

            eff_max = None if (plat in netdisk_plats and not max_items) else (int(max_items) if max_items else None)
            opts = TaskOptions(
                images=bool(images),
                videos=bool(videos),
                audios=bool(audios),
                documents=bool(documents),
                captions=bool(captions),
                stop_on_existing=int(stop_on_existing or 0),
                max_items=eff_max,
                max_height=self.s.max_height_for(plat) if max_height is None else int(max_height),
                max_file_mb=self.s.file_size_cap(),
                min_free_mb=int(self.s.reserve_gb() * 1024),
                sleep=float(self.s.sleep.get(plat, 1.0)),
                file_workers=int(self.s.file_workers or 1),
                chunks=max(1, int(getattr(self.s, "chunks_per_file", 1) or 1)),
                speed_limit_kb=int(bt_speed_cap_kb or getattr(self.s, "speed_limit_kb", 0) or 0),
            )
            media_meta: dict = {}
            if plat in netdisk_plats and selected_fids:
                media_meta["selected_fids"] = [str(x) for x in selected_fids if str(x)]
            if unpack_pwd:
                media_meta["unpack_password"] = unpack_pwd
                try:
                    from ...core import settings as _settings_mod
                    from ...core.automation_rules import PasswordVaultStore

                    PasswordVaultStore(_settings_mod.app_dir()).remember(
                        unpack_pwd,
                        label="capture",
                        platform=plat,
                    )
                except Exception:
                    _log.debug("持久化解压密码失败", exc_info=True)
            if bili_part:
                media_meta["bili_part"] = bili_part
            if yt_start_s:
                media_meta["yt_start_s"] = yt_start_s
            if media_meta:
                opts.media = media_meta
            if plat == "youtube":
                opts.yt = self.s.yt_options()
                if kind == "single" and isinstance(youtube_subtitles, dict):
                    from ...core.youtube_subtitles import video_id

                    if video_id(target_url) == youtube_subtitles.get("video_id"):
                        opts.youtube_subtitles = copy.deepcopy(youtube_subtitles)
            spec = TaskSpec(
                url=target_url,
                platform=plat,
                kind=kind,
                out_dir=self.s.out_dir,
                cookies=self.s.cookie_spec(plat),
                proxy=self.s.proxy_for(plat),
                options=opts,
            )
            if plat == "bt":
                from ...core.settings import refresh_bt_spec

                refresh_bt_spec(spec, self.s)
                if bt_speed_cap_kb > 0:
                    spec.options.bt["down_kb"] = int(bt_speed_cap_kb)

            try:
                if hasattr(self.sched, "admit"):
                    admission = self.sched.admit(spec, priority=PRIORITY_NORMAL)
                    if admissions is not None:
                        admissions.append(admission)
                    if not admission.created:
                        dup += 1
                        seen_keys.add(key)
                        receipts_with_order.append(
                            (
                                ln1,
                                {
                                    "line_no": ln1,
                                    "status": "duplicate",
                                    "platform": plat,
                                    "task_id": admission.task_id,
                                    "reason": "已在队列中",
                                    "raw_block": block_text,
                                },
                            )
                        )
                        continue
                    admitted_task_id = admission.task_id
                else:
                    st = self.sched.add(spec, priority=PRIORITY_NORMAL)
                    admitted_task_id = getattr(getattr(st, "spec", spec), "id", spec.id)
            except Exception as exc:
                _record_fail(ln1, block_text, f"入队失败：{exc}", plat)
                continue

            seen_keys.add(key)
            added += 1
            receipts_with_order.append(
                (
                    ln1,
                    {
                        "line_no": ln1,
                        "status": "added",
                        "platform": plat,
                        "task_id": admitted_task_id,
                        "reason": "已加入队列",
                        "raw_block": block_text,
                    },
                )
            )

        # Scan unclaimed non-empty physical lines (eD2k, unsupported schemes like ftp://, or invalid non-URL lines)
        i = 0
        while i < len(work_lines):
            if i in claimed_lines or not work_lines[i].strip():
                i += 1
                continue
            u_idxs = [i]
            claimed_lines.add(i)
            for step in (1, 2):
                nxt = i + step
                if (
                    nxt < len(work_lines)
                    and nxt not in claimed_lines
                    and nxt not in cand_line_set
                    and work_lines[nxt].strip()
                    and not scheme_re.search(work_lines[nxt])
                    and (text_pwd(work_lines[nxt]) or text_unpack_pwd(work_lines[nxt]))
                ):
                    u_idxs.append(nxt)
                    claimed_lines.add(nxt)
                else:
                    break
            ublock = "\n".join(work_lines[k] for k in u_idxs)
            first_ln = work_lines[i].strip()
            ed2ks = extract_ed2k_links(ublock)
            if ed2ks:
                _record_fail(
                    i + 1,
                    ublock,
                    f"检测到暂不支持的 eD2k 电驴链接（请使用专用 eD2k 客户端）：{self.redact_capture_error(ed2ks[0])[:72]}",
                    "ed2k",
                )
            elif scheme_re.search(first_ln):
                _record_fail(
                    i + 1,
                    ublock,
                    f"不支持的链接协议或格式：{self.redact_capture_error(first_ln)[:72]}",
                    "unsupported_scheme",
                )
            else:
                _record_fail(
                    i + 1,
                    ublock,
                    f"未检测到有效网址（请使用 https://… 或 magnet:?…）：{self.redact_capture_error(first_ln)[:60]}",
                    "no_url",
                )
            i += 1

        receipts_with_order.sort(key=lambda pair: pair[0])
        line_receipts = [item for _ln, item in receipts_with_order]

        if added:
            self._tasks_dirty = True
            if self._tasks_readonly:
                self._stage_readonly_delta()
            self._idle_status_settled = False
            self._sync_polling_cadence()
            self.tasks_updated.emit()
            self.status_changed.emit()
            paused_map = self.sched.paused_platforms()
            paused_hit = sorted(
                {
                    PF.label(p) if PF.is_known(p) else p
                    for p in paused_map
                    if any(t.spec.platform == p for t in self.sched.tasks.values())
                }
            )
            if paused_hit:
                self.toast_requested.emit(f"注意：{', '.join(paused_hit)} 已暂停，可在传输页恢复")
            elif self.sched.paused:
                self.toast_requested.emit("已加入队列（队列已暂停，可在顶栏或传输页恢复）")

        return {
            "added": added,
            "duplicates": dup,
            "failed": len(failed_blocks),
            "errors": errors,
            "line_receipts": line_receipts,
            "failed_blocks": failed_blocks,
            "no_valid_url": len(cand_items) == 0,
        }

    def import_torrents(self, paths: list[str]) -> tuple[int, int, list[str]]:
        if not bt_enabled():
            return 0, 0, ["未开启内置 BT 开关或当前为精简版"]
        g = globals()
        if "torrent_meta" in g and g["torrent_meta"] is not None:
            tm = g["torrent_meta"]
        elif "TM" in g and g["TM"] is not None:
            tm = g["TM"]
        else:
            tm = _resolve_lazy_export("torrent_meta")
        added, dup = 0, 0
        errs: list[str] = []
        for p in paths:
            try:
                info = tm.read_torrent(str(p))
                magnet = compact_magnet(info)
                tm.store_torrent(str(p))
                a, d, e = self.admit_text(magnet)
                added += a
                dup += d
                errs.extend(e)
            except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
                errs.append(f"{Path(str(p)).name}: {exc}")
        return added, dup, errs

    # ------------------------------------------------------------------ task control
    def set_paused(self, paused: bool) -> None:
        self.sched.set_paused(bool(paused))
        self._wake_status_if_active()
        self.status_changed.emit()

    def toggle_paused(self) -> bool:
        target = not bool(self.sched.paused)
        self.set_paused(target)
        return target

    def retry_tasks(self, task_ids: list[str]) -> int:
        count = 0
        for tid in task_ids:
            st = self.sched.tasks.get(tid)
            if st is None or st.status in (RUNNING, QUEUED):
                continue
            try:
                self.refresh_spec(st.spec)
            except (OSError, ValueError, KeyError, TypeError, RuntimeError):
                _log.debug("重试前刷新任务配置失败: %s", tid, exc_info=True)
            try:
                self.sched.retry(tid)
                if st.status == QUEUED:
                    count += 1
            except (OSError, ValueError, KeyError, TypeError, RuntimeError):
                _log.debug("重新排队任务失败: %s", tid, exc_info=True)
        if count:
            self._tasks_dirty = True
            self._idle_status_settled = False
            self._sync_polling_cadence()
            self.tasks_updated.emit()
            self.status_changed.emit()
        return count

    def retry_all_failed(self) -> int:
        ids = [
            tid for tid, st in list(self.sched.tasks.items())
            if st.status in (FAILED, NEED_LOGIN, NEED_VERIFY)
            or (st.status not in (RUNNING, QUEUED) and getattr(st, "login_problem", "") in (NEED_LOGIN, NEED_VERIFY))
        ]
        return self.retry_tasks(ids)

    def clear_finished(self) -> int:
        ids = [
            tid for tid, st in list(self.sched.tasks.items())
            if st.status in (DONE, CANCELED)
        ]
        if not ids:
            return 0
        for tid in ids:
            self.sched.remove(tid)
            self._last_task_statuses.pop(tid, None)
        self._tasks_dirty = True
        if self._tasks_readonly:
            self._stage_readonly_delta()
        self._wake_status_if_active()
        self._emit_tasks_updated_now()
        self.status_changed.emit()
        return len(ids)

    def refresh_spec(self, spec: TaskSpec) -> None:
        if spec.platform == "bt":
            from ...core.errors import UnsupportedError
            from ...core.settings import refresh_bt_spec
            if not bt_enabled():
                raise UnsupportedError("内置 BT 下载已关闭。")
            refresh_bt_spec(spec, self.s)
            return
        spec.out_dir = self.s.out_dir
        spec.proxy = self.s.proxy_for(spec.platform)
        spec.cookies = self.s.cookie_spec(spec.platform)
        if spec.options is not None:
            if spec.options.max_items == 0 and spec.platform in ALL_NETDISK_SET:
                spec.options.max_items = None
            spec.options.max_height = self.s.max_height_for(spec.platform)
            spec.options.max_file_mb = self.s.file_size_cap()
            spec.options.min_free_mb = int(self.s.reserve_gb() * 1024)
            spec.options.sleep = float(self.s.sleep.get(spec.platform, 1.0))
            spec.options.file_workers = int(self.s.file_workers or 1)
            if hasattr(spec.options, "chunks"):
                spec.options.chunks = max(1, int(getattr(self.s, "chunks_per_file", 1) or 1))
            if spec.platform == Platform.YOUTUBE.value:
                spec.options.yt = self.s.yt_options(spec.options.yt)

    def refresh_queued_specs(self) -> None:
        for st in list(self.sched.tasks.values()):
            if st.status == QUEUED:
                try:
                    self.refresh_spec(st.spec)
                except (OSError, ValueError, KeyError, TypeError, RuntimeError):
                    _log.debug("刷新排队任务配置失败: %s", st.id, exc_info=True)
        self.sched.poke()

    # ------------------------------------------------------------------ notifications & callbacks
    @property
    def notifications(self) -> list[StudioNotice]:
        return list(self._notifications)

    def _invalidate_unread_notice_cache(self) -> None:
        self._unread_notice_count_cache = None

    def unread_notice_count(self) -> int:
        cached = self._unread_notice_count_cache
        if cached is not None:
            return cached
        count = sum(1 for n in self._notifications if not n.read)
        self._unread_notice_count_cache = count
        return count

    def mark_notice_read(self, notice_id: int) -> bool:
        changed = False
        for n in self._notifications:
            if n.id == notice_id:
                if not n.read:
                    n.read = True
                    changed = True
                break
        if changed:
            self._invalidate_unread_notice_cache()
            self.notices_changed.emit()
        return changed

    def mark_all_notices_read(self) -> None:
        for n in self._notifications:
            n.read = True
        self._invalidate_unread_notice_cache()
        self.notices_changed.emit()

    def clear_notices(self) -> int:
        removed = len(self._notifications)
        self._notifications.clear()
        self._invalidate_unread_notice_cache()
        if removed:
            self.notices_changed.emit()
        return removed

    def notify(self, text: str, *, title: str = "COZONE", level: str = "info",
               actions: list[tuple[str, Callable[[], None]]] | None = None, key: str = "") -> None:
        if key:
            for existing in self._notifications:
                if existing.key == key:
                    existing.text = text
                    existing.title = title
                    existing.level = level
                    existing.created_at = time.time()
                    existing.read = False
                    if actions is not None:
                        existing.actions = list(actions)
                    self._invalidate_unread_notice_cache()
                    self.notices_changed.emit()
                    return
        n = StudioNotice(
            id=self._next_notice_id,
            title=title or "COZONE",
            text=str(text or ""),
            level=level,
            actions=list(actions or ()),
            key=key,
        )
        self._next_notice_id += 1
        self._notifications.insert(0, n)
        if len(self._notifications) > 200:
            self._notifications = self._notifications[:200]
        self._invalidate_unread_notice_cache()
        self.notices_changed.emit()

    def _dismiss_notice_by_key(self, key: str) -> None:
        if not key:
            return
        before = len(self._notifications)
        self._notifications = [n for n in self._notifications if n.key != key]
        if len(self._notifications) != before:
            self._invalidate_unread_notice_cache()
            self.notices_changed.emit()

    def _on_status_tick(self) -> None:
        if self._exit_saved:
            return
        has_running, has_queued = self._scheduler_activity_flags()
        speed = float(self.sched.total_speed() or 0.0) if (has_running or not self._idle_status_settled_flag) else 0.0
        if not has_running and speed <= 0.0:
            if self._idle_status_settled_flag:
                self._sync_polling_cadence(has_running=has_running, has_queued=has_queued)
                return
            self._idle_status_settled_flag = True
            self._sync_polling_cadence(has_running=has_running, has_queued=has_queued)
        else:
            self._idle_status_settled_flag = False
            self._sync_polling_cadence(has_running=has_running, has_queued=has_queued)
        self.status_changed.emit()

    def _schedule_tasks_updated(self) -> None:
        if self._exit_saved:
            return
        self._tasks_updated_pending = True
        if not self._tasks_updated_timer.isActive():
            self._tasks_updated_timer.start()

    def _emit_tasks_updated_now(self) -> None:
        if self._tasks_updated_timer.isActive():
            self._tasks_updated_timer.stop()
        self._tasks_updated_pending = False
        if not self._exit_saved:
            self.tasks_updated.emit()

    def _flush_tasks_updated(self) -> None:
        if not self._tasks_updated_pending or self._exit_saved:
            self._tasks_updated_pending = False
            return
        self._tasks_updated_pending = False
        self.tasks_updated.emit()

    def save_settings_debounced(self, delay_ms: int = 300) -> None:
        """Coalesce rapid Settings.save() calls onto a single-shot timer (flushed in shutdown)."""
        if self._exit_saved:
            self._flush_debounced_settings(force=True)
            return
        self._settings_save_pending = True
        delay = max(0, int(delay_ms or 0))
        if delay == 0:
            self._flush_debounced_settings()
            return
        self._settings_save_timer.setInterval(delay)
        self._settings_save_timer.start()

    def _flush_debounced_settings(self, *, force: bool = False) -> None:
        if self._settings_save_timer.isActive():
            self._settings_save_timer.stop()
        if not self._settings_save_pending and not force:
            return
        self._settings_save_pending = False
        try:
            self.s.save()
        except (OSError, ValueError, TypeError):
            _log.debug("延迟保存设置失败", exc_info=True)
        if not self._exit_saved and not self._shut:
            self._sync_polling_cadence()

    def _on_task_changed(self, st: TaskState) -> None:
        if self._exit_saved:
            return
        self._idle_status_settled = False
        prev_status = self._last_task_statuses.get(st.id)
        cur_status = st.status
        self._last_task_statuses[st.id] = cur_status
        if len(self._last_task_statuses) > 2000:
            alive = set(self.sched.tasks.keys())
            self._last_task_statuses = {k: v for k, v in self._last_task_statuses.items() if k in alive}
        if cur_status in (RUNNING,):
            self._progress_dirty = True
        else:
            self._tasks_dirty = True
        self._sync_polling_cadence()
        try:
            self._record_subscription_run(st)
        except (OSError, ValueError, KeyError, TypeError, RuntimeError):
            _log.exception("记录订阅更新结果失败")
        if cur_status == DONE and st.id not in self._auto_rule_done:
            self._maybe_run_task_automation(st)
        self.task_changed.emit(st)
        if cur_status == RUNNING and prev_status == RUNNING:
            self._schedule_tasks_updated()
        else:
            self._emit_tasks_updated_now()

    def run_task_automation(self, st: TaskState, *, dry_run: bool = False):
        """Evaluate AutomationRuleEngine for a finished TaskState cleanly (used live & by tests)."""
        from ...core.automation_rules import AutomationRuleEngine, TaskAutomationContext
        from ...core.settings import app_dir

        base = app_dir()
        engine = AutomationRuleEngine(
            base_dir=base,
            ffmpeg_bin=getattr(self.s, "ffmpeg_path", None) or None,
        )
        folder = str(getattr(st, "folder", "") or "")
        file_path = ""
        if folder and os.path.isdir(folder):
            cur_name = os.path.basename(str(getattr(st, "cur_name", "") or ""))
            cand = Path(folder) / cur_name if cur_name else None
            if cand is not None and cand.is_file():
                file_path = str(cand)
        elif folder and os.path.isfile(folder):
            file_path = folder
        media = getattr(getattr(st.spec, "options", None), "media", None) or {}
        extra_pwds = (str(media["unpack_password"]),) if isinstance(media, dict) and media.get("unpack_password") else ()
        ctx = TaskAutomationContext(
            task_id=st.id,
            platform=getattr(st.spec, "platform", ""),
            title=str(getattr(st, "cur_name", "") or getattr(st.spec, "url", "") or st.id),
            url=getattr(st.spec, "url", ""),
            folder=folder,
            file_path=file_path,
            extra_passwords=extra_pwds,
        )
        return engine.execute_task_done(ctx, dry_run=dry_run)

    def _maybe_run_task_automation(self, st: TaskState) -> None:
        from ...core.automation_rules import AutomationRuleStore
        from ...core.settings import app_dir

        try:
            rules = AutomationRuleStore(app_dir()).load()
        except (OSError, ValueError, KeyError, TypeError, RuntimeError):
            _log.debug("读取任务自动化规则失败", exc_info=True)
            return
        if not any(r.enabled for r in rules):
            return
        self._auto_rule_done.add(st.id)

        def _worker() -> None:
            try:
                if self._shut or self._exit_saved:
                    return
                rep = self.run_task_automation(st, dry_run=False)
                if rep.notifications and not self._shut and not self._exit_saved:
                    try:
                        self.bridge.toast.emit(rep.notifications[0])
                    except RuntimeError:
                        pass
            except Exception:
                _log.exception("执行任务自动化规则失败")

        threading.Thread(target=_worker, name=f"og-auto-{st.id[:8]}", daemon=True).start()

    @staticmethod
    def _partial_of(st: TaskState) -> tuple[str, str]:
        if st.error_kind == "need_login":
            return "need_login", f"下载中途需要登录（新增 {st.ok_run} 个文件），列表没有下载完"
        if st.error_kind == "need_verify":
            return "need_verify", f"下载中途需要人工验证（新增 {st.ok_run} 个文件），列表没有下载完"
        if getattr(st, "incomplete", False):
            return "incomplete", f"更新不完整：列表在中途被中断（新增 {st.ok_run} 个文件），下次更新会完整扫描，已下载的不会重下"
        if st.fail > 0:
            return "partial", f"{st.fail} 个文件下载失败（新增 {st.ok_run} 个文件），下次更新会重试"
        return "", ""

    def _record_subscription_run(self, st: TaskState) -> None:
        from ...core.subscriptions import author_folder_name

        if st.unfinished:
            self._sub_done.discard(st.id)
            return
        if st.status not in (DONE, FAILED, NEED_LOGIN, NEED_VERIFY) or st.id in self._sub_done or not len(self.subs):
            return
        self._sub_done.add(st.id)
        sub = self.subs.find(st.spec.url)
        if sub is None:
            return
        if st.folder and (not sub.name or sub.name == sub.ident or getattr(sub, "name_auto", False)):
            author = author_folder_name(st.folder, st.spec.out_dir, st.spec.platform, st.spec.kind)
            if author and author != sub.name:
                sub.name = author
                sub.name_auto = True
        if st.status == DONE:
            kind, err = self._partial_of(st)
            res = self.subs.record_run(
                st.spec.url,
                int(getattr(st, "ok_run", getattr(st, "ok", 0)) or 0),
                st.ended or None,
                error_kind=kind,
                error=err,
                partial=bool(kind),
            )
        else:
            kind = getattr(st, "error_kind", "") or {NEED_LOGIN: "need_login", NEED_VERIFY: "need_verify"}.get(
                st.status, "transient"
            )
            res = self.subs.record_run(
                st.spec.url,
                0,
                st.ended or None,
                ok=False,
                error_kind=kind,
                error=st.message,
            )
        if res is not None:
            self.subscriptions_changed.emit()
            if st.status != DONE and kind != "local" and res.fail_streak == 3:
                self.notify(
                    f"订阅「{res.name or res.ident}」已连续失败 {res.fail_streak} 次，已自动退避",
                    title="订阅异常",
                    level="warn",
                    key=f"sub:streak:{res.key}",
                )

    def _on_update_info(self, info) -> None:
        if isinstance(info, dict):
            self._update_info = info
            self.engine_updates_changed.emit(info)
            newer = [k for k, v in info.items() if isinstance(v, dict) and v.get("update_available")]
            if newer:
                self.notify(
                    f"发现新版本内核：{', '.join(newer)}，可在控制中心更新",
                    title="内核更新",
                    level="warn",
                    actions=[("打开更新器…", self.update_action_requested.emit)],
                    key="update:engines",
                )

    def _on_sched_notice(self, title: str, text: str) -> None:
        self.notify(text, title=title or "调度通知", level="warn")

    def _on_local_problem(self, kind: str, text: str) -> None:
        self.notify(text, title=f"本机环境问题 ({kind})", level="warn", key=f"local:{kind}")

    def _on_local_over(self, kind: str, state: str) -> None:
        if state == "back":
            self.toast_requested.emit(f"{kind} 已恢复正常，等待任务继续")

    def _on_engines_updated(self, summary: str) -> None:
        self.toast_requested.emit(summary or "下载内核已更新")

    def _on_platform_state(self, platform: str) -> None:
        self.s.paused_platforms = self.sched.paused_platforms()
        try:
            self.s.save()
        except (OSError, ValueError, TypeError):
            _log.debug("保存平台暂停状态失败", exc_info=True)
        self._wake_status_if_active()
        self.status_changed.emit()

    def _on_bulk_summary(self, data) -> None:
        self._bulk_summary_data = dict(data) if isinstance(data, dict) else {}
        self._wake_status_if_active()
        self.bulk_changed.emit()
        self.status_changed.emit()

    def _on_sched_health(self, kind: str, text: str) -> None:
        if kind == "loop_error":
            self.notify(text, title="调度循环异常", level="error", key="sched:health")

    # ------------------------------------------------------------------ background maintenance ticks
    def check_engine_updates(self) -> None:
        if getattr(self, "_exit_saved", False) or not bool(getattr(self.s, "check_updates", False)):
            return
        try:
            from ...core.updater import start_background_check
            start_background_check(self.bridge.update_info.emit)
        except (ImportError, OSError, ValueError, TypeError, RuntimeError):
            _log.debug("启动内核更新检查失败", exc_info=True)

    def run_subscriptions_update(self, keys: list[str] | None = None, *, auto: bool = False) -> int:
        subs = [s for s in list(self.subs) if (not keys or s.key in keys) and not s.paused]
        added = 0
        for s in subs:
            if self.sched.find_active(s.url) is not None:
                continue
            r = _router.safe_classify(s.url)
            plat = r.platform.value if r.platform != Platform.UNKNOWN else "sites"
            kind = r.kind.value if r.kind != LinkKind.UNKNOWN else "profile"
            img, vid = s.media_choice(bool(self.s.images), bool(self.s.videos))
            cap = getattr(s, "captions", None)
            opts = TaskOptions(
                images=bool(img),
                videos=bool(vid),
                audios=bool(getattr(self.s, "audios", True)),
                documents=bool(getattr(self.s, "documents", True)),
                captions=bool(self.s.captions) if cap is None else bool(cap),
                stop_on_existing=max(1, int(self.s.stop_on_existing or 3)),
                max_items=(int(s.max_items) if getattr(s, "max_items", None) else None),
                max_height=int(s.max_height) if s.max_height is not None else self.s.max_height_for(plat),
                max_file_mb=self.s.file_size_cap(),
                min_free_mb=int(self.s.reserve_gb() * 1024),
                sleep=float(self.s.sleep.get(plat, 1.0)),
                file_workers=int(self.s.file_workers or 1),
                chunks=max(1, int(getattr(self.s, "chunks_per_file", 1) or 1)),
                speed_limit_kb=max(0, int(getattr(self.s, "speed_limit_kb", 0) or 0)),
            )
            spec = TaskSpec(
                url=s.url,
                platform=plat,
                kind=kind,
                out_dir=self.s.out_dir,
                cookies=self.s.cookie_spec(plat),
                proxy=self.s.proxy_for(plat),
                options=opts,
            )
            st = self.sched.add(spec, priority=PRIORITY_AUTO if auto else PRIORITY_NORMAL)
            if auto:
                with self._sub_lock:
                    self._auto_ids.add(st.id)
                    self._new_src_of[st.id] = s.key
            added += 1

        if added:
            self._idle_status_settled = False
            self._sync_polling_cadence()
            self.tasks_updated.emit()
            self.subscriptions_changed.emit()
        return added

    def _on_maintenance_tick(self) -> None:
        if self._exit_saved or self._shut:
            return
        if self._has_scheduled_subscriptions():
            self._auto_sub_tick()
        self._health_tick()
        self._sync_polling_cadence()

    def _auto_sub_tick(self) -> None:
        if self._exit_saved:
            return
        now = time.time()
        global_hours = int(getattr(self.s, "sub_auto_hours", 0) or 0)
        due = []
        for s in list(self.subs):
            if s.paused or sub_backoff_active(s, now):
                continue
            hours = int(getattr(s, "interval_hours", 0) or global_hours or 0)
            if hours > 0 and (now - float(getattr(s, "last_run", 0.0) or 0.0)) >= hours * 3600.0:
                due.append(s.key)
        if due:
            self.run_subscriptions_update(due, auto=True)

    def _health_tick(self) -> None:
        if self._exit_saved:
            return
        now = time.time()
        try:
            _resolve_lazy_export("userdata").daily(self.library, now, root=str(self.s.out_dir or ""))
        except (sqlite3.Error, OSError, ValueError, TypeError, RuntimeError):
            _log.debug("执行每日数据巡检失败", exc_info=True)
        if self.s.probe_scope() == "off":
            return
        if self._health_thread is not None and self._health_thread.isRunning():
            return
        if not H.due(now, self.health.last_run_at(), self._started_at):
            return
        plats = [p for p in PLATFORMS if p != "instagram"]
        self.start_health_probe(plats)

    def start_health_probe(self, platforms: list[str] | None = None) -> bool:
        if self._health_thread is not None and self._health_thread.isRunning():
            return False
        plats = list(platforms or [p for p in PLATFORMS if p != "instagram"])
        hw_cls = _resolve_lazy_export("HealthWorker")
        w = hw_cls(H.HealthProbe(), plats)
        w.results_ready.connect(self._on_health_results, Qt.QueuedConnection)
        w.finished.connect(w.deleteLater)
        self._health_thread = w
        w.start()
        return True

    def _on_health_results(self, results) -> None:
        if isinstance(results, dict) and results:
            try:
                self.health.add_run(results)
            except (OSError, ValueError, KeyError, TypeError):
                _log.debug("写入健康探测结果失败", exc_info=True)
        self._health_thread = None
        if not self._exit_saved and not self._shut:
            self._sync_polling_cadence()

    # ------------------------------------------------------------------ persistence & shutdown
    def _load_waits(self) -> dict:
        f = scheduler_state_file()
        rr = durable.read_json(f, expect=dict)
        if rr.source == "main":
            try:
                f.unlink(missing_ok=True)
            except OSError:
                _log.debug("清理旧调度等待状态文件失败", exc_info=True)
        d = rr.data if isinstance(rr.data, dict) else {}
        self.sched.import_waits(d, source=rr.source)
        return d

    def _save_waits(self) -> None:
        try:
            durable.atomic_write_text(
                scheduler_state_file(),
                json.dumps(self.sched.export_waits(), ensure_ascii=False),
                keep_bak=0,
            )
        except (OSError, ValueError, TypeError):
            _log.debug("保存调度等待状态失败", exc_info=True)

    @property
    def tasks_readonly(self) -> bool:
        """True when ``tasks.json`` is protected against writes due to an exclusive lock or corruption."""
        return bool(self._tasks_readonly)

    def tasks_delta_path(self) -> Path:
        """Isolated incremental staging file used while ``tasks.json`` is in read-only protection mode."""
        return tasks_file().with_name(_TASKS_DELTA_FILE)

    def _current_regular_snapshot(self) -> list[dict]:
        return (
            self._bulk_dispatcher.regular_snapshot()
            if self._bulk_dispatcher is not None else self.sched.snapshot()
        )

    def _archive_limits(self) -> tuple[int, int]:
        raw_days = getattr(self.s, "archive_days", ARCHIVE_DAYS_DEFAULT)
        try:
            days = ARCHIVE_DAYS_DEFAULT if raw_days is None else max(0, int(raw_days))
        except (TypeError, ValueError):
            days = ARCHIVE_DAYS_DEFAULT
        raw_keep = getattr(self.s, "archive_keep", ARCHIVE_KEEP_DEFAULT)
        try:
            keep_n = ARCHIVE_KEEP_DEFAULT if raw_keep is None else max(0, int(raw_keep))
        except (TypeError, ValueError):
            keep_n = MAX_SAVED_TASKS
        return days, keep_n

    def _stage_readonly_delta(self) -> None:
        delta_p = self.tasks_delta_path()
        snap = self._current_regular_snapshot()
        try:
            _resolve_lazy_export("write_delta_records")(delta_p, snap)
        except (OSError, ValueError, TypeError):
            _log.exception("写入只读增量暂存文件失败: %s", delta_p)
        self._notify_readonly_protection()
        self._emit_persistence_state()

    def _action_retry_restore(self) -> None:
        self.retry_restore_tasks()

    def _action_retry_persistence(self) -> None:
        self.retry_persistence()

    def _notify_readonly_protection(self, *, corrupt: bool = False) -> None:
        staged_n = len(self._current_regular_snapshot())
        staged_hint = f"当前会话中的 {staged_n} 项任务已安全隔离暂存到独立增量文件，" if staged_n else "新增任务将安全隔离暂存到独立增量文件，"
        reason = "格式异常且无可用备份" if corrupt else "被其他程序独占锁定"
        self.notify(
            f"tasks.json {reason}，已进入只读保护模式（原队列文件与备份不会被覆盖）。"
            f"{staged_hint}解除占用后可点击重试恢复合并。",
            title="队列只读保护",
            level="warn",
            actions=[("重试恢复队列", self._action_retry_restore)],
            key="tasks.readonly",
        )

    def _notify_archive_error(self, err: str) -> None:
        self.notify(
            f"历史任务归档未落盘（{err}），待归档记录已安全保留在主任务表中，可点击重试。",
            title="任务归档待重试",
            level="warn",
            actions=[("重试归档与保存", self._action_retry_persistence)],
            key="tasks.archive",
        )

    def _notify_save_error(self, err: str) -> None:
        self.notify(
            f"任务主表 tasks.json 提交失败（{err}），内存与历史记录未丢失，解除占用后可点击重试。",
            title="队列保存待重试",
            level="error",
            actions=[("重试保存队列", self._action_retry_persistence)],
            key="tasks.save",
        )

    def queue_persistence_status(self) -> dict:
        """Return structured persistence/archive health for UI banners, buttons, and diagnostics."""
        delta_p = self.tasks_delta_path()
        readonly = bool(self._tasks_readonly)
        if readonly:
            staged = self._current_regular_snapshot()
            if not staged and (delta_p.exists() or durable.bak_path(delta_p).exists()):
                staged = _resolve_lazy_export("read_delta_records")(delta_p)
        elif delta_p.exists() or durable.bak_path(delta_p).exists():
            staged = _resolve_lazy_export("read_delta_records")(delta_p)
        else:
            staged = []
        rec_id_fn = _resolve_lazy_export("record_task_id") if staged else None
        staged_ids = [tid for d in staged if rec_id_fn is not None and (tid := rec_id_fn(d))]
        lock_err = str(self._tasks_lock_error or "") if readonly else ""
        arch_err = str(self._archive_error or "")
        save_err = str(self._save_error or "")
        pending_retry = bool(readonly or arch_err or save_err)
        if readonly:
            suffix = f"（已隔离暂存 {len(staged)} 项新增任务）" if staged else ""
            banner = f"队列文件被独占锁定，已开启只读保护{suffix}。请在解除文件占用后点击重试恢复。"
            action_label = "重试恢复队列"
        elif arch_err:
            banner = f"历史任务归档未完成（{arch_err}），原任务已保留在当前队列中，可点击重试。"
            action_label = "重试归档与保存"
        elif save_err:
            banner = f"任务队列保存失败（{save_err}），请检查磁盘或文件占用后点击重试。"
            action_label = "重试保存队列"
        else:
            banner = ""
            action_label = ""
        return {
            "readonly": readonly,
            "lock_error": lock_err,
            "delta_file": str(delta_p),
            "staged_count": len(staged),
            "staged_ids": staged_ids,
            "archive_error": arch_err,
            "save_error": save_err,
            "pending_retry": pending_retry,
            "banner_text": banner,
            "action_label": action_label,
        }

    def _emit_persistence_state(self) -> dict:
        state = self.queue_persistence_status()
        if not self._exit_saved:
            self.persistence_state_changed.emit(state)
            self.status_changed.emit()
        return state

    def _deserialize_states(self, records: list[dict]) -> list[TaskState]:
        states: list[TaskState] = []
        for d in records:
            if not isinstance(d, dict):
                continue
            try:
                st = TaskState.from_dict(d)
            except (ValueError, KeyError, TypeError, AttributeError):
                _log.debug("跳过无法反序列化的历史任务记录", exc_info=True)
                continue
            if (
                st.status == QUEUED
                and st.spec.options is not None
                and st.spec.options.max_items == 0
                and st.spec.platform in ALL_NETDISK_SET
            ):
                st.spec.options.max_items = None
            states.append(st)
        return states

    def _restore_states_into_scheduler(self, states: list[TaskState], *, pause_unfinished: bool = True) -> int:
        if not states:
            return 0
        unfinished = sum(st.status == QUEUED for st in states)
        for st in states:
            self.sched.restore(st)
            self._last_task_statuses[st.id] = st.status
        if pause_unfinished and unfinished and not self.unattended and not self._resume_restored:
            self.sched.set_paused(True)
            self.notify(
                f"已恢复 {unfinished} 个未完成任务（队列已保护性暂停，随时点击顶部继续）",
                title="队列恢复",
                level="info",
                key="restore:paused",
            )
        self._idle_status_settled = False
        self.tasks_updated.emit()
        return len(states)

    def _restore_tasks(self) -> None:
        tf = tasks_file()
        delta_p = tf.with_name(_TASKS_DELTA_FILE)
        has_main = tf.exists() or durable.bak_path(tf).exists()
        has_delta = delta_p.exists() or durable.bak_path(delta_p).exists()
        if not has_main and not has_delta:
            return

        if has_main:
            res = durable.read_json(tf, expect=list)
            if res.source in ("locked", "corrupt"):
                self._tasks_readonly = True
                self._tasks_lock_error = str(
                    res.error or ("tasks.json 格式损坏" if res.source == "corrupt" else "tasks.json 被独占锁定")
                )
                if has_delta:
                    prior_delta = _resolve_lazy_export("read_delta_records")(delta_p)
                    self._restore_states_into_scheduler(self._deserialize_states(prior_delta))
                self._notify_readonly_protection(corrupt=(res.source == "corrupt"))
                self._emit_persistence_state()
                return
            base_data = [d for d in (res.data if isinstance(res.data, list) else ()) if isinstance(d, dict)]
        else:
            base_data = []

        self._tasks_readonly = False
        self._tasks_lock_error = ""

        delta_data = _resolve_lazy_export("read_delta_records")(delta_p) if has_delta else []
        merged_data, _merged_n = _resolve_lazy_export("merge_base_and_delta")(base_data, delta_data)
        arch_ids = _resolve_lazy_export("archived_task_ids")() if merged_data else set()
        clean_data, reconciled_arch_ids = _resolve_lazy_export("filter_already_archived")(merged_data, arch_ids)

        self._restore_states_into_scheduler(self._deserialize_states(clean_data))

        if delta_data or reconciled_arch_ids:
            self._tasks_dirty = True
            self.save_tasks(force=True)
            if not self._save_error and not self._archive_error and has_delta:
                _resolve_lazy_export("clear_delta_files")(delta_p)
        self._emit_persistence_state()

    def retry_restore_tasks(
        self,
        *,
        retries: int | None = None,
        max_wait: float | None = None,
    ) -> QueueRecoveryResult:
        """Retry reading ``tasks.json``, exit read-only protection, and merge isolated delta tasks without duplicates."""
        qrr_cls = _resolve_lazy_export("QueueRecoveryResult")
        if not self._tasks_readonly:
            return qrr_cls(
                ok=True,
                readonly=False,
                restored_count=0,
                merged_delta_count=0,
                total_count=len(self.sched.tasks),
                source="active",
            )

        tf = tasks_file()
        delta_p = tf.with_name(_TASKS_DELTA_FILE)
        read_kw: dict = {}
        read_kw["retries"] = 3 if retries is None else max(1, int(retries))
        read_kw["max_wait"] = 0.35 if max_wait is None else max(0.0, float(max_wait))

        if tf.exists() or durable.bak_path(tf).exists():
            res = durable.read_json(tf, expect=list, **read_kw)
        else:
            res = durable.ReadResult(None, "missing", None, None, "")

        if res.source in ("locked", "corrupt"):
            self._tasks_lock_error = str(
                res.error or ("tasks.json 格式损坏" if res.source == "corrupt" else "tasks.json 仍被独占锁定")
            )
            self._stage_readonly_delta()
            self._notify_readonly_protection(corrupt=(res.source == "corrupt"))
            self._emit_persistence_state()
            return qrr_cls(
                ok=False,
                readonly=True,
                total_count=len(self.sched.tasks),
                error=self._tasks_lock_error,
                source=res.source,
            )

        raw_base = [d for d in (res.data if isinstance(res.data, list) else ()) if isinstance(d, dict)]
        arch_ids = _resolve_lazy_export("archived_task_ids")() if raw_base else set()
        clean_base, _reconciled = _resolve_lazy_export("filter_already_archived")(raw_base, arch_ids)
        disk_delta = _resolve_lazy_export("read_delta_records")(delta_p)
        live_snap = self._current_regular_snapshot()
        merge_fn = _resolve_lazy_export("merge_base_and_delta")
        rec_id_fn = _resolve_lazy_export("record_task_id")
        delta_combined, _ = merge_fn(disk_delta, live_snap)
        merged_records, merged_delta_n = merge_fn(clean_base, delta_combined)

        desired_ids = [tid for d in merged_records if (tid := rec_id_fn(d))]
        desired_set = set(desired_ids)

        # Drop any untouched queued duplicate in memory that was folded into an already-active base task.
        for live_tid, live_st in list(self.sched.tasks.items()):
            if live_tid not in desired_set and live_st.status == QUEUED and not live_st.ok and not live_st.fail:
                self.sched.remove(live_tid)
                self._last_task_statuses.pop(live_tid, None)

        new_records_to_restore = [
            d for d in merged_records
            if (tid := rec_id_fn(d)) and tid not in self.sched.tasks
        ]
        new_states = self._deserialize_states(new_records_to_restore)
        restored_n = self._restore_states_into_scheduler(new_states, pause_unfinished=True)

        # Preserve chronological order: historical tasks first, followed by newly added session delta tasks.
        with self.sched._lock:
            ordered_ids = [tid for tid in desired_ids if tid in self.sched.tasks]
            for extra_tid in list(self.sched.order):
                if extra_tid in self.sched.tasks and extra_tid not in desired_set:
                    ordered_ids.append(extra_tid)
            self.sched.order = ordered_ids
            self.sched.tasks = {tid: self.sched.tasks[tid] for tid in ordered_ids}

        self._tasks_readonly = False
        self._tasks_lock_error = ""
        self._dismiss_notice_by_key("tasks.readonly")

        self._tasks_dirty = True
        self.save_tasks(force=True)
        if not self._save_error and not self._archive_error:
            _resolve_lazy_export("clear_delta_files")(delta_p)

        self._idle_status_settled = False
        self._emit_tasks_updated_now()
        self._emit_persistence_state()
        self.toast_requested.emit(
            f"队列已恢复并合并（历史 {restored_n} 项，本次新增 {merged_delta_n} 项）"
        )
        return qrr_cls(
            ok=True,
            readonly=False,
            restored_count=restored_n,
            merged_delta_count=merged_delta_n,
            total_count=len(self.sched.tasks),
            source=res.source,
        )

    def retry_persistence(self) -> bool:
        """Unified one-click retry slot for UI banners: recovers read-only lock or retries archive/table save."""
        if self._tasks_readonly:
            return bool(self.retry_restore_tasks())
        self._tasks_dirty = True
        self.save_tasks(force=True)
        ok = not bool(self._archive_error or self._save_error)
        if ok and not self._exit_saved:
            self.toast_requested.emit("任务归档与队列保存已完成")
        return ok

    def save_tasks(self, *, force: bool = False) -> None:
        # A02 invariant: read-only lock protection strictly overrides force=True (normal exit, tray exit, force save).
        if self._tasks_readonly:
            if self._exit_saved and not force:
                return
            now = time.time()
            if not force and not self._tasks_dirty:
                if not self._progress_dirty or (now - self._last_save_at) < 30.0:
                    return
            self._tasks_dirty = False
            self._progress_dirty = False
            self._last_save_at = now
            self._stage_readonly_delta()
            if not self._exit_saved and not self._shut:
                self._sync_polling_cadence()
            return

        if self._exit_saved and not force:
            return
        now = time.time()
        was_dirty = self._tasks_dirty or force
        was_progress = self._progress_dirty
        if not force and not self._tasks_dirty:
            if not self._progress_dirty or (now - self._last_save_at) < 30.0:
                return
        self._tasks_dirty = False
        self._progress_dirty = False
        self._last_save_at = now

        snap = self._current_regular_snapshot()
        days, keep_n = self._archive_limits()
        if snap:
            data, to_archive = _resolve_lazy_export("archive_split")(snap, days=days, keep_n=keep_n, now=now)
        else:
            data, to_archive = [], []

        # B15 Phase 1: confirm idempotent archive persistence BEFORE removing entries from tasks.json snapshot.
        archive_failed_msg = ""
        archived_ok = False
        if to_archive:
            try:
                written = _resolve_lazy_export("append_archive")(to_archive, now=now)
                if written != len(to_archive):
                    archive_failed_msg = f"归档追加未完成（预期 {len(to_archive)} 条，实际 {written} 条）"
                else:
                    archived_ok = True
            except Exception as exc:  # noqa: BLE001
                archive_failed_msg = str(exc) or exc.__class__.__name__

        if archive_failed_msg:
            data = snap

        tf = tasks_file()
        prev_arch_err = self._archive_error
        prev_save_err = self._save_error
        try:
            text = json.dumps(data, ensure_ascii=False)
            if text != self._saved_text or not tf.exists():
                durable.atomic_write_text(tf, text, keep_bak=600)
                self._saved_text = text
        except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, RuntimeError) as exc:
            self._tasks_dirty = self._tasks_dirty or was_dirty or bool(to_archive)
            self._progress_dirty = self._progress_dirty or was_progress
            self._save_error = str(exc) or exc.__class__.__name__
            _log.exception("保存 tasks.json 失败")
            self._notify_save_error(self._save_error)
            self._emit_persistence_state()
            return

        self._save_error = ""
        if prev_save_err:
            self._dismiss_notice_by_key("tasks.save")

        if archive_failed_msg:
            self._tasks_dirty = True
            self._archive_error = archive_failed_msg
            _log.warning("任务归档写入失败，已保留原任务记录: %s", archive_failed_msg)
            self._notify_archive_error(archive_failed_msg)
            self._emit_persistence_state()
            return

        self._archive_error = ""
        if prev_arch_err:
            self._dismiss_notice_by_key("tasks.archive")

        # B15 Phase 2 complete: both archive JSONL and trimmed tasks.json are durable on disk; now evict in memory.
        if archived_ok and to_archive:
            rec_id_fn = _resolve_lazy_export("record_task_id")
            archived_ids = [tid for d in to_archive if (tid := rec_id_fn(d))]
            if archived_ids:
                for tid in archived_ids:
                    self.sched.remove(tid)
                    self._last_task_statuses.pop(tid, None)
                if not self._exit_saved:
                    self._idle_status_settled = False
                    self._emit_tasks_updated_now()

        if prev_arch_err or prev_save_err:
            self._emit_persistence_state()
        if not self._exit_saved and not self._shut:
            self._sync_polling_cadence()

    def _save_tasks(self, force: bool = False) -> None:
        self.save_tasks(force=force)
        if not self._exit_saved and not self._shut:
            self._sync_polling_cadence()

    def proxy_manager(self):
        if self._proxy_manager is None:
            from ...core.proxy_core import ProxyManager

            core_path = None
            if not getattr(sys, "frozen", False):
                lock = Path(__file__).resolve().parents[2] / "assets/native/mihomo/selfbuild-candidate.json"
                if lock.is_file():
                    try:
                        candidate = json.loads(lock.read_text("utf-8")).get("executable_cache_path")
                        if candidate:
                            core_path = Path(candidate)
                    except (OSError, ValueError, KeyError, TypeError, AttributeError):
                        _log.debug("读取代理内核候选路径失败", exc_info=True)
            self._proxy_manager = ProxyManager(parent=self, core_path=core_path, work_dir=app_dir() / "resource-proxy")
        return self._proxy_manager

    def shutdown(self) -> None:
        self._stop_all_timers()
        if self._exit_saved:
            return
        self._shut = True
        self._exit_saved = True
        self._tasks_updated_pending = False
        self._stop_all_timers()
        for sig, slot in (
            (self.bridge.changed, self._on_task_changed),
            (self.bridge.update_info, self._on_update_info),
            (self.bridge.notice, self._on_sched_notice),
            (self.bridge.local, self._on_local_problem),
            (self.bridge.local_over, self._on_local_over),
            (self.bridge.engines_updated, self._on_engines_updated),
            (self.bridge.platform_state, self._on_platform_state),
            (self.bridge.bulk_summary, self._on_bulk_summary),
            (self.bridge.health, self._on_sched_health),
            (self.bridge.library_changed, self._on_bridge_library_changed),
            (self.bridge.toast, self._on_bridge_toast),
            (self._status_timer.timeout, self._on_status_tick),
            (self._save_timer.timeout, self._save_tasks),
            (self._auto_timer.timeout, self._auto_sub_tick),
            (self._health_timer.timeout, self._on_maintenance_tick),
            (self._update_timer.timeout, self.check_engine_updates),
            (self._tasks_updated_timer.timeout, self._flush_tasks_updated),
            (self._settings_save_timer.timeout, self._flush_debounced_settings),
        ):
            _safe_disconnect(sig, slot)
        self._flush_debounced_settings()
        try:
            if self.sched.long_alive() > 0:
                self.sched.stop_long("exit")
                deadline = time.monotonic() + min(BT_STOP_GRACE, 8.0)
                while self.sched.long_alive() > 0 and time.monotonic() < deadline:
                    time.sleep(0.05)
        except (OSError, RuntimeError, ValueError, TypeError):
            _log.debug("停止长时任务失败", exc_info=True)
        if self._bulk_dispatcher is not None:
            try:
                self._bulk_dispatcher.stop(timeout=3.0)
            except (sqlite3.Error, OSError, RuntimeError, ValueError):
                _log.debug("停止批量调度器失败", exc_info=True)
        if self._indexer is not None:
            try:
                self._indexer.stop()
            except (sqlite3.Error, OSError, RuntimeError):
                _log.debug("停止媒体库索引器失败", exc_info=True)
        self._save_waits()
        self.save_tasks(force=True)
        if self._bulk_store is not None:
            try:
                self._bulk_store.close()
            except (sqlite3.Error, OSError, RuntimeError):
                _log.debug("关闭批量队列存储连接失败", exc_info=True)
        try:
            self.sched.shutdown()
        except (OSError, RuntimeError, ValueError):
            _log.debug("关闭任务调度器失败", exc_info=True)
        if self._proxy_manager is not None:
            try:
                self._proxy_manager.shutdown()
            except (OSError, RuntimeError, ValueError, TypeError):
                _log.debug("关闭代理管理器失败", exc_info=True)
            self._proxy_manager = None
        if self._health_thread is not None:
            try:
                from ..qthreads import release

                release(self._health_thread)
            except (RuntimeError, TypeError):
                _log.debug("释放健康探测线程失败", exc_info=True)
            self._health_thread = None
        if self.library is not None:
            try:
                close_fn = getattr(self.library, "close_all", None) or self.library.close
                close_fn()
            except (sqlite3.Error, OSError, RuntimeError):
                _log.debug("关闭本地媒体库失败", exc_info=True)
        self._stop_all_timers()
