"""Unified Control Center page: Settings + Storage Cleanup (with BT partials) + Health Probes + Kernel Updates + Diagnostics."""
from __future__ import annotations

import copy
from dataclasses import fields as _dc_fields, replace as _dc_replace
from datetime import datetime
import importlib
import importlib.util
import os
from pathlib import Path
import re
import shutil
import time
from typing import Any
import weakref

try:
    import shiboken6
except ImportError:  # pragma: no cover
    shiboken6 = None  # type: ignore[assignment]

from PySide6.QtCore import QEvent, QObject, QRectF, Qt, QTimer, QUrl, SIGNAL, Signal
from PySide6.QtGui import QColor, QDesktopServices, QFont, QImage, QPainter, QPixmap
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLayout,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from ...core import autostart, bt_policy, cleanup as C, diagnostics as D, relocate, settings as _settings_mod, updater
from ...core.bt_policy import bt_enabled
from ...core.external_test_profile import external_test_active
from ...core.legacy_names import PRODUCT_NAME
from ...core.models import PLATFORM_LABELS, Platform
from ...core.platform_groups import builtin_netdisk_source_count
from ...core.search_history_store import clear_all_workspace_search_history
from ...core.settings import PLATFORMS, QUALITY_HEIGHTS, Settings, motion_feel_for, quality_label
from ..qthreads import FnWorker, disconnect_all, release
from .motion import CollapsibleSection, FadeSlideStack, sync_window_motion_policy
from .qt_utils import fmt_bytes
from .theme import (
    ACCENT_LABELS,
    DENSITY_LABELS,
    THEME_LABELS,
    UI_SCALES,
    format_shortcut_display,
    resolve_studio_theme,
    studio_theme,
)
from .widgets import (
    AccentDotButton,
    EmptyState,
    FlowLayout,
    PillSegment,
    StatusBadge,
    StudioCard,
    StudioPageHeader,
    ThemeSwatchButton,
    studio_alert,
    studio_confirm,
)


def app_dir() -> Path:
    return _settings_mod.app_dir()


def cache_dir() -> Path:
    return _settings_mod.cache_dir()


_POSTER_CACHE_SUBDIRS: tuple[str, ...] = (
    "thumbs",
    "cinema_posters",
    "poster_cache",
    "cover_cache",
    "ebook_covers",
    "live-logos",
)
_EPG_CACHE_SUBDIRS: tuple[str, ...] = ("epg_cache",)
_EPG_CACHE_FILES: tuple[str, ...] = ("live-epg-cache.json", "cinema_resolve_cache.json")
_STREAM_TEMP_SUBDIRS: tuple[str, ...] = (
    "stream_cache",
    "media_temp",
    "probe_tmp",
    "temp_cache",
    "ebook_cache",
)
DISPOSABLE_CACHE_SUBDIRS: tuple[str, ...] = (
    _POSTER_CACHE_SUBDIRS + _EPG_CACHE_SUBDIRS + _STREAM_TEMP_SUBDIRS
)
_PROTECTED_USER_SUFFIXES: tuple[str, ...] = (
    ".db",
    ".db-wal",
    ".db-shm",
    ".db-journal",
    ".sqlite",
    ".sqlite3",
    ".sqlite3-wal",
    ".sqlite3-shm",
    ".bin",
    ".bak",
)
_PROTECTED_USER_EXACT: frozenset[str] = frozenset(
    {
        "settings.json",
        "tasks.json",
        "tasks_readonly_delta.json",
        "tasks_archive.jsonl",
        "subscriptions.json",
        "browser_bridge.json",
        "password_vault.json",
        "automation_rules.json",
        "search_history.json",
    }
)
_QUICK_FILTER_PRESETS: tuple[str, ...] = ("代理", "下载目录", "主题", "缓存", "快捷键")


