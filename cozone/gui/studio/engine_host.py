"""Clean headless backend host for COZONE Studio (decoupled from legacy MainWindow mixins)."""
from __future__ import annotations

import copy
import csv
import json
import logging
import os
import sqlite3
import sys
import threading
import time
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QObject, QTimer, Qt, Signal

from ...core import durable
from ...core import health as H
from ...core import platforms as PF
from ...core import router as _router
from ...core import sites as _sites
from ...core import torrent_meta as TM, userdata
from ...core.bt_policy import BT_REMOVED_MESSAGE, bt_enabled
from ...core.bulk_dispatch import BulkDispatcher
from ...core.bulk_queue import BulkQueue
from ...core.input_analysis import analyse_input, apply_netdisk_code, candidates_from_text
from ...core.library import AsyncIndexer, Library, library_file
from ...core.models import LONG_PLATFORMS, LinkKind, Platform, TaskOptions, TaskSpec
from ...core.notify_policy import NotifyPolicy
from ...engines.netdisk import pwd_from_query, text_pwd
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
from ..bulk_input import link_key
from ..health_dialog import HealthWorker
from ..library_restore import damaged_library
from ..mw_input import compact_magnet
from ..task_archive import (
    ARCHIVE_DAYS_DEFAULT,
    ARCHIVE_KEEP_DEFAULT,
    MAX_SAVED_TASKS,
    append_archive,
    archive_split,
)

_log = logging.getLogger("cozone.studio")


