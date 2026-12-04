"""Web/video download settings; legacy BT preferences remain stored but have no editor."""
from __future__ import annotations

import copy
import math
import os
from dataclasses import fields as dataclass_fields, replace
from pathlib import Path

from PySide6.QtCore import QEvent, QTime, QTimer, Qt, Signal
from PySide6.QtGui import QGuiApplication, QPalette
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox,
                               QFileDialog, QFormLayout, QFrame, QGridLayout, QGroupBox, QHBoxLayout, QHeaderView,
                               QLabel, QLineEdit, QMessageBox, QPushButton, QScrollArea, QSpinBox, QTableWidget,
                               QTableWidgetItem, QTabWidget, QTimeEdit, QVBoxLayout, QWidget)

from ..core import autostart
from ..core import platforms as PF
from ..core.models import PLATFORM_LABELS, Platform
from .bandwidth_display import budget_text

from ..core.settings import (LOGIN_PLATFORMS, MAX_FILE_MB_LIMIT, PLATFORMS, PROXY_POLICIES,
                             PROXY_POLICY_LABELS, QUALITY_HEIGHTS, YT_CODECS, YT_PACES, Settings,
                             normalize_proxy_url, quality_label, system_proxy)
from .app import ui_color
from .guards import settle_default
from .login_dialog import before_first_login
from .platform_rows import ShowAllButton, scope_of
from .task_archive import MAX_SAVED_TASKS

COOKIE_MODES = [("auto", "自动（有登录状态就用）"), ("none", "不使用"), ("file", "cookies.txt 文件"),
                ("browser", "从浏览器读取")]
BROWSERS = ["firefox", "edge", "chrome", "brave", "opera", "vivaldi"]
PROXY_HINT = "海外平台走代理、国内平台直连可避免被代理拖慢或风控"
ARCHIVE_KEEP_MIN = 100
PROXY_INVALID_TEXT = "全局代理地址无效，改用 http://主机:端口、socks5://主机:端口 或留空。"
QUALITY_HINT = "视频选不超过上限的最高画质。没有符合项时选最低画质，图片不受影响。"
SIZE_HINT = ("图片和视频仅在预知大小时限量，跳过原因见任务日志。"
             "画质和大小设置只影响新下载的文件，已下载的文件不会按新的画质或大小重新下载。")
# v0.12 保留空间 (Settings.min_free_gb; 0 = 不检查)
MIN_FREE_MAX_GB = 1000.0
MIN_FREE_HINT = ("磁盘空间低于保留值时停止启动任务，正在下载的任务会在写满前暂停。"
                 "空闲空间超过保留值 1 GB 后自动继续。读不到空间时跳过检查，0 = 不检查。")


# Public callers navigate by name; removed legacy pages fall back to General.
TABS = {"general": 0, "concurrency": 1, "cookie": 2, "network": 3, "quality": 4, "youtube": 5, "platforms": 6}
MEDIA_KIB_MAX = 2_000_000

# ---- YouTube
YT_CODEC_LABELS = {"compat": "兼容优先（H.264，到处都能播，推荐）", "best": "画质优先（VP9 / AV1，更清晰，文件更大）"}
YT_PACE_LABELS = {"safe": "稳妥（视频之间 10–20 秒，推荐）", "fast": "较快（3 秒，容易被限流）"}
YT_TOP_HINT = "YouTube 匿名下载，无需账号或 Cookie。并发、间隔、代理及画质上限在对应设置页调整。"
YT_CODEC_HINT = "画质优先常选到 AV1：在「大图浏览」里播放需要显卡支持 AV1 硬解"
YT_PACE_HINT = "只影响频道 / 播放列表 / 订阅更新；粘贴的单个视频立即开始"
YT_SOLVER_OK = "YouTube 解题器：{runtime} · ejs {ejs} 正常"
YT_SOLVER_BAD = "YouTube 解题器不可用：{note}"

# ---- v0.16 我使用的平台 / 平台探测 / 内核更新 (常规)
MY_PLATFORMS_TITLE = "我使用的平台"
MY_AUTO = "自动（按任务、订阅、登录和已下载内容选出）"
MY_MANUAL = "手动选择"
MY_AUTO_NOW = "现在是：{names}"
MY_AUTO_NONE = "现在还没有用过的平台：列表显示全部平台"
MY_PLATFORMS_HINT = ("未选平台默认隐藏，仍可下载。通过「显示全部平台」查看。"
                     "有任务、登录异常、暂停或冷却中的平台始终显示。")
PROBE_SCOPE_LABELS = {"mine": "每天探测我使用的平台", "all": "每天探测全部平台", "off": "关闭"}
PROBE_SCOPE_TIP = ("每天匿名解析公开链接，不下载。失败时通知，详情见「状态」。"
                   "为避免限流，Instagram 仅支持手动探测。")
CHECK_UPDATES_TEXT = "启动时检查下载内核有没有新版本（只提示，不安装）"
CHECK_UPDATES_TIP = "新版本仅提示，安装用「内核更新」"
AUTO_KERNEL_TEXT = "平台连续失败时自动更新内核（gallery-dl / yt-dlp）"
AUTO_KERNEL_TIP = ("Instagram、X、TikTok、B站、YouTube 连续失败时自动安装，每个内核 6 小时最多一次。"
                   "Instagram 要求验证或跳回首页时跳过。")
# v0.16 P1: Instagram 节奏 (ig_pacing) and the 下载目录 check
IG_PACING_TITLE = "Instagram 节奏（保护小号）"
IG_PACING_LABELS = {"on": "开：每下完一个主页休息 {lo}–{hi} 秒，连续下载 {h} 小时休息 {m} 分钟（推荐）",
                    "after_block": "平时关；被跳回首页后开 {after} 小时",
                    "off": "关（容易被 Instagram 限流或跳回首页）"}
IG_PACING_HINT = "只影响 Instagram 的主页 / 合集；手动粘贴的单条链接立即开始。"
IG_ESTIMATE = "按任务列表里的 {n} 个 Instagram 主页估算：每轮约多用 {t}。"
IG_ESTIMATE_NONE = "任务列表里还没有 Instagram 主页，估算不了多用的时间。"
OUT_DIR_BAD = "无法使用下载目录（{why}），可换个位置。"
OUT_DIR_SYNCED = "下载内容将由 {svc} 同步到云端，仍使用此目录吗？"
SAVE_FAILED = "设置没有保存：{why}"
# v0.17 the dialog's size and the platform tables' cells
DEFAULT_WIDTH = 720
MIN_DEFAULT_HEIGHT = 560
SCREEN_SHARE = 0.9                  # the default height takes at most this share of the screen's height
CELL_PAD = 3                        # px above and below a control in a platform table's cell
CELL_SIDE = 2
_OUT_BAD_CHARS = set('<>"|?*')


def out_dir_problem(path: str) -> str:
    """Why ``path`` cannot be the download directory ('' = fine): not a full path, characters Windows refuses, a drive
    that does not exist, or a folder that cannot be created / written (it is created when missing)."""
    p = str(path or "").strip()
    if not p or not os.path.isabs(p):
        return "需要完整路径，例如 D:\\下载"
    drive, rest = os.path.splitdrive(p)
    if any(c in _OUT_BAD_CHARS or ord(c) < 32 for c in rest):
        return "路径里有 Windows 不允许的字符"
    if drive and not os.path.exists(drive + os.sep):
        return f"找不到磁盘 {drive}"
    try:
        os.makedirs(p, exist_ok=True)
        probe = os.path.join(p, f".cozone_write_test_{os.getpid()}")
        with open(probe, "w", encoding="utf-8") as fh:
            fh.write("ok")
        os.remove(probe)                       # (our own probe file)
    except OSError as e:
        return f"无法在这里创建文件夹或写入文件（{e.strerror or e}）"
    return ""


def _duration(seconds: float) -> str:
    m = int(round(seconds / 60.0))
    if m < 60:
        return f"{max(1, m)} 分钟"
    return f"{m // 60} 小时" + (f" {m % 60} 分钟" if m % 60 else "")


def synced_folder(path: str) -> str:
    """The sync service whose folder holds ``path`` ('OneDrive', 'Dropbox' ...; '' = none known): the OneDrive
    folders Windows names in %OneDrive% / %OneDriveConsumer% / %OneDriveCommercial%, and folders named like a sync
    client's (「OneDrive - 公司名」, 「Dropbox (个人)」 too). The shared compatibility helper only inspects the path;
    it does not start an engine or read download state."""
    from ..engines.bt_storage import sync_service

    p = str(path or "").strip()
    return sync_service(p) if p else ""






