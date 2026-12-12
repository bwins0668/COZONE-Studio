"""Main window.

``MainWindow`` is assembled from one QMainWindow and companion mixins (all under ``gui/``):

* ``mw_layout``        toolbar / 更多 menu / three workspace bodies / status bar, window-state persistence
* ``mw_resource_search`` lazy resource widget factory / resource admission / search-only proxy lifecycle
* ``mw_input``         the link input box: paste, drop, clipboard watch, options, 开始下载
* ``mw_tasks``         task table, filter, context menu, per-task / per-platform actions, status text,
                       tasks.json persistence + archiving
* ``mw_subscriptions`` 订阅 updates (manual / automatic) and run bookkeeping; which downloads mark posts
                       「新」 (v0.9: subscription automatic updates only)
* ``mw_health``        daily platform health probe (timer, QThread, dialog)
* ``mw_dialogs``       secondary windows (设置 / 登录 / 维护 / Cookie 状态 / 已下载内容) and the engine update check
* ``mw_tray``          tray icon / menu, notices routing (a click on the 「N 条新作品」 balloon opens 新内容),
                       show / hide / quit, shutdown
* ``mw_bulk``          durable large-link batches, background dispatch and the paged bulk manager
* ``mw_safety``        v0.16 login and platform safety hooks (login entries of the context menu, platform states)
* ``mw_selfcheck``     v0.17 start-up self check, scheduler loop health and write failures of the window's own files
                       (its four hooks are defined only there: the class body below defines no name a mixin owns)

``task_archive`` holds the archive file helpers and the 查看归档 dialog.  Every constant and helper the
original single module exposed is re-exported here, so ``from cozone.gui.main_window import …`` keeps working.
"""
from __future__ import annotations

import logging
import sqlite3
import threading
import time

from PySide6.QtCore import QObject, QTimer, Qt, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QMainWindow

from .. import __version__
from ..core import health as H
from ..core import task_state
from ..core import userdata
from ..core.library import AsyncIndexer, Library, library_file
from ..core.models import Platform, TaskSpec
from ..core.errors import UnsupportedError
from ..core.scheduler import Scheduler, prune_logs  # noqa: F401  (prune_logs: re-exported)
from ..core.settings import Settings
from ..core.subscriptions import SubscriptionStore
from .health_dialog import HealthDialog, HealthWorker
from .library_dialog import LibraryDialog, damaged_library, offer_library_restore
from .mw_dialogs import UPDATE_CHECK_DELAY_MS, DialogsMixin
from .mw_bulk import BulkMixin
from .mw_health import HEALTH_TICK_MS, HealthMixin
from .mw_input import InputMixin
from .input_experience import InputExperienceMixin
from .mw_layout import LayoutMixin
from .mw_media import MediaWorkbenchMixin
from .mw_collections import CollectionsMixin
from .mw_resource_search import ResourceSearchMixin
from .mw_safety import SafetyMixin
from .mw_selfcheck import SelfCheckMixin
from .mw_subscriptions import AUTO_SUB_TICK_MS, SubscriptionsMixin
from .mw_tasks import TasksMixin
from .mw_tray import TrayMixin
from .subscriptions_dialog import SubscriptionsDialog

# re-exports: names that used to be defined in this module (tests and scripts import them from here)
from PySide6.QtWidgets import (QAbstractItemView, QMenu, QMessageBox, QToolBar, QToolButton,  # noqa: E402, F401
                               QWidget)
from PySide6.QtGui import QDesktopServices  # noqa: E402, F401
from .mw_dialogs import UPDATE_HINT, UPDATE_TIP  # noqa: E402, F401
from .mw_health import HEALTH_TIP  # noqa: E402, F401
from .mw_layout import MORE_TIP, UI_STATE_FILE, _more_icon, _NoticeStatusBar  # noqa: E402, F401
from .mw_subscriptions import SUB_STREAK_HINT, SUB_STREAK_NOTIFY  # noqa: E402, F401
from .mw_tasks import (OUT_DIR_MISSING, RESTORE_HELD, RESTORE_HINT, RESTORE_TAKEOVER_HINT,  # noqa: E402, F401
                       RESTORE_TRAY_HINT)