def _safe_disconnect(signal, slot=None) -> None:
    """Disconnect a Qt signal without failing on missing connections or deleted C++ objects."""
    if signal is None:
        return
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            if slot is None:
                signal.disconnect()
            else:
                signal.disconnect(slot)
    except (RuntimeError, TypeError):
        pass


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

    def __init__(self, settings: Settings, *, start_in_tray: bool = False, resume_restored: bool = False,
                 parent: QObject | None = None):
        super().__init__(parent)
        self.s = settings
        self.unattended = bool(start_in_tray)
        self._resume_restored = bool(resume_restored)
        self._exit_saved = False
        self._shut = False
        self._tasks_dirty = False
        self._progress_dirty = False
        self._last_save_at = 0.0
        self._tasks_readonly = False
        self._saved_text: str | None = None
        self._sub_lock = threading.RLock()
        self._auto_ids: set[str] = set()
        self._auto_rule_done: set[str] = set()
        self._new_src_of: dict[str, str] = {}
        self._sub_done: set[str] = set()
        self._update_info: dict | None = None
        self._notifications: list[StudioNotice] = []
        self._next_notice_id = 1
        self._bulk_store: BulkQueue | None = None
        self._bulk_dispatcher: BulkDispatcher | None = None
        self._bulk_summary_data: dict = {}
        self._health_thread: HealthWorker | None = None
        self._proxy_manager = None
        self._started_at = time.time()
        self._npolicy: NotifyPolicy | None = None
        self._idle_status_settled = False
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

        # Background timers
        self._status_timer = QTimer(self, interval=1000, timeout=self._on_status_tick)
        self._status_timer.start()
        self._save_timer = QTimer(self, interval=3000, timeout=self._save_tasks)
        self._save_timer.start()
        self._auto_timer = QTimer(self, interval=60_000, timeout=self._auto_sub_tick)
        self._auto_timer.start()
        self._health_timer = QTimer(self, interval=60_000, timeout=self._health_tick)
        self._health_timer.start()

        self._update_timer = QTimer(self)
        self._update_timer.setSingleShot(True)
        self._update_timer.setInterval(2500)
        self._update_timer.timeout.connect(self.check_engine_updates)
        if self.s.check_updates:
            self._update_timer.start()

    # ------------------------------------------------------------------ library
    def _init_library(self) -> None:
        try:
            self.library = Library(library_file())
            if userdata.check_due():
                bad = self.library.quick_check()
                if bad not in ("ok", ""):
                    raise sqlite3.DatabaseError(bad)
                if bad == "ok":
                    userdata.check_passed()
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
            self._lib_problem = damaged_library(library_file())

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
    def _init_bulk(self) -> None:
        try:
            self._bulk_store = BulkQueue()
            self._bulk_dispatcher = BulkDispatcher(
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

    def bulk_batches(self) -> list[dict]:
        if self._bulk_store is None:
            return []
        try:
            return self._bulk_store.list_batches(limit=100, offset=0)
        except (sqlite3.Error, OSError, ValueError, RuntimeError):
            _log.debug("读取批量队列批次失败", exc_info=True)
            return []

    def import_bulk_files(self, paths: list[str]) -> int:
        if self._bulk_store is None:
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
        if self._bulk_store is None:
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
        if self._bulk_store is None:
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
        if self._bulk_store is None:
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
        if self._bulk_store is None:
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
        if self._bulk_store is None:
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
        self._idle_status_settled = False
        self._emit_tasks_updated_now()
        self.status_changed.emit()

    def cancel_bulk_batches(self, batch_ids: list[str]) -> int:
        if self._bulk_store is None:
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
        if self._bulk_store is None:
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
        from ..task_archive import delete_archive_entries

        n = delete_archive_entries(keys)
        if n:
            self.tasks_updated.emit()
        return n

    def clear_archive_records(self) -> int:
        from ..task_archive import clear_archive

        n = clear_archive()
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

        candidates = candidates_from_text(raw, revision=1)
        analysis = analyse_input(candidates, ())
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
        raw = str(text or "").strip()
        if not raw:
            return 0, 0, []
        from ...core.share_extract import _NETDISK_PLATFORMS, extract_ed2k_links
        from ...core.url_semantics import normalize_mirror_and_clean_url, parse_url_semantics

        netdisk_plats = _NETDISK_PLATFORMS
        candidates = candidates_from_text(raw, revision=1)
        cand_items: list[tuple[str, str, str, str]] = [
            (
                c.url or c.raw_url,
                c.raw_url,
                getattr(c.source, "excerpt", "") or "",
                getattr(c, "unpack_password", "") or "",
            )
            for c in candidates
        ]
        if not cand_items:
            urls = _router.extract_urls(raw)
            if not urls and "magnet:?" in raw.lower():
                urls = [line.strip() for line in raw.splitlines() if "magnet:?" in line.lower()]
            cand_items = [(u, u, u, "") for u in urls]
        netdisk_count = sum(1 for c in candidates if c.platform in netdisk_plats)
        manual_code = (access_code or "").strip()
        single_fallback_code = text_pwd(raw) if netdisk_count <= 1 else ""

        added, dup = 0, 0
        errors: list[str] = []
        seen_keys: set[str] = set()
        for eff_url, raw_url, excerpt, unpack_pwd in cand_items:
            unwrapped = normalize_mirror_and_clean_url(_router.unwrap_share_url(eff_url or raw_url))
            raw_clean = normalize_mirror_and_clean_url(_router.unwrap_share_url(raw_url or eff_url))
            sem_raw = parse_url_semantics(raw_clean)
            sem_unw = parse_url_semantics(unwrapped)
            bili_part = sem_unw.bili_part or sem_raw.bili_part
            yt_start_s = sem_unw.yt_start_seconds or sem_raw.yt_start_seconds
            r = _router.safe_classify(unwrapped)
            if r.platform == Platform.BT and not bt_enabled():
                errors.append(BT_REMOVED_MESSAGE)
                continue
            if r.platform == Platform.UNKNOWN:
                if unwrapped != raw_url and not (eff_url or "").startswith("magnet:"):
                    errors.append(f"该二维码/跳转链接未指向受支持的有效网址：{unwrapped[:60]}")
                    continue
                low_u = unwrapped.lower()
                if not low_u.startswith(("http://", "https://")):
                    errors.append(f"无法识别的链接：{unwrapped[:60]}")
                    continue
                cached = _sites.match_cached(unwrapped)
                if cached is not None and cached.verdict in ("unsupported", "broken", "login", "owned"):
                    errors.append(cached.reason or f"不支持的网站：{unwrapped[:60]}")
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
                    line_code = pwd_from_query(unwrapped) or pwd_from_query(raw_url) or text_pwd(excerpt)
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
                            target_url = apply_netdisk_code(target_url, manual_code)
                    else:
                        eff_code = line_code or single_fallback_code
                        if eff_code and not existing_q_pwd:
                            target_url = apply_netdisk_code(target_url, eff_code)
            key = link_key(target_url)
            if admissions is None and (key in seen_keys or self.sched.find_active(target_url) is not None):
                dup += 1
                continue
            seen_keys.add(key)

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
            if admissions is None:
                self.sched.add(spec, priority=PRIORITY_NORMAL)
            else:
                admission = self.sched.admit(spec, priority=PRIORITY_NORMAL)
                admissions.append(admission)
                if not admission.created:
                    dup += 1
                    continue
            added += 1

        for elink in extract_ed2k_links(raw):
            errors.append(f"检测到暂不支持的 eD2k 电驴链接（请使用专用 eD2k 客户端）：{elink[:72]}")

        if added:
            self._tasks_dirty = True
            self._idle_status_settled = False
            self.tasks_updated.emit()
            self.status_changed.emit()
            paused_map = self.sched.paused_platforms()
            paused_hit = sorted({
                PF.label(p) if PF.is_known(p) else p
                for p in paused_map
                if any(t.spec.platform == p for t in self.sched.tasks.values())
            })
            if paused_hit:
                self.toast_requested.emit(f"注意：{', '.join(paused_hit)} 已暂停，可在传输页恢复")
            elif self.sched.paused:
                self.toast_requested.emit("已加入队列（队列已暂停，可在顶栏或传输页恢复）")
        return added, dup, errors

    def import_torrents(self, paths: list[str]) -> tuple[int, int, list[str]]:
        if not bt_enabled():
            return 0, 0, ["未开启内置 BT 开关或当前为精简版"]
        added, dup = 0, 0
        errs: list[str] = []
        for p in paths:
            try:
                info = TM.read_torrent(str(p))
                magnet = compact_magnet(info)
                TM.store_torrent(str(p))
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
        self._idle_status_settled = False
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
        self._idle_status_settled = False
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

    def unread_notice_count(self) -> int:
        return sum(1 for n in self._notifications if not n.read)

    def mark_all_notices_read(self) -> None:
        for n in self._notifications:
            n.read = True
        self.notices_changed.emit()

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
        self.notices_changed.emit()

    def _on_status_tick(self) -> None:
        if self._exit_saved:
            return
        tasks = list(self.sched.tasks.values())
        running = any(t.status == RUNNING for t in tasks)
        speed = float(self.sched.total_speed() or 0.0)
        if not running and speed <= 0.0:
            if self._idle_status_settled:
                return
            self._idle_status_settled = True
        else:
            self._idle_status_settled = False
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
        self._idle_status_settled = False
        self.status_changed.emit()

    def _on_bulk_summary(self, data) -> None:
        self._bulk_summary_data = dict(data) if isinstance(data, dict) else {}
        self._idle_status_settled = False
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
            self.tasks_updated.emit()
            self.subscriptions_changed.emit()
        return added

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
            userdata.daily(self.library, now, root=str(self.s.out_dir or ""))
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
        w = HealthWorker(H.HealthProbe(), plats)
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

    def _restore_tasks(self) -> None:
        res = durable.read_json(tasks_file(), expect=list)
        if res.source == "locked":
            self._tasks_readonly = True
            return
        data = res.data if isinstance(res.data, list) else None
        if not data:
            return
        states: list[TaskState] = []
        for d in data:
            try:
                states.append(TaskState.from_dict(d))
            except (ValueError, KeyError, TypeError, AttributeError):
                _log.debug("跳过无法反序列化的历史任务记录", exc_info=True)
                continue
        unfinished = sum(st.status == QUEUED for st in states)
        for st in states:
            if (
                st.status == QUEUED
                and st.spec.options is not None
                and st.spec.options.max_items == 0
                and st.spec.platform in ALL_NETDISK_SET
            ):
                st.spec.options.max_items = None
            self.sched.restore(st)
            self._last_task_statuses[st.id] = st.status
        if unfinished and not self.unattended and not self._resume_restored:
            self.sched.set_paused(True)
            self.notify(
                f"已恢复 {unfinished} 个未完成任务（队列已保护性暂停，随时点击顶部继续）",
                title="队列恢复",
                level="info",
                key="restore:paused",
            )
        self._idle_status_settled = False
        self.tasks_updated.emit()

    def save_tasks(self, *, force: bool = False) -> None:
        if (self._exit_saved or self._tasks_readonly) and not force:
            return
        now = time.time()
        if not force and not self._tasks_dirty:
            if not self._progress_dirty or (now - self._last_save_at) < 30.0:
                return
        self._tasks_dirty = False
        self._progress_dirty = False
        self._last_save_at = now
        try:
            snap = (
                self._bulk_dispatcher.regular_snapshot()
                if self._bulk_dispatcher is not None else self.sched.snapshot()
            )
            raw_days = getattr(self.s, "archive_days", ARCHIVE_DAYS_DEFAULT)
            days = ARCHIVE_DAYS_DEFAULT if raw_days is None else max(0, int(raw_days))
            data, archive = archive_split(
                snap,
                days=days,
                keep_n=int(getattr(self.s, "archive_keep", ARCHIVE_KEEP_DEFAULT) or MAX_SAVED_TASKS),
            )
            if archive:
                append_archive(archive)
            text = json.dumps(data, ensure_ascii=False)
            if text != self._saved_text or not tasks_file().exists():
                durable.atomic_write_text(tasks_file(), text, keep_bak=600)
                self._saved_text = text
        except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, RuntimeError):
            _log.exception("保存 tasks.json 失败")

    def _save_tasks(self, force: bool = False) -> None:
        self.save_tasks(force=force)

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
        if self._exit_saved:
            return
        self._shut = True
        self._exit_saved = True
        self._tasks_updated_pending = False
        for t in (
            self._status_timer,
            self._save_timer,
            self._auto_timer,
            self._health_timer,
            self._update_timer,
            self._tasks_updated_timer,
            self._settings_save_timer,
        ):
            try:
                t.stop()
            except (RuntimeError, TypeError):
                _log.debug("停止后台定时器失败", exc_info=True)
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