def yt_solver_text() -> tuple[str, bool]:
    """The solver line of the YouTube page (``engines.js_runtime.runtime_status``, which starts no process)."""
    try:
        from ..engines import js_runtime

        st = js_runtime.runtime_status()
    except Exception as e:  # noqa: BLE001 - shown, never raised
        return YT_SOLVER_BAD.format(note=f"{type(e).__name__}"), False
    if st.get("ok"):
        runtime = f"{st.get('runtime') or 'deno'} {st.get('version') or ''}".strip()
        return YT_SOLVER_OK.format(runtime=runtime, ejs=st.get("ejs") or "?"), True
    return YT_SOLVER_BAD.format(note=str(st.get("note") or "原因未知")), False


def cell_box(widget: QWidget) -> QWidget:
    """``widget`` in a box with CELL_PAD px above and below it (a platform table's cell: the control never touches the
    row's edge; the column's width follows the box)."""
    box = QWidget()
    lay = QHBoxLayout(box)
    lay.setContentsMargins(CELL_SIDE, CELL_PAD, CELL_SIDE, CELL_PAD)
    lay.setSpacing(0)
    lay.addWidget(widget)
    return box


def full_table_height(table: QTableWidget) -> int:
    """The height that shows every row of ``table`` (hidden ones too) without a scroll bar."""
    rows = table.verticalHeader().defaultSectionSize() * table.rowCount()
    head = table.horizontalHeader().sizeHint().height() if not table.horizontalHeader().isHidden() else 0
    return rows + head + 2 * table.frameWidth() + 2


def available_height(widget) -> int:
    """The available height of the screen ``widget`` is on (the primary screen before it is shown); 0 = unknown."""
    screen = widget.screen() if widget is not None else None
    screen = screen or QGuiApplication.primaryScreen()
    return screen.availableGeometry().height() if screen is not None else 0


def compact_rows(table: QTableWidget) -> int:
    """Rows only as tall as their cell widgets (v0.14: nine platforms fit the default size); returns the height."""
    h = 0
    for r in range(table.rowCount()):
        for c in range(table.columnCount()):
            w = table.cellWidget(r, c)
            if w is not None:
                h = max(h, w.sizeHint().height())
    h = max(h + 1, table.fontMetrics().height() + 6)
    vh = table.verticalHeader()
    vh.setMinimumSectionSize(min(vh.minimumSectionSize(), h))
    vh.setDefaultSectionSize(h)
    return h


def _hint(text: str) -> QLabel:
    lab = QLabel(text)
    lab.setWordWrap(True)
    lab.setForegroundRole(QPalette.PlaceholderText)
    return lab