from .mw_tray import TRAY_HIDDEN_HINT, app_icon  # noqa: E402, F401
from .task_archive import (ARCHIVE_DAYS_DEFAULT, ARCHIVE_FILE, ARCHIVE_KEEP_DEFAULT,  # noqa: E402, F401
                           ARCHIVE_READ_LINES, MAX_SAVED_TASKS, ArchiveDialog, append_archive, archive_file,
                           archive_split, read_archive, tail_lines)

_log = logging.getLogger("cozone.gui")


class _Bridge(QObject):
    changed = Signal(object)
    bulk_removed = Signal(object)
    bulk_update = Signal(object)
    update_info = Signal(object)   # core.updater → GUI thread
    notice = Signal(str, str)      # scheduler policy (platform failures) → tray / status bar
    local = Signal(str, str)       # v0.12: scheduler on_local (disk / root / net, text) → GUI thread
    local_over = Signal(str, str)  # v0.12: scheduler on_local_over (disk / root / net, back / idle) → GUI thread
    local_text = Signal(str, str)  # v0.12: scheduler on_local_text (a told problem's new text) → GUI thread
    engines_updated = Signal(str)  # v0.12: the scheduler's automatic engine update installed a version → GUI thread
    platform_state = Signal(str)   # v0.16: the scheduler's on_platform_state (pause / cooldown / rest) → GUI thread
    bulk_summary = Signal(object)  # v0.16: the bulk dispatcher's counts (mw_bulk.BulkSummary or its dict) → GUI thread
    health = Signal(str, str)      # v0.17: the scheduler's on_health ('loop_error' | 'ok', text) → GUI thread
    input_file_saved = Signal(str, str, str, str)   # task id, admission intent, status, actual saved path