def _is_reparse_or_symlink(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        st = os.lstat(path)
        attrs = getattr(st, "st_file_attributes", 0)
        return bool(attrs & 0x0400)
    except OSError:
        return False


def _is_protected_user_file(path: Path) -> bool:
    name = path.name.lower()
    if name in _PROTECTED_USER_EXACT:
        return True
    if any(name.endswith(sfx) for sfx in _PROTECTED_USER_SUFFIXES):
        return True
    if name.startswith("tasks") and name.endswith(".json"):
        return True
    if name.startswith(("settings.json", "subscriptions.json", "browser_bridge.json")):
        return True
    if any(part.lower() == "cookies" for part in path.parts):
        return True
    return False


def _is_same_or_inside(base: Path, target: Path) -> bool:
    try:
        b = os.path.normcase(os.path.realpath(str(base)))
        t = os.path.normcase(os.path.realpath(str(target)))
        return b == t or os.path.commonpath([b, t]) == b
    except (ValueError, OSError):
        return False


def _dedup_cache_paths(paths: list[Path], exclude_dirs: tuple[Path, ...] = ()) -> list[Path]:
    out: list[Path] = []
    seen: set[str] = set()
    clean_excludes = [p for p in exclude_dirs if str(p).strip()]
    for p in paths:
        if _is_reparse_or_symlink(p):
            continue
        if any(_is_same_or_inside(ex, p) or _is_same_or_inside(p, ex) for ex in clean_excludes):
            continue
        key = os.path.normcase(os.path.abspath(str(p)))
        if key not in seen:
            seen.add(key)
            out.append(p)
    return out


def _disposable_cache_targets(
    base_app_dir: Path | None = None,
    base_cache_dir: Path | None = None,
    *,
    exclude_dirs: tuple[Path, ...] = (),
) -> dict[str, list[Path]]:
    app_root = Path(base_app_dir) if base_app_dir is not None else app_dir()
    croot = Path(base_cache_dir) if base_cache_dir is not None else cache_dir()
    roots = [app_root]
    if os.path.normcase(os.path.abspath(str(croot))) != os.path.normcase(os.path.abspath(str(app_root))):
        roots.append(croot)

    poster_paths = [r / sub for r in roots for sub in _POSTER_CACHE_SUBDIRS]
    epg_paths = [r / sub for r in roots for sub in _EPG_CACHE_SUBDIRS] + [
        r / fn for r in roots for fn in _EPG_CACHE_FILES
    ]
    stream_paths = [r / sub for r in roots for sub in _STREAM_TEMP_SUBDIRS]
    return {
        "poster": _dedup_cache_paths(poster_paths, exclude_dirs),
        "epg": _dedup_cache_paths(epg_paths, exclude_dirs),
        "stream_temp": _dedup_cache_paths(stream_paths, exclude_dirs),
    }


def _scan_disposable_target(target: Path) -> tuple[int, int]:
    if not os.path.lexists(target) or _is_reparse_or_symlink(target):
        return 0, 0
    if target.is_file():
        if _is_protected_user_file(target):
            return 0, 0
        try:
            return int(target.stat().st_size), 1
        except OSError:
            return 0, 0
    if not target.is_dir():
        return 0, 0
    total_bytes = 0
    file_count = 0
    for dirpath, dirnames, filenames in os.walk(target, followlinks=False):
        cur_dir = Path(dirpath)
        dirnames[:] = [
            d for d in dirnames
            if d.lower() != "cookies" and not _is_reparse_or_symlink(cur_dir / d)
        ]
        for fn in filenames:
            fp = cur_dir / fn
            if _is_reparse_or_symlink(fp) or _is_protected_user_file(fp):
                continue
            try:
                total_bytes += int(fp.stat().st_size)
                file_count += 1
            except OSError:
                continue
    return total_bytes, file_count


def scan_disposable_cache_footprint(
    base_app_dir: Path | None = None,
    base_cache_dir: Path | None = None,
    *,
    exclude_dirs: tuple[Path, ...] = (),
) -> dict[str, Any]:
    """Measure disposable thumbnail/poster/EPG/stream cache footprint without touching user data."""
    targets = _disposable_cache_targets(base_app_dir, base_cache_dir, exclude_dirs=exclude_dirs)
    cat_bytes: dict[str, int] = {}
    total_files = 0
    for cat_key, paths in targets.items():
        b_sum = 0
        for p in paths:
            b, cnt = _scan_disposable_target(p)
            b_sum += b
            total_files += cnt
        cat_bytes[cat_key] = b_sum
    total_bytes = sum(cat_bytes.values())
    return {
        "poster_bytes": cat_bytes["poster"],
        "epg_bytes": cat_bytes["epg"],
        "stream_temp_bytes": cat_bytes["stream_temp"],
        "total_bytes": total_bytes,
        "total_mb": round(total_bytes / (1024 * 1024), 2),
        "file_count": total_files,
    }


def _purge_disposable_target(target: Path, errors: list[str]) -> tuple[int, int]:
    if not os.path.lexists(target) or _is_reparse_or_symlink(target):
        return 0, 0
    if target.is_file():
        if _is_protected_user_file(target):
            return 0, 0
        try:
            sz = int(target.stat().st_size)
            target.unlink()
            return sz, 1
        except OSError as exc:
            errors.append(f"{target.name}: {exc}")
            return 0, 0
    if not target.is_dir():
        return 0, 0
    freed = 0
    removed = 0
    for dirpath, dirnames, filenames in os.walk(target, topdown=True, followlinks=False):
        cur_dir = Path(dirpath)
        dirnames[:] = [
            d for d in dirnames
            if d.lower() != "cookies" and not _is_reparse_or_symlink(cur_dir / d)
        ]
        for fn in filenames:
            fp = cur_dir / fn
            if _is_reparse_or_symlink(fp) or _is_protected_user_file(fp):
                continue
            try:
                sz = int(fp.stat().st_size)
                fp.unlink()
                freed += sz
                removed += 1
            except OSError as exc:
                errors.append(f"{fp.name}: {exc}")
    for dirpath, dirnames, _filenames in os.walk(target, topdown=False, followlinks=False):
        cur_dir = Path(dirpath)
        for dn in dirnames:
            dp = cur_dir / dn
            if _is_reparse_or_symlink(dp):
                continue
            try:
                if not any(dp.iterdir()):
                    dp.rmdir()
            except OSError:
                pass
    return freed, removed


def purge_disposable_caches(
    base_app_dir: Path | None = None,
    base_cache_dir: Path | None = None,
    *,
    exclude_dirs: tuple[Path, ...] = (),
) -> dict[str, Any]:
    """Safely delete ONLY disposable poster/cover/EPG/stream temp caches.

    NEVER touches ``.db``, ``settings.json``, ``tasks*.json``, ``subscriptions.json``,
    ``browser_bridge.json``, cookies, or user downloads.
    """
    targets = _disposable_cache_targets(base_app_dir, base_cache_dir, exclude_dirs=exclude_dirs)
    errors: list[str] = []
    cat_freed: dict[str, int] = {}
    total_freed = 0
    total_removed = 0
    for cat_key, paths in targets.items():
        cf = 0
        for p in paths:
            fb, fc = _purge_disposable_target(p, errors)
            cf += fb
            total_freed += fb
            total_removed += fc
        cat_freed[cat_key] = cf
    return {
        "freed_bytes": total_freed,
        "freed_mb": round(total_freed / (1024 * 1024), 2),
        "removed_files": total_removed,
        "categories": cat_freed,
        "errors": errors,
    }


_MIXED_QUALITY_DATA = -1
_SETTINGS_RUNTIME_ATTRS = (
    "_probe_pair",
    "read_only",
    "_reset_pending",
    "_unpreserved_damage",
    "load_origin",
    "load_errors",
    "load_recovered",
    "_committed_download_policy",
)
_SECTION_SEARCH_ALIASES: dict[str, str] = {
    "general": "general",
    "常规与外观": "general",
    "network": "network",
    "网络与策略": "network",
    "engines": "engines",
    "引擎与 bt": "engines",
    "引擎与bt": "engines",
    "health": "health",
    "清理与健康": "health",
}


def _normalize_theme_choice(raw: str | None) -> str:
    """Normalize any current or legacy theme preference into the 2-theme UI choice ('system' | 'dark' | 'light')."""
    val = str(raw or "system").strip().lower()
    if not val or val == "system":
        return "system"
    return "dark" if resolve_studio_theme(val) == "obsidian" else "light"


class _HealthCell(QFrame):
    """Flat borderless card2 cell used inside the platform health status grid."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setFrameShape(QFrame.NoFrame)
        self.setMinimumHeight(34)

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(studio_theme.token("card2")))
        p.drawRoundedRect(QRectF(self.rect()), 8.0, 8.0)
        p.end()


def _make_card_title(text: str, parent: QWidget) -> QLabel:
    lbl = QLabel(text, parent)
    lbl.setProperty("card_title", True)
    f = QFont(lbl.font())
    f.setWeight(QFont.Weight.DemiBold)
    lbl.setFont(f)
    return lbl


class ControlCenterPage(QWidget):
    """Single-window Control Center with top PillSegment (no double sidebar), live card search & dirty save bar."""

    settings_saved = Signal()
    lan_remote_toggled = Signal(bool)
    theme_preference_changed = None  # optional hook wired by StudioWindow

    _TAB_ORDER: tuple[str, ...] = ("general", "network", "engines", "health")
    _HEALTH_REFRESH_TTL_S: float = 15.0
    _LAZY_TAB_ATTRS: dict[str, str] = {
        "proxy_edit": "network",
        "cb_sys_proxy": "network",
        "global_speed_spin": "network",
        "speed_spin": "network",
        "max_tasks_spin": "network",
        "workers_spin": "network",
        "chunks_spin": "network",
        "cb_window": "network",
        "win_start_edit": "network",
        "win_end_edit": "network",
        "_proxy_combos": "network",
        "_proxy_custom_edits": "network",
        "quality_combo": "engines",
        "max_mb_spin": "engines",
        "yt_codec_combo": "engines",
        "yt_pace_combo": "engines",
        "ig_pacing_combo": "engines",
        "cb_bt_enabled": "engines",
        "bt_dir_edit": "engines",
        "bt_down_spin": "engines",
        "bt_up_spin": "engines",
        "bt_enc_combo": "engines",
        "cb_bt_dht": "engines",
        "cb_bt_pex": "engines",
        "cb_bt_lsd": "engines",
        "cb_bt_upnp": "engines",
        "open_automation_btn": "engines",
        "open_vault_btn": "engines",
        "temp_cache_card": "health",
        "slimmer_scan_btn": "health",
        "slimmer_lzx_btn": "health",
        "temp_cache_row": "health",
        "temp_cache_size_lbl": "health",
        "temp_cache_badge": "health",
        "temp_cache_detail_lbl": "health",
        "slimmer_purge_btn": "health",
        "temp_cache_clean_btn": "health",
        "slimmer_summary_lbl": "health",
        "_toolchain_flow": "health",
        "source_pool_card": "health",
        "refresh_pool_health_btn": "health",
        "reset_breaker_btn": "health",
        "source_pool_summary_lbl": "health",
        "source_pool_grid": "health",
        "refresh_subsystem_btn": "health",
        "wal_checkpoint_btn": "health",
        "subsystem_health_lbl": "health",
        "_subsystem_flow": "health",
        "scan_btn": "health",
        "clean_btn": "health",
        "clear_search_history_btn": "health",
        "clean_summary_lbl": "health",
        "dup_scan_btn": "health",
        "dup_clean_btn": "health",
        "dup_summary_lbl": "health",
        "app_update_btn": "health",
        "check_kernel_btn": "health",
        "update_dlg_btn": "health",
        "diag_btn": "health",
        "kernel_lbl": "health",
        "probe_btn": "health",
        "health_grid": "health",
        "backup_card": "health",
        "export_cfg_btn": "health",
        "import_cfg_btn": "health",
        "rollback_cfg_btn": "health",
        "_backup_formats_flow": "health",
        "backup_desktop_badge": "health",
        "backup_web_badge": "health",
        "backup_desc_lbl": "health",
    }

    def __init__(self, host_obj, parent: QWidget | None = None):
        super().__init__(parent)
        self._host = host_obj
        self._cleanup_plan = None
        self._last_storage_report = None
        self._bt_partials: list = []
        self._dup_groups: tuple = ()
        self._loading_settings: bool = False
        self._suppress_external_theme_sync: bool = False
        self._dirty: bool = False
        self._shut: bool = False
        self._theme_unbind = None
        self._workers: set[FnWorker] = set()
        self._health_worker: FnWorker | None = None
        self._health_refresh_gen: int = 0
        self._health_dirty: bool = True
        self._last_health_refresh_at: float = 0.0
        self._rollback_known_available: bool = False
        self._last_subsystem_health: dict | None = None
        self._last_source_pool_health: dict[str, Any] | None = None
        self._built_tabs: set[str] = set()
        self._current_tab: str = "general"
        self._section_pages: dict[str, QWidget] = {}
        self._section_scrolls: dict[str, QScrollArea] = {}
        self._section_cards_cache: dict[str, list[StudioCard]] = {}
        self._card_search_cache: dict[int, tuple[str, str]] = {}
        self._last_seg_labels: dict[str, str] = {}
        self._last_scrolled_card_ref: weakref.ref[QWidget] | None = None
        self._last_temp_cache_stats: dict[str, Any] | None = None
        self._quick_filter_chips: dict[str, QPushButton] = {}
        self._draft: Settings = self._clone_settings(self._host.s)
        self._draft_ui_baseline: dict[str, Any] = {}
        self._committed_ui_baseline: dict[str, Any] = {}

        root = QVBoxLayout(self)
        root.setContentsMargins(24, 18, 24, 14)
        root.setSpacing(10)

        # Unified Header (single row: title + segment tabs + reset action)
        self.sub_seg = PillSegment(
            [
                ("general", "常规与外观"),
                ("network", "网络与策略"),
                ("engines", "引擎与 BT"),
                ("health", "清理与健康"),
            ],
            self,
        )
        self.sub_seg.changed.connect(self._on_user_tab_selected)

        self.page_header = StudioPageHeader("控制中心", segment=self.sub_seg, parent=self)

        self.reset_defaults_btn = QPushButton("恢复默认", self)
        self.reset_defaults_btn.setProperty("tier", "ghost")
        self.reset_defaults_btn.setCursor(Qt.PointingHandCursor)
        self.reset_defaults_btn.setToolTip("重置常规、网络与引擎，保留账号和登录态")
        self.reset_defaults_btn.clicked.connect(lambda: self.reset_to_defaults(confirm=True))
        self.page_header.add_action(self.reset_defaults_btn)

        # Hidden compatibility proxy kept so dirty-state tier checks still pass;
        # the bottom dirty-state bar's "保存并应用" is the single visible save CTA.
        self.save_btn = QPushButton("保存设置", self)
        self.save_btn.setProperty("tier", "ghost")
        self.save_btn.setCursor(Qt.PointingHandCursor)
        self.save_btn.clicked.connect(self.save_settings)
        self.save_btn.hide()
        root.addWidget(self.page_header)

        # Quick-Filter Bar at the top of ControlCenterPage ("搜索设置项")
        self.quick_filter_bar = QFrame(self)
        self.quick_filter_bar.setObjectName("studioSurfaceCard")
        qf_lay = QHBoxLayout(self.quick_filter_bar)
        qf_lay.setContentsMargins(14, 8, 14, 8)
        qf_lay.setSpacing(8)

        self.search_label = QLabel("搜索设置项", self.quick_filter_bar)
        self.search_label.setObjectName("controlQuickSearchLbl")
        self.search_label.setProperty("role", "strong")
        qf_lay.addWidget(self.search_label)

        self.search_box = QLineEdit(self.quick_filter_bar)
        self.search_box.setObjectName("controlQuickSearchBox")
        self.search_box.setAccessibleName("搜索设置项")
        self.search_box.setClearButtonEnabled(True)
        self.search_box.setMinimumWidth(196)
        self.search_box.setMaximumWidth(276)
        self.search_box.setToolTip("输入关键词筛选设置项")
        self._search_icon_action = self.search_box.addAction(
            studio_theme.icon("search", "subtle", 14),
            QLineEdit.LeadingPosition,
        )
        self.search_box.textChanged.connect(self._on_search)
        self.search_box.installEventFilter(self)
        self.search_label.setBuddy(self.search_box)
        qf_lay.addWidget(self.search_box, 1)

        for idx, preset_kw in enumerate(_QUICK_FILTER_PRESETS):
            chip = QPushButton(preset_kw, self.quick_filter_bar)
            chip.setObjectName(f"controlQuickChip_{idx}")
            chip.setCheckable(True)
            chip.setProperty("pill", True)
            chip.setMinimumHeight(28)
            chip.setCursor(Qt.PointingHandCursor)
            chip.setToolTip(f"筛选{preset_kw}设置")
            chip.clicked.connect(lambda _c=False, kw=preset_kw: self._on_quick_chip_clicked(kw))
            qf_lay.addWidget(chip)
            self._quick_filter_chips[preset_kw] = chip

        qf_lay.addStretch(1)
        self.search_status_lbl = QLabel("", self.quick_filter_bar)
        self.search_status_lbl.setObjectName("controlSearchStatusLbl")
        self.search_status_lbl.setProperty("role", "muted")
        self.search_status_lbl.hide()
        qf_lay.addWidget(self.search_status_lbl)
        root.addWidget(self.quick_filter_bar)

        self._tabs: dict[str, QPushButton] = dict(self.sub_seg._buttons)
        self.stack = FadeSlideStack(self)
        # Construct ONLY default visible Tab 0 ("general"); Tabs 1..3 are built lazily on demand.
        gen_page = self._build_general()
        self._built_tabs.add("general")
        self._section_pages["general"] = gen_page
        gen_sc = self._wrap_section_scroll(gen_page)
        self._section_scrolls["general"] = gen_sc
        self.stack.addWidget(gen_sc)
        for _lazy_key in self._TAB_ORDER[1:]:
            self.stack.addWidget(QWidget(self.stack))
        root.addWidget(self.stack, 1)

        self.search_empty = EmptyState(
            "未找到匹配的设置项",
            "试试主题、代理、端口、BT、清理或去重。",
            icon_name="search",
            action_text="清空搜索",
            on_action=lambda: self.search_box.clear(),
            parent=self,
        )
        self.search_empty.hide()
        root.addWidget(self.search_empty, 1)

        # Floating Dirty-State Save Bar
        self.dirty_bar = QFrame(self)
        self.dirty_bar.setObjectName("studioDirtyBar")
        dl = QHBoxLayout(self.dirty_bar)
        dl.setContentsMargins(16, 9, 14, 9)
        dl.setSpacing(10)
        dl_lbl = QLabel("有未保存的设置", self.dirty_bar)
        dl_lbl.setProperty("role", "section")
        dl.addWidget(dl_lbl, 1)
        discard_btn = QPushButton("放弃更改", self.dirty_bar)
        discard_btn.setProperty("tier", "ghost")
        discard_btn.setCursor(Qt.PointingHandCursor)
        discard_btn.clicked.connect(self._discard_changes)
        apply_btn = QPushButton("保存并应用", self.dirty_bar)
        apply_btn.setProperty("tier", "primary")
        apply_btn.setCursor(Qt.PointingHandCursor)
        apply_btn.clicked.connect(self.save_settings)
        dl.addWidget(discard_btn)
        dl.addWidget(apply_btn)
        self.dirty_bar.hide()
        self._dirty_section = CollapsibleSection(self.dirty_bar, self, expanded=False)
        root.addWidget(self._dirty_section)

        self._load_from_settings()
        self._connect_dirty_watchers()
        self._bind_theme()

    def _bind_theme(self) -> None:
        ref = weakref.ref(self)
        bound = [True]

        def _unbind(*_args) -> None:
            if not bound[0]:
                return
            bound[0] = False
            try:
                studio_theme.theme_changed.disconnect(_on_theme)
            except (RuntimeError, TypeError):
                pass

        def _on_theme(resolved: str = "") -> None:
            w = ref()
            if w is None or getattr(w, "_shut", False):
                _unbind()
                return
            try:
                w._on_external_theme_changed(resolved)
            except RuntimeError:
                _unbind()

        self._theme_unbind = _unbind
        studio_theme.theme_changed.connect(_on_theme)
        try:
            self.destroyed.connect(_unbind)
        except (AttributeError, RuntimeError, TypeError):
            pass

    def __getattr__(self, name: str) -> Any:
        tab = self._LAZY_TAB_ATTRS.get(name)
        if tab is not None and "_built_tabs" in self.__dict__:
            self._ensure_tab_built(tab)
            if name in self.__dict__:
                return self.__dict__[name]
        raise AttributeError(f"{type(self).__name__!r} object has no attribute {name!r}")

    def _wrap_section_scroll(self, page: QWidget) -> QScrollArea:
        outer_page = QWidget()
        olay = QVBoxLayout(outer_page)
        olay.setContentsMargins(0, 0, 0, 0)
        page.setMaximumWidth(880)
        olay.addWidget(page, 0, Qt.AlignHCenter)
        olay.addStretch(1)
        sc = QScrollArea(self.stack)
        sc.setWidgetResizable(True)
        sc.setFrameShape(QFrame.NoFrame)
        sc.setWidget(outer_page)
        return sc

    def _ensure_tab_built(self, key: str) -> QWidget | None:
        if key not in self._TAB_ORDER:
            return None
        if key in self._built_tabs:
            return self._section_pages.get(key)
        builders = {
            "general": self._build_general,
            "network": self._build_network,
            "engines": self._build_engines,
            "health": self._build_health,
        }
        page = builders[key]()
        self._built_tabs.add(key)
        self._section_pages[key] = page
        sc = self._wrap_section_scroll(page)
        self._section_scrolls[key] = sc
        idx = self._TAB_ORDER.index(key)
        cur_idx = self.stack.currentIndex()
        old = self.stack.widget(idx)
        if old is not None:
            self.stack.removeWidget(old)
            old.hide()
            old.deleteLater()
        self.stack.insertWidget(idx, sc)
        if cur_idx >= 0 and cur_idx != idx:
            self.stack.setCurrentIndex(cur_idx)
        self._populate_tab_from(key, self._draft)
        tab_draft_vals = self._read_tab_ui_values(key)
        self._draft_ui_baseline.update(tab_draft_vals)
        if not self._dirty:
            self._committed_ui_baseline.update(copy.deepcopy(tab_draft_vals))
        else:
            self._committed_ui_baseline.update(self._settings_tab_ui_baseline(key, self._host.s))
        self._connect_dirty_watchers_for(page)
        self._index_section_cards(key, page)
        return page

    def _cancel_workers(self) -> None:
        self._health_refresh_gen += 1
        self._health_worker = None
        for w in list(self._workers):
            w.cancel()
            disconnect_all(w.done)
            release(w)
        self._workers.clear()

    def closeEvent(self, event) -> None:  # noqa: N802
        self._cancel_workers()
        super().closeEvent(event)

    def shutdown(self) -> None:
        self._shut = True
        unbind = getattr(self, "_theme_unbind", None)
        self._theme_unbind = None
        if callable(unbind):
            unbind()
        self._cancel_workers()

    @staticmethod
    def _norm_dir_key(path_text: str) -> str:
        raw = str(path_text or "").strip()
        if not raw:
            return ""
        return os.path.normcase(os.path.normpath(raw))

    @staticmethod
    def _snapshot_settings(src: Settings) -> dict[str, Any]:
        snap: dict[str, Any] = {}
        for f in _dc_fields(Settings):
            if hasattr(src, f.name):
                snap[f.name] = copy.deepcopy(getattr(src, f.name))
        for attr in _SETTINGS_RUNTIME_ATTRS:
            if hasattr(src, attr):
                snap[attr] = copy.deepcopy(getattr(src, attr))
        return snap

    @classmethod
    def _restore_settings_snapshot(cls, dst: Settings, snap: dict[str, Any]) -> None:
        for k, v in snap.items():
            setattr(dst, k, copy.deepcopy(v))

    @classmethod
    def _fast_clone_value(cls, val: Any) -> Any:
        t = type(val)
        if t is dict:
            return {k: cls._fast_clone_value(v) for k, v in val.items()}
        if t is list:
            return [cls._fast_clone_value(v) for v in val]
        if t is set:
            return {cls._fast_clone_value(v) for v in val}
        if t is tuple:
            return tuple(cls._fast_clone_value(v) for v in val)
        if val is None or t in (str, int, float, bool, bytes, frozenset):
            return val
        return copy.deepcopy(val)

    @classmethod
    def _clone_settings(cls, src: Settings) -> Settings:
        if src is None:
            return Settings()
        field_copies = {
            f.name: cls._fast_clone_value(getattr(src, f.name))
            for f in _dc_fields(Settings)
            if hasattr(src, f.name)
        }
        clone = _dc_replace(src, **field_copies)
        for attr in _SETTINGS_RUNTIME_ATTRS:
            if hasattr(src, attr):
                setattr(clone, attr, cls._fast_clone_value(getattr(src, attr)))
        return clone

    @staticmethod
    def _snapshot_persisted_fields(src: Settings) -> dict[str, Any]:
        return {
            f.name: copy.deepcopy(getattr(src, f.name))
            for f in _dc_fields(Settings)
            if hasattr(src, f.name)
        }

    def _apply_committed_appearance(self, s: Settings, *, suppress_ui_sync: bool = False) -> None:
        mfeel = motion_feel_for(getattr(s, "motion_mode", "system"))
        red = str(getattr(s, "motion_mode", "system") or "system").strip().lower() == "reduced"
        prev_sup = self._suppress_external_theme_sync
        if suppress_ui_sync:
            self._suppress_external_theme_sync = True
        try:
            studio_theme.apply(
                str(getattr(s, "theme", "system") or "system"),
                accent=str(getattr(s, "ui_accent", "cobalt") or "cobalt"),
                density=str(getattr(s, "ui_density", "comfortable") or "comfortable"),
                scale=int(getattr(s, "ui_scale", 100) or 100),
                reduced_motion=red,
                motion_feel=mfeel,
            )
            sync_window_motion_policy(self.window(), s)
        finally:
            self._suppress_external_theme_sync = prev_sup

    def _refresh_scroll_layouts(self) -> None:
        stack = self.__dict__.get("stack")
        cur_sc = stack.currentWidget() if stack is not None else None
        if not isinstance(cur_sc, QScrollArea):
            return
        page = None
        for key, sc in self._section_scrolls.items():
            if sc is cur_sc:
                page = self._section_pages.get(key)
                break
        if page is not None:
            for lbl in page.findChildren(QLabel):
                lbl.updateGeometry()
            for child_lay in page.findChildren(QLayout):
                child_lay.invalidate()
            if page.layout() is not None:
                page.layout().invalidate()
                page.layout().activate()
            page.updateGeometry()
        inner = cur_sc.widget()
        if inner is not None:
            if inner.layout() is not None:
                inner.layout().invalidate()
                inner.layout().activate()
            inner.updateGeometry()
            inner.adjustSize()

    def _on_external_theme_changed(self, _resolved: str) -> None:
        if self._shut:
            return
        if getattr(self, "_search_icon_action", None) is not None:
            try:
                self._search_icon_action.setIcon(studio_theme.icon("search", "subtle", 14))
            except RuntimeError:
                pass
        self._refresh_scroll_layouts()
        if self._loading_settings or self._suppress_external_theme_sync:
            return
        raw = str(studio_theme.preference or studio_theme.name).strip().lower()
        norm = _normalize_theme_choice(raw)
        self._loading_settings = True
        try:
            ti = self.theme_combo.findData(norm)
            if ti >= 0 and self.theme_combo.currentIndex() != ti:
                self.theme_combo.setCurrentIndex(ti)
            self._sync_visual_swatches(norm, studio_theme.accent_key)
        finally:
            self._loading_settings = False
        host_s = getattr(self._host, "s", None)
        if host_s is not None:
            host_raw = str(getattr(host_s, "theme", "") or "").strip().lower()
            host_norm = _normalize_theme_choice(host_raw)
            if host_norm == norm:
                self._draft.theme = getattr(host_s, "theme", norm)
                cur_t = str(self.theme_combo.currentData() or "system")
                self._draft_ui_baseline["theme"] = cur_t
                self._committed_ui_baseline["theme"] = cur_t

    def _on_user_tab_selected(self, key: str) -> None:
        if hasattr(self, "search_empty") and not self.search_empty.isHidden():
            self.search_box.clear()
        self.select_tab(key)

    def set_section(self, section: int | str) -> None:
        if isinstance(section, int):
            if 0 <= section < len(self._TAB_ORDER):
                self.select_tab(self._TAB_ORDER[section])
            return
        self.select_tab(str(section or "").strip().lower())

    def select_tab(self, key: str) -> None:
        if key not in self._TAB_ORDER:
            return
        self._ensure_tab_built(key)
        self._current_tab = key
        idx = self._TAB_ORDER.index(key)
        self.stack.setCurrentIndex(idx)
        self.sub_seg.set_current(key, emit=False)
        self._refresh_scroll_layouts()
        if key == "health":
            self.refresh_health_and_updates(force=False)

    def _connect_dirty_watchers_for(self, page: QWidget) -> None:
        for ed in page.findChildren(QLineEdit):
            ed.textChanged.connect(self._on_widget_edited)
            ed.textEdited.connect(self._on_widget_edited)
        for cb in page.findChildren(QComboBox):
            cb.currentIndexChanged.connect(self._on_widget_edited)
        for sp in page.findChildren(QSpinBox):
            sp.valueChanged.connect(self._on_widget_edited)
        for dsp in page.findChildren(QDoubleSpinBox):
            dsp.valueChanged.connect(self._on_widget_edited)
        for chk in page.findChildren(QCheckBox):
            chk.toggled.connect(self._on_widget_edited)

    def _connect_dirty_watchers(self) -> None:
        for page in self._section_pages.values():
            self._connect_dirty_watchers_for(page)

    def _on_widget_edited(self, *_args) -> None:
        if self._loading_settings:
            return
        self._refresh_dirty_state()

    def _refresh_dirty_state(self) -> None:
        if self._loading_settings:
            return
        ui_differs = bool(self._committed_ui_baseline) and (self._read_ui_values() != self._committed_ui_baseline)
        draft_differs = self._snapshot_persisted_fields(self._draft) != self._snapshot_persisted_fields(self._host.s)
        if ui_differs or draft_differs:
            self._mark_dirty()
        else:
            self._clear_dirty()

    def _mark_dirty(self, *_args) -> None:
        if self._loading_settings:
            return
        self._dirty = True
        self.dirty_bar.show()
        if hasattr(self, "_dirty_section"):
            self._dirty_section.set_expanded(True, animate=True)
        self.save_btn.setProperty("tier", "primary")
        self.save_btn.style().unpolish(self.save_btn)
        self.save_btn.style().polish(self.save_btn)

    def _clear_dirty(self) -> None:
        self._dirty = False
        if hasattr(self, "_dirty_section"):
            self._dirty_section.set_expanded(False, animate=False)
        self.dirty_bar.hide()
        self.save_btn.setProperty("tier", "ghost")
        self.save_btn.style().unpolish(self.save_btn)
        self.save_btn.style().polish(self.save_btn)

    def _discard_changes(self) -> None:
        self._load_from_settings()
        self._apply_committed_appearance(self._host.s, suppress_ui_sync=False)
        self._clear_dirty()
        self._host.toast_requested.emit("已放弃未保存的更改")

    def reset_to_defaults(self, *, confirm: bool = False) -> bool:
        """Reset general/network/engine settings on the independent draft while preserving credentials & out_dir."""
        if confirm and not studio_confirm(
            self,
            "恢复出厂默认设置",
            "恢复外观、并发限速、代理和 BT 默认值？下载目录和已登录账号会保留。",
            ok_text="恢复默认",
            cancel_text="取消",
            danger=True,
            default_ok=False,
        ):
            return False
        fresh = Settings()
        draft = self._clone_settings(self._host.s)
        keep_dir = str(getattr(self._host.s, "out_dir", "") or "")
        for field_name in (
            "theme", "ui_accent", "ui_density", "ui_scale", "motion_mode",
            "min_free_gb", "sub_auto_hours", "archive_days", "stop_on_existing", "default_max_items",
            "restore_tasks", "minimize_to_tray", "autostart", "check_updates",
            "captions", "audios", "documents", "proxy", "use_system_proxy",
            "global_download_kb", "speed_limit_kb", "max_tasks", "file_workers", "chunks_per_file",
            "window_enabled", "window_start", "window_end", "proxy_policy", "proxy_custom",
            "quality_cap", "max_file_mb", "yt_codec", "yt_pace", "ig_pacing",
            "bt_enabled", "bt_down_kb", "bt_up_kb", "bt_encryption", "bt_dht", "bt_pex", "bt_lsd", "bt_upnp",
        ):
            if hasattr(fresh, field_name) and hasattr(draft, field_name):
                setattr(draft, field_name, copy.deepcopy(getattr(fresh, field_name)))
        if keep_dir:
            draft.out_dir = keep_dir
        self._draft = draft
        self._populate_widgets_from(self._draft)
        self._draft_ui_baseline = self._read_ui_values()
        self._preview_appearance()
        self._mark_dirty()
        self._host.toast_requested.emit("已载入默认设置，点击「立即保存并应用」生效")
        return True

    def _preview_appearance(self, *_args) -> None:
        if self._loading_settings:
            return
        th = str(self.theme_combo.currentData() or "system")
        acc = str(self.accent_combo.currentData() or "cobalt")
        den = str(self.density_combo.currentData() or "comfortable")
        scl = int(self.scale_combo.currentData() or 100)
        mm = str(self.motion_combo.currentData() or "system")
        red = (mm == "reduced")
        mfeel = motion_feel_for(mm)
        if hasattr(self, "motion_feel_seg"):
            self.motion_feel_seg.set_current(mfeel, emit=False)
        self._sync_visual_swatches(th, acc)
        prev_sup = self._suppress_external_theme_sync
        self._suppress_external_theme_sync = True
        try:
            studio_theme.apply(th, accent=acc, density=den, scale=scl, reduced_motion=red, motion_feel=mfeel)
        finally:
            self._suppress_external_theme_sync = prev_sup

    def _on_motion_feel_changed(self, feel: str) -> None:
        key = str(feel or "fluid").strip().lower()
        target_mm = "reduced" if key == "reduced" else ("snappy" if key == "snappy" else "fluid")
        idx = self.motion_combo.findData(target_mm)
        if idx >= 0 and self.motion_combo.currentIndex() != idx:
            self.motion_combo.setCurrentIndex(idx)
        elif not self._loading_settings:
            self._preview_appearance()
            self._refresh_dirty_state()

    def _sync_visual_swatches(self, theme_val: str, accent_val: str) -> None:
        for sw in getattr(self, "_theme_swatches", ()):
            sw.blockSignals(True)
            sw.setChecked(sw.theme_val == theme_val)
            sw.blockSignals(False)
            sw.update()
        for dot in getattr(self, "_accent_dots", ()):
            dot.blockSignals(True)
            dot.setChecked(dot.accent_key == accent_val)
            dot.blockSignals(False)
            dot.update()

    def _pick_theme_swatch(self, theme_val: str) -> None:
        idx = self.theme_combo.findData(theme_val)
        if idx >= 0:
            self.theme_combo.setCurrentIndex(idx)

    def _pick_accent_dot(self, accent_key: str) -> None:
        idx = self.accent_combo.findData(accent_key)
        if idx >= 0:
            self.accent_combo.setCurrentIndex(idx)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802
        if watched is getattr(self, "search_box", None) and event.type() == QEvent.Type.KeyPress:
            if getattr(event, "key", lambda: None)() == Qt.Key_Escape and self.search_box.text():
                self.search_box.clear()
                return True
        return super().eventFilter(watched, event)

    def _on_quick_chip_clicked(self, keyword: str) -> None:
        cur = self.search_box.text().strip().lstrip("!").strip()
        if cur.lower() == keyword.lower():
            self.search_box.clear()
        else:
            self.search_box.setText(keyword)
            self.search_box.setFocus(Qt.OtherFocusReason)

    def _sync_quick_filter_chips(self, active_q: str) -> None:
        for kw, chip in getattr(self, "_quick_filter_chips", {}).items():
            want = bool(active_q) and active_q == kw.lower()
            chip.blockSignals(True)
            chip.setChecked(want)
            chip.blockSignals(False)

    def _card_title_text(self, card: QWidget) -> str:
        titles: list[str] = []
        for lbl in card.findChildren(QLabel):
            if bool(lbl.property("card_title")):
                txt = (lbl.text() or "").strip()
                if txt:
                    titles.append(txt)
        return " ".join(titles).lower()

    def _card_search_text(self, card: QWidget) -> str:
        chunks: list[str] = []
        extra_kw = str(card.property("search_keywords") or "").strip()
        if extra_kw:
            chunks.append(extra_kw)
        acc = (card.accessibleName() or "").strip()
        if acc:
            chunks.append(acc)
        for cls in (QLabel, QCheckBox, QPushButton):
            for w in card.findChildren(cls):
                txt = (w.text() or "").strip()
                if txt:
                    chunks.append(txt)
        for cb in card.findChildren(QComboBox):
            for i in range(cb.count()):
                txt = (cb.itemText(i) or "").strip()
                if txt:
                    chunks.append(txt)
        return " ".join(chunks).lower()

    def _scroll_to_card(self, tab_key: str, card: QWidget | None) -> None:
        sc = self._section_scrolls.get(tab_key)
        page = self._section_pages.get(tab_key)
        if sc is None:
            return
        if card is None:
            self._last_scrolled_card_ref = None
            sc.verticalScrollBar().setValue(0)
            return
        self._last_scrolled_card_ref = weakref.ref(card)
        if page is not None and page.layout() is not None:
            page.layout().activate()
        inner = sc.widget()
        if inner is not None:
            if inner.layout() is not None:
                inner.layout().activate()
            inner.adjustSize()
        sc.ensureWidgetVisible(card, 16, 24)
        self_ref = weakref.ref(self)
        sc_ref = weakref.ref(sc)
        card_ref = weakref.ref(card)

        def _deferred_scroll() -> None:
            owner = self_ref()
            scroll_area = sc_ref()
            target = card_ref()
            if owner is None or scroll_area is None or target is None:
                return
            if shiboken6 is not None and (
                not shiboken6.isValid(owner)
                or not shiboken6.isValid(scroll_area)
                or not shiboken6.isValid(target)
            ):
                return
            if getattr(owner, "_shut", False):
                return
            try:
                if target.isVisible():
                    scroll_area.ensureWidgetVisible(target, 16, 24)
            except RuntimeError:
                pass

        QTimer.singleShot(0, self, _deferred_scroll)

    def _index_section_cards(self, key: str, page: QWidget | None) -> list[StudioCard]:
        if page is None:
            self._section_cards_cache[key] = []
            return []
        cards = page.findChildren(StudioCard)
        self._section_cards_cache[key] = cards
        cache = self._card_search_cache
        for c in cards:
            cache[id(c)] = (self._card_search_text(c), self._card_title_text(c))
        return cards

    def _invalidate_card_search_cache(self, tab_key: str | None = None) -> None:
        if tab_key is None:
            self._section_cards_cache.clear()
            self._card_search_cache.clear()
            return
        old_cards = self._section_cards_cache.pop(tab_key, ())
        for c in old_cards:
            self._card_search_cache.pop(id(c), None)

    def _card_search_entry(self, card: QWidget) -> tuple[str, str]:
        cid = id(card)
        entry = self._card_search_cache.get(cid)
        if entry is None:
            entry = (self._card_search_text(card), self._card_title_text(card))
            self._card_search_cache[cid] = entry
        return entry

    def _set_seg_label_cached(self, key: str, label: str) -> None:
        if self._last_seg_labels.get(key) != label:
            self._last_seg_labels[key] = label
            self.sub_seg.set_label(key, label)

    def _on_search(self, text: str) -> None:
        raw_q = (text or "").strip().lower()
        stripped_q = raw_q[1:].strip() if raw_q.startswith("!") else raw_q
        clean_q = re.sub(r"\s+", " ", stripped_q)
        compact_q = clean_q.replace(" ", "")
        base_labels = {
            "general": "常规与外观",
            "network": "网络与策略",
            "engines": "引擎与 BT",
            "health": "清理与健康",
        }
        self._sync_quick_filter_chips(clean_q)
        target_section = _SECTION_SEARCH_ALIASES.get(clean_q) or _SECTION_SEARCH_ALIASES.get(compact_q)
        if target_section is not None:
            for key in ("general", "network", "engines", "health"):
                page = self._section_pages.get(key)
                if page is not None:
                    cards = self._section_cards_cache.get(key)
                    if cards is None:
                        cards = self._index_section_cards(key, page)
                    for c in cards:
                        if c.isHidden():
                            c.setVisible(True)
                        if c.property("search_hit") is not False:
                            c.setProperty("search_hit", False)
                            c.style().unpolish(c)
                            c.style().polish(c)
                self._set_seg_label_cached(key, base_labels[key])
            if self.stack.isHidden():
                self.stack.setVisible(True)
            if "search_empty" in self.__dict__ and not self.search_empty.isHidden():
                self.search_empty.setVisible(False)
            if "search_status_lbl" in self.__dict__:
                self.search_status_lbl.setText(f"已定位「{base_labels[target_section]}」")
                self.search_status_lbl.show()
            self.select_tab(target_section)
            self._scroll_to_card(target_section, None)
            return

        q = clean_q
        tokens = [tok for tok in q.split() if tok]
        if tokens:
            for k in self._TAB_ORDER:
                self._ensure_tab_built(k)
        first_match_tab: str | None = None
        first_match_card: StudioCard | None = None
        title_match_tab: str | None = None
        title_match_card: StudioCard | None = None
        total_hits = 0
        for key in ("general", "network", "engines", "health"):
            page = self._section_pages.get(key)
            if page is None:
                continue
            cards = self._section_cards_cache.get(key)
            if cards is None:
                cards = self._index_section_cards(key, page)
            tab_hits = 0
            for c in cards:
                if tokens:
                    hay, title_hay = self._card_search_entry(c)
                    matched = all(tok in hay for tok in tokens)
                else:
                    title_hay = ""
                    matched = True
                if c.isHidden() == matched:
                    c.setVisible(matched)
                hit = bool(tokens) and matched
                if c.property("search_hit") != hit:
                    c.setProperty("search_hit", hit)
                    c.style().unpolish(c)
                    c.style().polish(c)
                if matched:
                    tab_hits += 1
                    total_hits += 1
                    if tokens:
                        if first_match_tab is None:
                            first_match_tab = key
                            first_match_card = c
                        if title_match_tab is None and title_hay and all(tok in title_hay for tok in tokens):
                            title_match_tab = key
                            title_match_card = c
            self._set_seg_label_cached(key, f"{base_labels[key]} ({tab_hits})" if q else base_labels[key])
        no_match = bool(q) and total_hits == 0
        if self.stack.isHidden() == (not no_match):
            self.stack.setVisible(not no_match)
        if "search_empty" in self.__dict__ and self.search_empty.isHidden() == no_match:
            self.search_empty.setVisible(no_match)
        if "search_status_lbl" in self.__dict__:
            if not q:
                self.search_status_lbl.setText("")
                self.search_status_lbl.hide()
            elif no_match:
                self.search_status_lbl.setText("无匹配项")
                self.search_status_lbl.show()
            else:
                self.search_status_lbl.setText(f"匹配 {total_hits} 项")
                self.search_status_lbl.show()
        chosen_tab = title_match_tab or first_match_tab
        chosen_card = title_match_card if title_match_tab is not None else first_match_card
        if chosen_tab is not None:
            self.select_tab(chosen_tab)
            self._scroll_to_card(chosen_tab, chosen_card)
        elif not q:
            self._last_scrolled_card_ref = None

    # ------------------------------------------------------------------ pages
    def _build_general(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(24, 20, 24, 24)
        lay.setSpacing(14)

        h = QLabel("外观与个性化", w)
        h.setProperty("role", "section")
        lay.addWidget(h)

        # Visual Theme Swatch & Accent Dot Picker Card
        c_vis = StudioCard(w, padding=(18, 16, 18, 16), spacing=12)
        c_vis.setObjectName("controlThemeCard")
        c_vis.setProperty("search_keywords", "外观 主题 配色 强调色 深色 浅色 磨砂暖砂 暗色 亮色 动效 theme")
        cl_vis = c_vis.body_layout()
        cl_vis.addWidget(_make_card_title("外观主题", c_vis))
        sw_row = QHBoxLayout()
        sw_row.setSpacing(10)
        self._theme_swatches: list[ThemeSwatchButton] = []
        for val, pkey, short_lbl in (
            ("system", "obsidian", "跟随系统"),
            ("dark", "obsidian", "深色"),
            ("light", "alabaster", "浅色 · 磨砂暖砂"),
        ):
            sw = ThemeSwatchButton(val, pkey, short_lbl, c_vis)
            sw.clicked.connect(lambda _c=False, v=val: self._pick_theme_swatch(v))
            sw_row.addWidget(sw)
            self._theme_swatches.append(sw)
        sw_row.addStretch(1)
        cl_vis.addLayout(sw_row)

        acc_row = QHBoxLayout()
        acc_row.setSpacing(10)
        acc_lbl = QLabel("强调色", c_vis)
        acc_lbl.setProperty("role", "muted")
        acc_row.addWidget(acc_lbl)
        self._accent_dots: list[AccentDotButton] = []
        for akey, albl in ACCENT_LABELS.items():
            dot = AccentDotButton(akey, albl, c_vis)
            dot.clicked.connect(lambda _c=False, k=akey: self._pick_accent_dot(k))
            acc_row.addWidget(dot)
            self._accent_dots.append(dot)
        acc_row.addStretch(1)
        cl_vis.addLayout(acc_row)

        feel_row = QHBoxLayout()
        feel_row.setSpacing(10)
        feel_lbl = QLabel("悬停动效", c_vis)
        feel_lbl.setProperty("role", "muted")
        feel_row.addWidget(feel_lbl)
        self.motion_feel_seg = PillSegment(
            [
                ("fluid", "流畅动效"),
                ("snappy", "简短动效"),
                ("reduced", "减少动效"),
            ],
            c_vis,
        )
        self.motion_feel_seg.changed.connect(self._on_motion_feel_changed)
        feel_row.addWidget(self.motion_feel_seg)
        feel_row.addStretch(1)
        cl_vis.addLayout(feel_row)
        lay.addWidget(c_vis)

        h2 = QLabel("常规与保存目录", w)
        h2.setProperty("role", "section")
        lay.addWidget(h2)

        c1 = StudioCard(w)
        c1.setObjectName("controlDownloadDirCard")
        c1.setProperty("search_keywords", "下载目录 保存目录 路径 文件夹 界面密度 字号缩放 磁盘 保留空间 订阅 归档 托盘 开机自启")
        cl1 = c1.body_layout()
        cl1.addWidget(_make_card_title("下载目录", c1))
        dir_sub = QLabel("目标盘有旧作者目录时，更改后可迁移作品库索引。", c1)
        dir_sub.setWordWrap(True)
        dir_sub.setProperty("role", "muted")
        cl1.addWidget(dir_sub)
        dir_row = QHBoxLayout()
        self.out_dir_edit = QLineEdit(c1)
        browse_btn = QPushButton("选择目录…", c1)
        browse_btn.clicked.connect(self._browse_dir)
        open_btn = QPushButton("打开目录", c1)
        open_btn.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(self.out_dir_edit.text().strip())))
        dir_row.addWidget(self.out_dir_edit, 1)
        dir_row.addWidget(browse_btn)
        dir_row.addWidget(open_btn)
        cl1.addLayout(dir_row)

        # Hidden state-binding combos kept for programmatic/test compatibility;
        # visual appearance & motion are exclusively controlled by the visual cards above.
        self.theme_combo = QComboBox(c1)
        for val, lbl_key in (
            ("system", "system"),
            ("dark", "obsidian"),
            ("light", "alabaster"),
        ):
            self.theme_combo.addItem(THEME_LABELS[lbl_key], val)
        self.theme_combo.currentIndexChanged.connect(self._preview_appearance)
        self.theme_combo.hide()

        self.accent_combo = QComboBox(c1)
        for val, lbl in ACCENT_LABELS.items():
            self.accent_combo.addItem(lbl, val)
        self.accent_combo.currentIndexChanged.connect(self._preview_appearance)
        self.accent_combo.hide()

        self.motion_combo = QComboBox(c1)
        for val, lbl in (
            ("fluid", "流畅动效（推荐）"),
            ("snappy", "标准克制（敏捷）"),
            ("reduced", "减弱 / 关闭动效"),
            ("system", "跟随系统（流畅）"),
            ("full", "完整动效（兼容）"),
        ):
            self.motion_combo.addItem(lbl, val)
        self.motion_combo.currentIndexChanged.connect(self._preview_appearance)
        self.motion_combo.hide()

        grid = QGridLayout()
        grid.setHorizontalSpacing(16)
        grid.setVerticalSpacing(10)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 0)
        grid.addWidget(QLabel("界面密度", c1), 0, 0)
        self.density_combo = QComboBox(c1)
        for val, lbl in DENSITY_LABELS.items():
            self.density_combo.addItem(lbl, val)
        self.density_combo.currentIndexChanged.connect(self._preview_appearance)
        self.density_combo.setFixedWidth(200)
        grid.addWidget(self.density_combo, 0, 1, Qt.AlignRight)

        grid.addWidget(QLabel("字号缩放", c1), 1, 0)
        self.scale_combo = QComboBox(c1)
        for pct in UI_SCALES:
            self.scale_combo.addItem(f"{pct}%" + ("（标准）" if pct == 100 else ""), pct)
        self.scale_combo.currentIndexChanged.connect(self._preview_appearance)
        self.scale_combo.setFixedWidth(200)
        grid.addWidget(self.scale_combo, 1, 1, Qt.AlignRight)

        grid.addWidget(QLabel("磁盘保留空间", c1), 2, 0)
        self.min_free_spin = QDoubleSpinBox(c1)
        self.min_free_spin.setRange(0.0, 1000.0)
        self.min_free_spin.setSuffix(" GB")
        self.min_free_spin.setSpecialValueText("不检查")
        self.min_free_spin.setFixedWidth(200)
        grid.addWidget(self.min_free_spin, 2, 1, Qt.AlignRight)

        grid.addWidget(QLabel("订阅自动检查", c1), 3, 0)
        self.sub_hours_spin = QSpinBox(c1)
        self.sub_hours_spin.setRange(0, 168)
        self.sub_hours_spin.setSuffix(" 小时")
        self.sub_hours_spin.setSpecialValueText("关闭")
        self.sub_hours_spin.setFixedWidth(200)
        grid.addWidget(self.sub_hours_spin, 3, 1, Qt.AlignRight)

        grid.addWidget(QLabel("任务自动归档", c1), 4, 0)
        self.archive_days_spin = QSpinBox(c1)
        self.archive_days_spin.setRange(0, 3650)
        self.archive_days_spin.setSuffix(" 天")
        self.archive_days_spin.setSpecialValueText("永不归档")
        self.archive_days_spin.setFixedWidth(200)
        grid.addWidget(self.archive_days_spin, 4, 1, Qt.AlignRight)

        grid.addWidget(QLabel("增量跳过阈值", c1), 5, 0)
        self.stop_existing_spin = QSpinBox(c1)
        self.stop_existing_spin.setRange(1, 500)
        self.stop_existing_spin.setSuffix(" 条")
        self.stop_existing_spin.setFixedWidth(200)
        grid.addWidget(self.stop_existing_spin, 5, 1, Qt.AlignRight)

        grid.addWidget(QLabel("默认采集上限", c1), 6, 0)
        self.default_max_spin = QSpinBox(c1)
        self.default_max_spin.setRange(0, 10000)
        self.default_max_spin.setSuffix(" 条")
        self.default_max_spin.setSpecialValueText("全部")
        self.default_max_spin.setFixedWidth(200)
        grid.addWidget(self.default_max_spin, 6, 1, Qt.AlignRight)
        cl1.addLayout(grid)

        self.cb_restore = QCheckBox("启动时恢复未完成的排队任务", c1)
        self.cb_close_tray = QCheckBox("点击窗口关闭按钮时最小化到系统托盘", c1)
        self.cb_autostart = QCheckBox("随 Windows 开机自启并在托盘运行", c1)
        if external_test_active():
            self.cb_autostart.setEnabled(False)
            self.cb_autostart.setToolTip("外测模式不改 Windows 启动项")
        self.cb_check_updates = QCheckBox("启动时自动检查应用与组件更新", c1)
        self.cb_def_captions = QCheckBox("默认保存作品正文文案 (.txt)", c1)
        self.cb_def_audios = QCheckBox("默认包含音频文件", c1)
        self.cb_def_documents = QCheckBox("默认包含附件 / 文档文件", c1)
        for cb in (self.cb_restore, self.cb_close_tray, self.cb_autostart, self.cb_check_updates,
                   self.cb_def_captions, self.cb_def_audios, self.cb_def_documents):
            cl1.addWidget(cb)
        lay.addWidget(c1)

        # Keyboard Shortcuts Reference Card
        c_keys = StudioCard(w)
        c_keys.setObjectName("controlShortcutsCard")
        c_keys.setProperty("search_keywords", "快捷键 键盘 热键 命令面板 搜索 工作台 帮助 shortcut")
        cl_keys = c_keys.body_layout()
        keys_head = QHBoxLayout()
        keys_head.addWidget(_make_card_title("快捷键", c_keys))
        keys_head.addStretch(1)
        self.open_shortcuts_btn = QPushButton("查看快捷键指引", c_keys)
        self.open_shortcuts_btn.setObjectName("controlOpenShortcutsBtn")
        self.open_shortcuts_btn.setProperty("tier", "ghost")
        self.open_shortcuts_btn.setCursor(Qt.PointingHandCursor)
        self.open_shortcuts_btn.setToolTip("打开快捷键指引浮层")
        self.open_shortcuts_btn.clicked.connect(self._open_shortcuts_guide)
        keys_head.addWidget(self.open_shortcuts_btn)
        cl_keys.addLayout(keys_head)
        keys_sub = QLabel("常用全局与工作台快捷键一览，随时按 F1 可唤出浮层指引。", c_keys)
        keys_sub.setProperty("role", "muted")
        keys_sub.setWordWrap(True)
        cl_keys.addWidget(keys_sub)
        keys_grid = QGridLayout()
        keys_grid.setSpacing(8)
        shortcut_rows = (
            ("Ctrl+K", "打开命令面板与快速跳转"),
            (f"Ctrl+{'F'}", "聚焦当前页搜索框"),
            ("Ctrl+Shift+1~5", "切换五大主工作台"),
            ("F1 / Esc", "快捷键指引 / 关闭浮层"),
        )
        for idx, (seq_txt, desc_txt) in enumerate(shortcut_rows):
            cell = _HealthCell(c_keys)
            rl = QHBoxLayout(cell)
            rl.setContentsMargins(10, 6, 10, 6)
            rl.setSpacing(8)
            k_lbl = QLabel(format_shortcut_display(seq_txt), cell)
            k_lbl.setProperty("mono", True)
            k_lbl.setProperty("role", "strong")
            d_lbl = QLabel(desc_txt, cell)
            d_lbl.setProperty("role", "muted")
            rl.addWidget(k_lbl)
            rl.addStretch(1)
            rl.addWidget(d_lbl)
            keys_grid.addWidget(cell, idx // 2, idx % 2)
        cl_keys.addLayout(keys_grid)
        lay.addWidget(c_keys)

        # Chrome / Edge Companion Extension Bridge Card (v0.60)
        c_ext = StudioCard(w)
        c_ext.setObjectName("controlExtensionCard")
        c_ext.setProperty("search_keywords", "浏览器扩展 伴侣 桥接 chrome edge cookie")
        cl_ext = c_ext.body_layout()
        ext_head = QHBoxLayout()
        ext_head.addWidget(_make_card_title("浏览器扩展", c_ext))
        ext_head.addStretch(1)
        self.ext_status_lbl = QLabel("桥接初始化中…", c_ext)
        self.ext_status_lbl.setProperty("role", "muted")
        ext_head.addWidget(self.ext_status_lbl)
        cl_ext.addLayout(ext_head)

        ext_desc = QLabel(
            "在 Chrome / Edge 加载后仅通过本机端口桥接，支持 4 线程接管并传递登录 Cookie。",
            c_ext,
        )
        ext_desc.setWordWrap(True)
        ext_desc.setProperty("role", "muted")
        cl_ext.addWidget(ext_desc)

        ext_row = QHBoxLayout()
        self.export_ext_btn = QPushButton("导出浏览器扩展…", c_ext)
        self.export_ext_btn.setProperty("tier", "primary")
        self.export_ext_btn.clicked.connect(self._export_browser_extension)
        self.ping_ext_btn = QPushButton("测试本地桥接", c_ext)
        self.ping_ext_btn.clicked.connect(self._ping_browser_bridge)
        if external_test_active():
            self.ext_status_lbl.setText("外测模式已关闭桥接")
            self.export_ext_btn.setEnabled(False)
            self.ping_ext_btn.setEnabled(False)
        ext_row.addWidget(self.export_ext_btn)
        ext_row.addWidget(self.ping_ext_btn)
        ext_row.addStretch(1)
        cl_ext.addLayout(ext_row)
        lay.addWidget(c_ext)

        # P3-1 Opt-in LAN Phone Remote Companion Card (v0.61)
        c_lan = StudioCard(w)
        c_lan.setObjectName("controlLanRemoteCard")
        c_lan.setProperty("search_keywords", "手机遥控 二维码 扫码 局域网 lan pin")
        cl_lan = c_lan.body_layout()
        lan_head = QHBoxLayout()
        lan_head.addWidget(_make_card_title("手机遥控", c_lan))
        lan_head.addStretch(1)
        self.lan_toggle_btn = QPushButton("开启手机遥控", c_lan)
        self.lan_toggle_btn.setCheckable(True)
        self.lan_toggle_btn.setProperty("tier", "primary")
        self.lan_toggle_btn.toggled.connect(self.lan_remote_toggled.emit)
        if external_test_active():
            self.lan_toggle_btn.setEnabled(False)
            self.lan_toggle_btn.setToolTip("外测模式不占用常规版遥控端口")
        lan_head.addWidget(self.lan_toggle_btn)
        cl_lan.addLayout(lan_head)

        lan_body = QHBoxLayout()
        self.lan_qr_lbl = QLabel("关闭中", c_lan)
        self.lan_qr_lbl.setFixedSize(112, 112)
        self.lan_qr_lbl.setAlignment(Qt.AlignCenter)
        self.lan_qr_lbl.setProperty("role", "muted")
        self.lan_qr_lbl.hide()
        lan_body.addWidget(self.lan_qr_lbl)
        self.lan_info_lbl = QLabel(
            f"默认关闭并启用 6 位 PIN；同一 Wi-Fi 扫码后可搜索 {builtin_netdisk_source_count()} 个网盘源、提交口令与查看进度。",
            c_lan,
        )
        self.lan_info_lbl.setWordWrap(True)
        self.lan_info_lbl.setProperty("role", "muted")
        lan_body.addWidget(self.lan_info_lbl, 1)
        cl_lan.addLayout(lan_body)
        lay.addWidget(c_lan)

        lay.addStretch(1)
        return w

    def _build_network(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(24, 20, 24, 24)
        lay.setSpacing(14)

        h = QLabel("网络、代理与下载速度", w)
        h.setProperty("role", "section")
        lay.addWidget(h)

        c1 = StudioCard(w)
        c1.setObjectName("controlProxySpeedCard")
        c1.setProperty("search_keywords", "代理 全局代理 系统代理 clash 限速 下载速度 并发 分片 定时段 proxy")
        cl1 = c1.body_layout()
        cl1.addWidget(_make_card_title("代理与限速", c1))
        grid = QGridLayout()
        grid.setHorizontalSpacing(16)
        grid.setVerticalSpacing(10)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 0)
        grid.addWidget(QLabel("全局代理 URL", c1), 0, 0)
        self.proxy_edit = QLineEdit(c1)
        self.proxy_edit.setFixedWidth(260)
        grid.addWidget(self.proxy_edit, 0, 1, Qt.AlignRight)

        self.cb_sys_proxy = QCheckBox("全局代理留空时自动跟随 Windows 系统代理", c1)
        grid.addWidget(self.cb_sys_proxy, 1, 0, 1, 2)

        grid.addWidget(QLabel("全局下载限速", c1), 2, 0)
        self.global_speed_spin = QSpinBox(c1)
        self.global_speed_spin.setRange(0, 2_000_000)
        self.global_speed_spin.setSuffix(" KB/s")
        self.global_speed_spin.setSpecialValueText("不限速")
        self.global_speed_spin.setFixedWidth(200)
        grid.addWidget(self.global_speed_spin, 2, 1, Qt.AlignRight)

        grid.addWidget(QLabel("单任务限速", c1), 3, 0)
        self.speed_spin = QSpinBox(c1)
        self.speed_spin.setRange(0, 2_000_000)
        self.speed_spin.setSuffix(" KB/s")
        self.speed_spin.setSpecialValueText("不限速")
        self.speed_spin.setFixedWidth(200)
        grid.addWidget(self.speed_spin, 3, 1, Qt.AlignRight)

        grid.addWidget(QLabel("同时运行任务", c1), 4, 0)
        self.max_tasks_spin = QSpinBox(c1)
        self.max_tasks_spin.setRange(1, 32)
        self.max_tasks_spin.setFixedWidth(200)
        grid.addWidget(self.max_tasks_spin, 4, 1, Qt.AlignRight)

        grid.addWidget(QLabel("单任务并发与分片", c1), 5, 0)
        conc_row = QHBoxLayout()
        conc_row.setContentsMargins(0, 0, 0, 0)
        conc_row.setSpacing(6)
        self.workers_spin = QSpinBox(c1)
        self.workers_spin.setRange(1, 16)
        self.workers_spin.setFixedWidth(68)
        self.chunks_spin = QSpinBox(c1)
        self.chunks_spin.setRange(1, 16)
        self.chunks_spin.setFixedWidth(68)
        conc_row.addStretch(1)
        conc_row.addWidget(QLabel("文件:", c1))
        conc_row.addWidget(self.workers_spin)
        conc_row.addWidget(QLabel("分片:", c1))
        conc_row.addWidget(self.chunks_spin)
        grid.addLayout(conc_row, 5, 1)

        win_row = QHBoxLayout()
        self.cb_window = QCheckBox("仅定时段内启动新任务", c1)
        self.win_start_edit = QLineEdit(c1)
        self.win_start_edit.setFixedWidth(72)
        self.win_start_edit.setAccessibleName("任务启动时段开始时间")
        self.win_start_edit.setPlaceholderText("02:00")
        self.win_end_edit = QLineEdit(c1)
        self.win_end_edit.setFixedWidth(72)
        self.win_end_edit.setAccessibleName("任务启动时段结束时间")
        self.win_end_edit.setPlaceholderText("07:00")
        win_row.addWidget(self.cb_window)
        win_row.addWidget(self.win_start_edit)
        win_row.addWidget(QLabel("~", c1))
        win_row.addWidget(self.win_end_edit)
        win_row.addStretch(1)
        grid.addLayout(win_row, 6, 0, 1, 2)
        cl1.addLayout(grid)

        proxy_dlg_btn = QPushButton("管理搜索专用 Clash 订阅代理…", c1)
        proxy_dlg_btn.clicked.connect(self._open_proxy_dialog)
        cl1.addWidget(proxy_dlg_btn, alignment=Qt.AlignLeft)
        lay.addWidget(c1)

        c2 = StudioCard(w)
        c2.setObjectName("controlPlatformProxyCard")
        c2.setProperty("search_keywords", "分平台代理 代理 端口 直连 自定义 proxy")
        cl2 = c2.body_layout()
        cl2.addWidget(_make_card_title("分平台代理", c2))
        self._proxy_combos: dict[str, QComboBox] = {}
        self._proxy_custom_edits: dict[str, QLineEdit] = {}
        pgrid = QGridLayout()
        pgrid.setHorizontalSpacing(14)
        pgrid.setVerticalSpacing(8)
        for idx, p in enumerate(PLATFORMS):
            cell = QWidget(c2)
            hl = QHBoxLayout(cell)
            hl.setContentsMargins(0, 0, 0, 0)
            hl.setSpacing(6)
            lbl = QLabel(PLATFORM_LABELS.get(Platform(p), p) if p in Platform._value2member_map_ else p, cell)
            lbl.setMinimumWidth(68)
            cb = QComboBox(cell)
            cb.setFixedWidth(104)
            for k, t in (("global", "跟随全局"), ("direct", "直连"), ("custom", "自定义")):
                cb.addItem(t, k)
            ce = QLineEdit(cell)
            ce.setAccessibleName(f"{lbl.text()}代理地址")
            ce.setPlaceholderText("http://地址:端口")
            ce.setVisible(False)
            cb.currentIndexChanged.connect(lambda _i, e=ce, cbox=cb: e.setVisible(cbox.currentData() == "custom"))
            hl.addWidget(lbl)
            hl.addWidget(cb)
            hl.addWidget(ce, 1)
            self._proxy_combos[p] = cb
            self._proxy_custom_edits[p] = ce
            pgrid.addWidget(cell, idx // 2, idx % 2)
        cl2.addLayout(pgrid)
        lay.addWidget(c2)
        lay.addStretch(1)
        return w

    def _build_engines(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(24, 20, 24, 24)
        lay.setSpacing(14)

        h = QLabel("引擎与 BT", w)
        h.setProperty("role", "section")
        lay.addWidget(h)

        c1 = StudioCard(w)
        c1.setObjectName("controlEnginePolicyCard")
        c1.setProperty("search_keywords", "画质 清晰度 单文件上限 youtube 编码 节奏 instagram")
        cl1 = c1.body_layout()
        cl1.addWidget(_make_card_title("画质与抓取节奏", c1))
        grid = QGridLayout()
        grid.setHorizontalSpacing(16)
        grid.setVerticalSpacing(10)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 0)
        grid.addWidget(QLabel("最高视频画质", c1), 0, 0)
        self.quality_combo = QComboBox(c1)
        for qh in QUALITY_HEIGHTS:
            self.quality_combo.addItem(quality_label(qh), qh)
        self.quality_combo.setFixedWidth(200)
        grid.addWidget(self.quality_combo, 0, 1, Qt.AlignRight)

        grid.addWidget(QLabel("单文件体积上限", c1), 1, 0)
        self.max_mb_spin = QSpinBox(c1)
        self.max_mb_spin.setRange(0, 1_000_000)
        self.max_mb_spin.setSuffix(" MB")
        self.max_mb_spin.setSpecialValueText("不限")
        self.max_mb_spin.setFixedWidth(200)
        grid.addWidget(self.max_mb_spin, 1, 1, Qt.AlignRight)

        grid.addWidget(QLabel("YouTube 编码偏好", c1), 2, 0)
        self.yt_codec_combo = QComboBox(c1)
        self.yt_codec_combo.addItem("兼容优先 (H.264)", "compat")
        self.yt_codec_combo.addItem("画质优先 (VP9 / AV1)", "best")
        self.yt_codec_combo.setFixedWidth(200)
        grid.addWidget(self.yt_codec_combo, 2, 1, Qt.AlignRight)

        grid.addWidget(QLabel("YouTube 合集抓取节奏", c1), 3, 0)
        self.yt_pace_combo = QComboBox(c1)
        self.yt_pace_combo.addItem("稳妥间隔（推荐防风控）", "safe")
        self.yt_pace_combo.addItem("快速连续", "fast")
        self.yt_pace_combo.setFixedWidth(200)
        grid.addWidget(self.yt_pace_combo, 3, 1, Qt.AlignRight)

        grid.addWidget(QLabel("Instagram 护号节奏", c1), 4, 0)
        self.ig_pacing_combo = QComboBox(c1)
        self.ig_pacing_combo.addItem("开启护号休眠（推荐）", "on")
        self.ig_pacing_combo.addItem("跳回首页后开启 24 小时", "after_block")
        self.ig_pacing_combo.addItem("关闭", "off")
        self.ig_pacing_combo.setFixedWidth(200)
        grid.addWidget(self.ig_pacing_combo, 4, 1, Qt.AlignRight)
        cl1.addLayout(grid)
        lay.addWidget(c1)

        c2 = StudioCard(w)
        cl2 = c2.body_layout()
        cl2.addWidget(_make_card_title("BT 引擎", c2))
        bt_sub = QLabel("基于 libtorrent 的内置 BT 与磁力下载设置。", c2)
        bt_sub.setProperty("role", "muted")
        cl2.addWidget(bt_sub)
        self.cb_bt_enabled = QCheckBox("启用内置 BT 磁力 / 种子直接下载", c2)
        cl2.addWidget(self.cb_bt_enabled)
        bt_dir_row = QHBoxLayout()
        self.bt_dir_edit = QLineEdit(c2)
        self.bt_dir_edit.setToolTip("留空用下载目录下的 bt")
        bt_dir_btn = QPushButton("选择目录…", c2)
        bt_dir_btn.clicked.connect(self._browse_bt_dir)
        bt_dir_row.addWidget(QLabel("BT 目录", c2))
        bt_dir_row.addWidget(self.bt_dir_edit, 1)
        bt_dir_row.addWidget(bt_dir_btn)
        cl2.addLayout(bt_dir_row)
        bt_grid = QGridLayout()
        bt_grid.setHorizontalSpacing(16)
        bt_grid.setVerticalSpacing(10)
        bt_grid.setColumnStretch(0, 1)
        bt_grid.setColumnStretch(1, 0)
        bt_grid.addWidget(QLabel("BT 下载限速", c2), 0, 0)
        self.bt_down_spin = QSpinBox(c2)
        self.bt_down_spin.setRange(0, 2_000_000)
        self.bt_down_spin.setSuffix(" KB/s")
        self.bt_down_spin.setSpecialValueText("全速")
        self.bt_down_spin.setFixedWidth(200)
        bt_grid.addWidget(self.bt_down_spin, 0, 1, Qt.AlignRight)

        bt_grid.addWidget(QLabel("BT 上传限速", c2), 1, 0)
        self.bt_up_spin = QSpinBox(c2)
        self.bt_up_spin.setRange(0, 2_000_000)
        self.bt_up_spin.setSuffix(" KB/s")
        self.bt_up_spin.setSpecialValueText("不限")
        self.bt_up_spin.setFixedWidth(200)
        bt_grid.addWidget(self.bt_up_spin, 1, 1, Qt.AlignRight)

        bt_grid.addWidget(QLabel("加密模式", c2), 2, 0)
        self.bt_enc_combo = QComboBox(c2)
        self.bt_enc_combo.addItem("允许加密", "enabled")
        self.bt_enc_combo.addItem("强制加密", "forced")
        self.bt_enc_combo.addItem("不加密", "disabled")
        self.bt_enc_combo.setFixedWidth(200)
        bt_grid.addWidget(self.bt_enc_combo, 2, 1, Qt.AlignRight)
        cl2.addLayout(bt_grid)

        bt_flags_row = QHBoxLayout()
        self.cb_bt_dht = QCheckBox("DHT", c2)
        self.cb_bt_pex = QCheckBox("PEX 交换", c2)
        self.cb_bt_lsd = QCheckBox("本地发现", c2)
        self.cb_bt_upnp = QCheckBox("UPnP / NAT-PMP", c2)
        for cb in (self.cb_bt_dht, self.cb_bt_pex, self.cb_bt_lsd, self.cb_bt_upnp):
            bt_flags_row.addWidget(cb)
        bt_flags_row.addStretch(1)
        cl2.addLayout(bt_flags_row)
        lay.addWidget(c2)

        # Studio 8.0 Automation Rule Engine & Unpack Password Vault Card
        c_auto = StudioCard(w)
        cl_auto = c_auto.body_layout()
        cl_auto.addWidget(_make_card_title("后处理规则", c_auto))
        auto_desc = QLabel(
            "完成后按平台或关键词匹配规则，自动调用密码库解压、无损封装 MP4 或归档。",
            c_auto,
        )
        auto_desc.setWordWrap(True)
        auto_desc.setProperty("role", "muted")
        cl_auto.addWidget(auto_desc)
        auto_row = QHBoxLayout()
        self.open_automation_btn = QPushButton("管理自动化规则…", c_auto)
        self.open_automation_btn.setProperty("tier", "primary")
        self.open_automation_btn.clicked.connect(self._open_automation_dialog)
        self.open_vault_btn = QPushButton("解压密码库…", c_auto)
        self.open_vault_btn.clicked.connect(self._open_password_vault_dialog)
        auto_row.addWidget(self.open_automation_btn)
        auto_row.addWidget(self.open_vault_btn)
        auto_row.addStretch(1)
        cl_auto.addLayout(auto_row)
        lay.addWidget(c_auto)
        lay.addStretch(1)
        return w

    def _open_automation_dialog(self) -> None:
        from .automation_dialog import AutomationRulesDialog

        dlg = AutomationRulesDialog(self)
        try:
            dlg.exec()
        finally:
            dlg.deleteLater()

    def _open_password_vault_dialog(self) -> None:
        from .automation_dialog import PasswordVaultDialog

        dlg = PasswordVaultDialog(self)
        try:
            dlg.exec()
        finally:
            dlg.deleteLater()

    def _open_shortcuts_guide(self) -> None:
        win = self.window()
        toggle_fn = getattr(win, "_toggle_quick_help", None) if win is not None else None
        if callable(toggle_fn):
            toggle_fn()
        elif hasattr(self._host, "toast_requested"):
            self._host.toast_requested.emit("按 F1 可随时打开或关闭快捷键指引")

    def _build_health(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(24, 20, 24, 24)
        lay.setSpacing(14)

        h = QLabel("清理与健康", w)
        h.setProperty("role", "section")
        lay.addWidget(h)

        # Disposable Cache Slimmer & Windows NTFS LZX Disk Optimizer Card
        c_slim = StudioCard(w)
        c_slim.setObjectName("tempCacheSlimCard")
        c_slim.setProperty(
            "search_keywords",
            "临时缓存瘦身 临时缓存 缓存 清理临时缓存 缩略图 海报 封面 epg 流媒体 磁盘瘦身 lzx 空间",
        )
        self.temp_cache_card = c_slim
        cl_slim = c_slim.body_layout()
        slim_top = QHBoxLayout()
        slim_top.addWidget(_make_card_title("临时缓存瘦身", c_slim))
        slim_top.addStretch(1)
        self.slimmer_scan_btn = QPushButton("扫描占用", c_slim)
        self.slimmer_scan_btn.setProperty("tier", "ghost")
        self.slimmer_scan_btn.setCursor(Qt.PointingHandCursor)
        self.slimmer_scan_btn.setToolTip("扫描目录与缓存占用")
        self.slimmer_scan_btn.clicked.connect(self._scan_storage_footprint)
        self.slimmer_lzx_btn = QPushButton("LZX 压缩运行目录", c_slim)
        self.slimmer_lzx_btn.setCursor(Qt.PointingHandCursor)
        self.slimmer_lzx_btn.setToolTip("无损压缩安装目录")
        self.slimmer_lzx_btn.clicked.connect(self._compress_install_lzx)
        slim_top.addWidget(self.slimmer_scan_btn)
        slim_top.addWidget(self.slimmer_lzx_btn)
        cl_slim.addLayout(slim_top)

        self.temp_cache_row = _HealthCell(c_slim)
        self.temp_cache_row.setObjectName("tempCacheOverviewRow")
        tc_row_lay = QHBoxLayout(self.temp_cache_row)
        tc_row_lay.setContentsMargins(12, 10, 12, 10)
        tc_row_lay.setSpacing(12)

        tc_info = QVBoxLayout()
        tc_info.setContentsMargins(0, 0, 0, 0)
        tc_info.setSpacing(3)
        tc_head = QHBoxLayout()
        tc_head.setContentsMargins(0, 0, 0, 0)
        tc_head.setSpacing(8)
        tc_row_title = QLabel("可清理临时缓存", self.temp_cache_row)
        tc_row_title.setProperty("role", "strong")
        self.temp_cache_size_lbl = QLabel("0.00 MB", self.temp_cache_row)
        self.temp_cache_size_lbl.setObjectName("tempCacheFootprintLbl")
        self.temp_cache_size_lbl.setProperty("mono", True)
        self.temp_cache_size_lbl.setProperty("role", "strong")
        self.temp_cache_badge = StatusBadge("已精简", "ok", self.temp_cache_row)
        tc_head.addWidget(tc_row_title)
        tc_head.addWidget(self.temp_cache_size_lbl)
        tc_head.addWidget(self.temp_cache_badge)
        tc_head.addStretch(1)
        tc_info.addLayout(tc_head)

        self.temp_cache_detail_lbl = QLabel(
            "缩略图与海报 0.00 MB · EPG 0.00 MB · 流媒体与临时 0.00 MB",
            self.temp_cache_row,
        )
        self.temp_cache_detail_lbl.setObjectName("tempCacheDetailLbl")
        self.temp_cache_detail_lbl.setProperty("role", "muted")
        self.temp_cache_detail_lbl.setWordWrap(True)
        tc_info.addWidget(self.temp_cache_detail_lbl)
        tc_row_lay.addLayout(tc_info, 1)

        self.slimmer_purge_btn = QPushButton("清理临时缓存", self.temp_cache_row)
        self.slimmer_purge_btn.setObjectName("tempCacheCleanBtn")
        self.slimmer_purge_btn.setProperty("tier", "primary")
        self.slimmer_purge_btn.setCursor(Qt.PointingHandCursor)
        self.slimmer_purge_btn.setToolTip("仅清理海报和临时缓存")
        self.slimmer_purge_btn.clicked.connect(self._purge_ephemeral_caches)
        self.temp_cache_clean_btn = self.slimmer_purge_btn
        tc_row_lay.addWidget(self.slimmer_purge_btn, 0, Qt.AlignVCenter)
        cl_slim.addWidget(self.temp_cache_row)

        self.slimmer_summary_lbl = QLabel(
            "仅清理缩略图、海报、EPG 与流媒体临时缓存，保留数据库、设置、任务、订阅与下载文件。",
            c_slim,
        )
        self.slimmer_summary_lbl.setProperty("role", "muted")
        self.slimmer_summary_lbl.setWordWrap(True)
        cl_slim.addWidget(self.slimmer_summary_lbl)
        lay.addWidget(c_slim)

        # Toolchain Capability Pills Card
        c_tc = StudioCard(w)
        c_tc.setProperty("search_keywords", "本机工具 ffmpeg yt-dlp gallery-dl aria2c webengine")
        cl_tc = c_tc.body_layout()
        cl_tc.addWidget(_make_card_title("本机工具", c_tc))
        tc_host = QWidget(c_tc)
        self._toolchain_flow = FlowLayout(tc_host, margin=0, spacing=8)
        cl_tc.addWidget(tc_host)
        lay.addWidget(c_tc)

        # Unified 6-Domain Resource Pool Health & Circuit-Breaker Management Card (v1.1.0)
        c_pool = StudioCard(w)
        c_pool.setObjectName("sourcePoolHealthCard")
        self.source_pool_card = c_pool
        cl_pool = c_pool.body_layout()
        pool_top = QHBoxLayout()
        pool_top.addWidget(_make_card_title("全站资源池健康度与熔断管理", c_pool))
        pool_top.addStretch(1)
        self.refresh_pool_health_btn = QPushButton("刷新状态", c_pool)
        self.refresh_pool_health_btn.setObjectName("refreshSourcePoolBtn")
        self.refresh_pool_health_btn.setProperty("tier", "ghost")
        self.refresh_pool_health_btn.setCursor(Qt.PointingHandCursor)
        self.refresh_pool_health_btn.setToolTip("刷新六大资源域状态")
        self.refresh_pool_health_btn.clicked.connect(self.refresh_source_pool_health)
        self.reset_breaker_btn = QPushButton("重置熔断缓存", c_pool)
        self.reset_breaker_btn.setObjectName("resetSourceBreakerBtn")
        self.reset_breaker_btn.setProperty("tier", "primary")
        self.reset_breaker_btn.setCursor(Qt.PointingHandCursor)
        self.reset_breaker_btn.setToolTip("恢复所有冷却期源节点")
        self.reset_breaker_btn.clicked.connect(self.reset_source_circuit_breakers)
        pool_top.addWidget(self.refresh_pool_health_btn)
        pool_top.addWidget(self.reset_breaker_btn)
        cl_pool.addLayout(pool_top)
        self.source_pool_summary_lbl = QLabel("正在汇总六大资源域启用源数与熔断冷却状态…", c_pool)
        self.source_pool_summary_lbl.setObjectName("sourcePoolSummaryLbl")
        self.source_pool_summary_lbl.setProperty("role", "muted")
        self.source_pool_summary_lbl.setWordWrap(True)
        self.source_pool_summary_lbl.setMinimumHeight(20)
        cl_pool.addWidget(self.source_pool_summary_lbl)
        self.source_pool_grid = QGridLayout()
        self.source_pool_grid.setSpacing(8)
        cl_pool.addLayout(self.source_pool_grid)
        lay.addWidget(c_pool)
        # Deferred until Health tab opens (refresh_health_and_updates calls refresh_source_pool_health).

        # Unified Subsystem Health Matrix Card (6 active + 1 legacy-optional)
        c_sub = StudioCard(w)
        cl_sub = c_sub.body_layout()
        sub_top = QHBoxLayout()
        sub_top.addWidget(_make_card_title("子系统与数据库健康", c_sub))
        sub_top.addStretch(1)
        self.refresh_subsystem_btn = QPushButton("刷新检查", c_sub)
        self.refresh_subsystem_btn.setProperty("tier", "ghost")
        self.refresh_subsystem_btn.setCursor(Qt.PointingHandCursor)
        self.refresh_subsystem_btn.clicked.connect(self.refresh_subsystem_health)
        self.wal_checkpoint_btn = QPushButton("执行数据库 WAL 整理", c_sub)
        self.wal_checkpoint_btn.setProperty("tier", "primary")
        self.wal_checkpoint_btn.setCursor(Qt.PointingHandCursor)
        self.wal_checkpoint_btn.clicked.connect(self.run_wal_checkpoint)
        sub_top.addWidget(self.refresh_subsystem_btn)
        sub_top.addWidget(self.wal_checkpoint_btn)
        cl_sub.addLayout(sub_top)
        self.subsystem_health_lbl = QLabel("正在读取子系统数据库状态…", c_sub)
        self.subsystem_health_lbl.setProperty("role", "muted")
        self.subsystem_health_lbl.setWordWrap(True)
        cl_sub.addWidget(self.subsystem_health_lbl)
        sub_pills_host = QWidget(c_sub)
        self._subsystem_flow = FlowLayout(sub_pills_host, margin=0, spacing=8)
        cl_sub.addWidget(sub_pills_host)
        lay.addWidget(c_sub)

        # Cleanup Card
        c1 = StudioCard(w)
        cl1 = c1.body_layout()
        top1 = QHBoxLayout()
        top1.addWidget(_make_card_title("空间清理", c1))
        top1.addStretch(1)
        self.scan_btn = QPushButton("扫描可清理文件", c1)
        self.scan_btn.clicked.connect(self.scan_cleanup)
        self.clean_btn = QPushButton("清理扫描结果", c1)
        self.clean_btn.setProperty("tier", "primary")
        self.clean_btn.setEnabled(False)
        self.clean_btn.clicked.connect(self.apply_cleanup)
        top1.addWidget(self.scan_btn)
        top1.addWidget(self.clean_btn)
        self.clear_search_history_btn = QPushButton("清空搜索历史", c1)
        self.clear_search_history_btn.setCursor(Qt.PointingHandCursor)
        self.clear_search_history_btn.setToolTip("清空各分区搜索词")
        self.clear_search_history_btn.clicked.connect(self.clear_search_history)
        top1.addWidget(self.clear_search_history_btn)
        cl1.addLayout(top1)
        self.clean_summary_lbl = QLabel("扫描临时缓存、旧日志与未完成 BT 文件，清理保留已完成作品和 Cookie。", c1)
        self.clean_summary_lbl.setProperty("role", "muted")
        self.clean_summary_lbl.setWordWrap(True)
        cl1.addWidget(self.clean_summary_lbl)
        lay.addWidget(c1)

        # P3-3 Exact Duplicate Large-File Scanner Card (v0.61)
        c_dup = StudioCard(w)
        cl_dup = c_dup.body_layout()
        dup_top = QHBoxLayout()
        dup_top.addWidget(_make_card_title("目录去重", c_dup))
        dup_top.addStretch(1)
        self.dup_scan_btn = QPushButton("扫描重复大文件 (>1MB)", c_dup)
        self.dup_scan_btn.clicked.connect(self._scan_duplicate_files)
        self.dup_clean_btn = QPushButton("多余副本移入回收站", c_dup)
        self.dup_clean_btn.setProperty("tier", "primary")
        self.dup_clean_btn.setEnabled(False)
        self.dup_clean_btn.clicked.connect(self._recycle_duplicate_files)
        dup_top.addWidget(self.dup_scan_btn)
        dup_top.addWidget(self.dup_clean_btn)
        cl_dup.addLayout(dup_top)
        self.dup_summary_lbl = QLabel("按内容比对下载目录重复文件，多余副本移入回收站。", c_dup)
        self.dup_summary_lbl.setProperty("role", "muted")
        self.dup_summary_lbl.setWordWrap(True)
        cl_dup.addWidget(self.dup_summary_lbl)
        lay.addWidget(c_dup)

        # Kernel Updates & Diagnostics Card
        c2 = StudioCard(w)
        cl2 = c2.body_layout()
        top2 = QHBoxLayout()
        top2.addWidget(_make_card_title("版本与诊断", c2))
        top2.addStretch(1)
        self.app_update_btn = QPushButton("检查应用更新", c2)
        self.app_update_btn.setProperty("tier", "primary")
        self.app_update_btn.setCursor(Qt.PointingHandCursor)
        self.app_update_btn.setToolTip("从 GitHub 检查更新")
        self.app_update_btn.clicked.connect(self._open_app_updater)
        self.check_kernel_btn = QPushButton("检查内核更新", c2)
        self.check_kernel_btn.clicked.connect(lambda: self._host.check_engine_updates())
        self.update_dlg_btn = QPushButton("打开版本更新器…", c2)
        self.update_dlg_btn.clicked.connect(self._open_updater)
        self.diag_btn = QPushButton("生成脱敏诊断包", c2)
        self.diag_btn.clicked.connect(self._build_diagnostics)
        top2.addWidget(self.app_update_btn)
        top2.addWidget(self.check_kernel_btn)
        top2.addWidget(self.update_dlg_btn)
        top2.addWidget(self.diag_btn)
        cl2.addLayout(top2)
        self.kernel_lbl = QLabel("正在读取核心组件版本…", c2)
        self.kernel_lbl.setProperty("role", "muted")
        cl2.addWidget(self.kernel_lbl)
        lay.addWidget(c2)

        # Health Probe Card
        c3 = StudioCard(w)
        cl3 = c3.body_layout()
        top3 = QHBoxLayout()
        top3.addWidget(_make_card_title("平台可用性", c3))
        top3.addStretch(1)
        self.probe_btn = QPushButton("立即探测常用平台", c3)
        self.probe_btn.clicked.connect(self._run_health_probe)
        top3.addWidget(self.probe_btn)
        cl3.addLayout(top3)
        probe_sub = QLabel("探测各平台连通状态；Instagram 需手动检测以避免限流。", c3)
        probe_sub.setProperty("role", "muted")
        probe_sub.setWordWrap(True)
        cl3.addWidget(probe_sub)
        self.health_grid = QGridLayout()
        self.health_grid.setSpacing(8)
        cl3.addLayout(self.health_grid)
        lay.addWidget(c3)
        # Config Capsule Backup & Restore Card (v1.5.0 Desktop .zip + Web Schema v3 .json)
        c4 = StudioCard(w)
        c4.setObjectName("controlBackupCard")
        c4.setProperty(
            "search_keywords",
            "配置备份 迁移 胶囊 导出 恢复 回滚 桌面端 网页端 zip json 音乐下载偏好 音源 歌单 影院片单 跳过点 直播收藏 电子书架 批注",
        )
        self.backup_card = c4
        cl4 = c4.body_layout()
        top4 = QHBoxLayout()
        top4.addWidget(_make_card_title("配置备份", c4))
        top4.addStretch(1)
        self.export_cfg_btn = QPushButton("导出配置包…", c4)
        self.export_cfg_btn.setCursor(Qt.PointingHandCursor)
        self.export_cfg_btn.setToolTip("导出桌面端或兼容 JSON 配置包")
        self.export_cfg_btn.clicked.connect(lambda: self.export_config_capsule())
        self.import_cfg_btn = QPushButton("从配置包恢复…", c4)
        self.import_cfg_btn.setProperty("tier", "primary")
        self.import_cfg_btn.setCursor(Qt.PointingHandCursor)
        self.import_cfg_btn.setToolTip("导入 .zip 或网页端 .json 胶囊")
        self.import_cfg_btn.clicked.connect(lambda: self.import_config_capsule())
        self.rollback_cfg_btn = QPushButton("回滚上次恢复", c4)
        self.rollback_cfg_btn.setProperty("tier", "ghost")
        self.rollback_cfg_btn.setCursor(Qt.PointingHandCursor)
        self.rollback_cfg_btn.clicked.connect(lambda: self.rollback_last_config_restore())
        top4.addWidget(self.export_cfg_btn)
        top4.addWidget(self.import_cfg_btn)
        top4.addWidget(self.rollback_cfg_btn)
        cl4.addLayout(top4)
        backup_badges_host = QWidget(c4)
        self._backup_formats_flow = FlowLayout(backup_badges_host, margin=0, spacing=8)
        self.backup_desktop_badge = StatusBadge(f"{PRODUCT_NAME} 桌面端 · .zip", "ok", backup_badges_host)
        self.backup_web_badge = StatusBadge(
            f"{PRODUCT_NAME}-Web 网页端 · Schema v3 .json", "accent", backup_badges_host
        )
        self._backup_formats_flow.addWidget(self.backup_desktop_badge)
        self._backup_formats_flow.addWidget(self.backup_web_badge)
        cl4.addWidget(backup_badges_host)
        cfg_sub = QLabel(
            "支持桌面端 .zip 与网页端 Schema v3 .json 配置胶囊：导出或恢复设置、影院片单与跳过点、直播收藏与自定义源、音乐歌单与下载偏好、电子书架与批注、网盘源、BT 源与订阅，不含明文 Cookie 与密钥。",
            c4,
        )
        cfg_sub.setObjectName("controlBackupDescLbl")
        cfg_sub.setProperty("role", "muted")
        cfg_sub.setWordWrap(True)
        self.backup_desc_lbl = cfg_sub
        cl4.addWidget(cfg_sub)
        self.rollback_cfg_btn.setEnabled(bool(self._rollback_known_available))
        self.rollback_cfg_btn.setToolTip(
            "回滚至上次导入前的自动备份" if self._rollback_known_available else "暂无可回滚的配置快照"
        )
        lay.addWidget(c4)

        lay.addStretch(1)
        return w

    # ------------------------------------------------------------------ wiring
    def _apply_directory_choice(self, edit: QLineEdit, chosen: str) -> bool:
        picked = str(chosen or "").strip()
        if not picked:
            return False
        if self._norm_dir_key(picked) == self._norm_dir_key(edit.text()):
            return False
        edit.setText(picked)
        self._refresh_dirty_state()
        return True

    def _browse_dir(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "选择下载根目录", self.out_dir_edit.text().strip())
        self._apply_directory_choice(self.out_dir_edit, d)

    def _browse_bt_dir(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "选择 BT 保存目录", self.bt_dir_edit.text().strip())
        self._apply_directory_choice(self.bt_dir_edit, d)

    def _open_proxy_dialog(self) -> None:
        from ..proxy_manager_dialog import ProxyManagerDialog
        dlg = ProxyManagerDialog(self, manager=self._host.proxy_manager())
        try:
            dlg.exec()
        finally:
            dlg.deleteLater()

    def _open_app_updater(self) -> None:
        win = self.window()
        if win is not None and hasattr(win, "open_app_update_dialog"):
            win.open_app_update_dialog()

    def _open_updater(self) -> None:
        from ..update_dialog import UpdateDialog
        dlg = UpdateDialog(self)
        try:
            dlg.exec()
        finally:
            dlg.deleteLater()
        self.refresh_health_and_updates(force=True)

    def set_bridge_info(self, port: int, token: str) -> None:
        self._bridge_port = int(port or 0)
        self._bridge_token = str(token or "")
        if hasattr(self, "ext_status_lbl"):
            self.ext_status_lbl.setText(
                f"已监听 127.0.0.1:{self._bridge_port}" if self._bridge_port > 0 else "本地桥接未启动"
            )

    def set_lan_remote_state(self, running: bool, url: str = "", pin: str = "") -> None:
        if hasattr(self, "lan_toggle_btn"):
            self.lan_toggle_btn.blockSignals(True)
            self.lan_toggle_btn.setChecked(bool(running))
            self.lan_toggle_btn.setText("关闭手机遥控" if running else "开启手机遥控")
            self.lan_toggle_btn.blockSignals(False)
        if not running or not url:
            self.lan_qr_lbl.hide()
            self.lan_info_lbl.setText(
                f"默认关闭并启用 6 位 PIN；同一 Wi-Fi 扫码后可搜索 {builtin_netdisk_source_count()} 个网盘源、提交口令与查看进度。"
            )
            return
        self.lan_info_lbl.setText(f"手机遥控已开启\n局域网地址：{url}\n6 位访问 PIN：{pin}\n手机连接同一 Wi-Fi 后扫码")
        try:
            from ...core.resource_qr import make_qr_matrix

            mat = make_qr_matrix(url)
            n = len(mat)
            quiet = 4
            side = n + quiet * 2
            img = QImage(side, side, QImage.Format_RGB32)
            img.fill(QColor(255, 255, 255))
            black = QColor(0, 0, 0).rgb()
            for y, row in enumerate(mat):
                for x, on in enumerate(row):
                    if on:
                        img.setPixel(x + quiet, y + quiet, black)
            pix = QPixmap.fromImage(img).scaled(112, 112, Qt.KeepAspectRatio, Qt.FastTransformation)
            self.lan_qr_lbl.setPixmap(pix)
            self.lan_qr_lbl.show()
        except Exception:
            self.lan_qr_lbl.hide()

    def _scan_duplicate_files(self) -> None:
        root = str(self._host.s.out_dir or "").strip()
        if not root or not os.path.isdir(root):
            self.dup_summary_lbl.setText("扫描失败：下载目录不存在，可在常规设置更改目录")
            return
        self.dup_scan_btn.setEnabled(False)
        self.dup_clean_btn.setEnabled(False)
        self.dup_summary_lbl.setText("正在比较文件内容…")

        def _work(stop):
            from ...core.dedup_scanner import scan_exact_duplicates

            return scan_exact_duplicates(root, stop=stop)

        w = FnWorker(_work)
        self._workers.add(w)
        QObject.connect(
            w,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, wk=w: self._on_dup_scan_done(wk, res, err),
            Qt.QueuedConnection,
        )
        w.start()

    def _on_dup_scan_done(self, worker: FnWorker, res, err) -> None:
        self._workers.discard(worker)
        release(worker)
        if self._shut:
            return
        try:
            self.dup_scan_btn.setEnabled(True)
            if err:
                self.dup_summary_lbl.setText(f"扫描失败：{err}")
                return
            groups = tuple(res or ())
            self._dup_groups = groups
            if not groups:
                self.dup_summary_lbl.setText("未找到内容相同的大文件（>1 MB）。")
                self.dup_clean_btn.setEnabled(False)
                return
            dup_cnt = sum(len(g.redundant_files) for g in groups)
            reclaim = sum(g.reclaimable_bytes for g in groups)
            self.dup_summary_lbl.setText(
                f"发现 {len(groups)} 组完全相同的大文件（共 {dup_cnt} 个多余副本，可释放 {fmt_bytes(reclaim)}，每组保留最新一份）"
            )
            self.dup_clean_btn.setEnabled(True)
        except RuntimeError:
            pass

    def _recycle_duplicate_files(self) -> None:
        groups = self._dup_groups
        if not groups:
            return
        self._dup_groups = ()
        if "dup_clean_btn" in self.__dict__:
            self.dup_clean_btn.setEnabled(False)
        if "dup_summary_lbl" in self.__dict__:
            self.dup_summary_lbl.setText("正在将多余副本移入回收站…")

        def _work(_stop):
            from ...core.dedup_scanner import recycle_redundant_duplicates

            return recycle_redundant_duplicates(groups)

        w = FnWorker(_work)
        self._workers.add(w)
        QObject.connect(
            w,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, wk=w: self._on_dup_recycle_done(wk, res, err),
            Qt.QueuedConnection,
        )
        w.start()

    def _on_dup_recycle_done(self, worker: FnWorker, res, err) -> None:
        self._workers.discard(worker)
        release(worker)
        if self._shut:
            return
        try:
            if err or not isinstance(res, tuple):
                if "dup_summary_lbl" in self.__dict__:
                    self.dup_summary_lbl.setText(f"移入回收站失败：{err}")
                return
            removed, reclaimed = res
            if "dup_summary_lbl" in self.__dict__:
                self.dup_summary_lbl.setText(f"已移入回收站 {removed} 个重复副本，释放 {fmt_bytes(reclaimed)}")
            self._host.toast_requested.emit(f"已释放 {fmt_bytes(reclaimed)} 重复大文件空间（已入回收站可找回）")
        except RuntimeError:
            pass

    def _export_browser_extension(self) -> None:
        from ...core.browser_bridge import DEFAULT_BRIDGE_PORT, export_companion_extension, load_or_create_bridge_token

        dest = QFileDialog.getExistingDirectory(self, "选择导出 Chrome / Edge 伴侣扩展目录")
        if not dest:
            return
        port = int(getattr(self, "_bridge_port", 0) or DEFAULT_BRIDGE_PORT)
        token = str(getattr(self, "_bridge_token", "") or load_or_create_bridge_token(app_dir()))
        try:
            out_dir = export_companion_extension(Path(dest) / "COZONE-Companion-Extension", port=port, token=token)
            self._host.toast_requested.emit(f"已导出扩展到：{out_dir}")
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(out_dir)))
        except Exception as exc:
            studio_alert(self, "导出扩展失败", str(exc), level="error")

    def _ping_browser_bridge(self) -> None:
        port = int(getattr(self, "_bridge_port", 0) or 0)
        if port <= 0:
            self._host.toast_requested.emit("本地桥接服务未启动")
            return
        if "ping_ext_btn" in self.__dict__:
            self.ping_ext_btn.setEnabled(False)

        def _work(_stop):
            import requests as _req

            with _req.Session() as sess:
                sess.trust_env = False
                r = sess.get(f"http://127.0.0.1:{port}/api/v1/ping", timeout=2.0)
                return r.json()

        w = FnWorker(_work, abandon=True)
        self._workers.add(w)
        QObject.connect(
            w,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda data, err, wk=w, p=port: self._on_ping_bridge_done(wk, p, data, err),
            Qt.QueuedConnection,
        )
        w.start()

    def _on_ping_bridge_done(self, worker: FnWorker, port: int, data, err) -> None:
        self._workers.discard(worker)
        disconnect_all(worker.done)
        release(worker)
        if self._shut:
            return
        try:
            if "ping_ext_btn" in self.__dict__:
                self.ping_ext_btn.setEnabled(True)
            if err:
                self._host.toast_requested.emit(f"本地桥接不可达：{err}")
                return
            if isinstance(data, dict) and data.get("ok"):
                self._host.toast_requested.emit(f"本地桥接正常：v{data.get('version')} (127.0.0.1:{port})")
            else:
                self._host.toast_requested.emit("本地桥接响应异常")
        except RuntimeError:
            pass

    _CAPSULE_EXPORT_FILTER: str = (
        f"{PRODUCT_NAME} 桌面端备份胶囊 (*.zip);;"
        f"{PRODUCT_NAME}-Web 兼容 JSON 备份 (*.json)"
    )
    _CAPSULE_IMPORT_FILTER: str = (
        f"配置备份胶囊 (*.zip *.json);;"
        f"{PRODUCT_NAME} 桌面端备份胶囊 (*.zip);;"
        f"{PRODUCT_NAME}-Web 网页端 Schema v3 备份 (*.json)"
    )

    _BACKUP_SECTION_LABELS: dict[str, str] = {
        "settings.json": "常规设置",
        "cinema_state.json": "影院片单与跳过点",
        "cinema_state": "影院片单与跳过点",
        "cinema_skip_markers": "影院跳过点",
        "cinema_sources.json": "影院源",
        "live-prefs.json": "直播收藏与偏好",
        "live_prefs.json": "直播收藏与偏好",
        "live_prefs": "直播收藏与偏好",
        "live-custom-sources.json": "直播自定义源",
        "live_custom_sources.json": "直播自定义源",
        "live_custom_sources": "直播自定义源",
        "vhub_modules.json": "视频模块",
        "vhub_sources.json": "自定义视频源",
        "music_downloader_prefs.json": "音乐下载偏好",
        "custom_music_sources.json": "自定义音源",
        "music_library_state.json": "音乐歌单",
        "music_library_state": "音乐歌单",
        "music_playlists": "音乐歌单",
        "music_playlist_favorites.json": "音乐歌单",
        "music_last_session.json": "音乐播放记录",
        "music_taste_summary.json": "音乐偏好摘要",
        "hifi_audio_prefs_sanitized.json": "音频偏好",
        "keyword_watches.json": "关键词追更",
        "subscriptions.json": "订阅",
        "netdisk_sources.json": "网盘源",
        "resource_sources.json": "磁力源",
        "aggregation_sources.json": "聚合源",
        "automation_rules.json": "后处理规则",
        "library_playback.json": "播放进度",
        "ebook_library_state.json": "电子书架与批注",
        "ebook_bookshelf": "电子书架",
        "ebook_progress": "电子书进度",
        "ebook_bookmarks": "电子书批注",
        "ebook_prefs": "电子书阅读设置",
        "comic_state.json": "漫画书架与进度",
        "tasks.json": "任务队列快照",
    }

    _CAPSULE_CATEGORY_GROUPS: tuple[tuple[str, frozenset[str]], ...] = (
        (
            "影院片单与跳过点",
            frozenset({"cinema_state.json", "cinema_state", "cinema_skip_markers", "cinema_sources.json"}),
        ),
        (
            "直播收藏与自定义源",
            frozenset(
                {
                    "live-prefs.json",
                    "live_prefs.json",
                    "live_prefs",
                    "live-custom-sources.json",
                    "live_custom_sources.json",
                    "live_custom_sources",
                }
            ),
        ),
        (
            "音乐歌单",
            frozenset(
                {
                    "music_library_state.json",
                    "music_library_state",
                    "music_playlists",
                    "music_playlist_favorites.json",
                    "music_last_session.json",
                    "music_downloader_prefs.json",
                    "custom_music_sources.json",
                }
            ),
        ),
        (
            "电子书架与批注",
            frozenset(
                {
                    "ebook_library_state.json",
                    "ebook_bookshelf",
                    "ebook_progress",
                    "ebook_bookmarks",
                    "ebook_prefs",
                }
            ),
        ),
        (
            "常规设置与规则",
            frozenset(
                {
                    "settings.json",
                    "automation_rules.json",
                    "library_playback.json",
                    "hifi_audio_prefs_sanitized.json",
                    "music_taste_summary.json",
                }
            ),
        ),
        (
            "漫画与订阅资源源",
            frozenset(
                {
                    "comic_state.json",
                    "subscriptions.json",
                    "keyword_watches.json",
                    "netdisk_sources.json",
                    "resource_sources.json",
                    "aggregation_sources.json",
                    "vhub_modules.json",
                    "vhub_sources.json",
                    "tasks.json",
                }
            ),
        ),
    )

    @classmethod
    def _format_capsule_source_app(cls, info: dict) -> str:
        raw_app = str(info.get("app") or info.get("source_app") or "").strip()
        origin = str(info.get("origin") or info.get("platform") or "").strip().lower()
        if bool(info.get("is_web")) or origin == "web" or "web" in raw_app.lower():
            return f"{PRODUCT_NAME}-Web 网页端"
        return f"{PRODUCT_NAME} 桌面端"

    @classmethod
    def _format_capsule_schema_version(cls, info: dict) -> str:
        raw_schema = info.get("schema")
        if raw_schema is None:
            raw_schema = info.get("schema_version")
        if isinstance(raw_schema, int) and not isinstance(raw_schema, bool) and raw_schema > 0:
            return f"Schema v{raw_schema}"
        if isinstance(raw_schema, str):
            digits = raw_schema.strip().lstrip("vV")
            if digits.isdigit() and int(digits) > 0:
                return f"Schema v{int(digits)}"
        return "Schema 未知"

    @classmethod
    def _format_capsule_timestamp(cls, info: dict) -> str:
        for key in ("created_at", "exported_at"):
            raw = info.get(key)
            if raw is None or isinstance(raw, bool):
                continue
            if isinstance(raw, (int, float)) and raw > 0:
                ts_sec = float(raw) / 1000.0 if float(raw) >= 1e11 else float(raw)
                return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts_sec))
            if isinstance(raw, str):
                text = raw.strip()
                if not text:
                    continue
                try:
                    num = float(text)
                    if num > 0:
                        ts_sec = num / 1000.0 if num >= 1e11 else num
                        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts_sec))
                except ValueError:
                    pass
                try:
                    dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
                    if dt.tzinfo is not None:
                        dt = dt.astimezone()
                    return dt.strftime("%Y-%m-%d %H:%M:%S")
                except ValueError:
                    continue
        return "未知"

    @classmethod
    def _extract_capsule_categories(cls, sections: dict[str, int]) -> list[tuple[str, int]]:
        if not isinstance(sections, dict) or not sections:
            return []
        non_empty: list[tuple[str, int]] = []
        present: list[tuple[str, int]] = []
        for label, keys in cls._CAPSULE_CATEGORY_GROUPS:
            matched = [k for k in sections if k in keys]
            if not matched:
                continue
            subtotal = sum(max(0, int(sections[k] or 0)) for k in matched)
            present.append((label, subtotal))
            if subtotal > 0:
                non_empty.append((label, subtotal))
        return non_empty if non_empty else present

    @classmethod
    def _format_capsule_sections(cls, counts: dict[str, int]) -> str:
        merged: dict[str, int] = {}
        for key, cnt in counts.items():
            label = cls._BACKUP_SECTION_LABELS.get(key, key)
            val = max(0, int(cnt or 0))
            merged[label] = merged.get(label, 0) + val
        parts = [f"{label} {cnt}" if cnt > 0 else label for label, cnt in merged.items()]
        if len(parts) > 6:
            return "、".join(parts[:6]) + f" 等 {len(parts)} 项"
        return "、".join(parts)

    def export_config_capsule(self, target_path: Path | str | None = None) -> Path | None:
        from ...core.config_backup import export_migration_capsule, inspect_backup_capsule

        if target_path is None:
            fn, selected_filter = QFileDialog.getSaveFileName(
                self,
                "导出脱敏配置备份包",
                "cozone_config_capsule.zip",
                self._CAPSULE_EXPORT_FILTER,
            )
            if not fn:
                return None
            dest = Path(fn)
            if not dest.suffix:
                want_json = ".json" in str(selected_filter or "").lower() and ".zip" not in str(selected_filter or "").lower()
                dest = dest.with_suffix(".json" if want_json else ".zip")
        else:
            dest = Path(target_path)

        try:
            root = app_dir()
            if not (root / "settings.json").is_file() and getattr(self._host, "s", None) is not None:
                save_fn = getattr(self._host.s, "save", None)
                if callable(save_fn):
                    try:
                        save_fn()
                    except Exception:
                        pass
            export_migration_capsule(dest, base_dir=root, include_sensitive=False)
            info = inspect_backup_capsule(dest)
            sec_map = info.get("sections") or {}
            summary = self._format_capsule_sections(sec_map)
            detail = f"：{summary}" if summary else ""
            self._host.toast_requested.emit(f"已导出脱敏配置包（共 {len(sec_map)} 项{detail}）")
            return dest
        except Exception as exc:
            self._host.toast_requested.emit(f"导出失败：{exc}")
            studio_alert(self, "导出失败", str(exc), level="error")
            return None

    def _apply_rollback_available(self, available: bool) -> None:
        self._rollback_known_available = bool(available)
        if "rollback_cfg_btn" not in self.__dict__:
            return
        self.rollback_cfg_btn.setEnabled(self._rollback_known_available)
        self.rollback_cfg_btn.setToolTip(
            "回滚至上次导入前的自动备份" if self._rollback_known_available else "暂无可回滚的配置快照"
        )

    def _refresh_rollback_button(self) -> None:
        try:
            from ...core.config_backup import latest_pre_restore_backup

            snap = latest_pre_restore_backup(app_dir())
            self._apply_rollback_available(snap is not None)
        except Exception:
            self._apply_rollback_available(False)

    def _reload_after_capsule_import(self, root: Path, restored: dict[str, int]) -> None:
        from dataclasses import fields as _dc_fields
        from ...core.config_backup import _read_json
        from ...core.settings import Settings
        from ...core.subscriptions import SubscriptionStore

        if "settings.json" in restored and getattr(self._host, "s", None) is not None:
            prev_out_dir = str(getattr(self._host.s, "out_dir", "") or "")
            prev_bt_dir = str(getattr(self._host.s, "bt_dir", "") or "")
            disk_cfg = _read_json(root / "settings.json")
            reloaded = Settings.load()
            for f in _dc_fields(Settings):
                if hasattr(self._host.s, f.name) and hasattr(reloaded, f.name):
                    setattr(self._host.s, f.name, getattr(reloaded, f.name))
            if prev_out_dir and not (isinstance(disk_cfg, dict) and disk_cfg.get("out_dir")):
                self._host.s.out_dir = prev_out_dir
            if prev_bt_dir and not (isinstance(disk_cfg, dict) and disk_cfg.get("bt_dir")):
                self._host.s.bt_dir = prev_bt_dir
            self._load_from_settings()
            s = self._host.s
            mfeel = "reduced" if s.motion_mode == "reduced" else ("snappy" if s.motion_mode == "snappy" else "fluid")
            studio_theme.apply(
                s.theme,
                accent=s.ui_accent,
                density=s.ui_density,
                scale=s.ui_scale,
                reduced_motion=(s.motion_mode == "reduced"),
                motion_feel=mfeel,
            )

        if "subscriptions.json" in restored and hasattr(self._host, "subs"):
            try:
                self._host.subs = SubscriptionStore.load()
                if hasattr(self._host, "subscriptions_changed"):
                    self._host.subscriptions_changed.emit()
            except Exception:
                pass
        elif "keyword_watches.json" in restored and hasattr(self._host, "subscriptions_changed"):
            try:
                self._host.subscriptions_changed.emit()
            except Exception:
                pass

        if hasattr(self._host, "refresh_queued_specs"):
            try:
                self._host.refresh_queued_specs()
            except Exception:
                pass
        self.settings_saved.emit()

    @classmethod
    def _format_capsule_preview(cls, info: dict) -> str:
        source_app = cls._format_capsule_source_app(info)
        schema_text = cls._format_capsule_schema_version(info)
        raw_ver = str(info.get("version") or "").strip()
        ver_clean = raw_ver.lstrip("vV")
        if ver_clean and ver_clean.lower() != "web":
            ver_display = f"v{ver_clean}（{schema_text}）"
        else:
            ver_display = schema_text
        ts_text = cls._format_capsule_timestamp(info)
        raw_sec = info.get("sections") or info.get("section_counts") or {}
        sec_map = raw_sec if isinstance(raw_sec, dict) else {}
        categories = cls._extract_capsule_categories(sec_map)
        cat_text = (
            "、".join(f"{name} ({cnt})" if cnt > 0 else name for name, cnt in categories)
            if categories
            else "无数据分类"
        )
        sec_text = cls._format_capsule_sections(sec_map) if sec_map else "无配置项"
        total = int(info.get("total_items") or sum(max(0, int(v or 0)) for v in sec_map.values()))
        return (
            f"来源应用：{source_app}\n"
            f"来源版本：{ver_display}\n"
            f"导出时间：{ts_text}\n"
            f"数据分类：{cat_text}\n"
            f"包含项目：{sec_text}（共 {total} 项）\n\n"
            "恢复前会自动备份当前配置，可随时点击「回滚上次恢复」还原。"
        )

    def import_config_capsule(self, source_path: Path | str | None = None) -> dict[str, int]:
        from ...core.config_backup import (
            create_pre_restore_backup,
            import_migration_capsule,
            inspect_backup_capsule,
        )

        if source_path is None:
            fn, _ = QFileDialog.getOpenFileName(
                self,
                "选择配置备份包恢复（.zip / .json）",
                "",
                self._CAPSULE_IMPORT_FILTER,
            )
            if not fn:
                return {}
            src = Path(fn)
        else:
            src = Path(source_path)

        try:
            info = inspect_backup_capsule(src)
            if not studio_confirm(
                self,
                "确认恢复配置包",
                self._format_capsule_preview(info),
                ok_text="确认恢复",
                cancel_text="取消",
                default_ok=True,
            ):
                return {}
            root = app_dir()
            create_pre_restore_backup(root)
            restored = import_migration_capsule(src, base_dir=root)
            self._reload_after_capsule_import(root, restored)
            self._refresh_rollback_button()
            if "_subsystem_flow" in self.__dict__:
                try:
                    self.refresh_subsystem_health()
                except Exception:
                    pass

            summary = self._format_capsule_sections(restored)
            source_app = self._format_capsule_source_app(info)
            if "settings.json" in restored:
                self._host.toast_requested.emit(
                    f"已恢复 {source_app} {len(restored)} 项配置（{summary}），设置与主题已生效"
                )
            else:
                self._host.toast_requested.emit(
                    f"已恢复 {source_app} {len(restored)} 项数据（{summary}），配置已同步生效"
                )
            return restored
        except Exception as exc:
            self._host.toast_requested.emit(f"恢复失败：{exc}")
            studio_alert(self, "恢复失败", str(exc), level="error")
            return {}

    def rollback_last_config_restore(self, *, confirm: bool = True) -> dict[str, int]:
        """Restore the most recent automatic pre-restore snapshot created before a capsule import."""
        from ...core.config_backup import (
            import_migration_capsule,
            inspect_backup_capsule,
            latest_pre_restore_backup,
        )

        root = app_dir()
        snap = latest_pre_restore_backup(root)
        if snap is None:
            self._refresh_rollback_button()
            self._host.toast_requested.emit("没有可回滚的恢复前配置快照")
            return {}
        try:
            info = inspect_backup_capsule(snap)
            sec_map = info.get("sections") or {}
            if not sec_map:
                self._host.toast_requested.emit("上次恢复前的快照为空，无需回滚")
                return {}
            if confirm and not studio_confirm(
                self,
                "回滚上次恢复",
                f"快照文件：{snap.name}\n{self._format_capsule_preview(info)}",
                ok_text="确认回滚",
                cancel_text="取消",
                default_ok=False,
            ):
                return {}
            restored = import_migration_capsule(snap, base_dir=root)
            self._reload_after_capsule_import(root, restored)
            self._refresh_rollback_button()
            summary = self._format_capsule_sections(restored)
            self._host.toast_requested.emit(f"已回滚至上次恢复前快照（{summary}），设置与主题已生效")
            return restored
        except Exception as exc:
            self._host.toast_requested.emit(f"回滚失败：{exc}")
            studio_alert(self, "回滚失败", str(exc), level="error")
            return {}

    def _export_config_backup(self) -> None:
        self.export_config_capsule()

    def _import_config_backup(self) -> None:
        self.import_config_capsule()

    def _read_tab_ui_values(self, key: str) -> dict[str, Any]:
        if key == "general" and "general" in self._built_tabs:
            return {
                "out_dir_norm": self._norm_dir_key(self.out_dir_edit.text()),
                "theme": str(self.theme_combo.currentData() or "system"),
                "ui_accent": str(self.accent_combo.currentData() or "cobalt"),
                "ui_density": str(self.density_combo.currentData() or "comfortable"),
                "ui_scale": int(self.scale_combo.currentData() or 100),
                "motion_mode": str(self.motion_combo.currentData() or "system"),
                "min_free_gb": round(float(self.min_free_spin.value()), 6),
                "sub_auto_hours": int(self.sub_hours_spin.value()),
                "archive_days": int(self.archive_days_spin.value()),
                "stop_on_existing": int(self.stop_existing_spin.value()),
                "default_max_items": int(self.default_max_spin.value()),
                "restore_tasks": bool(self.cb_restore.isChecked()),
                "minimize_to_tray": bool(self.cb_close_tray.isChecked()),
                "autostart": bool(self.cb_autostart.isChecked()),
                "check_updates": bool(self.cb_check_updates.isChecked()),
                "captions": bool(self.cb_def_captions.isChecked()),
                "audios": bool(self.cb_def_audios.isChecked()),
                "documents": bool(self.cb_def_documents.isChecked()),
            }
        if key == "network" and "network" in self._built_tabs:
            pol: dict[str, str] = {}
            custom_map: dict[str, str] = {}
            for p, cb in self._proxy_combos.items():
                pol[p] = str(cb.currentData() or "global")
                ce = self._proxy_custom_edits.get(p)
                custom_map[p] = ce.text().strip() if ce is not None else ""
            return {
                "proxy": self.proxy_edit.text().strip(),
                "use_system_proxy": bool(self.cb_sys_proxy.isChecked()),
                "global_download_kb": int(self.global_speed_spin.value()),
                "speed_limit_kb": int(self.speed_spin.value()),
                "max_tasks": int(self.max_tasks_spin.value()),
                "file_workers": int(self.workers_spin.value()),
                "chunks_per_file": int(self.chunks_spin.value()),
                "window_enabled": bool(self.cb_window.isChecked()),
                "window_start": self.win_start_edit.text().strip(),
                "window_end": self.win_end_edit.text().strip(),
                "proxy_policy": pol,
                "proxy_custom": custom_map,
            }
        if key == "engines" and "engines" in self._built_tabs:
            qdata = self.quality_combo.currentData()
            qchoice = _MIXED_QUALITY_DATA if qdata == _MIXED_QUALITY_DATA else int(qdata or 0)
            return {
                "quality_cap_choice": qchoice,
                "max_file_mb": int(self.max_mb_spin.value()),
                "yt_codec": str(self.yt_codec_combo.currentData() or "compat"),
                "yt_pace": str(self.yt_pace_combo.currentData() or "safe"),
                "ig_pacing_mode": str(self.ig_pacing_combo.currentData() or "on"),
                "bt_enabled": bool(self.cb_bt_enabled.isChecked()),
                "bt_dir_norm": self._norm_dir_key(self.bt_dir_edit.text()),
                "bt_down_kb": int(self.bt_down_spin.value()),
                "bt_up_kb": int(self.bt_up_spin.value()),
                "bt_encryption": str(self.bt_enc_combo.currentData() or "enabled"),
                "bt_dht": bool(self.cb_bt_dht.isChecked()),
                "bt_pex": bool(self.cb_bt_pex.isChecked()),
                "bt_lsd": bool(self.cb_bt_lsd.isChecked()),
                "bt_upnp": bool(self.cb_bt_upnp.isChecked()),
            }
        return {}

    def _settings_tab_ui_baseline(self, key: str, s: Settings) -> dict[str, Any]:
        if key == "network":
            raw_pol = dict(getattr(s, "proxy_policy", {}) or {})
            raw_custom = dict(getattr(s, "proxy_custom", {}) or {})
            return {
                "proxy": str(getattr(s, "proxy", "") or "").strip(),
                "use_system_proxy": bool(getattr(s, "use_system_proxy", True)),
                "global_download_kb": int(getattr(s, "global_download_kb", 0) or 0),
                "speed_limit_kb": int(getattr(s, "speed_limit_kb", 0) or 0),
                "max_tasks": int(getattr(s, "max_tasks", 6) or 6),
                "file_workers": int(getattr(s, "file_workers", 4) or 4),
                "chunks_per_file": int(getattr(s, "chunks_per_file", 4) or 4),
                "window_enabled": bool(getattr(s, "window_enabled", False)),
                "window_start": str(getattr(s, "window_start", "02:00") or "02:00").strip(),
                "window_end": str(getattr(s, "window_end", "07:00") or "07:00").strip(),
                "proxy_policy": {p: str(raw_pol.get(p, "global") or "global") for p in PLATFORMS},
                "proxy_custom": {p: str(raw_custom.get(p, "") or "").strip() for p in PLATFORMS},
            }
        if key == "engines":
            qcap = dict(getattr(s, "quality_cap", {}) or {})
            if qcap:
                qvals = [int(s.max_height_for(p)) for p in PLATFORMS] if hasattr(s, "max_height_for") else [int(v or 0) for v in qcap.values()]
            else:
                qvals = [0]
            qchoice = _MIXED_QUALITY_DATA if len(set(qvals)) > 1 else (qvals[0] if qvals else 0)
            return {
                "quality_cap_choice": qchoice,
                "max_file_mb": int(getattr(s, "max_file_mb", 0) or 0),
                "yt_codec": str(getattr(s, "yt_codec", "compat") or "compat"),
                "yt_pace": str(getattr(s, "yt_pace", "safe") or "safe"),
                "ig_pacing_mode": str((getattr(s, "ig_pacing", {}) or {}).get("mode", "on") or "on"),
                "bt_enabled": bool(getattr(s, "bt_enabled", True)),
                "bt_dir_norm": self._norm_dir_key(str(getattr(s, "bt_dir", "") or "")),
                "bt_down_kb": int(getattr(s, "bt_down_kb", 0) or 0),
                "bt_up_kb": int(getattr(s, "bt_up_kb", 0) or 0),
                "bt_encryption": str(getattr(s, "bt_encryption", "enabled") or "enabled"),
                "bt_dht": bool(getattr(s, "bt_dht", True)),
                "bt_pex": bool(getattr(s, "bt_pex", True)),
                "bt_lsd": bool(getattr(s, "bt_lsd", True)),
                "bt_upnp": bool(getattr(s, "bt_upnp", False)),
            }
        return {}

    def _read_ui_values(self) -> dict[str, Any]:
        vals: dict[str, Any] = {}
        for key in ("general", "network", "engines"):
            if key in self._built_tabs:
                vals.update(self._read_tab_ui_values(key))
        return vals

    def _populate_tab_from(self, key: str, s: Settings) -> None:
        if key not in self._built_tabs:
            return
        prev_loading = self._loading_settings
        self._loading_settings = True
        try:
            if key == "general":
                self.out_dir_edit.setText(str(s.out_dir or ""))
                raw_theme = str(s.theme or "system").strip().lower()
                norm_theme = _normalize_theme_choice(raw_theme)
                ti = self.theme_combo.findData(norm_theme)
                if ti >= 0:
                    self.theme_combo.setCurrentIndex(ti)
                acc_val = str(getattr(s, "ui_accent", "cobalt") or "cobalt")
                ai = self.accent_combo.findData(acc_val)
                if ai >= 0:
                    self.accent_combo.setCurrentIndex(ai)
                self._sync_visual_swatches(norm_theme, acc_val)
                di = self.density_combo.findData(str(getattr(s, "ui_density", "comfortable") or "comfortable"))
                if di >= 0:
                    self.density_combo.setCurrentIndex(di)
                si = self.scale_combo.findData(int(getattr(s, "ui_scale", 100) or 100))
                if si >= 0:
                    self.scale_combo.setCurrentIndex(si)
                raw_mm = str(getattr(s, "motion_mode", "system") or "system").strip().lower()
                mi = self.motion_combo.findData(raw_mm)
                if mi < 0:
                    mi = self.motion_combo.findData("system")
                if mi >= 0:
                    self.motion_combo.setCurrentIndex(mi)
                if "motion_feel_seg" in self.__dict__:
                    self.motion_feel_seg.set_current(motion_feel_for(raw_mm), emit=False)
                self.min_free_spin.setValue(float(getattr(s, "min_free_gb", 2.0) or 0.0))
                self.sub_hours_spin.setValue(int(getattr(s, "sub_auto_hours", 0) or 0))
                self.archive_days_spin.setValue(int(getattr(s, "archive_days", 30) or 0))
                self.stop_existing_spin.setValue(int(getattr(s, "stop_on_existing", 10) or 10))
                self.default_max_spin.setValue(int(getattr(s, "default_max_items", 0) or 0))
                self.cb_restore.setChecked(bool(s.restore_tasks))
                self.cb_close_tray.setChecked(bool(getattr(s, "minimize_to_tray", False)))
                self.cb_autostart.setChecked(not external_test_active() and bool(getattr(s, "autostart", False)))
                self.cb_check_updates.setChecked(bool(s.check_updates))
                self.cb_def_captions.setChecked(bool(getattr(s, "captions", False)))
                self.cb_def_audios.setChecked(bool(getattr(s, "audios", True)))
                self.cb_def_documents.setChecked(bool(getattr(s, "documents", True)))
            elif key == "network":
                self.proxy_edit.setText(str(s.proxy or ""))
                self.cb_sys_proxy.setChecked(bool(getattr(s, "use_system_proxy", True)))
                self.global_speed_spin.setValue(int(getattr(s, "global_download_kb", 0) or 0))
                self.speed_spin.setValue(int(getattr(s, "speed_limit_kb", 0) or 0))
                self.max_tasks_spin.setValue(int(s.max_tasks or 6))
                self.workers_spin.setValue(int(getattr(s, "file_workers", 4) or 4))
                self.chunks_spin.setValue(int(getattr(s, "chunks_per_file", 4) or 4))
                self.cb_window.setChecked(bool(getattr(s, "window_enabled", False)))
                self.win_start_edit.setText(str(getattr(s, "window_start", "02:00") or "02:00"))
                self.win_end_edit.setText(str(getattr(s, "window_end", "07:00") or "07:00"))
                custom_map = dict(getattr(s, "proxy_custom", {}) or {})
                for p, cb in self._proxy_combos.items():
                    pol = (s.proxy_policy or {}).get(p, "global")
                    idx = cb.findData(pol)
                    if idx >= 0:
                        cb.setCurrentIndex(idx)
                    ce = self._proxy_custom_edits.get(p)
                    if ce is not None:
                        ce.setText(str(custom_map.get(p, "") or ""))
                        ce.setVisible(pol == "custom")
            elif key == "engines":
                qcap = dict(getattr(s, "quality_cap", {}) or {})
                if qcap:
                    qvals = [int(s.max_height_for(p)) for p in PLATFORMS] if hasattr(s, "max_height_for") else [int(v or 0) for v in qcap.values()]
                else:
                    qvals = [0]
                mixed_idx = self.quality_combo.findData(_MIXED_QUALITY_DATA)
                if mixed_idx >= 0:
                    self.quality_combo.removeItem(mixed_idx)
                if len(set(qvals)) > 1:
                    self.quality_combo.insertItem(0, "分平台独立限额（保持现有）", _MIXED_QUALITY_DATA)
                    self.quality_combo.setCurrentIndex(0)
                else:
                    cur_q = qvals[0] if qvals else 0
                    qi = self.quality_combo.findData(cur_q)
                    if qi >= 0:
                        self.quality_combo.setCurrentIndex(qi)

                self.max_mb_spin.setValue(int(getattr(s, "max_file_mb", 0) or 0))
                yi = self.yt_codec_combo.findData(str(getattr(s, "yt_codec", "compat")))
                if yi >= 0:
                    self.yt_codec_combo.setCurrentIndex(yi)
                ypi = self.yt_pace_combo.findData(str(getattr(s, "yt_pace", "safe")))
                if ypi >= 0:
                    self.yt_pace_combo.setCurrentIndex(ypi)
                ig_mode = (getattr(s, "ig_pacing", {}) or {}).get("mode", "on")
                igi = self.ig_pacing_combo.findData(ig_mode)
                if igi >= 0:
                    self.ig_pacing_combo.setCurrentIndex(igi)

                self.cb_bt_enabled.setChecked(bool(getattr(s, "bt_enabled", True)))
                self.bt_dir_edit.setText(str(getattr(s, "bt_dir", "") or ""))
                self.bt_down_spin.setValue(int(getattr(s, "bt_down_kb", 0) or 0))
                self.bt_up_spin.setValue(int(getattr(s, "bt_up_kb", 0) or 0))
                bi = self.bt_enc_combo.findData(str(getattr(s, "bt_encryption", "enabled")))
                if bi >= 0:
                    self.bt_enc_combo.setCurrentIndex(bi)
                self.cb_bt_dht.setChecked(bool(getattr(s, "bt_dht", True)))
                self.cb_bt_pex.setChecked(bool(getattr(s, "bt_pex", True)))
                self.cb_bt_lsd.setChecked(bool(getattr(s, "bt_lsd", True)))
                self.cb_bt_upnp.setChecked(bool(getattr(s, "bt_upnp", False)))
        finally:
            self._loading_settings = prev_loading

    def _populate_widgets_from(self, s: Settings) -> None:
        for key in ("general", "network", "engines"):
            if key in self._built_tabs:
                self._populate_tab_from(key, s)

    def _load_from_settings(self) -> None:
        self._draft = self._clone_settings(self._host.s)
        self._populate_widgets_from(self._draft)
        self._draft_ui_baseline = self._read_ui_values()
        self._committed_ui_baseline = copy.deepcopy(self._draft_ui_baseline)
        self._clear_dirty()

    def _apply_changed_ui_to(
        self,
        target: Settings,
        cur_ui: dict[str, Any],
        base_ui: dict[str, Any],
    ) -> None:
        def _changed(k: str) -> bool:
            return k in cur_ui and cur_ui.get(k) != base_ui.get(k)

        if _changed("out_dir_norm"):
            new_dir = self.out_dir_edit.text().strip()
            if new_dir:
                target.out_dir = new_dir
        if _changed("theme"):
            target.theme = str(cur_ui["theme"] or "system")
        if _changed("ui_accent"):
            target.ui_accent = str(cur_ui["ui_accent"] or "cobalt")
        if _changed("ui_density"):
            target.ui_density = str(cur_ui["ui_density"] or "comfortable")
        if _changed("ui_scale"):
            target.ui_scale = int(cur_ui["ui_scale"] or 100)
        if _changed("motion_mode"):
            target.motion_mode = str(cur_ui["motion_mode"] or "system")
        if _changed("min_free_gb"):
            target.min_free_gb = float(self.min_free_spin.value())
        if _changed("sub_auto_hours"):
            target.sub_auto_hours = int(cur_ui["sub_auto_hours"])
        if _changed("archive_days"):
            target.archive_days = int(cur_ui["archive_days"])
        if _changed("stop_on_existing"):
            target.stop_on_existing = int(cur_ui["stop_on_existing"])
        if _changed("default_max_items"):
            target.default_max_items = int(cur_ui["default_max_items"])
        if _changed("restore_tasks"):
            target.restore_tasks = bool(cur_ui["restore_tasks"])
        if _changed("minimize_to_tray"):
            target.minimize_to_tray = bool(cur_ui["minimize_to_tray"])
        if _changed("autostart"):
            target.autostart = bool(cur_ui["autostart"])
        if _changed("check_updates"):
            target.check_updates = bool(cur_ui["check_updates"])
        if _changed("captions"):
            target.captions = bool(cur_ui["captions"])
        if _changed("audios"):
            target.audios = bool(cur_ui["audios"])
        if _changed("documents"):
            target.documents = bool(cur_ui["documents"])

        if _changed("proxy"):
            target.proxy = str(cur_ui["proxy"] or "")
        if _changed("use_system_proxy"):
            target.use_system_proxy = bool(cur_ui["use_system_proxy"])
        if _changed("global_download_kb"):
            target.global_download_kb = int(cur_ui["global_download_kb"])
        if _changed("speed_limit_kb"):
            target.speed_limit_kb = int(cur_ui["speed_limit_kb"])
        if _changed("max_tasks"):
            target.max_tasks = int(cur_ui["max_tasks"])
        if _changed("file_workers"):
            target.file_workers = int(cur_ui["file_workers"])
        if _changed("chunks_per_file"):
            target.chunks_per_file = int(cur_ui["chunks_per_file"])
        if _changed("window_enabled"):
            target.window_enabled = bool(cur_ui["window_enabled"])
        if _changed("window_start") and str(cur_ui["window_start"] or "").strip():
            target.window_start = str(cur_ui["window_start"]).strip()
        if _changed("window_end") and str(cur_ui["window_end"] or "").strip():
            target.window_end = str(cur_ui["window_end"]).strip()

        cur_pol = dict(cur_ui.get("proxy_policy") or {})
        base_pol = dict(base_ui.get("proxy_policy") or {})
        cur_custom = dict(cur_ui.get("proxy_custom") or {})
        base_custom = dict(base_ui.get("proxy_custom") or {})
        if cur_pol != base_pol or cur_custom != base_custom:
            pol = dict(target.proxy_policy or {})
            custom_map = dict(getattr(target, "proxy_custom", {}) or {})
            for p, val in cur_pol.items():
                if val != base_pol.get(p):
                    pol[p] = str(val or "global")
            for p, val in cur_custom.items():
                if val != base_custom.get(p):
                    custom_map[p] = str(val or "")
            target.proxy_policy = pol
            target.proxy_custom = custom_map

        if _changed("quality_cap_choice"):
            qv = int(cur_ui["quality_cap_choice"])
            if qv != _MIXED_QUALITY_DATA:
                qcap = dict(getattr(target, "quality_cap", {}) or {})
                for k in PLATFORMS:
                    qcap[k] = qv
                target.quality_cap = qcap

        if _changed("max_file_mb"):
            target.max_file_mb = int(cur_ui["max_file_mb"])
        if _changed("yt_codec"):
            target.yt_codec = str(cur_ui["yt_codec"] or "compat")
        if _changed("yt_pace"):
            target.yt_pace = str(cur_ui["yt_pace"] or "safe")
        if _changed("ig_pacing_mode"):
            pacing = dict(getattr(target, "ig_pacing", {}) or {})
            pacing["mode"] = str(cur_ui["ig_pacing_mode"] or "on")
            target.ig_pacing = pacing

        if _changed("bt_enabled"):
            target.bt_enabled = bool(cur_ui["bt_enabled"])
        if _changed("bt_dir_norm"):
            target.bt_dir = self.bt_dir_edit.text().strip()
        if _changed("bt_down_kb"):
            target.bt_down_kb = int(cur_ui["bt_down_kb"])
        if _changed("bt_up_kb"):
            target.bt_up_kb = int(cur_ui["bt_up_kb"])
        if _changed("bt_encryption"):
            target.bt_encryption = str(cur_ui["bt_encryption"] or "enabled")
        if _changed("bt_dht"):
            target.bt_dht = bool(cur_ui["bt_dht"])
        if _changed("bt_pex"):
            target.bt_pex = bool(cur_ui["bt_pex"])
        if _changed("bt_lsd"):
            target.bt_lsd = bool(cur_ui["bt_lsd"])
        if _changed("bt_upnp"):
            target.bt_upnp = bool(cur_ui["bt_upnp"])

    def save_settings(self) -> bool:
        s = self._host.s
        old_dir = str(s.out_dir or "")
        old_autostart = bool(getattr(s, "autostart", False))

        candidate = self._clone_settings(self._draft)
        cur_ui = self._read_ui_values()
        self._apply_changed_ui_to(candidate, cur_ui, self._draft_ui_baseline)

        prev_snap = self._snapshot_settings(s)
        for f in _dc_fields(Settings):
            if hasattr(s, f.name) and hasattr(candidate, f.name):
                setattr(s, f.name, copy.deepcopy(getattr(candidate, f.name)))

        save_err: Exception | None = None
        saved_ok: object = None
        try:
            saved_ok = s.save()
        except Exception as exc:  # noqa: BLE001 - rollback uncommitted draft & runtime preview on any write failure
            save_err = exc
            saved_ok = False

        if save_err is not None or saved_ok is False:
            self._restore_settings_snapshot(s, prev_snap)
            self._apply_committed_appearance(s, suppress_ui_sync=True)
            self._mark_dirty()
            if save_err is not None:
                detail = str(save_err).strip() or "写入设置文件失败"
                self._host.toast_requested.emit(f"设置保存失败：{detail}")
            else:
                self._host.toast_requested.emit("设置保存失败，未写入磁盘，请检查配置目录的写入权限")
            return False

        if "engines" in self._built_tabs and self.quality_combo.currentData() != _MIXED_QUALITY_DATA:
            mixed_idx = self.quality_combo.findData(_MIXED_QUALITY_DATA)
            if mixed_idx >= 0:
                self._loading_settings = True
                try:
                    self.quality_combo.removeItem(mixed_idx)
                finally:
                    self._loading_settings = False

        self._draft = self._clone_settings(s)
        self._draft_ui_baseline = self._read_ui_values()
        self._committed_ui_baseline = copy.deepcopy(self._draft_ui_baseline)

        if s.autostart or s.autostart != old_autostart:
            if not autostart.set_enabled(s.autostart):
                self._host.toast_requested.emit("开机自启注册表项写入失败，开机自启未生效")
        self._apply_committed_appearance(s, suppress_ui_sync=False)
        self._clear_dirty()
        self._host.refresh_queued_specs()

        new_dir = str(s.out_dir or "").strip()
        if new_dir and old_dir and os.path.normcase(os.path.abspath(old_dir)) != os.path.normcase(os.path.abspath(new_dir)):
            lib = self._host.library
            if lib is not None:
                try:
                    plan = relocate.plan_root_move(lib, old_dir, new_dir)
                    if plan.moves and studio_confirm(
                        self,
                        "迁移作品库路径",
                        relocate.describe_root_move(plan),
                        ok_text="迁移",
                        cancel_text="暂不迁移",
                        default_ok=True,
                    ):
                        relocate.apply_root_move(lib, plan)
                except Exception:
                    pass
        self._host.toast_requested.emit("设置已保存")
        self.settings_saved.emit()
        return True

    def scan_cleanup(self) -> None:
        self.scan_btn.setEnabled(False)
        self.clean_summary_lbl.setText("正在扫描可清理文件…")
        out_dir = str(self._host.s.out_dir or "")
        app_root = str(app_dir())
        bt_dirs = list(self._host.s.bt_skip_dirs()) if hasattr(self._host.s, "bt_skip_dirs") else []

        def work(_stop):
            return C.scan(out_dir, app_root, bt_dirs=bt_dirs)

        w = FnWorker(work)
        self._workers.add(w)
        QObject.connect(
            w,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda plan, err, wk=w: self._on_cleanup_scanned(plan, err, wk),
            Qt.QueuedConnection,
        )
        w.start()

    def _on_cleanup_scanned(self, plan, err, worker: FnWorker | None = None) -> None:
        if worker is not None:
            self._workers.discard(worker)
            release(worker)
        if self._shut:
            return
        try:
            self.scan_btn.setEnabled(True)
            if err or plan is None:
                self.clean_summary_lbl.setText(f"扫描失败：{err}")
                return
            self._cleanup_plan = plan
            total = plan.total_bytes
            parts = [f"{c.label}：{fmt_bytes(c.bytes)}" for c in plan.categories if c.bytes > 0]
            self.clean_summary_lbl.setText(
                f"可清理 {fmt_bytes(total)}（" + ("；".join(parts) if parts else "无可清理项") + "）"
            )
            self.clean_btn.setEnabled(total > 0)
        except RuntimeError:
            pass

    def apply_cleanup(self) -> None:
        plan = self._cleanup_plan
        if plan is None:
            return
        keys = [c.key for c in plan.categories if c.bytes > 0]
        self._cleanup_plan = None
        if "clean_btn" in self.__dict__:
            self.clean_btn.setEnabled(False)
        if "clean_summary_lbl" in self.__dict__:
            self.clean_summary_lbl.setText("正在清理可释放文件…")

        def _work(_stop):
            return C.apply(plan, keys)

        w = FnWorker(_work)
        self._workers.add(w)
        QObject.connect(
            w,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, wk=w: self._on_cleanup_applied(wk, res, err),
            Qt.QueuedConnection,
        )
        w.start()

    def _on_cleanup_applied(self, worker: FnWorker, res, err) -> None:
        self._workers.discard(worker)
        release(worker)
        if self._shut:
            return
        try:
            if err or res is None:
                if "clean_summary_lbl" in self.__dict__:
                    self.clean_summary_lbl.setText(f"清理失败：{err}")
                return
            if "clean_summary_lbl" in self.__dict__:
                self.clean_summary_lbl.setText(f"清理完成，已释放 {fmt_bytes(getattr(res, 'freed_bytes', 0))}")
            self._host.toast_requested.emit("清理完成")
        except RuntimeError:
            pass

    def clear_search_history(self) -> int:
        win = self.window()
        clear_fn = getattr(win, "clear_all_search_histories", None) if win is not None else None
        if callable(clear_fn):
            cleared = int(clear_fn() or 0)
        else:
            cleared = int(clear_all_workspace_search_history() or 0)
        if "clean_summary_lbl" in self.__dict__:
            self.clean_summary_lbl.setText(
                f"已清空 {cleared} 条搜索历史记录。" if cleared else "当前没有可清空的搜索历史。"
            )
        return cleared

    def _protected_user_dirs(self) -> tuple[Path, ...]:
        dirs: list[Path] = []
        s = getattr(self._host, "s", None)
        for attr in ("out_dir", "bt_dir"):
            raw = str(getattr(s, attr, "") or "").strip() if s is not None else ""
            if raw:
                dirs.append(Path(raw))
        return tuple(dirs)

    def _apply_temp_cache_stats(self, stats: dict[str, Any]) -> dict[str, Any]:
        self._last_temp_cache_stats = stats
        total_mb = float(stats["total_mb"])
        poster_mb = stats["poster_bytes"] / (1024 * 1024)
        epg_mb = stats["epg_bytes"] / (1024 * 1024)
        stream_mb = stats["stream_temp_bytes"] / (1024 * 1024)
        if "temp_cache_size_lbl" in self.__dict__:
            self.temp_cache_size_lbl.setText(f"{total_mb:.2f} MB")
        if "temp_cache_detail_lbl" in self.__dict__:
            self.temp_cache_detail_lbl.setText(
                f"缩略图与海报 {poster_mb:.2f} MB · EPG {epg_mb:.2f} MB · 流媒体与临时 {stream_mb:.2f} MB"
            )
        if "temp_cache_badge" in self.__dict__:
            if total_mb >= 50.0:
                self.temp_cache_badge.set_badge("建议清理", "warn")
            elif stats["total_bytes"] > 0:
                self.temp_cache_badge.set_badge("可清理", "accent")
            else:
                self.temp_cache_badge.set_badge("已精简", "ok")
        return stats

    def refresh_temp_cache_overview(self) -> dict[str, Any]:
        stats = scan_disposable_cache_footprint(exclude_dirs=self._protected_user_dirs())
        return self._apply_temp_cache_stats(stats)

    def _scan_storage_footprint(self) -> None:
        self.slimmer_scan_btn.setEnabled(False)
        self.slimmer_summary_lbl.setText("正在扫描运行目录与缓存…")
        self.refresh_temp_cache_overview()

        def _work(_stop):
            from ...core.app_slimmer import scan_storage_footprint

            return scan_storage_footprint()

        w = FnWorker(_work)
        self._workers.add(w)
        QObject.connect(
            w,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda rep, err, wk=w: self._on_slimmer_scan_done(wk, rep, err),
            Qt.QueuedConnection,
        )
        w.start()

    def _on_slimmer_scan_done(self, worker: FnWorker, report, err) -> None:
        self._workers.discard(worker)
        release(worker)
        if self._shut:
            return
        try:
            self.slimmer_scan_btn.setEnabled(True)
            if err or report is None:
                self.slimmer_summary_lbl.setText(f"扫描占用失败：{err}")
                return
            self._last_storage_report = report
            stats = self.refresh_temp_cache_overview()
            saved = report.install_saved_bytes
            self.slimmer_summary_lbl.setText(
                f"运行目录：逻辑 {fmt_bytes(report.install_logical_bytes)} / 实占磁盘 {fmt_bytes(report.install_disk_bytes)}"
                f"（已压缩节省 {fmt_bytes(saved)}）｜"
                f"临时缓存 {stats['total_mb']:.2f} MB"
                f"｜WebEngine 缓存 {fmt_bytes(report.webengine_cache_bytes)}"
            )
        except RuntimeError:
            pass

    def _purge_ephemeral_caches(self) -> None:
        self.slimmer_purge_btn.setEnabled(False)
        self.slimmer_summary_lbl.setText("正在清理缩略图、海报、EPG 与流媒体临时缓存…")
        excluded = self._protected_user_dirs()
        cur_app = app_dir()
        cur_cache = cache_dir()

        def _work(_stop):
            return purge_disposable_caches(cur_app, cur_cache, exclude_dirs=excluded)

        w = FnWorker(_work)
        self._workers.add(w)
        QObject.connect(
            w,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, wk=w: self._on_slimmer_purge_done(wk, res, err),
            Qt.QueuedConnection,
        )
        w.start()

    def _on_slimmer_purge_done(self, worker: FnWorker, res, err) -> None:
        self._workers.discard(worker)
        release(worker)
        if self._shut:
            return
        try:
            self.slimmer_purge_btn.setEnabled(True)
            if err or not isinstance(res, dict):
                self.slimmer_summary_lbl.setText(f"清理临时缓存失败：{err}")
                return
            freed = int(res.get("freed_bytes") or 0)
            freed_mb = float(res.get("freed_mb") or 0.0)
            removed = int(res.get("removed_files") or 0)
            self.refresh_temp_cache_overview()
            if removed > 0:
                self.slimmer_summary_lbl.setText(
                    f"已清理 {removed} 个临时缓存文件，释放 {freed_mb:.2f} MB（{fmt_bytes(freed)}）空间。"
                )
                self._host.toast_requested.emit(f"已释放 {freed_mb:.2f} MB 临时缓存")
            else:
                self.slimmer_summary_lbl.setText("当前没有可清理的临时缓存，数据库、设置与下载文件未受影响。")
                self._host.toast_requested.emit("当前无临时缓存需要清理")
        except RuntimeError:
            pass

    def _compress_install_lzx(self) -> None:
        self.slimmer_lzx_btn.setEnabled(False)
        self.slimmer_summary_lbl.setText("正在用 NTFS LZX 无损压缩运行目录…")

        def _work(_stop):
            from ...core.app_slimmer import _resolve_install_dir, compress_install_dir_lzx

            target = (
                Path(self._last_storage_report.install_dir)
                if self._last_storage_report is not None and self._last_storage_report.install_dir
                else _resolve_install_dir()
            )
            return compress_install_dir_lzx(target)

        w = FnWorker(_work)
        self._workers.add(w)
        QObject.connect(
            w,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, wk=w: self._on_slimmer_lzx_done(wk, res, err),
            Qt.QueuedConnection,
        )
        w.start()

    def _on_slimmer_lzx_done(self, worker: FnWorker, res, err) -> None:
        self._workers.discard(worker)
        release(worker)
        if self._shut:
            return
        try:
            self.slimmer_lzx_btn.setEnabled(True)
            if err or not isinstance(res, dict):
                self.slimmer_summary_lbl.setText(f"LZX 压缩失败：{err}")
                return
            if not res.get("ok"):
                self.slimmer_summary_lbl.setText(f"LZX 压缩未完成：{res.get('note') or '未知错误'}")
                return
            before_mb = float(res.get("before_disk_mb") or 0.0)
            after_mb = float(res.get("after_disk_mb") or 0.0)
            saved_mb = float(res.get("saved_mb") or 0.0)
            self.slimmer_summary_lbl.setText(
                f"LZX 无损压缩完成：{before_mb:.1f} MB → {after_mb:.1f} MB，本次节省 {saved_mb:.1f} MB"
            )
            self._host.toast_requested.emit(f"LZX 无损压缩完成，节省 {saved_mb:.1f} MB")
        except RuntimeError:
            pass

    @staticmethod
    def _collect_toolchain_checks(bridge_port: int = 0) -> tuple[str, tuple[tuple[str, str, str], ...]]:
        vers = updater.recorded_versions()
        v_parts = [f"{k}: {v[0]} ({v[1]})" for k, v in vers.items()] if isinstance(vers, dict) else []
        bt_on = bt_enabled()
        bt_cap = bt_policy.bt_capability_status()
        if not bt_on and bt_cap.get("settings_enabled"):
            bt_cap = {**bt_cap, "settings_enabled": False, "built_in_bt_download": False, "state": "disabled"}
        bt_txt = bt_policy.bt_status_summary(bt_cap)
        kernel_txt = " · ".join(v_parts + [bt_txt])

        has_webengine = importlib.util.find_spec("PySide6.QtWebEngineWidgets") is not None
        has_ffmpeg = bool(shutil.which("ffmpeg") or D._ffmpeg_present())
        has_aria2 = bool(shutil.which("aria2c"))
        has_yt = bool(isinstance(vers, dict) and vers.get("yt_dlp", ("?",))[0] not in ("", "?"))
        has_gd = bool(isinstance(vers, dict) and vers.get("gallery_dl", ("?",))[0] not in ("", "?"))
        has_bridge = int(bridge_port or 0) > 0
        if not bt_on:
            bt_role, bt_st = "muted", "未启用"
        else:
            bt_state = str(bt_cap.get("state") or "")
            if bt_state == "ready":
                bt_role, bt_st = "ok", "已就绪"
            elif bt_state == "load_failed":
                bt_role, bt_st = "err", "加载失败"
            elif bt_state == "missing":
                bt_role, bt_st = "muted", "不含组件"
            else:
                bt_role, bt_st = "muted", "未启用"
        checks = (
            ("yt-dlp", "ok" if has_yt else "warn", "就绪" if has_yt else "未检出"),
            ("gallery-dl", "ok" if has_gd else "warn", "就绪" if has_gd else "未检出"),
            ("ffmpeg", "ok" if has_ffmpeg else "warn", "就绪" if has_ffmpeg else "缺失(影响混流)"),
            ("aria2c", "ok" if has_aria2 else "muted", "就绪" if has_aria2 else "可选"),
            ("BT 内核", bt_role, bt_st),
            ("WebEngine", "ok" if has_webengine else "warn", "可用" if has_webengine else "精简版"),
            ("浏览器伴侣", "ok" if has_bridge else "muted", f":{bridge_port}" if has_bridge else "未启动"),
        )
        return kernel_txt, checks

    def _apply_toolchain_checks(self, checks: tuple[tuple[str, str, str], ...]) -> None:
        if "_toolchain_flow" not in self.__dict__:
            return
        while self._toolchain_flow.count():
            it = self._toolchain_flow.takeAt(0)
            tw = it.widget()
            if tw is not None:
                tw.hide()
                tw.setParent(None)
                tw.deleteLater()
        parent_w = self._toolchain_flow.parentWidget()
        for name, role, st_txt in checks:
            badge = StatusBadge(f"{name} · {st_txt}", role, parent_w)
            self._toolchain_flow.addWidget(badge)
            badge.show()

    def _refresh_toolchain_pills(self) -> None:
        self._ensure_tab_built("health")
        _kernel_txt, checks = self._collect_toolchain_checks(int(getattr(self, "_bridge_port", 0) or 0))
        self._apply_toolchain_checks(checks)

    _SOURCE_POOL_DOMAINS: tuple[tuple[str, str, int, int], ...] = (
        ("cinema", "影院", 30, 32),
        ("live", "直播", 20, 20),
        ("music", "音乐", 12, 12),
        ("ebook", "电子书", 59, 59),
        ("netdisk", "网盘", 7, 11),
        ("portal", "扩展媒体源", 34, 44),
    )

    _ROUTER_DOMAIN_ALIASES: dict[str, tuple[str, ...]] = {
        "cinema": ("cinema", "vod", "影院"),
        "live": ("live", "iptv", "直播"),
        "music": ("music", "audio", "音乐"),
        "ebook": ("ebook", "book", "books", "电子书"),
        "netdisk": ("netdisk", "pan", "cloud", "网盘"),
        "portal": ("portal", "extension", "ext_media", "vhub", "media_ext", "extra", "扩展媒体源"),
    }

    @staticmethod
    def _load_source_health_router() -> Any | None:
        try:
            return importlib.import_module("cozone.core.source_health_router")
        except Exception:
            return None

    @classmethod
    def _extract_router_domain_map(cls, router_mod: Any, base: Path) -> dict[str, dict[str, Any]]:
        if router_mod is None:
            return {}
        raw_payload: Any = None
        for fn_name in (
            "collect_source_pool_health",
            "get_all_domain_health",
            "get_pool_health_snapshot",
            "pool_health_snapshot",
            "domain_summaries",
            "snapshot",
            "summary",
            "get_summary",
        ):
            fn = getattr(router_mod, fn_name, None)
            if callable(fn):
                try:
                    raw_payload = fn(base_dir=base)
                except TypeError:
                    try:
                        raw_payload = fn(base)
                    except TypeError:
                        try:
                            raw_payload = fn()
                        except Exception:
                            raw_payload = None
                    except Exception:
                        raw_payload = None
                except Exception:
                    raw_payload = None
                if raw_payload is not None:
                    break

        router_inst: Any = None
        if raw_payload is None:
            for getter_name in ("shared_source_health_router", "get_router", "default_router", "router"):
                cand = getattr(router_mod, getter_name, None)
                if callable(cand):
                    try:
                        router_inst = cand()
                    except Exception:
                        router_inst = None
                elif cand is not None:
                    router_inst = cand
                if router_inst is not None:
                    break
            if router_inst is None:
                cls_cand = getattr(router_mod, "SourceHealthRouter", None)
                if callable(cls_cand):
                    try:
                        router_inst = cls_cand(base_dir=base)
                    except TypeError:
                        try:
                            router_inst = cls_cand()
                        except Exception:
                            router_inst = None
                    except Exception:
                        router_inst = None

            if router_inst is not None:
                for m_name in ("snapshot", "summary", "domain_summaries", "all_domains", "collect"):
                    m = getattr(router_inst, m_name, None)
                    if callable(m):
                        try:
                            raw_payload = m()
                            break
                        except Exception:
                            continue
                if raw_payload is None and callable(getattr(router_inst, "get_domain_health", None)):
                    per_dom: dict[str, Any] = {}
                    for d_key, _lbl, _eb, _tb in cls._SOURCE_POOL_DOMAINS:
                        try:
                            per_dom[d_key] = router_inst.get_domain_health(d_key)
                        except Exception:
                            continue
                    if per_dom:
                        raw_payload = per_dom

        if isinstance(raw_payload, dict) and isinstance(raw_payload.get("domains"), (dict, list)):
            raw_payload = raw_payload["domains"]

        records_by_raw_key: dict[str, dict[str, Any]] = {}
        if isinstance(raw_payload, dict):
            for k, v in raw_payload.items():
                if isinstance(v, dict):
                    records_by_raw_key[str(k).strip().lower()] = v
                elif hasattr(v, "__dict__"):
                    records_by_raw_key[str(k).strip().lower()] = dict(vars(v))
        elif isinstance(raw_payload, (list, tuple)):
            for item in raw_payload:
                d = dict(item) if isinstance(item, dict) else (dict(vars(item)) if hasattr(item, "__dict__") else None)
                if isinstance(d, dict):
                    dk = str(d.get("domain") or d.get("key") or d.get("id") or "").strip().lower()
                    if dk:
                        records_by_raw_key[dk] = d

        if not records_by_raw_key:
            return {}

        matched: dict[str, dict[str, Any]] = {}
        used_raw_keys: set[str] = set()
        for canon_key, aliases in cls._ROUTER_DOMAIN_ALIASES.items():
            for al in aliases:
                al_low = al.lower()
                if al_low in records_by_raw_key:
                    matched[canon_key] = records_by_raw_key[al_low]
                    used_raw_keys.add(al_low)
                    break
        if "portal" not in matched:
            for rk, rv in records_by_raw_key.items():
                if rk not in used_raw_keys:
                    matched["portal"] = rv
                    break
        return matched

    @classmethod
    def _collect_local_domain_fallback(cls, domain_key: str, base: Path, def_enabled: int, def_total: int) -> dict[str, Any]:
        enabled = def_enabled
        total = def_total
        avg_ms = 0
        cooldown = 0
        now_ts = time.time()

        try:
            if domain_key == "cinema":
                from ...core import cinema_providers, cinema_sources

                srcs = cinema_sources.CinemaSourceStore(base).load()
                if srcs:
                    total = len(srcs)
                    enabled = sum(1 for s in srcs if s.enabled)
                lats = list(cinema_sources.load_cached_source_latencies(base).values())
                pos_lats = [int(v) for v in lats if isinstance(v, (int, float)) and v > 0]
                if pos_lats:
                    avg_ms = int(round(sum(pos_lats) / len(pos_lats)))
                for s in srcs:
                    if not s.enabled:
                        continue
                    h = cinema_providers.get_source_health(s.id)
                    if isinstance(h, dict) and float(h.get("fail_cnt") or 0.0) >= 3.0 and float(h.get("cool_until") or 0.0) > now_ts:
                        cooldown += 1
            elif domain_key == "live":
                from ...core import live_catalog, live_sources_store

                builtin_n = len(getattr(live_catalog, "GLOBAL_PUBLIC_SOURCES", ()) or ())
                custom_n = len(live_sources_store.LiveCustomSourceStore().list_sources())
                total = max(1, builtin_n + custom_n)
                enabled = total
            elif domain_key == "music":
                from ...core import free_music_hub

                srcs = free_music_hub.SourceRegistry("music").sources()
                if srcs:
                    total = len(srcs)
                    enabled = sum(1 for s in srcs if bool(s.get("enabled", True)) and not bool(s.get("deleted", False)))
            elif domain_key == "ebook":
                from ...core import ebook_hub

                hub = ebook_hub.EbookHubService(app_dir=base)
                srcs = hub.list_sources()
                if srcs:
                    total = len(srcs)
                    enabled = sum(1 for s in srcs if bool(s.get("enabled", True)))
                    ms_vals = [int(s["latency_ms"]) for s in srcs if isinstance(s.get("latency_ms"), (int, float)) and s["latency_ms"] > 0]
                    if ms_vals:
                        avg_ms = int(round(sum(ms_vals) / len(ms_vals)))
            elif domain_key == "netdisk":
                from ...core import netdisk_search_store, netdisk_source_health

                srcs = netdisk_search_store.NetdiskSourceStore(base).load()
                if srcs:
                    total = len(srcs)
                    enabled = sum(1 for s in srcs if s.enabled)
                nd_h = netdisk_source_health.NetdiskSourceHealth(base)
                cooldown = sum(1 for s in srcs if s.enabled and nd_h.is_cooled_down(s.id, now=now_ts))
                with nd_h._lock:
                    nd_ms = [
                        int(round(float(v.get("avg_ms") or 0.0)))
                        for v in nd_h._data.values()
                        if isinstance(v, dict) and float(v.get("avg_ms") or 0.0) > 0
                    ]
                if nd_ms:
                    avg_ms = int(round(sum(nd_ms) / len(nd_ms)))
            elif domain_key == "portal":
                from ...core import vhub_registry

                all_s = vhub_registry.all_manageable_sources()
                act_s = vhub_registry.active_sources()
                if all_s:
                    total = len(all_s)
                    enabled = len(act_s)
                ht = vhub_registry.health_tracker()
                cd_cnt = 0
                vh_ms: list[int] = []
                for s in act_s:
                    lat_val = ht.latency_ms(s.key)
                    if isinstance(lat_val, (int, float)) and lat_val > 0:
                        vh_ms.append(int(round(lat_val)))
                    adp = vhub_registry.get_adapter(s.key)
                    mirrors = tuple(getattr(adp, "mirrors", ()) or ()) or (str(getattr(s, "entry_url", "") or ""),)
                    if any(m and ht.is_in_cooldown(s.key, m) for m in mirrors):
                        cd_cnt += 1
                cooldown = cd_cnt
                if vh_ms:
                    avg_ms = int(round(sum(vh_ms) / len(vh_ms)))
        except Exception:
            pass

        return {
            "key": domain_key,
            "enabled": max(0, int(enabled)),
            "total": max(max(0, int(enabled)), int(total)),
            "avg_ms": max(0, int(avg_ms)),
            "cooldown": max(0, int(cooldown)),
        }

    def collect_source_pool_health(self) -> dict[str, Any]:
        base = app_dir()
        router_mod = self._load_source_health_router()
        router_map = self._extract_router_domain_map(router_mod, base)

        domains_out: list[dict[str, Any]] = []
        for domain_key, display_label, def_en, def_tot in self._SOURCE_POOL_DOMAINS:
            fb = self._collect_local_domain_fallback(domain_key, base, def_en, def_tot)
            r_item = router_map.get(domain_key)
            if isinstance(r_item, dict):
                en_val = r_item.get("enabled", r_item.get("enabled_count", r_item.get("active_count", fb["enabled"])))
                tot_val = r_item.get("total", r_item.get("total_count", max(int(en_val or 0), fb["total"])))
                ms_val = r_item.get("avg_latency_ms", r_item.get("latency_ms", r_item.get("avg_ms", fb["avg_ms"])))
                cd_val = r_item.get(
                    "cooldown",
                    r_item.get(
                        "cooldown_count",
                        r_item.get("open_breakers", r_item.get("circuit_open_count", fb["cooldown"])),
                    ),
                )
                try:
                    enabled = max(0, int(en_val))
                except (TypeError, ValueError):
                    enabled = fb["enabled"]
                try:
                    total = max(enabled, int(tot_val))
                except (TypeError, ValueError):
                    total = max(enabled, fb["total"])
                try:
                    avg_ms = max(0, int(round(float(ms_val or 0))))
                except (TypeError, ValueError):
                    avg_ms = fb["avg_ms"]
                try:
                    cooldown = max(0, int(cd_val or 0))
                except (TypeError, ValueError):
                    cooldown = fb["cooldown"]
                from_router = True
            else:
                enabled = fb["enabled"]
                total = fb["total"]
                avg_ms = fb["avg_ms"]
                cooldown = fb["cooldown"]
                from_router = False

            domains_out.append(
                {
                    "key": domain_key,
                    "label": display_label,
                    "enabled": enabled,
                    "total": total,
                    "avg_ms": avg_ms,
                    "cooldown": cooldown,
                    "from_router": from_router,
                }
            )

        return {
            "router_active": bool(router_mod is not None and router_map),
            "router_module_loaded": router_mod is not None,
            "domains": domains_out,
            "total_enabled": sum(d["enabled"] for d in domains_out),
            "total_sources": sum(d["total"] for d in domains_out),
            "total_cooldown": sum(d["cooldown"] for d in domains_out),
        }

    def _apply_source_pool_health(self, snap: dict[str, Any]) -> dict[str, Any]:
        self._last_source_pool_health = snap
        if "source_pool_grid" in self.__dict__:
            while self.source_pool_grid.count():
                it = self.source_pool_grid.takeAt(0)
                cw = it.widget()
                if cw is not None:
                    cw.hide()
                    cw.setParent(None)
                    cw.deleteLater()

            for idx, dom in enumerate(snap["domains"]):
                cell = _HealthCell(self.source_pool_card)
                cell.setObjectName(f"sourcePoolCell_{dom['key']}")
                cell.setMinimumHeight(56)
                cl = QVBoxLayout(cell)
                cl.setContentsMargins(10, 7, 10, 7)
                cl.setSpacing(3)

                top_row = QHBoxLayout()
                top_row.setContentsMargins(0, 0, 0, 0)
                top_row.setSpacing(6)
                name_lbl = QLabel(dom["label"], cell)
                nf = QFont(name_lbl.font())
                nf.setWeight(QFont.Weight.DemiBold)
                name_lbl.setFont(nf)
                name_lbl.setMinimumHeight(20)
                top_row.addWidget(name_lbl, 1)

                cd_n = int(dom["cooldown"])
                en_n = int(dom["enabled"])
                ms_n = int(dom["avg_ms"])
                if cd_n > 0:
                    badge = StatusBadge(f"冷却 {cd_n}", "warn", cell)
                elif en_n <= 0:
                    badge = StatusBadge("未启用", "muted", cell)
                elif ms_n > 0:
                    badge = StatusBadge("正常", "ok", cell)
                else:
                    badge = StatusBadge("就绪", "ok", cell)
                top_row.addWidget(badge)
                cl.addLayout(top_row)

                lat_txt = f"延迟 {ms_n} ms" if ms_n > 0 else "待测速"
                cool_txt = f" · 冷却 {cd_n} 源" if cd_n > 0 else " · 0 冷却"
                meta_lbl = QLabel(f"启用 {en_n}/{dom['total']} 源 · {lat_txt}{cool_txt}", cell)
                meta_lbl.setProperty("role", "muted")
                meta_lbl.setMinimumHeight(18)
                cl.addWidget(meta_lbl)

                self.source_pool_grid.addWidget(cell, idx // 3, idx % 3)
                cell.show()

        if "source_pool_summary_lbl" in self.__dict__:
            mode_txt = "实时健康路由" if snap["router_active"] else "内置基数巡检"
            cd_total = int(snap["total_cooldown"])
            cool_summary = f"熔断冷却 {cd_total} 源" if cd_total > 0 else "当前无熔断冷却节点"
            self.source_pool_summary_lbl.setText(
                f"六大资源域已启用 {snap['total_enabled']}/{snap['total_sources']} 源 ｜ {mode_txt} ｜ {cool_summary}"
            )
        return snap

    def refresh_source_pool_health(self) -> dict[str, Any]:
        snap = self.collect_source_pool_health()
        return self._apply_source_pool_health(snap)

    def reset_source_circuit_breakers(self) -> dict[str, Any]:
        """Idempotently clear all runtime circuit-breaker cooldowns across all 6 resource domains."""
        base = app_dir()
        now_ts = time.time()
        recovered = 0
        router_used = False

        router_mod = self._load_source_health_router()
        if router_mod is not None:
            for fn_name in (
                "reset_all_breakers",
                "reset_circuit_breakers",
                "reset_all",
                "clear_cooldowns",
                "reset",
            ):
                fn = getattr(router_mod, fn_name, None)
                if callable(fn):
                    try:
                        res = fn(base_dir=base)
                    except TypeError:
                        try:
                            res = fn()
                        except Exception:
                            res = None
                    except Exception:
                        res = None
                    router_used = True
                    if isinstance(res, int) and not isinstance(res, bool):
                        recovered += max(0, res)
                    elif isinstance(res, dict):
                        recovered += max(0, int(res.get("recovered", res.get("reset_count", 0)) or 0))
                    break
            if not router_used:
                for getter_name in ("shared_source_health_router", "get_router", "default_router", "router"):
                    cand = getattr(router_mod, getter_name, None)
                    inst = cand() if callable(cand) else cand
                    if inst is None:
                        continue
                    for m_name in ("reset_all", "reset_breakers", "clear_cooldowns", "reset"):
                        m = getattr(inst, m_name, None)
                        if callable(m):
                            try:
                                res = m()
                                router_used = True
                                if isinstance(res, int) and not isinstance(res, bool):
                                    recovered += max(0, res)
                                elif isinstance(res, dict):
                                    recovered += max(0, int(res.get("recovered", res.get("reset_count", 0)) or 0))
                            except Exception:
                                pass
                            break
                    if router_used:
                        break

        # 1. Cinema health cache & runtime streaks
        try:
            from ...core import cinema_providers

            cinema_providers.reset_source_health()
        except Exception:
            pass

        # 2. Netdisk 30-min circuit breaker cooldowns
        try:
            from ...core import netdisk_source_health

            nd_h = netdisk_source_health.NetdiskSourceHealth(base)
            nd_changed = False
            with nd_h._lock:
                for sid, cur in list(nd_h._data.items()):
                    if not isinstance(cur, dict):
                        continue
                    was_cool = float(cur.get("cool_until") or 0.0) > now_ts
                    had_streak = int(cur.get("streak") or 0) > 0
                    if was_cool or had_streak:
                        if was_cool:
                            recovered += 1
                        updated = dict(cur)
                        updated["cool_until"] = 0.0
                        updated["streak"] = 0
                        updated["last_error"] = ""
                        nd_h._data[sid] = updated
                        nd_changed = True
                if nd_changed:
                    nd_h.save()
        except Exception:
            pass

        # 3. BT / Resource 24h circuit breaker cooldowns
        try:
            from ...core import bt_source_health

            bt_cb = bt_source_health.SourceCircuitBreaker(base)
            bt_changed = False
            for sid, cur in list(bt_cb._data.items()):
                if not isinstance(cur, dict):
                    continue
                was_cool = float(cur.get("cool_until") or 0.0) > now_ts
                had_fails = int(cur.get("fails") or 0) > 0
                if was_cool or had_fails:
                    if was_cool:
                        recovered += 1
                    updated = dict(cur)
                    updated["cool_until"] = 0.0
                    updated["fails"] = 0
                    updated["last_error"] = ""
                    bt_cb._data[sid] = updated
                    bt_changed = True
            if bt_changed:
                bt_cb.save()
        except Exception:
            pass

        # 4. Extension media source cooldown tracker
        try:
            from ...core import vhub_registry

            ht = vhub_registry.health_tracker()
            for s in vhub_registry.all_manageable_sources():
                adp = vhub_registry.get_adapter(s.key)
                mirrors = tuple(getattr(adp, "mirrors", ()) or ()) or (str(getattr(s, "entry_url", "") or ""),)
                if any(m and ht.is_in_cooldown(s.key, m) for m in mirrors):
                    recovered += 1
            ht.reset()
        except Exception:
            pass

        self.refresh_source_pool_health()
        self.refresh_subsystem_health()
        msg = (
            f"已重置熔断缓存，恢复 {recovered} 个冷却节点"
            if recovered > 0
            else "熔断缓存已重置，当前无冷却节点"
        )
        if hasattr(self._host, "toast_requested"):
            self._host.toast_requested.emit(msg)
        return {"ok": True, "recovered": recovered, "router_used": router_used}

    _SUBSYSTEM_DB_LABELS: dict[str, str] = {
        "library.db": "作品库",
        "cinema_state.db": "影院",
        "music_library.db": "旧版音乐库",
        "comic_state.db": "漫画",
        "resource_results.sqlite3": "磁力源",
        "bulk_queue.sqlite3": "批量队列",
        "ebook_library.db": "电子书",
    }

    def _apply_subsystem_health(self, report: dict) -> dict:
        self._last_subsystem_health = report
        if "_subsystem_flow" in self.__dict__:
            while self._subsystem_flow.count():
                it = self._subsystem_flow.takeAt(0)
                tw = it.widget()
                if tw is not None:
                    tw.hide()
                    tw.setParent(None)
                    tw.deleteLater()
            parent_w = self._subsystem_flow.parentWidget()
            dbs = report.get("databases") or {}
            for _sub, fname in D.SUBSYSTEM_DBS:
                entry = dbs.get(fname) or {}
                label = self._SUBSYSTEM_DB_LABELS.get(fname, fname)
                if not entry.get("exists"):
                    role, st_txt = ("muted", "旧版可选") if entry.get("legacy_optional") else ("muted", "未创建")
                elif entry.get("quick_check") == "ok":
                    wal_b = int(entry.get("wal_bytes") or 0)
                    role = "ok"
                    st_txt = f"正常 · WAL {fmt_bytes(wal_b)}" if wal_b > 0 else "正常"
                elif entry.get("quick_check") == "busy":
                    role, st_txt = "warn", "占用中"
                else:
                    role, st_txt = "err", "异常"
                badge = StatusBadge(f"{label} · {st_txt}", role, parent_w)
                self._subsystem_flow.addWidget(badge)
                badge.show()
        if "subsystem_health_lbl" in self.__dict__:
            existing = int(report.get("existing_count") or 0)
            healthy = int(report.get("healthy_count") or 0)
            unhealthy = int(report.get("unhealthy_count") or 0)
            total_db = int(report.get("total_db_bytes") or 0)
            total_wal = int(report.get("total_wal_bytes") or 0)
            quar = int(report.get("quarantined_count") or 0)
            bt_open = int(report.get("bt_breaker_open_count") or 0)
            rec_txt = " · 设置曾自动恢复" if report.get("settings_recovered") else ""
            extras = [f"数据库 {healthy}/{existing} 正常（共 {fmt_bytes(total_db)} · WAL {fmt_bytes(total_wal)}）"]
            if unhealthy > 0:
                extras.append(f"异常 {unhealthy} 项")
            if quar > 0:
                extras.append(f"隔离文件 {quar} 个")
            if bt_open > 0:
                extras.append(f"BT 熔断冷却 {bt_open} 源")
            self.subsystem_health_lbl.setText(" ｜ ".join(extras) + rec_txt)
        return report

    def refresh_subsystem_health(self) -> dict:
        report = D.collect_subsystem_health(app_dir())
        return self._apply_subsystem_health(report)

    def run_wal_checkpoint(self) -> None:
        if "wal_checkpoint_btn" not in self.__dict__ or not self.wal_checkpoint_btn.isEnabled():
            return
        self.wal_checkpoint_btn.setEnabled(False)
        self.wal_checkpoint_btn.setText("正在整理 WAL…")
        root = app_dir()

        def _work(_stop):
            return D.checkpoint_subsystem_databases(root)

        w = FnWorker(_work)
        self._workers.add(w)
        QObject.connect(
            w,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, wk=w: self._on_wal_checkpoint_done(wk, res, err),
            Qt.QueuedConnection,
        )
        w.start()

    def _on_wal_checkpoint_done(self, worker: FnWorker, res, err) -> None:
        self._workers.discard(worker)
        release(worker)
        if self._shut:
            return
        try:
            self.wal_checkpoint_btn.setEnabled(True)
            self.wal_checkpoint_btn.setText("执行数据库 WAL 整理")
            if err or not isinstance(res, dict):
                self._host.toast_requested.emit(f"数据库 WAL 整理失败：{err}")
                return
            self.refresh_subsystem_health()
            cnt = int(res.get("checkpointed") or 0)
            reclaimed = int(res.get("reclaimed_wal_bytes") or 0)
            self._host.toast_requested.emit(
                f"已整理 {cnt} 个子系统数据库 WAL（收缩 {fmt_bytes(reclaimed)}）"
            )
        except RuntimeError:
            pass

    def _start_async_health_refresh(self) -> None:
        prev = self._health_worker
        if prev is not None:
            self._health_worker = None
            self._workers.discard(prev)
            prev.cancel()
            disconnect_all(prev.done)
            release(prev)
        self._health_refresh_gen += 1
        gen = self._health_refresh_gen
        root = app_dir()
        cache_root = cache_dir()
        excluded = self._protected_user_dirs()
        bridge_port = int(getattr(self, "_bridge_port", 0) or 0)

        def _work(stop):
            if stop():
                return None
            kernel_txt, toolchain_checks = self._collect_toolchain_checks(bridge_port)
            if stop():
                return None
            temp_stats = scan_disposable_cache_footprint(root, cache_root, exclude_dirs=excluded)
            if stop():
                return None
            sub_report = D.collect_subsystem_health(root)
            if stop():
                return None
            pool_snap = self.collect_source_pool_health()
            if stop():
                return None
            rollback_avail = False
            try:
                from ...core.config_backup import latest_pre_restore_backup

                rollback_avail = latest_pre_restore_backup(root) is not None
            except Exception:
                rollback_avail = False
            return {
                "kernel_txt": kernel_txt,
                "toolchain_checks": toolchain_checks,
                "temp_stats": temp_stats,
                "sub_report": sub_report,
                "pool_snap": pool_snap,
                "rollback_avail": rollback_avail,
            }

        w = FnWorker(_work)
        self._health_worker = w
        self._workers.add(w)
        QObject.connect(
            w,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda payload, err, g=gen, wk=w: self._on_health_refresh_done(g, wk, payload, err),
            Qt.QueuedConnection,
        )
        w.start()

    def _on_health_refresh_done(self, gen: int, worker: FnWorker, payload, err) -> None:
        if worker is self._health_worker:
            self._health_worker = None
        self._workers.discard(worker)
        release(worker)
        if self._shut or gen != self._health_refresh_gen or err or not isinstance(payload, dict):
            return
        try:
            if "kernel_lbl" in self.__dict__:
                self.kernel_lbl.setText(str(payload.get("kernel_txt") or ""))
            checks = payload.get("toolchain_checks")
            if checks is not None:
                self._apply_toolchain_checks(checks)
            temp_stats = payload.get("temp_stats")
            if isinstance(temp_stats, dict):
                self._apply_temp_cache_stats(temp_stats)
            sub_report = payload.get("sub_report")
            if isinstance(sub_report, dict):
                self._apply_subsystem_health(sub_report)
            pool_snap = payload.get("pool_snap")
            if isinstance(pool_snap, dict):
                self._apply_source_pool_health(pool_snap)
            self._apply_rollback_available(bool(payload.get("rollback_avail", False)))
        except RuntimeError:
            pass

    def refresh_health_and_updates(self, *, force: bool = False) -> bool:
        if self._shut:
            return False
        if not force and self._current_tab != "health":
            self._health_dirty = True
            return False
        now = time.monotonic()
        if (
            not force
            and not self._health_dirty
            and self._last_health_refresh_at > 0.0
            and (now - self._last_health_refresh_at) < self._HEALTH_REFRESH_TTL_S
        ):
            return False
        self._ensure_tab_built("health")
        self._health_dirty = False
        self._last_health_refresh_at = now

        while self.health_grid.count():
            it = self.health_grid.takeAt(0)
            w = it.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()
        latest = self._host.health.latest()
        for idx, p in enumerate(PLATFORMS):
            lbl = PLATFORM_LABELS.get(Platform(p), p) if p in Platform._value2member_map_ else p
            pr = latest.get(p)
            row = _HealthCell()
            rl = QHBoxLayout(row)
            rl.setContentsMargins(10, 6, 10, 6)
            pl_lbl = QLabel(lbl, row)
            pl_lbl.setMinimumHeight(20)
            rl.addWidget(pl_lbl)
            rl.addStretch(1)
            if pr is None:
                rl.addWidget(StatusBadge("未探测", "muted", row))
            elif pr.ok:
                rl.addWidget(StatusBadge("可用", "ok", row))
            else:
                rl.addWidget(StatusBadge("异常", "err", row))
            self.health_grid.addWidget(row, idx // 3, idx % 3)
            row.show()

        self._start_async_health_refresh()
        return True

    def _run_health_probe(self) -> None:
        if self._host.start_health_probe():
            self._host.toast_requested.emit("正在检查平台可用性…")
            if self._host._health_thread is not None:
                self._host._health_thread.finished.connect(
                    lambda: self.refresh_health_and_updates(force=True),
                    Qt.QueuedConnection,
                )

    def _build_diagnostics(self) -> None:
        if not self.diag_btn.isEnabled():
            return                                   # a bundle is being written already
        summary = None
        try:
            summary = self._host.sched.snapshot() if hasattr(self._host.sched, "snapshot") else None
        except Exception:  # noqa: BLE001 - the bundle is still worth building without the snapshot
            summary = None
        lib = self._host.library
        self.diag_btn.setEnabled(False)
        self.diag_btn.setText("正在生成诊断包…")

        def _work(_stop):
            return D.build_bundle(lib=lib, sched_summary=summary)

        w = FnWorker(_work)                          # off the GUI thread: a slow disk or a huge log must not freeze it
        self._workers.add(w)
        QObject.connect(
            w,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda p, err, wk=w: self._on_diagnostics_built(p, err, wk),
            Qt.QueuedConnection,
        )
        w.start()

    def _on_diagnostics_built(self, p, err, worker: FnWorker | None = None) -> None:
        if worker is not None:
            self._workers.discard(worker)
            release(worker)
        if self._shut:
            return
        try:
            self.diag_btn.setEnabled(True)
            self.diag_btn.setText("生成脱敏诊断包")
            if err or p is None:
                self._host.toast_requested.emit(f"生成诊断包失败：{err}")
                return
            path = Path(str(p))
            self._host.toast_requested.emit(f"已生成脱敏诊断包：{path.name}")
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.parent)))
        except RuntimeError:                         # the page was closed while the worker ran
            pass


PageControlCenter = ControlCenterPage