class SettingsDialog(QDialog):
    motion_preferences_changed = Signal(str, int)

    def __init__(self, settings: Settings, parent=None, tab: str | int = "general",
                 finished_tasks: int | None = None, *, support_provider=None, support_checker=None,
                 support_context_provider=None):
        """``finished_tasks``: how many ended tasks the live list holds right now (the main window passes it);
        lowering 「最多保留 N 条」 below that number asks for confirmation, because the surplus is archived on
        the next save."""
        super().__init__(parent)
        self.s = settings
        self.finished_tasks = finished_tasks
        # Optional, metadata-only producer/fast check submission. A check service
        # owns all async generation/version validation and process cancellation.
        self._support_provider = support_provider
        self._support_default_provider = None
        self._support_checker = support_checker
        self._support_dialog = None
        self._support_controller = None
        self._support_binding = None
        self._support_context_provider = support_context_provider
        self._support_versions = {}
        self._support_record_sha256 = ""
        self._support_source_epoch = ""
        self.finished.connect(self._close_platform_support)
        self.setWindowTitle("设置")
        self.resize(DEFAULT_WIDTH, MIN_DEFAULT_HEIGHT)
        # v0.16: 「显示全部平台（N）」 of the four platform tables (their rows outside 我使用的平台 are hidden)
        self.show_all_btn = ShowAllButton(self)
        tabs = self.tabs = QTabWidget()
        tabs.addTab(self._general_tab(), "常规")
        tabs.addTab(self._concurrency_tab(), "并发与速度")
        tabs.addTab(self._cookie_tab(), "登录 / Cookie")
        tabs.addTab(self._network_tab(), "网络")
        tabs.addTab(self._quality_tab(), "画质与大小")
        tabs.addTab(self._youtube_tab(), "YouTube")
        tabs.addTab(self._platforms_tab(), "平台")
        self._page_scrolls = []
        # The stack's minimum is the largest page, even when another tab is shown.
        # Keep the tabs and Save/Cancel reachable on short screens; tall content scrolls.
        for index in range(tabs.count()):
            page = tabs.widget(index)
            if isinstance(page, QScrollArea):
                continue
            label = tabs.tabText(index)
            tabs.removeTab(index)
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QFrame.NoFrame)
            scroll.setWidget(page)
            self._page_scrolls.append(scroll)
            tabs.insertTab(index, scroll, label)
        for t in (self.plat, self.ck, self.px, self.quality_table):
            compact_rows(t)
        for table, plats in ((self.plat, PLATFORMS), (self.ck, LOGIN_PLATFORMS), (self.px, PLATFORMS),
                             (self.quality_table, PLATFORMS)):
            self.show_all_btn.add_table(table, plats)
        self._my_platforms_changed()
        tabs.currentChanged.connect(self._tab_changed)
        reveal = tab == "my_platforms"                 # (v0.16: 常规, scrolled to 我使用的平台)
        tab = "general" if reveal else tab
        tabs.setCurrentIndex(TABS.get(tab, TABS["general"]) if isinstance(tab, str) else int(tab))
        self._tab_changed(tabs.currentIndex())
        if reveal:
            QTimer.singleShot(0, self, self.reveal_my_platforms)
        btns = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        btns.button(QDialogButtonBox.Ok).setText("保存")
        btns.button(QDialogButtonBox.Cancel).setText("取消")
        btns.accepted.connect(self._save)
        btns.rejected.connect(self.reject)
        bottom = QHBoxLayout()
        bottom.addWidget(self.show_all_btn)
        bottom.addStretch(1)
        bottom.addWidget(btns)
        lay = QVBoxLayout(self)
        lay.addWidget(tabs)
        lay.addLayout(bottom)
        # v0.16: Enter saves (the one default button); the wheel never changes a box that was not clicked (bootstrap)
        settle_default(self, btns.button(QDialogButtonBox.Ok))
        self.resize(DEFAULT_WIDTH, self.default_height())

    def default_height(self) -> int:
        """Fit the platform tables within SCREEN_SHARE of the available screen height."""
        tables = (self.plat, self.px, self.quality_table)
        held = [(w, w.minimumHeight()) for w in tables]
        for i in range(self.tabs.count()):
            self.tabs.widget(i).ensurePolished()      # (a page not shown yet: its style's sizes, as when shown)
        try:
            for t in tables:
                visible = min(11, sum(not t.isRowHidden(row) for row in range(t.rowCount())))
                t.setMinimumHeight(t.horizontalHeader().sizeHint().height() + 2 * t.frameWidth() + 2
                                   + t.verticalHeader().defaultSectionSize() * visible)
            QApplication.sendPostedEvents(None, QEvent.LayoutRequest)
            need = self.sizeHint().height()
            chrome = need - self.tabs.sizeHint().height() + self.tabs.tabBar().sizeHint().height() + 4
            need = max(need, max((scroll.widget().sizeHint().height() for scroll in self._page_scrolls), default=0)
                       + chrome)
        finally:
            for w, h in held:
                w.setMinimumHeight(h)
            QApplication.sendPostedEvents(None, QEvent.LayoutRequest)
            self.layout().activate()
        avail = available_height(self)
        cap = int(avail * SCREEN_SHARE) if avail else max(MIN_DEFAULT_HEIGHT, need)
        return max(min(MIN_DEFAULT_HEIGHT, cap), min(need, cap))

    def showEvent(self, event):  # noqa: N802 - Qt override
        super().showEvent(event)
        self._update_motion_hint()
        handle = self.windowHandle()
        if handle is not None and not getattr(self, "_motion_window_connected", False):
            handle.screenChanged.connect(self._update_motion_hint)
            self._motion_window_connected = True
        # Qt can retain a temporary minimum from default_height() until the first
        # show/layout pass. Fit again after that pass, before the user interacts.
        QTimer.singleShot(0, self, self._fit_available_height)

    def _fit_available_height(self):
        available = available_height(self)
        cap = int(available * SCREEN_SHARE)
        if available and self.height() > cap:
            self.resize(self.width(), max(self.minimumSizeHint().height(), cap))

    # ------------------------------------------------------------------ tabs
    def _platforms_tab(self):
        from ..core.platform_matrix import rows
        from ..core.settings import app_dir
        from .platform_matrix import PlatformMatrix

        try:
            from ..core.updater import recorded_versions

            versions = recorded_versions()
        except (ImportError, OSError, ValueError):
            versions = {}                 # The optional updater is not required to open local settings.

        self._support_versions = versions  # existing metadata snapshot, no new GUI IO
        parent = self.parent()
        health = getattr(parent, "health", None)
        sched = getattr(parent, "sched", None)
        login_files = {}
        for key in PF.keys(login=True):
            choice = self.s.cookie_choice(key)
            if choice.mode == "browser":
                login_files[key] = {"browser": True}
                continue
            path = Path(choice.file) if choice.mode == "file" and choice.file else (
                app_dir() / "cookies" / f"{key}.txt" if choice.mode == "auto" else None)
            try:
                login_files[key] = bool(path is not None and path.stat().st_size > 0)
            except OSError:
                login_files[key] = False
        data = rows(self.s, health.latest() if health is not None else {},
                    sched.platform_states() if sched is not None else {},
                    login_files=login_files, versions=versions)
        visible = set(scope_of(self))
        self.platform_matrix = PlatformMatrix([replace(row, shown=row.key in visible) for row in data], self)
        self.platform_matrix.modify_requested.connect(self._matrix_modify)
        self.platform_matrix.support_requested.connect(self._matrix_support)
        return self.platform_matrix

    def _support_snapshot(self, key):
        from .platform_support import _get, unavailable_view

        label = next((row.label for row in self.platform_matrix.rows if row.key == key), key)
        try:
            if self._support_provider is None:
                if self._support_default_provider is None:
                    from .. import __version__
                    from .platform_support_provider import PackagedSupportProvider

                    self._support_default_provider = PackagedSupportProvider(PF.REGISTRY,
                        app_version=__version__, versions=self._support_versions)
                view = self._support_default_provider(key)
            else:
                view = self._support_provider(key)
            if _get(view, "key", "") != key:
                return unavailable_view(key, label, "本地资料不属于当前平台，尚未应用。")
            return view
        except Exception:
            # An unavailable optional producer must not make settings impossible
            # to open, and must never turn unknown into a compatible state.
            return unavailable_view(key, label, "本地能力资料暂未加载；原平台设置仍可使用。")

    def _matrix_support(self, key):
        from .platform_support import PlatformSupportDialog

        if not any(row.key == key for row in self.platform_matrix.rows):
            return
        dialog = self._support_dialog
        if dialog is None:
            dialog = PlatformSupportDialog(self)
            self._support_dialog = dialog
            dialog.check_requested.connect(lambda value, dialog=dialog: self._platform_support_check(dialog, value))
            dialog.settings_requested.connect(lambda value, dialog=dialog: self._platform_support_settings(dialog, value))
            dialog.closed.connect(lambda _value, dialog=dialog: self._forget_platform_support(dialog))
            dialog.destroyed.connect(lambda _obj=None, dialog=dialog: self._forget_platform_support(dialog))
        dialog.set_view(self._support_snapshot(key))
        if self._support_checker is None:
            self._bind_platform_kernel(dialog, key)
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def _platform_support_check(self, dialog, key):
        if dialog is not self._support_dialog or dialog.platform_key != key or dialog._closed:
            return False
        if self._support_checker is None:
            return False
        try:
            # Submit only: the callback must not perform IO on the GUI thread.
            self._support_checker(key)
        except Exception:
            from .platform_support import unavailable_view

            dialog.set_view(unavailable_view(key, reason="本地核对未能开始，请稍后重试。"))
            return False
        return True

    def set_platform_support_view(self, view):
        """Apply only after the owner validated generation and kernel fingerprints."""
        from .platform_support import _get

        dialog = self._support_dialog
        if dialog is None or dialog._closed or _get(view, "key", "") != dialog.platform_key:
            return False
        dialog.set_view(view)
        if self._support_checker is None:
            from .platform_support_provider import local_check_policy

            allowed, _reason = local_check_policy(PF.info(dialog.platform_key), PF.REGISTRY)
            busy = self._support_controller is not None and self._support_controller.busy
            dialog.check_button.setEnabled(allowed and bool(_get(view, "can_check", False)) and not busy)
        return True

    def _platform_support_settings(self, dialog, key):
        if dialog is self._support_dialog and not dialog._closed and dialog.platform_key == key:
            dialog.close()
            self._matrix_modify(key)

    def _forget_platform_support(self, dialog):
        if dialog is self._support_dialog:
            self._support_dialog = None
            binding, self._support_binding = self._support_binding, None
            if binding is not None:
                binding.close()

    def _close_platform_support(self):
        dialog, self._support_dialog = self._support_dialog, None
        binding, self._support_binding = self._support_binding, None
        if binding is not None:
            binding.close()
        if dialog is not None and not dialog._closed:
            dialog.close()
        controller, self._support_controller = self._support_controller, None
        if controller is not None:
            controller.close()

    def _platform_kernel_context(self, key):
        if self._support_context_provider is not None:
            return self._support_context_provider(key)
        from .platform_kernel_check import context_from_cached

        view = self._support_snapshot(key)
        identity = self._support_default_provider.identity(key) if self._support_provider is None else {}
        from ..core.legacy_names import profile_directory

        root = profile_directory()
        return context_from_cached(PF.info(key), PF.REGISTRY, view,
            self._support_versions, root, record_sha256=self._support_record_sha256,
            source_epoch=self._support_source_epoch, **identity)

    def _accept_platform_kernel_result(self, response):
        if self._support_provider is None and self._support_default_provider is not None \
                and self._support_controller is not None and self._support_controller.owns_response(response):
            from .platform_kernel_check import snapshots_from_result

            values = snapshots_from_result(response)
            if values:
                self._support_default_provider.set_actual_snapshots(values)

    def _bind_platform_kernel(self, dialog, key):
        from .local_kernel_controller import LocalKernelController
        from .platform_kernel_check import PlatformKernelBinding, VIEW_FIELDS, _get
        from .platform_support_provider import local_check_policy

        allowed, reason = local_check_policy(PF.info(key), PF.REGISTRY)
        if not allowed:
            binding, self._support_binding = self._support_binding, None
            if binding is not None:
                binding.close()
            if self._support_controller is not None:
                self._support_controller.cancel()
            value = {name: _get(self._support_snapshot(key), name) for name in VIEW_FIELDS}
            value["can_check"] = False
            dialog.set_view(value)
            dialog.check_button.setToolTip(reason)
            return
        if self._support_controller is None:
            self._support_controller = LocalKernelController(self)
        if self._support_binding is None or self._support_binding.dialog is not dialog:
            self._support_binding = PlatformKernelBinding(dialog, self._support_controller,
                context_factory=self._platform_kernel_context, view_factory=self._support_snapshot,
                on_result=self._accept_platform_kernel_result)
        try:
            self._support_binding.refresh_context(key)
            dialog.check_button.setToolTip(reason)
        except (ValueError, RuntimeError):
            self._support_controller.cancel()
            value = {name: _get(self._support_snapshot(key), name) for name in VIEW_FIELDS}
            entry = dict(name="主动本地接口检查", value="检查尚未准备好",
                         detail="缓存来源无法确认，请关闭设置后重开或刷新来源；没有执行平台请求。")
            value["evidence"] = (*tuple(value.get("evidence") or ()), entry)
            value["can_check"] = False
            dialog.set_view(value)

    def set_platform_support_sources(self, versions, *, record_sha256="", source_epoch=""):
        """Owner publishes a background source snapshot; no GUI stat/import here."""
        self._support_versions = dict(versions)
        self._support_record_sha256 = record_sha256
        self._support_source_epoch = source_epoch
        if self._support_default_provider is not None:
            self._support_default_provider.update_sources(versions, record_sha256=record_sha256,
                                                          source_epoch=source_epoch)
        if self._support_dialog is not None and self._support_checker is None:
            self._bind_platform_kernel(self._support_dialog, self._support_dialog.platform_key)

    def _matrix_modify(self, key: str) -> None:
        if key == "bt":
            return
        if self.show_all_btn.row_hidden(key):
            self.show_all_btn.show_all = True
            self.show_all_btn.apply()
        self.tabs.setCurrentIndex(TABS["concurrency"])
        if key in PLATFORMS:
            row = list(PLATFORMS).index(key)
            self.plat.selectRow(row)
            self.plat.scrollToItem(self.plat.item(row, 0))
            control = self._slp.get(key)
            if control is not None:
                control.setFocus()

    def _general_tab(self):
        w = QWidget()
        f = QFormLayout(w)
        self.out = QLineEdit(self.s.out_dir)
        browse = QPushButton("浏览…")
        browse.clicked.connect(self._browse)
        row = QHBoxLayout()
        row.addWidget(self.out)
        row.addWidget(browse)
        f.addRow("下载目录", row)

        self.min_free = QDoubleSpinBox()
        self.min_free.setRange(0.0, MIN_FREE_MAX_GB)
        self.min_free.setDecimals(1)
        self.min_free.setSingleStep(0.5)
        self.min_free.setSuffix(" GB")
        self.min_free.setSpecialValueText("不检查")
        self.min_free.setValue(min(MIN_FREE_MAX_GB, self.s.reserve_gb()))
        self.min_free.setToolTip(MIN_FREE_HINT)
        self.min_free.setMaximumWidth(192)
        f.addRow("保留空间（0 = 不检查）", self.min_free)

        media_box = QGroupBox("新任务的默认内容")
        media_layout = QVBoxLayout(media_box)
        media_row = QHBoxLayout()
        self.audios = QCheckBox("音频")
        self.audios.setObjectName("settingsAudios")
        self.audios.setChecked(bool(getattr(self.s, "audios", True)))
        self.documents = QCheckBox("文档与独立字幕")
        self.documents.setObjectName("settingsDocuments")
        self.documents.setChecked(bool(getattr(self.s, "documents", True)))
        media_row.addWidget(self.audios)
        media_row.addWidget(self.documents)
        media_row.addStretch(1)
        media_layout.addLayout(media_row)
        media_layout.addWidget(_hint("图片与视频在抓取区选择；YouTube 字幕仍按原有语言选项单独选择。"))
        f.addRow(media_box)

        self.clip = QCheckBox("监听剪贴板：复制支持的链接后自动填入输入框")
        self.clip.setChecked(self.s.watch_clipboard)
        f.addRow("剪贴板", self.clip)

        appearance = QGroupBox("外观与动效")
        appearance_form = QFormLayout(appearance)
        appearance_form.setVerticalSpacing(8)
        self.theme = QComboBox()
        for k, v in (("system", "跟随系统"), ("light", "浅色"), ("dark", "深色")):
            self.theme.addItem(v, k)
        self.theme.setCurrentIndex(max(0, self.theme.findData(self.s.theme)))
        appearance_form.addRow("配色", self.theme)
        self.motion_mode = QComboBox()
        self.motion_mode.setObjectName("settingsMotionMode")
        self.motion_mode.setAccessibleName("界面动效")
        for key, label in (("system", "跟随系统"), ("full", "完整动效"), ("reduced", "减少动效")):
            self.motion_mode.addItem(label, key)
        self.motion_mode.setCurrentIndex(max(0, self.motion_mode.findData(getattr(self.s, "motion_mode", "system"))))
        self.motion_mode.setToolTip("减少动效时保留状态，省略过渡")
        appearance_form.addRow("界面动效", self.motion_mode)
        self.animation_fps = QComboBox()
        self.animation_fps.setObjectName("settingsAnimationFps")
        self.animation_fps.setAccessibleName("动画帧率上限")
        self.animation_fps.addItem("跟随屏幕（自动）", 0)
        self.animation_fps.addItem("60 Hz 上限（省电）", 60)
        self.animation_fps.setCurrentIndex(max(0, self.animation_fps.findData(getattr(self.s, "animation_fps", 0))))
        self.animation_fps.setToolTip("只影响动画刷新率")
        appearance_form.addRow("动画帧率上限", self.animation_fps)
        self.motion_hint = _hint("")
        self.motion_hint.setObjectName("settingsMotionHint")
        appearance_form.addRow(self.motion_hint)
        for combo in (self.theme, self.motion_mode, self.animation_fps):
            combo.setMaximumWidth(360)
        self.motion_mode.currentIndexChanged.connect(self._update_motion_hint)
        self.animation_fps.currentIndexChanged.connect(self._update_motion_hint)
        self._update_motion_hint()
        f.addRow(appearance)

        self.stop_existing = QSpinBox()
        self.stop_existing.setRange(1, 500)
        self.stop_existing.setValue(max(1, int(self.s.stop_on_existing or 10)))
        self.stop_existing.setSuffix(" 个作品")
        self.stop_existing.setToolTip("只补新内容时，连续命中即停止翻页")
        self.stop_existing.setMaximumWidth(192)
        f.addRow("增量更新：连续已下载过", self.stop_existing)

        self.auto_retry = QSpinBox()
        self.auto_retry.setRange(0, 5)
        self.auto_retry.setValue(int(self.s.auto_retry))
        self.auto_retry.setSpecialValueText("不重试")
        self.auto_retry.setSuffix(" 次")
        self.auto_retry.setToolTip("网络或接口错误20秒后重试，登录验证除外")
        self.auto_retry.setMaximumWidth(192)
        f.addRow("失败自动重试", self.auto_retry)

        self.restore = QCheckBox("重新打开软件时保留任务列表（未完成的任务重新排队，但先暂停）")
        self.restore.setChecked(self.s.restore_tasks)
        f.addRow("任务记录", self.restore)

        self.archive_days = QSpinBox()
        self.archive_days.setRange(0, 3650)
        self.archive_days.setValue(max(0, int(getattr(self.s, "archive_days", 30) or 0)))
        self.archive_days.setSpecialValueText("不归档")
        self.archive_days.setSuffix(" 天")
        self.archive_days.setToolTip("包含已完成、失败和取消的任务")
        self.archive_days.setMaximumWidth(192)
        f.addRow("完成超过 N 天的任务移入归档", self.archive_days)
        self.archive_keep = QSpinBox()
        self.archive_keep.setRange(ARCHIVE_KEEP_MIN, MAX_SAVED_TASKS)        # the hard cap of tasks.json (C4)
        self.archive_keep.setSingleStep(100)
        self.archive_keep.setValue(min(MAX_SAVED_TASKS, max(ARCHIVE_KEEP_MIN,
                                                            int(getattr(self.s, "archive_keep", 2000) or 2000))))
        self.archive_keep.setSuffix(" 条")
        self.archive_keep.setToolTip(f"上限 {MAX_SAVED_TASKS} 条，较早的移入归档")
        self.archive_keep.setMaximumWidth(192)
        f.addRow("最多保留 N 条已结束任务", self.archive_keep)

        self.check_updates = QCheckBox(CHECK_UPDATES_TEXT)
        self.check_updates.setChecked(bool(self.s.check_updates))
        self.check_updates.setToolTip(CHECK_UPDATES_TIP)
        f.addRow("检查更新", self.check_updates)
        # v0.16: the automatic engine update has its own switch (检查更新 only checks for a new version)
        self.auto_update_kernel = QCheckBox(AUTO_KERNEL_TEXT)
        self.auto_update_kernel.setChecked(bool(getattr(self.s, "auto_update_kernel", self.s.check_updates)))
        self.auto_update_kernel.setToolTip(AUTO_KERNEL_TIP)
        f.addRow("自动更新内核", self.auto_update_kernel)

        # v0.16: the daily probe's scope (health_probe_scope; Instagram is never probed automatically)
        self.probe_scope = QComboBox()
        for k in ("mine", "all", "off"):
            self.probe_scope.addItem(PROBE_SCOPE_LABELS[k], k)
        self.probe_scope.setCurrentIndex(max(0, self.probe_scope.findData(self.s.probe_scope())))
        self.probe_scope.setToolTip(PROBE_SCOPE_TIP)
        f.addRow("平台探测", self._row(self.probe_scope, "不自动探测 Instagram"))

        self.sub_auto_hours = QSpinBox()
        self.sub_auto_hours.setRange(0, 168)
        self.sub_auto_hours.setValue(int(self.s.sub_auto_hours or 0))
        self.sub_auto_hours.setSpecialValueText("关闭")
        self.sub_auto_hours.setSuffix(" 小时")
        self.sub_auto_hours.setToolTip("暂停的订阅跳过。独立周期优先，设为 0 时全部关闭。")
        self.sub_auto_hours.setMaximumWidth(192)
        f.addRow("订阅自动更新间隔（小时，0=关闭）", self.sub_auto_hours)

        self.min_tray = QCheckBox("关闭窗口时最小化到托盘")
        self.min_tray.setChecked(bool(self.s.minimize_to_tray))
        self.min_tray.setToolTip("关闭窗口继续下载，从托盘退出")
        f.addRow("系统托盘", self.min_tray)
        self.tray_notify = QCheckBox("托盘气泡提示")
        self.tray_notify.setChecked(bool(self.s.tray_notify))
        self.tray_notify.setToolTip("订阅自动更新完成后提示新增数量")
        f.addRow("", self.tray_notify)

        self.autostart = QCheckBox("开机自动启动（最小化到托盘）")
        self.autostart.setChecked(bool(self.s.autostart))
        self.autostart.setToolTip("登录 Windows 时后台启动。仅写入当前用户启动项，取消即移除，无需管理员权限。")
        f.addRow("开机自启", self.autostart)
        self.my_box = self._my_platforms_box()
        f.addRow(self.my_box)
        f.addRow(self._ig_pacing_box())
        scroll = self.general_scroll = QScrollArea()      # (v0.16: the page grew; the dialog keeps its default size)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidget(w)
        return scroll

    def _update_motion_hint(self, *_args):
        """Screen-reported cadence is a scheduling hint, never a measured presentation rate."""
        screen = self.screen() or QGuiApplication.primaryScreen()
        previous = getattr(self, "_motion_screen", None)
        if previous is not screen:
            try:
                changed = getattr(previous, "refreshRateChanged", None)
                if changed is not None:
                    changed.disconnect(self._update_motion_hint)
            except RuntimeError:
                pass
            self._motion_screen = screen
            changed = getattr(screen, "refreshRateChanged", None)
            if changed is not None:
                changed.connect(self._update_motion_hint)
        try:
            rate = float(screen.refreshRate()) if screen is not None else 0.0
        except (RuntimeError, TypeError, ValueError):
            rate = 0.0
        known = math.isfinite(rate) and 1 <= rate <= 1000
        current = f"当前屏幕报告约 {rate:g} Hz。" if known else "当前屏幕刷新率未知，将使用兼容调度。"
        reduced = self.motion_mode.currentData() == "reduced"
        self.animation_fps.setEnabled(not reduced)
        detail = "减少动效时省略过渡动画。" if reduced else "实际流畅度还取决于窗口合成器、负载与显示设备。"
        self.motion_hint.setText(current + detail)
        self.motion_hint.setToolTip("屏幕报告值，非软件实际帧率")

    def _ig_pacing_box(self) -> QGroupBox:
        """v0.16 P1 「Instagram 节奏」 (``ig_pacing``'s mode) with what it costs for the profiles in the task list."""
        cfg = self.s.ig_pacing_config()
        box = QGroupBox(IG_PACING_TITLE)
        v = QVBoxLayout(box)
        v.setContentsMargins(8, 6, 8, 8)
        self.ig_mode = QComboBox()
        lo, hi = cfg["rest_s"]
        for k in ("on", "after_block", "off"):
            self.ig_mode.addItem(IG_PACING_LABELS[k].format(lo=f"{lo:g}", hi=f"{hi:g}", h=f"{cfg['session_h']:g}",
                                                             m=f"{cfg['session_rest_min']:g}",
                                                             after=f"{cfg['after_block_h']:g}"), k)
        self.ig_mode.setCurrentIndex(max(0, self.ig_mode.findData(cfg["mode"])))
        row = QHBoxLayout()
        row.addWidget(self.ig_mode)
        row.addStretch(1)
        v.addLayout(row)
        self.ig_estimate = _hint(self._ig_estimate_text(cfg))
        v.addWidget(self.ig_estimate)
        v.addWidget(_hint(IG_PACING_HINT))
        return box

    def _ig_estimate_text(self, cfg: dict) -> str:
        """「按任务列表里的 72 个 Instagram 主页估算：每轮约多用 1 小时 15 分钟。」 (the main window counts them)."""
        from .platform_rows import window_hook

        fn = window_hook(self, "_ig_profiles_summary")
        try:
            n, hours = fn() if fn is not None else (0, 0.0)
        except Exception:  # noqa: BLE001 - a hint only
            n, hours = 0, 0.0
        if not n:
            return IG_ESTIMATE_NONE
        lo, hi = cfg["rest_s"]
        extra = n * (lo + hi) / 2.0
        if cfg["session_h"] and hours >= cfg["session_h"]:
            extra += int(hours // cfg["session_h"]) * cfg["session_rest_min"] * 60.0
        return IG_ESTIMATE.format(n=n, t=_duration(extra))

    def reveal_my_platforms(self) -> None:
        """常规, scrolled down to 「我使用的平台」 (the upgrade hint's 「去设置」)."""
        self.tabs.setCurrentIndex(TABS["general"])
        self.general_scroll.ensureWidgetVisible(self.my_box, 0, 8)
        self.my_mode.setFocus()

    def _my_platforms_box(self) -> QGroupBox:
        """v0.16 「我使用的平台」 (``my_platforms``): 自动, or the platforms ticked by hand."""
        box = QGroupBox(MY_PLATFORMS_TITLE)
        v = QVBoxLayout(box)
        v.setContentsMargins(8, 6, 8, 8)
        self.my_mode = QComboBox()
        self.my_mode.addItem(MY_AUTO, "auto")
        self.my_mode.addItem(MY_MANUAL, "manual")
        self.my_now = QLabel("")
        self.my_now.setForegroundRole(QPalette.PlaceholderText)
        self.my_now.setWordWrap(True)
        top = QHBoxLayout()
        top.addWidget(self.my_mode)
        top.addSpacing(10)
        top.addWidget(self.my_now, 1)
        v.addLayout(top)
        grid = QGridLayout()
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(4)
        self.my_boxes: dict[str, QCheckBox] = {}
        for i, p in enumerate(PF.keys(web=True)):       # (the platform lists have no BT row; BT is never probed)
            cb = QCheckBox(PF.label(p))
            from .theme import mark_icon

            cb.setIcon(mark_icon(p))
            cb.toggled.connect(self._my_platforms_changed)
            grid.addWidget(cb, i // 5, i % 5)
            self.my_boxes[p] = cb
        v.addLayout(grid)
        v.addWidget(_hint(MY_PLATFORMS_HINT))
        choice = PF.my_choice(self.s)
        self._auto_set = frozenset(scope_of(self, "auto"))
        self.my_mode.setCurrentIndex(0 if choice == "auto" else 1)
        self._fill_my_boxes(self._auto_set if choice == "auto" else frozenset(choice))
        self.my_mode.currentIndexChanged.connect(self._my_mode_changed)
        return box

    def _fill_my_boxes(self, ticked) -> None:
        manual = self.my_mode.currentData() == "manual"
        for p, cb in self.my_boxes.items():
            cb.blockSignals(True)
            cb.setChecked(p in ticked)
            cb.setEnabled(manual)
            cb.blockSignals(False)
        names = "、".join(PF.label(p) for p in PF.ordered(self._auto_set) if p in self.my_boxes)
        all_shown = set(self.my_boxes) <= set(self._auto_set)
        self.my_now.setText("" if manual else (MY_AUTO_NOW.format(names=names) if not all_shown else MY_AUTO_NONE))

    def _my_mode_changed(self, *_a) -> None:
        # (switching to 手动 starts from what 自动 picks now)
        self._fill_my_boxes(self._auto_set if self.my_mode.currentData() == "auto" else
                            frozenset(p for p, cb in self.my_boxes.items() if cb.isChecked()) or self._auto_set)
        self._my_platforms_changed()

    def my_platforms_choice(self) -> object:
        """The 我使用的平台 value being edited: 'auto' or the ticked platforms (registry order)."""
        if self.my_mode.currentData() == "auto":
            return "auto"
        return [p for p, cb in self.my_boxes.items() if cb.isChecked()]

    def _my_platforms_changed(self, *_a) -> None:
        """The platform tables follow the choice being edited at once."""
        if not hasattr(self, "my_mode"):
            return
        shown = set(scope_of(self, self.my_platforms_choice()))
        for key in PLATFORMS:
            if (self._lim[key].value() != PF.info(key).limit or self._slp[key].value() != PF.info(key).sleep
                    or self._qcap[key].currentData() != 0 or self._pxw[key][0].currentData() != "global"
                    or self._pxw[key][1].text().strip()):
                shown.add(key)
        self.show_all_btn.set_visible_platforms(shown)
        if hasattr(self, "platform_matrix"):
            self.platform_matrix.rows = [replace(row, shown=row.key in shown) for row in self.platform_matrix.rows]
            self.platform_matrix._fill()

    def _tab_changed(self, index: int) -> None:
        self.show_all_btn.set_context(index in (TABS["concurrency"], TABS["cookie"], TABS["network"],
                                                TABS["quality"]))

    def _concurrency_tab(self):
        w = QWidget()
        v = QVBoxLayout(w)
        v.setSpacing(10)
        speed_box = QGroupBox("速度与并发")
        g = QFormLayout(speed_box)
        g.setVerticalSpacing(6)
        self.max_tasks = QSpinBox()
        self.max_tasks.setRange(1, 64)
        self.max_tasks.setValue(self.s.max_tasks)
        g.addRow("同时运行的任务数（总上限）", self.max_tasks)
        self.file_workers = QSpinBox()
        self.file_workers.setRange(1, 32)
        self.file_workers.setValue(self.s.file_workers)
        g.addRow("每个任务同时下载的文件数", self.file_workers)
        self.chunks = QSpinBox()
        self.chunks.setRange(1, 16)
        self.chunks.setValue(max(1, min(16, int(self.s.chunks_per_file or 4))))
        self.chunks.setToolTip("1 为不分块，多段会增加服务器压力")
        g.addRow("每个文件的并行分块数（大文件）", self.chunks)

        self.speed_limit = QSpinBox()
        self.speed_limit.setRange(0, 1_000_000)
        self.speed_limit.setSingleStep(100)
        self.speed_limit.setValue(max(0, int(self.s.speed_limit_kb or 0)))
        self.speed_limit.setSpecialValueText("不限")
        self.speed_limit.setSuffix(" KB/s")
        self.speed_limit.setToolTip("每个网页任务的并行文件 / 分块共享此上限；待启动、重试的任务在启动前更新，"
                                    "正在运行的任务保留原值。\n0 = 不限速。限速时不再因为“节点太慢”切换备用地址。")
        g.addRow("单任务下载上限（0=不限）", self.speed_limit)

        self.global_download = QSpinBox()
        self.global_download.setRange(0, MEDIA_KIB_MAX)
        self.global_download.setSingleStep(100)
        self.global_download.setValue(int(getattr(self.s, "global_download_kb", 0) or 0))
        self.global_download.setSpecialValueText("不限")
        self.global_download.setSuffix(" KiB/s")
        self.global_download.setToolTip("本窗口队列受支持媒体下载合计的平均速率上限，不含 API、协议开销、上传或缓冲瞬时峰值。\n"
                                        "更改后等待原下载进程结束才生效，不会自动中断下载。")
        g.addRow("全局媒体下载上限（0=不限）", self.global_download)
        for spin in (self.max_tasks, self.file_workers, self.chunks, self.speed_limit, self.global_download):
            spin.setMaximumWidth(192)
        schedule_box = QGroupBox("调度与下载时段")
        schedule = QFormLayout(schedule_box)
        schedule.setVerticalSpacing(6)
        self.fair_platform = QCheckBox("同优先级任务按平台轮流开始")
        self.fair_platform.setChecked(bool(getattr(self.s, "fair_platform_start", False)))
        self.fair_platform.setToolTip("不抢占运行任务，不缩短平台冷却")
        schedule.addRow("平台轮转", self.fair_platform)
        self.yield_long_waits = QCheckBox("平台等待至少 5 分钟时让出下载名额")
        self.yield_long_waits.setChecked(bool(getattr(self.s, "yield_long_waits", False)))
        self.yield_long_waits.setToolTip("用于受支持的网页任务；保留原平台等待到期时间，之后继续排队。\n"
                                        "人工验证、暂停、取消及中断保护仍优先。")
        schedule.addRow("长等待让位", self.yield_long_waits)
        getter = getattr(getattr(self.parent(), "sched", None), "budget_state", None)
        state = getter() if callable(getter) else None
        shown = budget_text(state)
        self.bandwidth_state = QLabel(shown.summary)
        self.bandwidth_state.setWordWrap(True)
        self.bandwidth_state.setToolTip(shown.detail)
        self.bandwidth_state.setAccessibleName(shown.summary)
        g.addRow("当前状态", self.bandwidth_state)

        self.window_enabled = QCheckBox("只在时段内下载")
        self.window_enabled.setChecked(bool(self.s.window_enabled))
        self.window_enabled.setToolTip("可跨夜，不打断正在下载的任务")
        self.window_start = QTimeEdit(self._qtime(self.s.window_start, QTime(2, 0)))
        self.window_end = QTimeEdit(self._qtime(self.s.window_end, QTime(7, 0)))
        for te in (self.window_start, self.window_end):
            te.setDisplayFormat("HH:mm")
            te.setEnabled(self.window_enabled.isChecked())
        self.window_enabled.toggled.connect(self.window_start.setEnabled)
        self.window_enabled.toggled.connect(self.window_end.setEnabled)
        wrow = QHBoxLayout()
        wrow.setSpacing(8)                      # (「只在时段内下载」 and 「至」 apart from the time boxes)
        wrow.addWidget(self.window_enabled)
        wrow.addWidget(self.window_start)
        wrow.addWidget(QLabel("至"))
        wrow.addWidget(self.window_end)
        wrow.addStretch(1)
        schedule.addRow("下载时段", wrow)
        v.addWidget(speed_box)
        v.addWidget(schedule_box)

        box = QGroupBox("各平台单独限制（Instagram / X 并发过高容易被限流或封号）")
        bl = QVBoxLayout(box)
        bl.setContentsMargins(6, 4, 6, 6)
        self.plat = QTableWidget(len(PLATFORMS), 3)
        self.plat.setHorizontalHeaderLabels(["平台", "最多同时任务", "请求间隔（秒）"])
        self.plat.verticalHeader().setVisible(False)
        self.plat.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self._lim, self._slp = {}, {}
        for i, p in enumerate(PLATFORMS):
            self.plat.setItem(i, 0, QTableWidgetItem(PLATFORM_LABELS[Platform(p)]))
            sb = QSpinBox()
            sb.setRange(1, 32)
            sb.setValue(int(self.s.limits.get(p, 2)))
            ds = QDoubleSpinBox()
            ds.setRange(0, 60)
            ds.setSingleStep(0.5)
            ds.setValue(float(self.s.sleep.get(p, 1.0)))
            if p == "instagram":
                ds.setToolTip("登录下载的请求间隔至少随机等待 6–12 秒；这里设置得更高时按更长间隔等待，"
                              "主页之间的休息另由 Instagram 节奏保护控制。")
            self.plat.setCellWidget(i, 1, cell_box(sb))
            self.plat.setCellWidget(i, 2, cell_box(ds))
            self._lim[p], self._slp[p] = sb, ds
        bl.addWidget(self.plat)
        v.addWidget(box)
        return w

    def _cookie_tab(self):
        w = QWidget()
        v = QVBoxLayout(w)
        tip = QLabel("默认“自动”：没登录时匿名下载；在“登录管理”里登录过的平台会自动带上登录状态。\n"
                     "“从浏览器读取”在 Windows 上建议用 Firefox（新版 Chrome / Edge 的 Cookie 加密后可能读取失败）。")
        tip.setWordWrap(True)
        v.addWidget(tip)
        self.ck = QTableWidget(len(LOGIN_PLATFORMS), 4)
        self.ck.setHorizontalHeaderLabels(["平台", "方式", "浏览器", "cookies.txt"])
        self.ck.verticalHeader().setVisible(False)
        self.ck.horizontalHeader().setSectionResizeMode(3, QHeaderView.Stretch)
        self.ck.horizontalHeader().resizeSection(1, 190)    # "自动（有登录状态就用）" needs ~165 px
        self._ckw = {}
        for i, p in enumerate(LOGIN_PLATFORMS):          # (v0.14: YouTube has no login)
            c = self.s.cookies.get(p, {})
            self.ck.setItem(i, 0, QTableWidgetItem(PLATFORM_LABELS[Platform(p)]))
            mode = QComboBox()
            for k, label in COOKIE_MODES:
                mode.addItem(label, k)
            mode.setCurrentIndex(max(0, mode.findData(c.get("mode", "auto"))))
            br = QComboBox()
            br.addItems(BROWSERS)
            br.setCurrentText(c.get("browser", "firefox"))
            fl = QLineEdit(c.get("file", ""))
            fl.setPlaceholderText("点击选择…")
            fl.mousePressEvent = lambda e, le=fl: self._pick_cookie(le)
            self.ck.setCellWidget(i, 1, cell_box(mode))
            self.ck.setCellWidget(i, 2, cell_box(br))
            self.ck.setCellWidget(i, 3, cell_box(fl))
            self._ckw[p] = (mode, br, fl)
        v.addWidget(self.ck)
        return w

    def _network_tab(self):
        w = QWidget()
        v = QVBoxLayout(w)
        g = QGroupBox("全局代理")
        f = QFormLayout(g)
        self.proxy = QLineEdit(self.s.proxy)
        self.proxy.setPlaceholderText("http(s)/socks5://主机:端口")
        f.addRow("代理", self.proxy)
        self.sysproxy = QCheckBox("代理留空时使用系统代理" + (f"（当前：{system_proxy()}）" if system_proxy() else "（当前未开启）"))
        self.sysproxy.setChecked(self.s.use_system_proxy)
        f.addRow("", self.sysproxy)
        v.addWidget(g)

        box = QGroupBox("按平台代理")
        bl = QVBoxLayout(box)
        hint = QLabel(PROXY_HINT + "。「跟随全局」= 上面的设置；「直连」= 即使开了系统代理也不走代理；"
                      "「自定义」= 该平台单独用一个代理地址（http:// 或 socks5://）。")
        hint.setWordWrap(True)
        bl.addWidget(hint)
        self.px = QTableWidget(len(PLATFORMS), 3)
        self.px.setHorizontalHeaderLabels(["平台", "策略", "自定义代理地址"])
        self.px.verticalHeader().setVisible(False)
        self.px.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.px.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self._pxw: dict[str, tuple[QComboBox, QLineEdit]] = {}
        for i, p in enumerate(PLATFORMS):
            self.px.setItem(i, 0, QTableWidgetItem(PLATFORM_LABELS[Platform(p)]))
            pol = QComboBox()
            for k in PROXY_POLICIES:
                pol.addItem(PROXY_POLICY_LABELS[k], k)
            pol.setCurrentIndex(max(0, pol.findData(self.s.proxy_policy.get(p, "global"))))
            url = QLineEdit(str(self.s.proxy_custom.get(p, "") or ""))
            url.setPlaceholderText("http(s)/socks5://主机:端口")
            url.setEnabled(pol.currentData() == "custom")
            pol.currentIndexChanged.connect(lambda _i, c=pol, le=url: le.setEnabled(c.currentData() == "custom"))
            self.px.setCellWidget(i, 1, cell_box(pol))
            self.px.setCellWidget(i, 2, cell_box(url))
            self._pxw[p] = (pol, url)
        bl.addWidget(self.px)
        v.addWidget(box, 1)
        return w

    def _quality_tab(self):
        w = QWidget()
        v = QVBoxLayout(w)
        box = QGroupBox("视频画质上限（按平台）")
        bl = QVBoxLayout(box)
        hint = QLabel(QUALITY_HINT)
        hint.setWordWrap(True)
        bl.addWidget(hint)
        self.quality_table = QTableWidget(len(PLATFORMS), 2)
        self.quality_table.setHorizontalHeaderLabels(["平台", "画质上限"])
        self.quality_table.verticalHeader().setVisible(False)
        self.quality_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self._qcap: dict[str, QComboBox] = {}
        for i, p in enumerate(PLATFORMS):
            self.quality_table.setItem(i, 0, QTableWidgetItem(PLATFORM_LABELS[Platform(p)]))
            cb = QComboBox()
            for h in QUALITY_HEIGHTS:
                cb.addItem(quality_label(h), h)
            cb.setCurrentIndex(max(0, cb.findData(self.s.max_height_for(p))))
            cb.setToolTip("原画 = 不限制，下载能拿到的最高画质")
            self.quality_table.setCellWidget(i, 1, cell_box(cb))
            self._qcap[p] = cb
        bl.addWidget(self.quality_table)
        v.addWidget(box, 1)

        f = QFormLayout()
        self.max_file_mb = QSpinBox()
        self.max_file_mb.setRange(0, MAX_FILE_MB_LIMIT)
        self.max_file_mb.setSingleStep(100)
        self.max_file_mb.setValue(self.s.file_size_cap())
        self.max_file_mb.setSpecialValueText("不限")
        self.max_file_mb.setSuffix(" MB")
        self.max_file_mb.setMinimumWidth(140)
        self.max_file_mb.setMaximumWidth(200)
        self.max_file_mb.setToolTip("0 为不限")
        f.addRow("单个文件超过 N MB 时跳过（0 = 不限）", self.max_file_mb)
        v.addLayout(f)
        size_hint = QLabel(SIZE_HINT)
        size_hint.setWordWrap(True)
        v.addWidget(size_hint)
        return w

    # ------------------------------------------------------------------ shared rows / YouTube
    @staticmethod
    def _row(widget, hint: str = "") -> QHBoxLayout:
        row = QHBoxLayout()
        row.addWidget(widget)
        if hint:
            row.addSpacing(10)
            row.addWidget(_hint(hint), 1)
        else:
            row.addStretch(1)
        return row

    @staticmethod
    def _stacked(widget, hint: str) -> QVBoxLayout:
        """A control with its explanation right below it."""
        box = QVBoxLayout()
        box.setSpacing(2)
        row = QHBoxLayout()
        row.addWidget(widget)
        row.addStretch(1)
        box.addLayout(row)
        box.addWidget(_hint(hint))
        return box



    def _youtube_tab(self):
        s = self.s
        w = QWidget()
        v = QVBoxLayout(w)
        v.addWidget(_hint(YT_TOP_HINT))
        f = QFormLayout()
        self.yt_codec = QComboBox()
        for k in YT_CODECS:
            self.yt_codec.addItem(YT_CODEC_LABELS.get(k, k), k)
        self.yt_codec.setCurrentIndex(max(0, self.yt_codec.findData(s.yt_codec)))
        f.addRow("编码偏好", self._stacked(self.yt_codec, YT_CODEC_HINT))
        self.yt_pace = QComboBox()
        for k in YT_PACES:
            self.yt_pace.addItem(YT_PACE_LABELS.get(k, k), k)
        self.yt_pace.setCurrentIndex(max(0, self.yt_pace.findData(s.yt_pace)))
        f.addRow("视频之间等待", self._stacked(self.yt_pace, YT_PACE_HINT))
        text, ok = yt_solver_text()
        self.yt_solver = QLabel(text)
        self.yt_solver.setWordWrap(True)
        self.yt_solver.setTextInteractionFlags(Qt.TextSelectableByMouse)
        if not ok:
            pal = self.yt_solver.palette()
            pal.setColor(QPalette.WindowText, ui_color("error"))
            self.yt_solver.setPalette(pal)
        f.addRow("解题器", self.yt_solver)
        v.addLayout(f)
        v.addStretch(1)
        scroll = QScrollArea()                    # (its long choices never widen the dialog)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidget(w)
        return scroll




    @staticmethod
    def _qtime(text: str, default: QTime) -> QTime:
        t = QTime.fromString(str(text or ""), "HH:mm")
        return t if t.isValid() else default

    # ------------------------------------------------------------------ actions
    def _browse(self):
        d = QFileDialog.getExistingDirectory(self, "选择下载目录", self.out.text())
        if d:
            self.out.setText(d)

    def _pick_cookie(self, le):
        f, _ = QFileDialog.getOpenFileName(self, "选择 cookies.txt", "", "Cookie 文件 (*.txt);;所有文件 (*)")
        if f:
            le.setText(f)

    def invalid_proxy_rows(self) -> list[str]:
        """Platforms whose policy is 自定义 but whose URL is not a usable proxy address."""
        return [p for p, (pol, url) in self._pxw.items()
                if pol.currentData() == "custom" and normalize_proxy_url(url.text()) is None]

    def global_proxy_invalid(self) -> bool:
        """The 全局代理 field holds text that is not a usable proxy address (empty is fine).  Same rule as the
        per-platform 自定义 column (C3: ``127.0.0.1:7890`` without a scheme, ``host:abc``, embedded spaces or a
        full-width scheme used to be saved and handed to the engines as-is)."""
        txt = self.proxy.text().strip()
        return bool(txt) and normalize_proxy_url(txt) is None

    def archive_keep_shrinks_below_count(self) -> int:
        """How many ended tasks the new 「最多保留 N 条」 would push into the archive on the next save (0 = none
        or unknown): only when the value was lowered and the main window told us the live count."""
        n = self.finished_tasks
        if n is None:
            return 0
        new = self.archive_keep.value()
        cur = int(getattr(self.s, "archive_keep", 2000) or 2000)
        return max(0, n - new) if new < cur else 0

    def _gate_first_logins(self) -> list[str]:
        """v0.13: the platforms whose new cookie choice gives a login where none is in use now run the main window's
        小号 gate (``login_dialog.before_first_login``; it acts for 抖音 / 小红书) before the choice is applied: queued
        tasks read these live settings when they start.  Returns those platforms."""
        probe = copy.copy(self.s)
        probe.cookies = dict(self.s.cookies) if isinstance(self.s.cookies, dict) else {}
        out = []
        self._gate_undos = []
        for p, (mode, br, fl) in self._ckw.items():
            probe.cookies[p] = {"mode": mode.currentData(), "browser": br.currentText(), "file": fl.text().strip()}
            try:
                first = bool(probe.cookie_spec(p)) and not self.s.cookie_spec(p)
            except Exception:  # noqa: BLE001 - the choice is saved all the same
                first = False
            if first:
                undo = before_first_login(self, p, str(mode.currentData() or ""))
                if callable(undo):
                    self._gate_undos.append(undo)
                out.append(p)
        return out

    def out_dir_check(self) -> bool:
        """v0.16 P1: a changed 下载目录 - quotes taken off - must be a full, writable path (refused with the reason); a
        synced folder asks once.  True: save."""
        text = self.out.text().strip().strip('"').strip("'").strip()
        if text != self.out.text():
            self.out.setText(text)
        if not text or os.path.normcase(text) == os.path.normcase(str(self.s.out_dir or "")):
            return True
        why = out_dir_problem(text)
        if why:
            QMessageBox.warning(self, "下载目录", OUT_DIR_BAD.format(why=why))
            self.tabs.setCurrentIndex(TABS["general"])
            self.out.setFocus()
            return False
        svc = synced_folder(text)
        if svc:
            r = QMessageBox.question(self, "下载目录", OUT_DIR_SYNCED.format(svc=svc),
                                     QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if r != QMessageBox.Yes:
                self.tabs.setCurrentIndex(TABS["general"])
                self.out.setFocus()
                return False
        return True

    def _save(self):
        s = self.s
        if not self.out_dir_check():
            return
        bad = self.invalid_proxy_rows()
        if bad:
            names = "、".join(PLATFORM_LABELS[Platform(p)] for p in bad)
            QMessageBox.warning(self, "代理地址无效",
                                f"{names} 的自定义代理地址无效。请填写 http://主机:端口 或 socks5://主机:端口，"
                                "或把策略改为「跟随全局」/「直连」。")
            self.tabs.setCurrentIndex(TABS["network"])
            return
        if self.global_proxy_invalid():
            QMessageBox.warning(self, "代理地址无效", PROXY_INVALID_TEXT)
            self.tabs.setCurrentIndex(TABS["network"])
            self.proxy.setFocus()
            return
        surplus = self.archive_keep_shrinks_below_count()
        if surplus > 0:
            r = QMessageBox.question(self, "移入归档",
                                     f"任务列表里现有 {self.finished_tasks} 条已结束的任务，超过新的上限 "
                                     f"{self.archive_keep.value()} 条：保存后约 {surplus} 条最早的会移入归档"
                                     "（不丢弃，「更多 → 查看归档…」可查看）。确定吗？",
                                     QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if r != QMessageBox.Yes:
                self.tabs.setCurrentIndex(TABS["general"])
                self.archive_keep.setFocus()
                return
        self._gate_first_logins()
        # (v0.16 P1: what the settings were, for a save that fails)
        before = {f.name: copy.deepcopy(getattr(s, f.name)) for f in dataclass_fields(s)}
        s.out_dir = self.out.text().strip() or s.out_dir
        s.min_free_gb = round(float(self.min_free.value()), 1)
        s.proxy = normalize_proxy_url(self.proxy.text()) or ""
        s.use_system_proxy = self.sysproxy.isChecked()
        for p, (pol, url) in self._pxw.items():
            s.proxy_policy[p] = pol.currentData()
            s.proxy_custom[p] = url.text().strip()
        s.archive_days = self.archive_days.value()
        s.archive_keep = self.archive_keep.value()
        s.watch_clipboard = self.clip.isChecked()
        s.theme = self.theme.currentData()
        s.audios = self.audios.isChecked()
        s.documents = self.documents.isChecked()
        s.motion_mode = str(self.motion_mode.currentData() or "system")
        s.animation_fps = int(self.animation_fps.currentData() or 0)
        s.stop_on_existing = self.stop_existing.value()
        s.auto_retry = self.auto_retry.value()
        s.restore_tasks = self.restore.isChecked()
        s.check_updates = self.check_updates.isChecked()
        s.auto_update_kernel = self.auto_update_kernel.isChecked()
        s.health_probe_scope = str(self.probe_scope.currentData() or "mine")
        s.health_probe = s.health_probe_scope != "off"
        s.my_platforms = self.my_platforms_choice()
        pacing = dict(s.ig_pacing_config())
        pacing["mode"] = str(self.ig_mode.currentData() or "on")
        s.ig_pacing = pacing
        s.sub_auto_hours = self.sub_auto_hours.value()
        s.minimize_to_tray = self.min_tray.isChecked()
        s.tray_notify = self.tray_notify.isChecked()
        s.max_tasks = self.max_tasks.value()
        s.file_workers = self.file_workers.value()
        s.chunks_per_file = self.chunks.value()
        s.speed_limit_kb = self.speed_limit.value()
        s.global_download_kb = self.global_download.value()
        s.fair_platform_start = self.fair_platform.isChecked()
        s.yield_long_waits = self.yield_long_waits.isChecked()
        s.window_enabled = self.window_enabled.isChecked()
        s.window_start = self.window_start.time().toString("HH:mm")
        s.window_end = self.window_end.time().toString("HH:mm")
        if not isinstance(s.quality_cap, dict):
            s.quality_cap = {}
        for p, cb in self._qcap.items():
            s.quality_cap[p] = int(cb.currentData() or 0)
        s.max_file_mb = self.max_file_mb.value()
        want = self.autostart.isChecked()
        was_autostart = bool(s.autostart)
        s.autostart = want
        for p in PLATFORMS:
            s.limits[p] = self._lim[p].value()
            s.sleep[p] = self._slp[p].value()
        for p in LOGIN_PLATFORMS:
            mode, br, fl = self._ckw[p]
            s.cookies[p] = {"mode": mode.currentData(), "browser": br.currentText(), "file": fl.text().strip()}
        self._save_youtube(s)
        try:
            s.confirm_reset()
        except OSError as e:
            # (v0.16 P1: nothing half-applied - the window keeps the values, the program the old ones)
            for k, v in before.items():
                setattr(s, k, v)
            for undo in reversed(getattr(self, "_gate_undos", [])):
                undo()
            self._gate_undos = []
            QMessageBox.warning(self, "设置", SAVE_FAILED.format(why=e.strerror or e))
            return
        self._gate_undos = []
        # autostart: the registry is only touched when the user turned the option on or off - and only once
        # settings.json was written (a failed save changes nothing, the 「启动」 entry included)
        if want or want != was_autostart:
            if not autostart.set_enabled(want):
                QMessageBox.warning(self, "开机自启", "无法写入注册表「启动」项，开机自启设置未生效。")
        self.motion_preferences_changed.emit(s.motion_mode, s.animation_fps)
        self.accept()

    def _save_youtube(self, s: Settings) -> None:
        """Save only the visible YouTube preferences; legacy BT fields are untouched."""
        s.yt_codec = str(self.yt_codec.currentData() or "compat")
        s.yt_pace = str(self.yt_pace.currentData() or "safe")