class MainWindow(LayoutMixin, CollectionsMixin, MediaWorkbenchMixin, ResourceSearchMixin, InputExperienceMixin, InputMixin,
                 TasksMixin, SubscriptionsMixin, HealthMixin, DialogsMixin, TrayMixin, BulkMixin,
                 SafetyMixin, SelfCheckMixin, QMainWindow):
    """The main window; its behaviour is split over the ``mw_*`` mixins (see the module docstring)."""

    def __init__(self, settings: Settings, start_in_tray: bool = False, resume_restored: bool = False):
        super().__init__()
        self.s = settings
        from .frame_clock import FrameClock
        from .motion_policy import MotionPolicy

        self.motion_policy = MotionPolicy(settings=self.s, parent=self)
        self.frame_clock = FrameClock(self, policy=self.motion_policy, parent=self)
        # ``--tray`` (autostart): begin hidden in the system tray when one is available (see show_initial);
        # ``unattended`` = nobody is watching, so restored tasks must continue instead of pausing the queue
        self.unattended = bool(start_in_tray)
        # ``resume_restored``: this start took over a running COZONE (upgrade): its re-queued tasks go on
        # downloading as they did there - with its platform cooldowns / throttle, and paused if its queue was
        # (scheduler_state.json; an old version saves none: rate-limited platforms cool down once, the queue runs)
        self._resume_restored = bool(resume_restored)
        self.start_hidden = bool(start_in_tray) and self._tray_available()
        self.setWindowTitle(f"COZONE 全平台媒体下载器  v{__version__}")
        self.resize(1180, 760)
        self.setAcceptDrops(True)

        self.bridge = _Bridge()
        self.bridge.changed.connect(self._on_task_changed, Qt.QueuedConnection)
        self.bridge.changed.connect(self._connection_task_changed, Qt.QueuedConnection)
        self.bridge.update_info.connect(self._on_update_info, Qt.QueuedConnection)
        self.bridge.notice.connect(self._on_sched_notice, Qt.QueuedConnection)
        self.bridge.local.connect(self._on_local_problem, Qt.QueuedConnection)
        self.bridge.local_over.connect(self._on_local_over, Qt.QueuedConnection)
        self.bridge.local_text.connect(self._on_local_text, Qt.QueuedConnection)
        self.bridge.engines_updated.connect(self._on_engines_updated, Qt.QueuedConnection)
        self.bridge.input_file_saved.connect(self._input_file_saved, Qt.QueuedConnection)
        # local index of downloaded files (已下载内容): fed from the scheduler's file events, written only here
        self.library: Library | None = None
        self._indexer: AsyncIndexer | None = None
        self._lib_dlg: LibraryDialog | None = None
        # 新内容 (v0.9, mw_subscriptions): automatic-update task ids (they mark their downloads 「新」), the
        # source key per task, the posts each task of the running automatic batch brought (written from the
        # scheduler thread under the lock) and what a click on the last tray balloon does
        self._auto_ids: set[str] = set()
        self._new_src_of: dict[str, str] = {}
        self._new_works: dict[str, set] = {}
        self._new_works_lock = threading.Lock()
        self._tray_route: str | None = None
        # v0.13 一键恢复: why library.db cannot be used when it is damaged (not merely locked) - offered by a notice
        # once the window is up and by 已下载内容; the new index takes over through _adopt_library
        self._lib_problem = ""
        self._restore_dlg = None

        def adopt(lib: Library) -> None:
            self.library = lib
            self._indexer = AsyncIndexer(lib, root=lambda: self.s.out_dir)
            self._lib_problem = ""
        self._adopt_library = adopt
        try:
            self.library = Library(library_file())
            if userdata.check_due():                     # (v0.13: at most once a day, 0.3 s at 50 000 posts)
                try:
                    bad = self.library.quick_check()
                except sqlite3.DatabaseError as e:
                    if userdata.damage_error(str(e)):
                        raise
                    bad = ""                             # (locked right now: no damage, the next start checks)
                if bad not in ("ok", ""):
                    raise sqlite3.DatabaseError(bad)
                if bad == "ok":
                    userdata.check_passed()
            self._indexer = AsyncIndexer(self.library, root=lambda: self.s.out_dir)
        except Exception:  # noqa: BLE001 - the index is a convenience; downloads must work without it
            if self.library is not None:
                try:
                    self.library.close_all()
                except Exception:  # noqa: BLE001
                    pass
            self.library = None
            self._lib_problem = damaged_library(library_file())
        if self._lib_problem:
            QTimer.singleShot(0, self, lambda: offer_library_restore(self))
        self.sched = Scheduler(lambda: (self.s.max_tasks, self.s.limits), self.bridge.changed.emit,
                               auto_retry=lambda: self.s.auto_retry, on_file=self._on_file_saved)
        self.sched.connection_worker_environment = self._connection_worker_environment

        self.sched.get_download_policy = self.s.download_policy
        # unattended-operation policy: download window, platform cooldowns, automatic extractor update
        self.sched.get_window = self._download_window
        # v0.16: the automatic engine update has its own switch (检查更新 only checks for a new version)
        self.sched.check_updates = lambda: bool(self.s.auto_update_kernel)
        self.sched.on_notice = self.bridge.notice.emit
        self.sched.on_engines_updated = self.bridge.engines_updated.emit      # (v0.12: its badge / notice follow)
        # v0.12: this machine's problems (full disk / drive missing / network down) and the 保留空间 setting
        self.sched.on_local = self.bridge.local.emit
        self.sched.on_local_over = self.bridge.local_over.emit
        self.sched.on_local_text = self.bridge.local_text.emit
        self.sched.get_reserve_gb = lambda: self.s.reserve_gb()
        self.sched.get_out_dir = lambda: str(self.s.out_dir or "")     # (v0.14 review: a BT folder on another drive)
        # restored / retried tasks use the *current* download dir, proxy and cookies, not the saved ones
        self.sched.refresh_spec = self._refresh_spec
        # v0.16: Instagram's pacing as set in 设置; platform pauses / cooldowns / rests reach the GUI thread (saved at
        # once, see _platform_state_changed); the pauses of the last run hold their platform back from the start
        self.sched.get_pacing = self._pacing_for
        self.sched.on_platform_state = self.bridge.platform_state.emit
        self.bridge.platform_state.connect(self._platform_state_changed, Qt.QueuedConnection)
        self.sched.restore_platform_pauses(self.s.paused_platforms)
        # v0.17: the scheduler loop's health (it keeps failing / it runs again) reaches the GUI thread
        self.sched.on_health = self.bridge.health.emit
        self.bridge.health.connect(self._on_sched_health, Qt.QueuedConnection)

        # subscriptions (订阅): profile links to re-check with one click
        self.subs = SubscriptionStore.load()
        self._migrate_sub_keys()              # v0.12: B站 list keys, once, before any add / update
        self._subs_dlg: SubscriptionsDialog | None = None
        self._sub_skip: set[str] = set()      # task ids restored from disk already finished: never record
        self._sub_done: set[str] = set()      # task ids whose completion was recorded already
        self._sub_hinted = False
        self._login_seen = self._login_states()     # v0.12: a changed login forgets its reminders (mw_dialogs)
        self._update_info: dict | None = None
        # automatic subscription updates (v0.12): every batch not settled yet; ``_auto_batch`` is the view of
        # their task ids, ``_batch_ids_view`` the frozen copy the scheduler thread reads
        self._batches: list = []
        self._batch_ids_view: frozenset = frozenset()
        self._quitting = False                # True while 退出 (tray menu) is closing the window for real
        self._quit_force = False              # ... without the confirmation box (--quit from a script)
        self._quit_box_open = False           # the 「还有任务在下载」 question is up: a second quit_app does nothing
        self._tray_hint_shown = False
        # task-table bookkeeping (mw_tasks): the task whose log the pane shows, the per-task save signature
        # (so byte progress alone does not rewrite tasks.json every 3 s) and the NEED_LOGIN tasks already hinted
        self._log_task_id: str | None = None
        self._save_sigs: dict[str, tuple] = {}
        self._progress_dirty = False
        self._last_save_at = 0.0
        self._login_hinted: set[str] = set()
        # platform health probe (core/health.py): store + the QThread of the run in progress
        self._started_at = time.time()
        self.health = H.HealthStore.load()
        self._health_dlg: HealthDialog | None = None
        self._health_thread: HealthWorker | None = None
        H.cleanup_probe_dir()                 # leftovers of a probe interrupted by a crash

        self._build_toolbar()
        self._build_body()
        self._build_statusbar()
        self._build_tray()
        self._restore_ui_state()
        self._last_clip = ""
        QGuiApplication.clipboard().dataChanged.connect(self._on_clipboard)
        self._status_timer = QTimer(self, interval=1000, timeout=self._update_status)
        self._status_timer.start()
        self._auto_timer = QTimer(self, interval=AUTO_SUB_TICK_MS, timeout=self._auto_update_tick)
        self._auto_timer.start()
        self._health_timer = QTimer(self, interval=HEALTH_TICK_MS, timeout=self._health_tick)
        self._health_timer.start()
        # v0.12: while the program keeps running, the engine update check and prune_logs once a day (both also
        # run right at start-up, below)
        self._daily_at = time.time()
        self._daily_timer = QTimer(self, interval=HEALTH_TICK_MS, timeout=self._daily_tick)
        self._daily_timer.start()

        # task list persistence: saved a few seconds after any change and on exit
        self._tasks_dirty = False
        # v0.17 (mw_tasks): tasks.json held by another program at the start is never written in this run; after a
        # failed write the next tries wait (how many failed in a row, and until when - time.monotonic())
        self._tasks_readonly = False
        self._save_fails = 0
        self._save_retry_at = 0.0
        self._save_timer = QTimer(self, interval=3000, timeout=self._save_tasks)
        self._save_timer.start()
        try:
            self._prune_thread = task_state.prune_logs_async()      # (v0.17: a slow disk never holds the start)
        except Exception:  # noqa: BLE001 - old logs only: the window opens all the same
            self._prune_thread = None
            _log.exception("清理旧日志的线程没能启动")
        self._restore_hint = ""
        # what the previous instance's queue was waiting for (cooldowns / throttle / 暂停队列, scheduler_state.json)
        self._pending_restore: tuple | None = None      # the --tray restore balloon, shown by show_initial
        self._saved_waits = self._load_waits()
        if self._saved_waits:
            self._save_waits()          # (reading removed the file: what it held must survive a crash of this run)
        # v0.17 (mw_selfcheck): with settings that are only the defaults - settings.json held by another program, no
        # backup - the queue is paused before anything comes back or starts
        self._hold_unread_settings()
        if self.s.restore_tasks:
            self._restore_tasks()
        self._recover_removed()         # v0.16: a removal the last run could still undo when it was cut off
        self._init_bulk()
        self._init_input_experience()
        self._update_status()
        self._update_filter_count()     # v0.17: an empty list says what to do right away
        if self.s.check_updates:
            QTimer.singleShot(UPDATE_CHECK_DELAY_MS, self._start_update_check)
        if getattr(self.s, "load_errors", None):
            QTimer.singleShot(0, self._report_settings_errors)
        QTimer.singleShot(0, self, self._startup_hooks)       # v0.16: once the window is up

    def _startup_hooks(self) -> None:
        """Once after start-up (the window is built, the task list and the bulk queue are restored): the self check
        (``_selfcheck_startup``, v0.17: what the files said when they were read), the login / platform safety part
        (``_safety_startup``), then the bulk queue (``_bulk_startup``); then the filter chips show the platform pauses
        taken over from the last run (``restore_platform_pauses`` tells no one).  A hook that raises is logged and
        never stops the next one.  Not for a window that has shut down already."""
        if getattr(self, "_exit_saved", False):
            return
        for hook in (self._selfcheck_startup, self._safety_startup, self._bulk_startup, self._facets_refresh):
            try:
                hook()
            except Exception:  # noqa: BLE001 - one part must not break the start of the others
                _log.exception("启动步骤 %s 出错", getattr(hook, "__name__", hook))

    def _pacing_for(self, platform: str) -> dict | None:
        """Scheduler ``get_pacing`` hook (scheduler thread): Instagram's pacing as set in 设置 (a valid copy of
        ``ig_pacing``; its ``mode`` says whether and when it applies), None for every other platform."""
        if platform != Platform.INSTAGRAM.value:
            return None
        return self.s.ig_pacing_config()

    def _platform_state_changed(self, platform: str) -> None:
        """``Bridge.platform_state`` (GUI thread): ``platform`` was paused / resumed, or a cooldown / rest of it began.
        The pauses go to settings.json and the cooldowns to scheduler_state.json at once (a crash or a Windows restart
        must not forget them); then the safety part (``_on_platform_state``) and the filter chips follow.  Nothing after
        the exit's own save (the next instance, an upgrade taking over, may have written these files already)."""
        if getattr(self, "_exit_saved", False):
            return
        self._save_platform_pauses()
        self._save_waits()
        hooks = [lambda: self._on_platform_state(platform), self._facets_refresh]
        if getattr(self, "_v3_enabled", False):
            bar = getattr(self, "_v3_commandbar", None)
            if bar is not None and hasattr(bar, "refresh_platform_health"):
                hooks.append(bar.refresh_platform_health)
        for hook in hooks:
            try:
                hook()
            except Exception:  # noqa: BLE001 - a display / notice problem must not stop the other
                _log.exception("平台状态（%s）更新出错", platform)

    def _save_platform_pauses(self) -> None:
        """The scheduler's platform pauses into settings.json (``paused_platforms``), only when they changed.  v0.17: a
        save that fails is told to ``_write_failed('settings', exc)`` and tried again with the next platform state
        change and at the exit (a pause must survive a restart); one that works to ``_write_ok('settings')``."""
        unsaved = getattr(self, "_pauses_unsaved", False)
        try:
            pauses = self.sched.paused_platforms()
            if pauses == self.s.paused_platforms and not unsaved:
                return
            self.s.paused_platforms = pauses
            self.s.save()
        except Exception as exc:  # noqa: BLE001 - never let bookkeeping break the UI
            if not unsaved:
                _log.exception("保存平台暂停状态失败")       # (once per run of failures)
            self._pauses_unsaved = True
            hook, args = self._write_failed, ("settings", exc)
        else:
            self._pauses_unsaved = False
            hook, args = self._write_ok, ("settings",)
        try:
            hook(*args)
        except Exception:  # noqa: BLE001 - telling about it must never break the state change
            _log.exception("设置保存结果的提示出错")

    def _download_window(self) -> tuple[str, str] | None:
        """(start, end) of the download time window for the scheduler, None when the feature is off."""
        if not self.s.window_enabled:
            return None
        return str(self.s.window_start or "00:00"), str(self.s.window_end or "00:00")

    def _report_settings_errors(self) -> None:
        """Settings.load() had to reset invalid values: tell the user once and persist the corrected file."""
        errs = list(getattr(self.s, "load_errors", ()) or ())
        if not errs:
            return
        self.s.load_errors = []
        self._on_sched_notice("设置文件有误", "以下设置无效，已恢复默认：" + "；".join(errs[:4])
                              + (f" 等 {len(errs)} 项" if len(errs) > 4 else ""))
        try:
            self.s.save()
        except Exception:  # noqa: BLE001
            pass

    def _refresh_spec(self, spec: TaskSpec) -> None:
        """Refresh webpage task options immediately before start; v0.44: BT follows the single-point policy gate
        (closed: the historical read-only refusal; open: the BT root / options.bt refresh of settings)."""
        if spec.platform == "bt":
            from ..core.bt_policy import bt_enabled
            from ..core.settings import refresh_bt_spec

            if not bt_enabled():
                raise UnsupportedError("此版本已移除内置 BT 下载；历史 BT 记录仅供查看。")
            refresh_bt_spec(spec, self.s)
            return
        if isinstance(getattr(spec.options, "media", None), dict) and "connection" in spec.options.media:
            from ..core.collection_connection import connection_from_spec

            if connection_from_spec(spec) is None:
                raise UnsupportedError("来源连接无效，请重新连接并选择文件。")
            # The user approved these exact file/output/options. A live session
            # cannot silently migrate to a new route or output when queued.
            return
        spec.out_dir = self.s.out_dir
        spec.proxy = self.s.proxy_for(spec.platform)
        spec.cookies = None if getattr(spec.options, "media", None) else self.s.cookie_spec(spec.platform)
        # quality / size caps as configured *now* (so changing them applies to queued / retried / restored
        # tasks); a subscribed link keeps its own 画质上限 override (Subscription.max_height)
        opts = spec.options
        if opts is not None and hasattr(opts, "max_height"):
            opts.max_height = self._max_height_for_spec(spec)
            opts.max_file_mb = self.s.file_size_cap()
        if opts is not None and hasattr(opts, "min_free_mb"):
            opts.min_free_mb = int(self.s.reserve_gb() * 1024)      # v0.12 保留空间 (0 = no check)
        if opts is not None and hasattr(opts, "yt") and spec.platform == Platform.YOUTUBE.value:
            opts.yt = self.s.yt_options(opts.yt)
        # v0.16: request interval, files per task, chunks and speed limit as configured now, too (queued tasks, retries
        # and bulk rows start with what 设置 says; a running task keeps its values)
        if opts is not None and hasattr(opts, "sleep") and hasattr(opts, "file_workers"):
            opts.sleep = float(self.s.sleep.get(spec.platform, 1.0))
            opts.file_workers = self.s.file_workers
            if hasattr(opts, "chunks"):
                opts.chunks = max(1, int(self.s.chunks_per_file or 1))
            if hasattr(opts, "speed_limit_kb"):
                opts.speed_limit_kb = max(0, int(self.s.speed_limit_kb or 0))
        # v0.12: a task without the automatic name of its subscription (one v0.11 left in tasks.json, its 重试, a pasted
        # subscribed link) gets it - the hint to a v0.11 folder of an author who renamed (engines.accounts step 3);
        # before its first run, which renames the subscription after the folder it used
        if not getattr(spec, "folder_hint", "x"):
            sub = self._subscription_of(spec)
            if sub is not None:
                spec.folder_hint = self._folder_hint(sub)
