"""Portal-dedicated local cache center dialog and directory helpers (v1.1.4).

Provides:
* :class:`PortalCacheDialog`: full task queue viewer, section/status filters,
  output directory & format settings, per-task pause/resume/retry/play/read/
  reveal/remove actions, and 4-theme WCAG >= 4.5:1 styling (zero hardcoded hex).
* :func:`pick_portal_cache_directory`: native folder picker with optional
  persistence into ``PortalCacheManager``.
* :func:`open_portal_cache_dialog`: reuse or open the cache center dialog
  scoped to an optional portal section.
* :func:`open_path_in_explorer`: safe Windows Explorer reveal with
  ``CREATE_NO_WINDOW`` and headless/offscreen guard.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any, Callable
import weakref

from PySide6.QtCore import QPoint, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QCloseEvent, QColor, QDesktopServices, QFont, QHideEvent
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

try:
    import shiboken6
except Exception:  # noqa: BLE001
    shiboken6 = None  # type: ignore[assignment]

from ...core.db_cache_manager import (
    HLS_SEGMENT_WORKERS,
    LOW_DISK_WARN_BYTES,
    SECTION_FILTER_ALIASES,
    SECTION_SUBFOLDERS,
    PortalCacheManager,
    PortalCacheTask,
    shared_portal_cache_manager,
)
from . import motion as _studio_motion_mod
from . import section_kit as _section_kit_mod
from . import theme as _studio_theme_mod
from .qt_utils import clear_layout_safely, wcag_contrast, wcag_ensure_contrast, wcag_rel_luminance
from .theme import (
    DARK_THEMES,
    STUDIO_THEMES,
    resolve_studio_theme,
    mono_font,
    resolved_tokens,
    studio_icon,
    studio_theme,
)
from .widgets import PillSegment, StudioCard, apply_studio_chrome

logger = logging.getLogger(__name__)

__all__ = [
    "DbCacheDrawer",
    "PortalCacheDialog",
    "open_path_in_explorer",
    "open_portal_cache_dialog",
    "pick_portal_cache_directory",
]

_SECTION_FILTER_ITEMS: list[tuple[str, str]] = [
    ("", "全部"),
    ("vhub", "聚合视频"),
    ("p5vod", "精选专线"),
    ("comic", "漫画"),
    ("detail", "详情"),
]
_VALID_SECTION_FILTERS: frozenset[str] = frozenset(k for k, _ in _SECTION_FILTER_ITEMS)
_SECTION_ALIAS_TO_FILTER: dict[str, str] = {
    alias: canon
    for canon, aliases in SECTION_FILTER_ALIASES.items()
    for alias in aliases
}

_LOW_DISK_WARN_BYTES = LOW_DISK_WARN_BYTES

_STATUS_FILTER_ITEMS: list[tuple[str, str]] = [
    ("all", "全部"),
    ("active", "进行中"),
    ("completed", "已完成"),
    ("failed", "失败"),
]
_VALID_STATUS_FILTERS: frozenset[str] = frozenset(k for k, _ in _STATUS_FILTER_ITEMS)

_STATUS_LABELS: dict[str, str] = {
    "queued": "排队中",
    "running": "下载中",
    "paused": "已暂停",
    "completed": "已完成",
    "failed": "失败",
    "canceled": "已取消",
}

_COMIC_FORMAT_ITEMS: tuple[tuple[str, str], ...] = (
    ("cbz", "CBZ 归档"),
    ("folder", "图片文件夹"),
)

_REFRESH_COALESCE_MS = 60


def _qt_valid(obj: Any) -> bool:
    if obj is None:
        return False
    kit_fn = getattr(_section_kit_mod, "is_qt_valid", None)
    if callable(kit_fn):
        try:
            return bool(kit_fn(obj))
        except Exception:  # noqa: BLE001
            return False
    motion_fn = getattr(_studio_motion_mod, "_qt_valid", None)
    if callable(motion_fn):
        try:
            return bool(motion_fn(obj))
        except Exception:  # noqa: BLE001
            return False
    if shiboken6 is not None:
        try:
            return bool(shiboken6.isValid(obj))
        except Exception:  # noqa: BLE001
            return False
    return True


def _relative_luminance(color: QColor | str) -> float:
    return wcag_rel_luminance(color, theme_mod=_studio_theme_mod)


def _contrast_ratio(fg: QColor | str, bg: QColor | str) -> float:
    return wcag_contrast(fg, bg, theme_mod=_studio_theme_mod)


def _ensure_wcag_contrast(fg: QColor | str, bg: QColor | str, min_ratio: float = 4.5) -> QColor:
    """Nudge ``fg`` minimally toward black or white ink so WCAG contrast >= ``min_ratio``."""
    out = QColor(fg) if isinstance(fg, QColor) else QColor(str(fg or ""))
    bg_c = QColor(bg) if isinstance(bg, QColor) else QColor(str(bg or ""))
    if not out.isValid() or not bg_c.isValid():
        return out
    res = wcag_ensure_contrast(
        out,
        bg_c,
        min_ratio=min_ratio,
        preserve_alpha=True,
        want_qcolor=True,
        theme_mod=_studio_theme_mod,
        ratio_fn=_contrast_ratio,
    )
    return res if isinstance(res, QColor) else QColor(str(res))


def _query_disk_free_bytes(path: str | Path) -> int | None:
    """Query target drive free disk space via ``shutil.disk_usage`` with safe fallback."""
    raw = str(path or "").strip()
    if not raw:
        return None
    try:
        cur = Path(raw)
        while not cur.exists():
            parent = cur.parent
            if parent == cur:
                break
            cur = parent
        usage = shutil.disk_usage(cur)
        free_raw = getattr(usage, "free", None)
        if free_raw is None and isinstance(usage, (tuple, list)) and len(usage) >= 3:
            free_raw = usage[2]
        if free_raw is None:
            return None
        free_val = int(free_raw)
        return free_val if free_val >= 0 else None
    except (OSError, ValueError, TypeError, RuntimeError):
        return None


def _format_disk_free_text(free_bytes: int | None) -> str:
    """Format free disk bytes cleanly as ``可用空间 XX.X GB`` (or fallback when unavailable)."""
    if free_bytes is None or free_bytes < 0:
        return "可用空间 未知"
    gb = float(free_bytes) / float(1024 ** 3)
    return f"可用空间 {gb:.1f} GB"


def _format_bytes(num_bytes: float) -> str:
    val = max(0.0, float(num_bytes or 0.0))
    if val < 1024.0:
        return f"{int(val)} B"
    for unit in ("KB", "MB", "GB", "TB"):
        val /= 1024.0
        if val < 1024.0 or unit == "TB":
            return f"{val:.1f} {unit}"
    return f"{val:.1f} TB"


def _section_display_name(section_key: str) -> str:
    key = str(section_key or "").strip().lower()
    if key in SECTION_SUBFOLDERS:
        return str(SECTION_SUBFOLDERS[key])
    return key or "本地缓存"


def _source_display_badge(section_key: str, source_key: str) -> str:
    sec = str(section_key or "").strip().lower()
    src = str(source_key or "").strip()
    if not src or src.lower() == sec:
        return ""
    if src.lower() in SECTION_SUBFOLDERS:
        return ""
    return src


def _status_badge_kind(status: str) -> str:
    st = str(status or "").strip().lower()
    if st in ("running", "queued"):
        return "active"
    if st == "completed":
        return "completed"
    if st == "failed":
        return "failed"
    return "paused"


def _format_task_meta(task: PortalCacheTask) -> tuple[str, bool]:
    """Return ``(meta_line, is_error)`` describing progress, speed, size, or error."""
    status = str(task.status or "").strip().lower()
    kind = str(task.kind or "").strip().lower()
    err = str(task.error or "").strip()
    parts: list[str] = []

    if task.is_preview:
        parts.append("预览片段")

    if status == "failed":
        if err:
            parts.append(f"失败：{err}")
        else:
            parts.append("下载失败，可点击重试")
        return " · ".join(parts), True

    if status == "completed":
        parts.append("已完成")
        if task.total_units > 0 and kind == "comic":
            parts.append(f"{task.done_units or task.total_units}/{task.total_units} 页")
        if task.bytes_written > 0:
            parts.append(_format_bytes(task.bytes_written))
        if task.output_path:
            parts.append(Path(task.output_path).name)
        return " · ".join(parts), False

    if status == "canceled":
        parts.append("已取消")
        if task.bytes_written > 0:
            parts.append(_format_bytes(task.bytes_written))
        return " · ".join(parts), False

    # queued / running / paused
    unit_suffix = "页" if kind == "comic" else "片"
    if task.total_units > 0 and (kind == "comic" or task.total_units <= 50_000):
        parts.append(f"{task.done_units}/{task.total_units} {unit_suffix}")
    if task.bytes_written > 0:
        parts.append(_format_bytes(task.bytes_written))
    if status == "running" and task.speed_bps > 0:
        parts.append(f"{_format_bytes(task.speed_bps)}/s")
    if task.progress_pct > 0 and status in ("running", "paused"):
        parts.append(f"{min(100.0, max(0.0, float(task.progress_pct))):.0f}%")

    if not parts:
        if status == "queued":
            parts.append("等待队列调度…")
        elif status == "paused":
            parts.append("已暂停，点击继续恢复")
        else:
            parts.append("准备下载…")
    return " · ".join(parts), False


def _is_headless_platform() -> bool:
    env_plat = str(os.environ.get("QT_QPA_PLATFORM", "") or "").strip().lower()
    if env_plat in ("offscreen", "minimal"):
        return True
    try:
        from PySide6.QtGui import QGuiApplication

        app = QGuiApplication.instance()
        if app is not None and app.platformName().lower() in ("offscreen", "minimal"):
            return True
    except Exception:  # noqa: BLE001
        pass
    return False


def open_path_in_explorer(path: str | Path) -> bool:
    """Reveal a local file or open a local folder safely without flashing a console window."""
    raw = str(path or "").strip()
    if not raw:
        return False
    try:
        target = Path(os.path.normpath(raw))
        if not target.exists():
            return False
    except OSError:
        return False
    if _is_headless_platform():
        return True
    if sys.platform == "win32":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        exe = os.path.join(os.environ.get("SystemRoot") or r"C:\Windows", "explorer.exe")
        try:
            if target.is_file():
                subprocess.Popen(
                    f'"{exe}" /select,"{target}"',
                    creationflags=flags,
                )
            else:
                subprocess.Popen(
                    [exe, str(target)],
                    creationflags=flags,
                )
            return True
        except OSError:
            pass
    try:
        folder = target if target.is_dir() else target.parent
        if folder.is_dir():
            return bool(QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder))))
    except Exception:  # noqa: BLE001
        return False
    return False


def pick_portal_cache_directory(
    parent: QWidget | None = None,
    manager: PortalCacheManager | None = None,
    *,
    title: str = "选择本地缓存目录",
    persist: bool = True,
) -> str:
    """Prompt the user to choose a local cache folder and optionally persist it."""
    mgr = manager if manager is not None else shared_portal_cache_manager()
    current_dir = mgr.effective_output_dir()
    start_dir = ""
    if current_dir.exists():
        start_dir = str(current_dir)
    elif current_dir.parent.exists():
        start_dir = str(current_dir.parent)
    chosen = QFileDialog.getExistingDirectory(parent, str(title or "选择本地缓存目录"), start_dir)
    clean = str(chosen or "").strip()
    if not clean:
        return ""
    norm = str(Path(clean))
    if persist:
        mgr.update_settings(output_dir=norm)
    return norm


def _find_portal_ancestor(widget: QWidget | None) -> QWidget | None:
    cur = widget
    visited: set[int] = set()
    while cur is not None and id(cur) not in visited:
        visited.add(id(cur))
        if callable(getattr(cur, "open_cache_dialog", None)):
            return cur
        try:
            cur = cur.parentWidget()
        except RuntimeError:
            return None
    return None


def open_portal_cache_dialog(
    parent: QWidget | None = None,
    manager: PortalCacheManager | None = None,
    *,
    section_key: str = "",
) -> "PortalCacheDialog":
    """Open or reuse the local cache center dialog, optionally pre-filtered to ``section_key``."""
    if manager is None:
        portal = _find_portal_ancestor(parent)
        if portal is not None:
            dlg = portal.open_cache_dialog(section_key=str(section_key or ""))
            if isinstance(dlg, PortalCacheDialog):
                return dlg

    reuse: PortalCacheDialog | None = None
    if parent is not None:
        cand = getattr(parent, "_portal_cache_dialog", None)
        if (
            isinstance(cand, PortalCacheDialog)
            and _qt_valid(cand)
            and not getattr(cand, "_shut", False)
            and (manager is None or cand._manager is manager)
        ):
            reuse = cand

    if reuse is None:
        dlg = PortalCacheDialog(manager=manager, parent=parent)
        if parent is not None:
            try:
                setattr(parent, "_portal_cache_dialog", dlg)
            except Exception:  # noqa: BLE001
                pass
    else:
        dlg = reuse

    if section_key:
        dlg.set_section_filter(section_key)
    else:
        dlg.refresh_now()
    dlg.show()
    dlg.raise_()
    dlg.activateWindow()
    return dlg


class _ElidedTextLabel(QLabel):
    """Single-line plain-text label with automatic ellipsis and non-expanding minimum width."""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        elide_mode: Qt.TextElideMode = Qt.ElideRight,
        min_width: int = 60,
    ) -> None:
        super().__init__("", parent)
        self._full: str = ""
        self._elide_mode = elide_mode
        self.setTextFormat(Qt.PlainText)
        self.setMinimumWidth(max(24, int(min_width)))
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)

    @property
    def full_text(self) -> str:
        return self._full

    def set_full(self, text: str) -> None:
        self._full = str(text or "")
        self.setAccessibleName(self._full)
        self._fit()

    def _fit(self) -> None:
        avail = max(24, self.contentsRect().width() - 2)
        if avail <= 24:
            avail = max(24, self.width() - 6)
        self.setText(self.fontMetrics().elidedText(self._full, self._elide_mode, avail))

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._fit()


class PortalCacheDialog(QDialog):
    """Portal-dedicated local cache queue and directory configuration dialog."""

    open_item_requested = Signal(str, str, str, str)
    directory_changed = Signal(str)
    _manager_event_signal = Signal(str)

    def __init__(
        self,
        manager: PortalCacheManager | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("dbPortalCacheDialog")
        self.setWindowTitle("本地缓存管理")
        self.setMinimumSize(680, 480)
        self.resize(900, 600)
        apply_studio_chrome(self, animate=True)

        self._manager: PortalCacheManager = (
            manager if manager is not None else shared_portal_cache_manager()
        )
        self._section_filter: str = ""
        self._status_filter: str = "all"
        self._shut: bool = False
        self._active_theme_key: str = studio_theme.name
        self._unbind_manager: Callable[[], None] | None = None
        self._unbind_theme: Callable[[], None] | None = None
        self._ctx_menu: QMenu | None = None
        self._row_widgets: dict[str, QFrame] = {}

        self._refresh_timer = QTimer(self)
        self._refresh_timer.setSingleShot(True)
        self._refresh_timer.setInterval(_REFRESH_COALESCE_MS)
        self._refresh_timer.timeout.connect(self.refresh_now)

        self._build_ui()
        self._manager_event_signal.connect(self._on_manager_event_gui, Qt.QueuedConnection)
        self._bind_manager()
        self._bind_theme()
        self.apply_theme()
        self.refresh_now()

    # --------------------------------------------------------------- UI layout

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        # Header
        hdr = QHBoxLayout()
        hdr.setContentsMargins(0, 0, 0, 0)
        hdr.setSpacing(10)
        title_col = QVBoxLayout()
        title_col.setContentsMargins(0, 0, 0, 0)
        title_col.setSpacing(2)
        self.title_lbl = QLabel("本地缓存管理", self)
        self.title_lbl.setTextFormat(Qt.PlainText)
        self.title_lbl.setProperty("role", "title")
        self.summary_lbl = QLabel("共 0 项缓存任务", self)
        self.summary_lbl.setObjectName("dbCacheSummaryLabel")
        self.summary_lbl.setTextFormat(Qt.PlainText)
        self.summary_lbl.setProperty("role", "muted")
        title_col.addWidget(self.title_lbl)
        title_col.addWidget(self.summary_lbl)
        hdr.addLayout(title_col, 1)
        root.addLayout(hdr)

        # Output directory & cache settings card
        self.settings_card = StudioCard(self, padding=(12, 10, 12, 10), spacing=8)
        self.settings_card.setObjectName("dbCacheSettingsCard")
        slay = self.settings_card.body_layout()

        dir_row = QHBoxLayout()
        dir_row.setContentsMargins(0, 0, 0, 0)
        dir_row.setSpacing(8)
        dir_caption = QLabel("缓存目录", self.settings_card)
        dir_caption.setTextFormat(Qt.PlainText)
        dir_caption.setProperty("role", "muted")
        dir_row.addWidget(dir_caption)

        self.output_dir_label = _ElidedTextLabel(
            self.settings_card,
            elide_mode=Qt.ElideMiddle,
            min_width=120,
        )
        self.output_dir_label.setObjectName("dbCacheOutputDirLabel")
        self.output_dir_label.setFixedHeight(30)
        self.output_dir_label.setAlignment(Qt.AlignVCenter | Qt.AlignLeft)
        self.output_dir_label.setFont(mono_font(8.8))
        dir_row.addWidget(self.output_dir_label, 1)

        self.disk_space_label = QLabel("可用空间 未知", self.settings_card)
        self.disk_space_label.setObjectName("dbCacheDiskSpaceLabel")
        self.disk_space_label.setTextFormat(Qt.PlainText)
        self.disk_space_label.setFixedHeight(30)
        self.disk_space_label.setAlignment(Qt.AlignVCenter | Qt.AlignCenter)
        self.disk_space_label.setFont(mono_font(8.4))
        self.disk_space_label.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.disk_space_label.setProperty("lowSpace", False)
        self.disk_space_label.setToolTip("目标磁盘可用空间")
        self.disk_space_label.setAccessibleName("目标磁盘可用空间")
        dir_row.addWidget(self.disk_space_label)

        self.pick_dir_btn = QPushButton("选择目录", self.settings_card)
        self.pick_dir_btn.setObjectName("dbCachePickDirBtn")
        self.pick_dir_btn.setProperty("tier", "primary")
        self.pick_dir_btn.setAutoDefault(False)
        self.pick_dir_btn.setFixedHeight(30)
        self.pick_dir_btn.setIconSize(QSize(13, 13))
        self.pick_dir_btn.setCursor(Qt.PointingHandCursor)
        self.pick_dir_btn.setToolTip("选择本地缓存目录")
        self.pick_dir_btn.setAccessibleName("选择目录")
        self.pick_dir_btn.clicked.connect(self._on_pick_directory)
        dir_row.addWidget(self.pick_dir_btn)

        self.open_dir_btn = QPushButton("打开目录", self.settings_card)
        self.open_dir_btn.setObjectName("dbCacheOpenDirBtn")
        self.open_dir_btn.setProperty("tier", "subtle")
        self.open_dir_btn.setAutoDefault(False)
        self.open_dir_btn.setFixedHeight(30)
        self.open_dir_btn.setIconSize(QSize(13, 13))
        self.open_dir_btn.setCursor(Qt.PointingHandCursor)
        self.open_dir_btn.setToolTip("打开当前缓存目录")
        self.open_dir_btn.setAccessibleName("打开目录")
        self.open_dir_btn.clicked.connect(self._on_open_directory)
        dir_row.addWidget(self.open_dir_btn)
        slay.addLayout(dir_row)

        opt_row = QHBoxLayout()
        opt_row.setContentsMargins(0, 0, 0, 0)
        opt_row.setSpacing(10)

        self.organize_check = QCheckBox("按板块分目录", self.settings_card)
        self.organize_check.setObjectName("dbCacheOrganizeCheck")
        self.organize_check.setCursor(Qt.PointingHandCursor)
        self.organize_check.setToolTip("按板块建立子文件夹")
        self.organize_check.toggled.connect(self._on_organize_toggled)
        opt_row.addWidget(self.organize_check)

        self.save_cover_check = QCheckBox("保存封面", self.settings_card)
        self.save_cover_check.setObjectName("dbCacheSaveCoverCheck")
        self.save_cover_check.setCursor(Qt.PointingHandCursor)
        self.save_cover_check.setToolTip("同时保存封面图片")
        self.save_cover_check.toggled.connect(self._on_save_cover_toggled)
        opt_row.addWidget(self.save_cover_check)

        fmt_lbl = QLabel("漫画格式", self.settings_card)
        fmt_lbl.setTextFormat(Qt.PlainText)
        fmt_lbl.setProperty("role", "muted")
        opt_row.addWidget(fmt_lbl)

        self.comic_format_combo = QComboBox(self.settings_card)
        self.comic_format_combo.setObjectName("dbCacheComicFormatCombo")
        self.comic_format_combo.setFixedHeight(28)
        self.comic_format_combo.setMinimumWidth(112)
        self.comic_format_combo.setCursor(Qt.PointingHandCursor)
        self.comic_format_combo.setToolTip("漫画本地保存格式")
        self.comic_format_combo.setAccessibleName("漫画格式")
        for fmt_key, fmt_label in _COMIC_FORMAT_ITEMS:
            self.comic_format_combo.addItem(fmt_label, fmt_key)
        self.comic_format_combo.currentIndexChanged.connect(self._on_comic_format_changed)
        opt_row.addWidget(self.comic_format_combo)

        conc_lbl = QLabel("并发数", self.settings_card)
        conc_lbl.setTextFormat(Qt.PlainText)
        conc_lbl.setProperty("role", "muted")
        opt_row.addWidget(conc_lbl)

        self.concurrency_combo = QComboBox(self.settings_card)
        self.concurrency_combo.setObjectName("dbCacheConcurrencyCombo")
        self.concurrency_combo.setFixedHeight(28)
        self.concurrency_combo.setFixedWidth(64)
        self.concurrency_combo.setCursor(Qt.PointingHandCursor)
        self.concurrency_combo.setToolTip("同时下载任务数")
        self.concurrency_combo.setAccessibleName("并发数")
        for val in (1, 2, 3, 4):
            self.concurrency_combo.addItem(str(val), val)
        self.concurrency_combo.currentIndexChanged.connect(self._on_concurrency_changed)
        opt_row.addWidget(self.concurrency_combo)

        self.hls_workers_badge = QLabel(f"HLS {HLS_SEGMENT_WORKERS} 路并行", self.settings_card)
        self.hls_workers_badge.setObjectName("dbCacheHlsWorkersBadge")
        self.hls_workers_badge.setTextFormat(Qt.PlainText)
        self.hls_workers_badge.setFixedHeight(28)
        self.hls_workers_badge.setAlignment(Qt.AlignVCenter | Qt.AlignCenter)
        self.hls_workers_badge.setFont(mono_font(8.2))
        self.hls_workers_badge.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.hls_workers_badge.setToolTip("HLS 分片并行预取路数")
        self.hls_workers_badge.setAccessibleName(f"HLS {HLS_SEGMENT_WORKERS} 路并行")
        opt_row.addWidget(self.hls_workers_badge)

        opt_row.addStretch(1)
        slay.addLayout(opt_row)
        root.addWidget(self.settings_card)

        # Filter pills row
        filter_row = QHBoxLayout()
        filter_row.setContentsMargins(0, 0, 0, 0)
        filter_row.setSpacing(10)

        self.section_segment = PillSegment(list(_SECTION_FILTER_ITEMS), self)
        self.section_segment.setObjectName("dbCacheSectionSegment")
        self.section_segment.changed.connect(self._on_section_filter_changed)
        filter_row.addWidget(self.section_segment)

        filter_row.addStretch(1)

        self.status_segment = PillSegment(list(_STATUS_FILTER_ITEMS), self)
        self.status_segment.setObjectName("dbCacheStatusSegment")
        self.status_segment.changed.connect(self._on_status_filter_changed)
        filter_row.addWidget(self.status_segment)
        root.addLayout(filter_row)

        # Global batch actions row
        action_row = QHBoxLayout()
        action_row.setContentsMargins(0, 0, 0, 0)
        action_row.setSpacing(8)

        self.filter_count_lbl = _ElidedTextLabel(self, elide_mode=Qt.ElideRight, min_width=80)
        self.filter_count_lbl.setObjectName("dbCacheFilterCountLabel")
        self.filter_count_lbl.setProperty("role", "muted")
        action_row.addWidget(self.filter_count_lbl, 1)

        self.delete_files_check = QCheckBox("同时删除文件", self)
        self.delete_files_check.setObjectName("dbCacheDeleteFilesCheck")
        self.delete_files_check.setCursor(Qt.PointingHandCursor)
        self.delete_files_check.setToolTip("删除任务时清理本地文件")
        action_row.addWidget(self.delete_files_check)

        self.pause_all_btn = QPushButton("全部暂停", self)
        self.pause_all_btn.setObjectName("dbCachePauseAllBtn")
        self.pause_all_btn.setProperty("tier", "subtle")
        self.pause_all_btn.setAutoDefault(False)
        self.pause_all_btn.setFixedHeight(28)
        self.pause_all_btn.setCursor(Qt.PointingHandCursor)
        self.pause_all_btn.setToolTip("暂停全部活动任务")
        self.pause_all_btn.clicked.connect(self._on_pause_all)
        action_row.addWidget(self.pause_all_btn)

        self.resume_all_btn = QPushButton("全部继续", self)
        self.resume_all_btn.setObjectName("dbCacheResumeAllBtn")
        self.resume_all_btn.setProperty("tier", "subtle")
        self.resume_all_btn.setAutoDefault(False)
        self.resume_all_btn.setFixedHeight(28)
        self.resume_all_btn.setCursor(Qt.PointingHandCursor)
        self.resume_all_btn.setToolTip("继续全部暂停任务")
        self.resume_all_btn.clicked.connect(self._on_resume_all)
        action_row.addWidget(self.resume_all_btn)

        self.retry_failed_btn = QPushButton("重试失败", self)
        self.retry_failed_btn.setObjectName("dbCacheRetryFailedBtn")
        self.retry_failed_btn.setProperty("tier", "subtle")
        self.retry_failed_btn.setAutoDefault(False)
        self.retry_failed_btn.setFixedHeight(28)
        self.retry_failed_btn.setCursor(Qt.PointingHandCursor)
        self.retry_failed_btn.setToolTip("重试全部失败任务")
        self.retry_failed_btn.clicked.connect(self._on_retry_failed)
        action_row.addWidget(self.retry_failed_btn)

        self.clear_completed_btn = QPushButton("清空已完成", self)
        self.clear_completed_btn.setObjectName("dbCacheClearCompletedBtn")
        self.clear_completed_btn.setProperty("tier", "subtle")
        self.clear_completed_btn.setAutoDefault(False)
        self.clear_completed_btn.setFixedHeight(28)
        self.clear_completed_btn.setCursor(Qt.PointingHandCursor)
        self.clear_completed_btn.setToolTip("清空已完成记录")
        self.clear_completed_btn.clicked.connect(self._on_clear_completed)
        action_row.addWidget(self.clear_completed_btn)
        root.addLayout(action_row)

        # Task list scroll area
        self._scroll = QScrollArea(self)
        self._scroll.setObjectName("dbCacheTaskScroll")
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)

        self._task_host = QWidget(self._scroll)
        self._task_host.setObjectName("dbCacheTaskHost")
        self._task_lay = QVBoxLayout(self._task_host)
        self._task_lay.setContentsMargins(0, 2, 4, 4)
        self._task_lay.setSpacing(8)
        self._scroll.setWidget(self._task_host)
        root.addWidget(self._scroll, 1)

        # Footer
        foot = QHBoxLayout()
        foot.setContentsMargins(0, 0, 0, 0)
        foot.setSpacing(8)
        self.footer_hint_lbl = QLabel("所有缓存文件仅保存在本地目录。", self)
        self.footer_hint_lbl.setTextFormat(Qt.PlainText)
        self.footer_hint_lbl.setProperty("role", "muted")
        foot.addWidget(self.footer_hint_lbl, 1)

        self.close_btn = QPushButton("关闭", self)
        self.close_btn.setObjectName("dbCacheCloseBtn")
        self.close_btn.setProperty("tier", "subtle")
        self.close_btn.setAutoDefault(False)
        self.close_btn.setFixedHeight(30)
        self.close_btn.setCursor(Qt.PointingHandCursor)
        self.close_btn.setToolTip("关闭窗口")
        self.close_btn.clicked.connect(self.close)
        foot.addWidget(self.close_btn)
        root.addLayout(foot)

    # --------------------------------------------------------------- bindings

    def _bind_manager(self) -> None:
        if self._unbind_manager is not None:
            return
        ref = weakref.ref(self)

        def _listener(event: str, _payload: Any) -> None:
            dlg = ref()
            if dlg is None or dlg._shut:
                return
            try:
                dlg._manager_event_signal.emit(str(event or ""))
            except RuntimeError:
                pass

        try:
            self._unbind_manager = self._manager.add_listener(_listener)
        except Exception:  # noqa: BLE001
            logger.exception("db_cache_drawer: failed to bind manager listener")
            self._unbind_manager = None

    def _unbind_manager_listener(self) -> None:
        unbind = self._unbind_manager
        self._unbind_manager = None
        if callable(unbind):
            try:
                unbind()
            except Exception:  # noqa: BLE001
                pass

    def _bind_theme(self) -> None:
        if self._unbind_theme is not None:
            return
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

        def _on_theme(name: str = "") -> None:
            dlg = ref()
            if dlg is None or dlg._shut or not _qt_valid(dlg):
                _unbind()
                return
            try:
                dlg.apply_theme(str(name or "").strip() or None)
            except RuntimeError:
                _unbind()

        studio_theme.theme_changed.connect(_on_theme)
        self._unbind_theme = _unbind
        try:
            self.destroyed.connect(_unbind)
        except (AttributeError, RuntimeError, TypeError):
            pass

    def _on_manager_event_gui(self, _event_name: str = "") -> None:
        if self._shut or not _qt_valid(self):
            return
        if not self._refresh_timer.isActive():
            self._refresh_timer.start()

    # --------------------------------------------------------------- theming

    def apply_theme(self, theme_key: str | None = None) -> None:
        if self._shut or not _qt_valid(self):
            return
        raw_key = str(theme_key or "").strip().lower()
        resolved_key = (
            resolve_studio_theme(raw_key)
            if raw_key in ("dark", "light", "obsidian", "alabaster", "midnight", "paper", "warm_paper", "warm")
            else raw_key
        )
        if resolved_key not in STUDIO_THEMES:
            resolved_key = studio_theme.name
        self._active_theme_key = resolved_key
        tok = resolved_tokens(resolved_key, studio_theme.accent_key)
        is_dark = resolved_key in DARK_THEMES

        bg_c = QColor(tok["bg"])
        card_c = QColor(tok["card"])
        card2_c = QColor(tok["card2"])
        inp_c = QColor(tok["input"])
        hov_c = QColor(tok["hover"])
        menu_c = QColor(tok["menu"])
        track_c = QColor(tok["track"])
        acc_c = QColor(tok["accent"])
        acc_hov_c = QColor(tok["accent_hover"])
        acc_bg_c = QColor(tok["accent_bg"])
        ok_c = QColor(tok["ok"])
        ok_bg_c = QColor(tok["ok_bg"])
        warn_c = QColor(tok["warn"])
        warn_bg_c = QColor(tok["warn_bg"])
        err_c = QColor(tok["err"])
        err_bg_c = QColor(tok["err_bg"])
        border_tok = tok["border"]
        border_strong_tok = tok["border_strong"]
        pill_bg_c = card2_c if is_dark else card_c

        text_raw = QColor(tok["text"])
        muted_raw = QColor(tok["muted"])
        disabled_raw = QColor(tok["disabled"])
        acc_fg_raw = QColor(tok["accent_fg"])

        text_bg_c = _ensure_wcag_contrast(text_raw, bg_c, 4.5)
        muted_bg_c = _ensure_wcag_contrast(muted_raw, bg_c, 4.5)
        text_card_c = _ensure_wcag_contrast(text_raw, card_c, 4.5)
        muted_card_c = _ensure_wcag_contrast(muted_raw, card_c, 4.5)
        text_card2_c = _ensure_wcag_contrast(text_raw, card2_c, 4.5)
        muted_card2_c = _ensure_wcag_contrast(muted_raw, card2_c, 4.5)
        disabled_card2_c = _ensure_wcag_contrast(disabled_raw, card2_c, 3.0)
        text_inp_c = _ensure_wcag_contrast(text_raw, inp_c, 4.5)
        muted_inp_c = _ensure_wcag_contrast(muted_raw, inp_c, 4.5)
        text_pill_c = _ensure_wcag_contrast(text_raw, pill_bg_c, 4.5)
        text_hov_c = _ensure_wcag_contrast(text_raw, hov_c, 4.5)
        text_menu_c = _ensure_wcag_contrast(text_raw, menu_c, 4.5)
        pri_fg_c = _ensure_wcag_contrast(acc_fg_raw, acc_c, 4.5)
        pri_hov_fg_c = _ensure_wcag_contrast(acc_fg_raw, acc_hov_c, 4.5)
        err_card_c = _ensure_wcag_contrast(err_c, card_c, 4.5)
        ok_card_c = _ensure_wcag_contrast(ok_c, card_c, 4.5)
        acc_badge_fg_c = _ensure_wcag_contrast(acc_c, acc_bg_c, 4.5)
        ok_badge_fg_c = _ensure_wcag_contrast(ok_c, ok_bg_c, 4.5)
        warn_badge_fg_c = _ensure_wcag_contrast(warn_c, warn_bg_c, 4.5)
        err_badge_fg_c = _ensure_wcag_contrast(err_c, err_bg_c, 4.5)

        self.setStyleSheet(
            f"QDialog#dbPortalCacheDialog {{ background: {bg_c.name()}; color: {text_bg_c.name()}; }}"
            f"QScrollArea#dbCacheTaskScroll {{ background: transparent; border: none; }}"
            f"QWidget#dbCacheTaskHost {{ background: transparent; }}"
            f"QFrame#dbCacheSettingsCard, QFrame#dbCacheTaskRow, QFrame#dbCacheEmptyCard {{"
            f" background: {card_c.name()}; border: 1px solid {border_tok}; border-radius: 10px; }}"
            f"QLabel#dbCacheOutputDirLabel {{"
            f" background: {inp_c.name()}; color: {text_inp_c.name()};"
            f" border: 1px solid {border_tok}; border-radius: 7px; padding: 0px 10px; }}"
            f"QLabel#dbCacheDiskSpaceLabel {{"
            f" background: {card2_c.name()}; color: {muted_card2_c.name()};"
            f" border: 1px solid {border_tok}; border-radius: 7px; padding: 0px 9px; font-weight: 500; }}"
            f"QLabel#dbCacheHlsWorkersBadge {{"
            f" background: {card2_c.name()}; color: {muted_card2_c.name()};"
            f" border: 1px solid {border_tok}; border-radius: 7px; padding: 0px 8px; font-weight: 500; }}"
            f"QLabel#dbCacheDiskSpaceLabel[lowSpace=\"true\"] {{"
            f" background: {warn_bg_c.name()}; color: {warn_badge_fg_c.name()};"
            f" border: 1px solid {border_strong_tok}; font-weight: 600; }}"
            f"QLabel {{ color: {text_bg_c.name()}; background: transparent; }}"
            f"QLabel[role=\"muted\"] {{ color: {muted_bg_c.name()}; }}"
            f"QFrame#dbCacheSettingsCard QLabel, QFrame#dbCacheTaskRow QLabel, QFrame#dbCacheEmptyCard QLabel {{"
            f" color: {text_card_c.name()}; }}"
            f"QFrame#dbCacheSettingsCard QLabel[role=\"muted\"],"
            f" QFrame#dbCacheTaskRow QLabel[role=\"muted\"],"
            f" QFrame#dbCacheEmptyCard QLabel[role=\"muted\"] {{ color: {muted_card_c.name()}; }}"
            f"QFrame#dbCacheTaskRow QLabel[role=\"err\"] {{ color: {err_card_c.name()}; font-weight: 500; }}"
            f"QFrame#dbCacheTaskRow QLabel[role=\"ok\"] {{ color: {ok_card_c.name()}; font-weight: 600; }}"
            f"QLabel#dbCacheSectionBadge, QLabel#dbCacheSourceBadge {{"
            f" background: {card2_c.name()}; color: {muted_card2_c.name()};"
            f" border: 1px solid {border_tok}; border-radius: 6px; padding: 1px 7px; font-weight: 600; }}"
            f"QLabel#dbCacheStatusBadge {{"
            f" border-radius: 6px; padding: 1px 8px; font-weight: 600; }}"
            f"QLabel#dbCacheStatusBadge[statusKind=\"active\"] {{"
            f" background: {acc_bg_c.name()}; color: {acc_badge_fg_c.name()}; border: 1px solid {border_tok}; }}"
            f"QLabel#dbCacheStatusBadge[statusKind=\"completed\"] {{"
            f" background: {ok_bg_c.name()}; color: {ok_badge_fg_c.name()}; border: 1px solid {border_tok}; }}"
            f"QLabel#dbCacheStatusBadge[statusKind=\"failed\"] {{"
            f" background: {err_bg_c.name()}; color: {err_badge_fg_c.name()}; border: 1px solid {err_c.name()}; }}"
            f"QLabel#dbCacheStatusBadge[statusKind=\"paused\"] {{"
            f" background: {warn_bg_c.name()}; color: {warn_badge_fg_c.name()}; border: 1px solid {border_tok}; }}"
            f"QCheckBox {{ color: {text_bg_c.name()}; spacing: 6px; background: transparent; }}"
            f"QFrame#dbCacheSettingsCard QCheckBox {{ color: {text_card_c.name()}; }}"
            f"QComboBox {{ background: {inp_c.name()}; color: {text_inp_c.name()};"
            f" border: 1px solid {border_tok}; border-radius: 7px; padding: 2px 8px; }}"
            f"QComboBox:hover {{ border-color: {border_strong_tok}; }}"
            f"QComboBox QAbstractItemView {{ background: {menu_c.name()}; color: {text_menu_c.name()};"
            f" border: 1px solid {border_strong_tok}; selection-background-color: {hov_c.name()};"
            f" selection-color: {text_hov_c.name()}; }}"
            f"QProgressBar#dbCacheTaskProgress {{"
            f" background: {track_c.name()}; border: none; border-radius: 3px; }}"
            f"QProgressBar#dbCacheTaskProgress::chunk {{"
            f" background: {acc_c.name()}; border-radius: 3px; }}"
            f"QProgressBar#dbCacheTaskProgress[statusKind=\"completed\"]::chunk {{"
            f" background: {ok_c.name()}; }}"
            f"QProgressBar#dbCacheTaskProgress[statusKind=\"failed\"]::chunk {{"
            f" background: {err_c.name()}; }}"
            f"QPushButton {{"
            f" background: {card2_c.name()}; color: {text_card2_c.name()};"
            f" border: 1px solid {border_tok}; border-radius: 7px; padding: 3px 10px; font-weight: 500; }}"
            f"QPushButton:hover {{ background: {hov_c.name()}; color: {text_hov_c.name()};"
            f" border-color: {border_strong_tok}; }}"
            f"QPushButton:disabled {{ background: {card2_c.name()}; color: {disabled_card2_c.name()};"
            f" border-color: {border_tok}; }}"
            f"QPushButton[tier=\"primary\"] {{"
            f" background: {acc_c.name()}; color: {pri_fg_c.name()};"
            f" border: 1px solid {acc_c.name()}; font-weight: 600; }}"
            f"QPushButton[tier=\"primary\"]:hover {{"
            f" background: {acc_hov_c.name()}; color: {pri_hov_fg_c.name()};"
            f" border-color: {acc_hov_c.name()}; }}"
            f"QPushButton[tier=\"subtle\"] {{"
            f" background: {card2_c.name()}; color: {text_card2_c.name()};"
            f" border: 1px solid {border_tok}; }}"
            f"QPushButton[tier=\"subtle\"]:hover {{"
            f" background: {hov_c.name()}; color: {text_hov_c.name()};"
            f" border-color: {border_strong_tok}; }}"
            f"QFrame#dbCacheSectionSegment, QFrame#dbCacheStatusSegment {{"
            f" background: {inp_c.name()}; border: 1px solid {border_tok}; border-radius: 10px; }}"
            f"QFrame#dbCacheSectionSegment QPushButton, QFrame#dbCacheStatusSegment QPushButton {{"
            f" background: transparent; border: none; padding: 4px 10px;"
            f" color: {muted_inp_c.name()}; font-weight: 500; }}"
            f"QFrame#dbCacheSectionSegment QPushButton:hover,"
            f" QFrame#dbCacheStatusSegment QPushButton:hover,"
            f" QFrame#dbCacheSectionSegment QPushButton:checked,"
            f" QFrame#dbCacheStatusSegment QPushButton:checked {{"
            f" background: transparent; border: none; color: {text_pill_c.name()}; font-weight: 600; }}"
            f"QMenu {{ background: {menu_c.name()}; color: {text_menu_c.name()};"
            f" border: 1px solid {border_strong_tok}; border-radius: 8px; padding: 4px; }}"
            f"QMenu::item {{ padding: 6px 14px; border-radius: 5px; }}"
            f"QMenu::item:selected {{ background: {hov_c.name()}; color: {text_hov_c.name()}; }}"
        )

        self.pick_dir_btn.setIcon(studio_icon("folder", pri_fg_c.name(), 13))
        self.open_dir_btn.setIcon(studio_icon("external", text_card2_c.name(), 13))
        self.section_segment.update()
        self.status_segment.update()

    # --------------------------------------------------------------- public filters & refresh

    def set_section_filter(self, section_key: str) -> None:
        key = str(section_key or "").strip().lower()
        if key not in _VALID_SECTION_FILTERS:
            key = _SECTION_ALIAS_TO_FILTER.get(key, "")
        if key not in _VALID_SECTION_FILTERS:
            key = ""
        self._section_filter = key
        self.section_segment.set_current(key, emit=False)
        self.refresh_now()

    def set_status_filter(self, status_key: str) -> None:
        key = str(status_key or "all").strip().lower()
        if key not in _VALID_STATUS_FILTERS:
            key = "all"
        self._status_filter = key
        self.status_segment.set_current(key, emit=False)
        self.refresh_now()

    def refresh_now(self) -> None:
        if self._shut or not _qt_valid(self):
            return
        if self._refresh_timer.isActive():
            self._refresh_timer.stop()
        self._close_ctx_menu()
        self._sync_settings_ui()
        self._rebuild_task_rows()

    def _refresh_disk_space(self, target_dir: str | Path) -> None:
        free_bytes = _query_disk_free_bytes(target_dir)
        text = _format_disk_free_text(free_bytes)
        low = free_bytes is not None and free_bytes < _LOW_DISK_WARN_BYTES
        self.disk_space_label.setText(text)
        self.disk_space_label.setAccessibleName(text)
        if self.disk_space_label.property("lowSpace") is not low:
            self.disk_space_label.setProperty("lowSpace", low)
            st = self.disk_space_label.style()
            if st is not None:
                st.unpolish(self.disk_space_label)
                st.polish(self.disk_space_label)

    def _sync_settings_ui(self) -> None:
        cfg = self._manager.get_settings()
        eff_dir = str(self._manager.effective_output_dir())
        self.output_dir_label.set_full(eff_dir)
        self._refresh_disk_space(eff_dir)

        for widget in (
            self.organize_check,
            self.save_cover_check,
            self.comic_format_combo,
            self.concurrency_combo,
        ):
            widget.blockSignals(True)
        try:
            self.organize_check.setChecked(bool(cfg.organize_by_section))
            self.save_cover_check.setChecked(bool(cfg.save_cover_sidecar))
            fmt_idx = self.comic_format_combo.findData(str(cfg.comic_format or "cbz"))
            if fmt_idx >= 0:
                self.comic_format_combo.setCurrentIndex(fmt_idx)
            conc_idx = self.concurrency_combo.findData(int(cfg.max_concurrent_tasks or 2))
            if conc_idx >= 0:
                self.concurrency_combo.setCurrentIndex(conc_idx)
            eff_hls = max(1, min(int(getattr(cfg, "segment_workers", HLS_SEGMENT_WORKERS) or HLS_SEGMENT_WORKERS), HLS_SEGMENT_WORKERS))
            badge_txt = f"HLS {eff_hls} 路并行"
            self.hls_workers_badge.setText(badge_txt)
            self.hls_workers_badge.setAccessibleName(badge_txt)
        finally:
            for widget in (
                self.organize_check,
                self.save_cover_check,
                self.comic_format_combo,
                self.concurrency_combo,
            ):
                widget.blockSignals(False)

    def _rebuild_task_rows(self) -> None:
        all_tasks = list(self._manager.list_tasks())
        alias_keys = SECTION_FILTER_ALIASES.get(self._section_filter)
        if alias_keys is not None and not isinstance(self._manager, PortalCacheManager):
            status_rows = list(
                self._manager.list_tasks(
                    section_key="",
                    status_filter=self._status_filter,
                )
            )
            filtered_tasks = [
                t for t in status_rows if str(t.section_key or "").strip().lower() in alias_keys
            ]
        else:
            filtered_tasks = list(
                self._manager.list_tasks(
                    section_key=self._section_filter,
                    status_filter=self._status_filter,
                )
            )

        active_cnt = sum(1 for t in all_tasks if t.status in ("queued", "running"))
        paused_cnt = sum(1 for t in all_tasks if t.status == "paused")
        done_cnt = sum(1 for t in all_tasks if t.status == "completed")
        failed_cnt = sum(1 for t in all_tasks if t.status in ("failed", "canceled"))

        self.summary_lbl.setText(
            f"共 {len(all_tasks)} 项 · 进行中 {active_cnt} · 已暂停 {paused_cnt}"
            f" · 已完成 {done_cnt} · 失败 {failed_cnt}"
        )
        self.filter_count_lbl.set_full(f"当前显示 {len(filtered_tasks)} / {len(all_tasks)} 项")

        self.pause_all_btn.setEnabled(active_cnt > 0)
        self.resume_all_btn.setEnabled(paused_cnt > 0)
        self.retry_failed_btn.setEnabled(failed_cnt > 0)
        self.clear_completed_btn.setEnabled(done_cnt > 0)

        self._row_widgets.clear()
        clear_layout_safely(self._task_lay)

        if not filtered_tasks:
            empty_card = QFrame(self._task_host)
            empty_card.setObjectName("dbCacheEmptyCard")
            elay = QVBoxLayout(empty_card)
            elay.setContentsMargins(24, 34, 24, 34)
            elay.setSpacing(6)
            title_msg = "暂无本地缓存任务" if not all_tasks else "当前筛选下没有缓存任务"
            sub_msg = (
                "可在聚合视频、精选专线、漫画或详情页点击缓存按钮，文件将保存到上方缓存目录。"
                if not all_tasks
                else "请切换板块或状态筛选条件，查看其它本地缓存任务。"
            )
            empty_title = QLabel(title_msg, empty_card)
            empty_title.setObjectName("dbCacheEmptyTitle")
            empty_title.setTextFormat(Qt.PlainText)
            empty_title.setAlignment(Qt.AlignCenter)
            empty_title.setProperty("role", "strong")
            empty_sub = QLabel(sub_msg, empty_card)
            empty_sub.setObjectName("dbCacheEmptyLabel")
            empty_sub.setTextFormat(Qt.PlainText)
            empty_sub.setWordWrap(True)
            empty_sub.setAlignment(Qt.AlignCenter)
            empty_sub.setProperty("role", "muted")
            elay.addWidget(empty_title)
            elay.addWidget(empty_sub)
            self._task_lay.addWidget(empty_card)
            self._task_lay.addStretch(1)
            return

        for task in filtered_tasks:
            row = self._build_task_row(task)
            self._row_widgets[task.task_id] = row
            self._task_lay.addWidget(row)
        self._task_lay.addStretch(1)

    def _build_task_row(self, task: PortalCacheTask) -> QFrame:
        row = QFrame(self._task_host)
        row.setObjectName("dbCacheTaskRow")
        row.setProperty("taskId", task.task_id)
        row.setContextMenuPolicy(Qt.CustomContextMenu)
        row.customContextMenuRequested.connect(
            lambda pos, tid=task.task_id, r=row: self._on_row_context_menu(r, pos, tid)
        )

        vlay = QVBoxLayout(row)
        vlay.setContentsMargins(12, 10, 12, 10)
        vlay.setSpacing(7)

        # Row 1: section/source badge + title + status badge
        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(6)

        sec_badge = QLabel(_section_display_name(task.section_key), row)
        sec_badge.setObjectName("dbCacheSectionBadge")
        sec_badge.setTextFormat(Qt.PlainText)
        bf = QFont(sec_badge.font())
        bf.setPointSizeF(max(8.0, bf.pointSizeF() - 1.0))
        sec_badge.setFont(bf)
        top.addWidget(sec_badge)

        src_text = _source_display_badge(task.section_key, task.source_key)
        if src_text:
            src_badge = QLabel(src_text, row)
            src_badge.setObjectName("dbCacheSourceBadge")
            src_badge.setTextFormat(Qt.PlainText)
            src_badge.setFont(bf)
            top.addWidget(src_badge)

        title_lbl = _ElidedTextLabel(row, elide_mode=Qt.ElideRight, min_width=120)
        title_lbl.setObjectName("dbCacheTaskTitle")
        tf = QFont(title_lbl.font())
        tf.setWeight(QFont.Weight.DemiBold)
        title_lbl.setFont(tf)
        title_lbl.set_full(str(task.title or task.item_id or task.task_id))
        top.addWidget(title_lbl, 1)

        st_key = str(task.status or "").strip().lower()
        st_kind = _status_badge_kind(st_key)
        st_badge = QLabel(_STATUS_LABELS.get(st_key, st_key or "未知"), row)
        st_badge.setObjectName("dbCacheStatusBadge")
        st_badge.setProperty("statusKind", st_kind)
        st_badge.setTextFormat(Qt.PlainText)
        st_badge.setFont(bf)
        top.addWidget(st_badge)
        vlay.addLayout(top)

        # Row 2: progress bar
        pbar = QProgressBar(row)
        pbar.setObjectName("dbCacheTaskProgress")
        pbar.setProperty("statusKind", st_kind)
        pbar.setRange(0, 100)
        pct_val = 100 if st_key == "completed" else int(round(max(0.0, min(100.0, float(task.progress_pct or 0.0)))))
        pbar.setValue(pct_val)
        pbar.setTextVisible(False)
        pbar.setFixedHeight(6)
        vlay.addWidget(pbar)

        # Row 3: meta telemetry + per-task action buttons
        bottom = QHBoxLayout()
        bottom.setContentsMargins(0, 0, 0, 0)
        bottom.setSpacing(6)

        meta_text, is_err = _format_task_meta(task)
        meta_lbl = _ElidedTextLabel(row, elide_mode=Qt.ElideRight, min_width=120)
        meta_lbl.setObjectName("dbCacheTaskMeta")
        meta_lbl.setProperty("role", "err" if is_err else "muted")
        meta_lbl.setFont(mono_font(8.5))
        meta_lbl.set_full(meta_text)
        bottom.addWidget(meta_lbl, 1)

        tid = task.task_id
        if st_key in ("running", "queued"):
            pause_btn = self._make_row_btn("暂停", "dbCacheRowPauseBtn", "暂停任务", row)
            pause_btn.clicked.connect(lambda _c=False, t=tid: self._on_pause_task(t))
            bottom.addWidget(pause_btn)
        elif st_key == "paused":
            resume_btn = self._make_row_btn("继续", "dbCacheRowResumeBtn", "继续任务", row, tier="primary")
            resume_btn.clicked.connect(lambda _c=False, t=tid: self._on_resume_task(t))
            bottom.addWidget(resume_btn)
        elif st_key in ("failed", "canceled"):
            retry_btn = self._make_row_btn("重试", "dbCacheRowRetryBtn", "重试任务", row, tier="primary")
            retry_btn.clicked.connect(lambda _c=False, t=tid: self._on_retry_task(t))
            bottom.addWidget(retry_btn)
        elif st_key == "completed":
            is_comic = str(task.kind or "").strip().lower() == "comic"
            open_btn = self._make_row_btn(
                "阅读" if is_comic else "播放",
                "dbCacheRowOpenBtn",
                "打开本地阅读" if is_comic else "打开本地播放",
                row,
                tier="primary",
            )
            open_btn.clicked.connect(
                lambda _c=False, sec=task.section_key, src=task.source_key, iid=task.item_id, out=task.output_path: (
                    self.open_item_requested.emit(sec, src, iid, out)
                )
            )
            bottom.addWidget(open_btn)

            reveal_btn = self._make_row_btn("定位文件", "dbCacheRowRevealBtn", "在文件夹中定位", row)
            reveal_btn.clicked.connect(
                lambda _c=False, out=task.output_path: self._on_reveal_task_output(out)
            )
            bottom.addWidget(reveal_btn)

        remove_btn = self._make_row_btn("删除", "dbCacheRowRemoveBtn", "移除任务", row)
        remove_btn.clicked.connect(lambda _c=False, t=tid: self._on_remove_task(t))
        bottom.addWidget(remove_btn)
        vlay.addLayout(bottom)

        return row

    @staticmethod
    def _make_row_btn(
        text: str,
        obj_name: str,
        tooltip: str,
        parent: QWidget,
        *,
        tier: str = "subtle",
    ) -> QPushButton:
        btn = QPushButton(text, parent)
        btn.setObjectName(obj_name)
        btn.setProperty("tier", tier)
        btn.setAutoDefault(False)
        btn.setFixedHeight(26)
        btn.setCursor(Qt.PointingHandCursor)
        btn.setToolTip(tooltip)
        btn.setAccessibleName(text)
        return btn

    # --------------------------------------------------------------- actions

    def _on_pick_directory(self) -> None:
        chosen = pick_portal_cache_directory(self, self._manager, persist=True)
        if not chosen:
            return
        self.output_dir_label.set_full(chosen)
        self._refresh_disk_space(chosen)
        self.directory_changed.emit(chosen)
        self.refresh_now()

    def _on_reveal_task_output(self, output_path: str) -> bool:
        raw = str(output_path or "").strip()
        if raw and open_path_in_explorer(raw):
            return True
        if raw:
            try:
                parent = Path(os.path.normpath(raw)).parent
                if parent.is_dir() and open_path_in_explorer(parent):
                    return True
            except OSError:
                pass
        try:
            fallback_dir = self._manager.effective_output_dir()
            if fallback_dir.is_dir():
                return bool(open_path_in_explorer(fallback_dir))
        except Exception:  # noqa: BLE001
            pass
        return False

    def _on_open_directory(self) -> None:
        target = self._manager.effective_output_dir()
        try:
            target.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        open_path_in_explorer(target)

    def _on_organize_toggled(self, checked: bool) -> None:
        self._manager.update_settings(organize_by_section=bool(checked))

    def _on_save_cover_toggled(self, checked: bool) -> None:
        self._manager.update_settings(save_cover_sidecar=bool(checked))

    def _on_comic_format_changed(self, _index: int) -> None:
        val = str(self.comic_format_combo.currentData() or "cbz")
        self._manager.update_settings(comic_format=val)

    def _on_concurrency_changed(self, _index: int) -> None:
        val = int(self.concurrency_combo.currentData() or 2)
        self._manager.update_settings(max_concurrent_tasks=val)

    def _on_section_filter_changed(self, key: str) -> None:
        self.set_section_filter(key)

    def _on_status_filter_changed(self, key: str) -> None:
        self.set_status_filter(key)

    def _on_pause_all(self) -> None:
        self._manager.pause_all()
        self.refresh_now()

    def _on_resume_all(self) -> None:
        self._manager.resume_all()
        self.refresh_now()

    def _on_retry_failed(self) -> None:
        self._manager.retry_all_failed()
        self.refresh_now()

    def _on_clear_completed(self) -> None:
        self._manager.clear_completed(delete_files=self.delete_files_check.isChecked())
        self.refresh_now()

    def _on_pause_task(self, task_id: str) -> None:
        self._manager.pause_task(task_id)
        self.refresh_now()

    def _on_resume_task(self, task_id: str) -> None:
        self._manager.resume_task(task_id)
        self.refresh_now()

    def _on_retry_task(self, task_id: str) -> None:
        self._manager.retry_task(task_id)
        self.refresh_now()

    def _on_remove_task(self, task_id: str, *, delete_files: bool | None = None) -> None:
        want_del = self.delete_files_check.isChecked() if delete_files is None else bool(delete_files)
        self._manager.remove_task(task_id, delete_files=want_del)
        self.refresh_now()

    def _close_ctx_menu(self) -> None:
        menu = self._ctx_menu
        self._ctx_menu = None
        if menu is not None and _qt_valid(menu):
            try:
                menu.close()
                menu.deleteLater()
            except RuntimeError:
                pass

    def _on_row_context_menu(self, row: QWidget, local_pos: QPoint, task_id: str) -> None:
        if self._shut or not _qt_valid(row):
            return
        self._close_ctx_menu()
        task = self._manager.get_task(task_id)
        if task is None:
            return
        menu = QMenu(self)
        menu.setAttribute(Qt.WA_DeleteOnClose, True)
        self._ctx_menu = menu
        if task.status == "completed" and task.output_path:
            act_open = menu.addAction("阅读" if task.kind == "comic" else "播放")
            act_open.triggered.connect(
                lambda _c=False, t=task: self.open_item_requested.emit(
                    t.section_key, t.source_key, t.item_id, t.output_path
                )
            )
            act_dir = menu.addAction("定位文件")
            act_dir.triggered.connect(lambda _c=False, p=task.output_path: self._on_reveal_task_output(p))
            menu.addSeparator()
        act_rm_rec = menu.addAction("仅移除记录")
        act_rm_rec.triggered.connect(lambda _c=False, tid=task_id: self._on_remove_task(tid, delete_files=False))
        act_rm_all = menu.addAction("删除记录与本地文件")
        act_rm_all.triggered.connect(lambda _c=False, tid=task_id: self._on_remove_task(tid, delete_files=True))

        def _cleanup_on_hide(m: QMenu = menu) -> None:
            if getattr(self, "_ctx_menu", None) is m:
                self._ctx_menu = None
            if _qt_valid(m):
                try:
                    m.deleteLater()
                except RuntimeError:
                    pass

        menu.aboutToHide.connect(_cleanup_on_hide)
        menu.popup(row.mapToGlobal(local_pos))

    # --------------------------------------------------------------- lifecycle

    def shutdown(self) -> None:
        if self._shut:
            return
        self._shut = True
        self._close_ctx_menu()
        try:
            if _qt_valid(self._refresh_timer):
                self._refresh_timer.stop()
        except RuntimeError:
            pass
        self._unbind_manager_listener()
        unbind_theme = self._unbind_theme
        self._unbind_theme = None
        if callable(unbind_theme):
            unbind_theme()
        try:
            self._manager_event_signal.disconnect(self._on_manager_event_gui)
        except (RuntimeError, TypeError):
            pass
        self._row_widgets.clear()
        if _qt_valid(getattr(self, "_task_lay", None)):
            clear_layout_safely(self._task_lay)

    def hideEvent(self, event: QHideEvent) -> None:  # noqa: N802
        self._close_ctx_menu()
        super().hideEvent(event)

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802
        self.shutdown()
        super().closeEvent(event)


DbCacheDrawer = PortalCacheDialog
