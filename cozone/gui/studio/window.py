"""COZONE Studio single-window shell: Top OmniBar, collapsible NavRail, Page Stack, Drawer & Tray."""
from __future__ import annotations

import ctypes
import importlib
import os
import re
import shutil
import sys
import time
import weakref
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import unquote, urlsplit

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPoint, QSize, QTimer, Qt, QUrl, SIGNAL, Signal
from PySide6.QtGui import QCloseEvent, QDragEnterEvent, QDropEvent, QGuiApplication, QIcon, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMenu,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from ... import __version__
from ...core.platform_groups import ALL_NETDISK_SET
from ...core.task_state import FAILED, NEED_LOGIN, NEED_VERIFY, QUEUED, RUNNING
from ...core.search_history_store import (
    SCOPE_LABELS,
    clear_all_workspace_search_history_report,
    shared_search_history_store,
)
from ...core.settings import Settings, app_dir
from . import media_focus as media_focus_mod
from .engine_host import StudioHost
from .media_focus import claim_media_focus, release_media_focus, subscribe_focus_changed
from .motion import (
    FadeSlideStack,
    WindowThemeVeil,
    attach_window_frame_clock,
    motion_enabled,
    stop_animations_for,
    sync_window_motion_policy,
)
from .omnibar import OmniBar, _has_raw_playback_error
from .theme import apply_windows_titlebar, format_shortcut_display, mono_font, studio_theme
from .widgets import (
    AnimatedNavRail,
    ClipboardBar,
    DropZoneOverlay,
    MiniNowPlayingCard,
    NavRailButton,
    NavSectionHeader,
    SlideDrawer,
    StatusBadge,
    ToastBanner,
    _bind_theme_changed,
    studio_confirm,
)

if TYPE_CHECKING:
    from .mini_pill import MiniFloatingPill, QuickHelpOverlay
    from .omnibar import WorkspaceSwitcherPopover
    from .page_capture import CapturePage
    from .page_cinema import CinemaHubPage
    from .page_control_center import ControlCenterPage
    from .page_discover import DiscoverHubPage
    from .page_ebook import EbookHubPage
    from .page_library import LibraryPage
    from .page_live import LiveHubPage
    from .page_sniff import SniffStudioPage
    from .page_subscriptions import SubscriptionsPage
    from .page_transfers import TransfersPage
    from .pip_window import MiniPiPWindow
    from .widgets_palette import GlobalCommandPalette


_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "AccountsDialog": (".accounts_overlay", "AccountsDialog"),
    "CapturePage": (".page_capture", "CapturePage"),
    "CinemaHubPage": (".page_cinema", "CinemaHubPage"),
    "ControlCenterPage": (".page_control_center", "ControlCenterPage"),
    "DiscoverHubPage": (".page_discover", "DiscoverHubPage"),
    "EbookHubPage": (".page_ebook", "EbookHubPage"),
    "LibraryPage": (".page_library", "LibraryPage"),
    "LiveHubPage": (".page_live", "LiveHubPage"),
    "SniffStudioPage": (".page_sniff", "SniffStudioPage"),
    "SubscriptionsPage": (".page_subscriptions", "SubscriptionsPage"),
    "TransfersPage": (".page_transfers", "TransfersPage"),
    "offer_library_restore": ("..library_restore", "offer_library_restore"),
}


def _fmt_bytes(n: float | int | None) -> str:
    if not n:
        return "0"
    val = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if val < 1024:
            return f"{val:.0f}{unit}" if unit == "B" else f"{val:.1f}{unit}"
        val /= 1024.0
    return f"{val:.1f}TB"


fmt_bytes = _fmt_bytes


def _resolve_lazy_export(name: str):
    g = globals()
    if name in g and g[name] is not None:
        return g[name]
    spec = _LAZY_EXPORTS.get(name)
    if spec is not None:
        mod_name, attr_name = spec
        mod = importlib.import_module(mod_name, __package__)
        return getattr(mod, attr_name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __getattr__(name: str):
    return _resolve_lazy_export(name)


_NAV_ITEMS: tuple[tuple[str, str, str], ...] = (
    ("capture", "采集", "plus"),
    ("discover", "全网搜源", "search"),
    ("sniff", "网页嗅探", "globe"),
    ("transfers", "传输", "download"),
    ("subscriptions", "订阅追更", "sync"),
    ("library", "作品库", "grid"),
)

_CINEMA_NAV_ITEMS: tuple[tuple[str, str, str], ...] = (
    ("cinema_discover", "热映片库", "grid"),
    ("cinema_watch", "在线播放", "play"),
    ("cinema_watchlist", "追剧与历史", "star"),
    ("cinema_sources", "免登片源", "layers"),
)

_LIVE_NAV_ITEMS: tuple[tuple[str, str, str], ...] = (
    ("live_home", "频道热播", "radio"),
    ("live_fav", "我的收藏", "star"),
    ("live_sources", "源管理", "layers"),
    ("live_tv", "全球电视", "tv"),
    ("live_radio", "全球电台", "headphones"),
    ("live_webcams", "实景镜头", "globe"),
)

_MUSIC_NAV_ITEMS: tuple[tuple[str, str, str], ...] = (
    ("music_discover", "音乐下载", "download"),
)

_EBOOK_NAV_ITEMS: tuple[tuple[str, str, str], ...] = (
    ("ebook_discover", "聚合书城", "globe"),
    ("ebook_shelf", "离线书架", "bookmark"),
    ("ebook_reader", "正在阅读", "file"),
    ("ebook_sources", "书源与导出", "layers"),
)

_WORKSPACE_RAIL_ITEMS: tuple[tuple[str, str, str, str], ...] = (
    ("cinema", "影院", "影院", "film"),
    ("live", "直播", "直播", "tv"),
    ("music", "音乐", "音乐", "music"),
    ("grab", "采集", "采集", "download"),
    ("ebook", "电子书", "电子书", "book"),
)

_SUB_NAV_SECTION_TITLES: dict[str, str] = {
    "cinema": "影院分类",
    "live": "直播分类",
    "music": "音乐空间",
    "grab": "采集视图",
    "ebook": "书库视图",
}

_SHORT_NAV_LABELS: dict[str, str] = {
    "cinema_discover": "片库",
    "cinema_watch": "播放",
    "cinema_watchlist": "追剧",
    "cinema_sources": "片源",
    "live_home": "频道",
    "live_fav": "收藏",
    "live_sources": "源",
    "live_tv": "电视",
    "live_radio": "电台",
    "live_webcams": "实景",
    "music_discover": "下载",
    "music_cnhifi": "下载",
    "music_player": "下载",
    "music_library": "下载",
    "music_sources": "下载",
    "ebook_discover": "书城",
    "ebook_shelf": "书架",
    "ebook_reader": "阅读",
    "ebook_sources": "书源",
    "capture": "采集",
    "discover": "搜源",
    "sniff": "嗅探",
    "transfers": "传输",
    "subscriptions": "订阅",
    "library": "作品",
    "control": "设置",
}
_GRAB_NAV_KEYS: frozenset[str] = frozenset(k for k, _l, _i in _NAV_ITEMS)
_CINEMA_NAV_KEYS: frozenset[str] = frozenset(k for k, _l, _i in _CINEMA_NAV_ITEMS)
_LIVE_NAV_KEYS: frozenset[str] = frozenset(k for k, _l, _i in _LIVE_NAV_ITEMS)
_MUSIC_NAV_KEYS: frozenset[str] = frozenset(k for k, _l, _i in _MUSIC_NAV_ITEMS)
_EBOOK_NAV_KEYS: frozenset[str] = frozenset(k for k, _l, _i in _EBOOK_NAV_ITEMS)
_DROPPED_EBOOK_EXTS: frozenset[str] = frozenset({
    ".epub",
    ".pdf",
    ".txt",
    ".mobi",
    ".azw3",
    ".fb2",
})
_LOCAL_CINEMA_VIDEO_EXTS: frozenset[str] = frozenset({
    ".mp4",
    ".mov",
    ".m4v",
    ".webm",
    ".mkv",
    ".flv",
    ".ts",
    ".avi",
    ".wmv",
    ".3gp",
    ".ogv",
    ".mpeg",
    ".mpg",
})
_NATURAL_SORT_RE = re.compile(r"(\d+)")
_LOCAL_PROGRESS_RESUME_MIN_MS: int = 2000
_MAX_LOCAL_SIBLING_EPISODES: int = 500
_LAZY_PAGE_KEYS: frozenset[str] = frozenset(
    {"capture", "transfers", "discover", "sniff", "subscriptions", "library", "control"}
)
_OMNIBAR_DIRECT_RESUME_SIGNALS: tuple[str, ...] = (
    "direct_resume_requested",
    "resume_direct_requested",
    "resume_latest_requested",
    "quick_resume_requested",
    "split_resume_requested",
)
_RAIL_BTN_H_COLLAPSED: int = 42
_RAIL_BTN_H_EXPANDED: int = 36

_KEY_PRESS = QEvent.KeyPress
_KEY_RELEASE = QEvent.KeyRelease

_MEDIA_KEY_ACTIONS: dict[int, str] = {
    int(Qt.Key_MediaTogglePlayPause): "toggle_play",
    int(Qt.Key_MediaPlay): "play",
    int(Qt.Key_MediaPause): "pause",
    int(Qt.Key_MediaNext): "next",
    int(Qt.Key_MediaPrevious): "previous",
    int(Qt.Key_MediaStop): "stop",
    int(Qt.Key_VolumeMute): "toggle_mute",
}


try:
    import shiboken6 as _shiboken6
except Exception:  # pragma: no cover
    _shiboken6 = None


def _qt_valid(obj: object | None) -> bool:
    if obj is None:
        return False
    if _shiboken6 is not None:
        try:
            return bool(_shiboken6.isValid(obj))
        except Exception:
            return False
    return True


def _qevent_cpp_ptr(event: QEvent) -> int:
    if _shiboken6 is not None:
        try:
            ptrs = _shiboken6.getCppPointer(event)
            if ptrs:
                return int(ptrs[0])
        except Exception:
            pass
    return id(event)


def _natural_episode_sort_key(path: Path) -> tuple[tuple[tuple[int, object], ...], str, str]:
    """Natural sort key for sibling video filenames (``1, 2, ..., 10``, ``E01..E12``)."""
    stem = path.stem or path.name
    parts = tuple(
        (0, int(tok)) if tok.isdigit() else (1, tok.casefold())
        for tok in _NATURAL_SORT_RE.split(stem)
        if tok
    )
    return (parts, path.suffix.casefold(), path.name.casefold())


def _local_file_to_url(path: Path) -> str:
    """Convert a resolved local file path to a ``file:///`` URL via ``QUrl.fromLocalFile``."""
    return QUrl.fromLocalFile(str(path.resolve())).toString(
        QUrl.ComponentFormattingOption.FullyEncoded
    )


def _file_url_to_local_path(raw: str) -> str:
    """Decode a ``file:`` URL back to a normalized local filesystem path (or ``""`` for non-file URLs)."""
    text = str(raw or "").strip()
    if not text or not text.lower().startswith("file:"):
        return ""
    from urllib.request import url2pathname

    q = QUrl(text)
    if q.isLocalFile():
        host = str(q.host() or "").strip()
        if host.lower() == "localhost":
            parsed = urlsplit(text)
            local = url2pathname(unquote(parsed.path or ""))
        else:
            local = q.toLocalFile()
        if local:
            return os.path.normpath(local)
    parsed = urlsplit(text)
    if parsed.scheme.lower() == "file":
        local = url2pathname(unquote(parsed.path or ""))
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            local = f"//{parsed.netloc}{local}"
        if local:
            return os.path.normpath(local)
    return ""


def _label_sibling_video_paths(videos: list[Path], target: Path) -> list[tuple[str, Path]]:
    """Build concise, collision-free episode labels for naturally sorted sibling videos."""
    if len(videos) <= 1:
        return [(target.name, videos[0])] if videos else []
    stems = [p.stem or p.name for p in videos]
    from ...core.cinema_models import extract_episode_number

    extracted = [extract_episode_number(s) for s in stems]
    non_none = [n for n in extracted if n is not None]
    has_num_collision = len(non_none) != len(set(non_none))
    is_monotonic = all(non_none[i] < non_none[i + 1] for i in range(len(non_none) - 1))
    has_stem_collision = len({s.casefold() for s in stems}) != len(stems)
    if not has_num_collision and not has_stem_collision and is_monotonic:
        return [(stems[i], videos[i]) for i in range(len(videos))]
    width = max(2, len(str(len(videos))))
    out: list[tuple[str, Path]] = []
    for idx, p in enumerate(videos):
        base = p.name if has_stem_collision else stems[idx]
        out.append((f"第{idx + 1:0{width}d}集 {base}", p))
    return out


def _scan_sibling_local_videos(fp: Path) -> tuple[list[tuple[str, Path]], int]:
    """Scan ``fp.parent`` for all sibling video files, sort naturally, and locate ``fp``."""
    target = fp.resolve()
    target_norm = os.path.normcase(os.path.abspath(str(target)))
    by_norm: dict[str, Path] = {}
    folder = target.parent
    if folder.is_dir():
        try:
            with os.scandir(folder) as it:
                for entry in it:
                    try:
                        if not entry.is_file():
                            continue
                    except OSError:
                        continue
                    ext = os.path.splitext(entry.name)[1].lower()
                    if ext not in _LOCAL_CINEMA_VIDEO_EXTS:
                        continue
                    if entry.name.lower().endswith(".og-audio" + ext):
                        continue
                    try:
                        cand = Path(entry.path).resolve()
                    except OSError:
                        continue
                    norm = os.path.normcase(os.path.abspath(str(cand)))
                    by_norm.setdefault(norm, cand)
        except OSError:
            pass
    by_norm.setdefault(target_norm, target)
    videos = sorted(by_norm.values(), key=_natural_episode_sort_key)
    active_idx = 0
    for idx, cand in enumerate(videos):
        if os.path.normcase(os.path.abspath(str(cand))) == target_norm:
            active_idx = idx
            break
    if len(videos) > _MAX_LOCAL_SIBLING_EPISODES:
        half = _MAX_LOCAL_SIBLING_EPISODES // 2
        start = max(0, min(active_idx - half, len(videos) - _MAX_LOCAL_SIBLING_EPISODES))
        videos = videos[start : start + _MAX_LOCAL_SIBLING_EPISODES]
        active_idx -= start
    return _label_sibling_video_paths(videos, target), active_idx


def _collect_local_video_episodes(fp: Path) -> tuple[list[tuple[str, Path]], int]:
    """Collect naturally sorted sibling video episodes, delegating to ``page_library`` when available."""
    target = fp.resolve()
    target_norm = os.path.normcase(os.path.abspath(str(target)))
    collect_fn = None
    try:
        from . import page_library as _pl_mod

        collect_fn = getattr(_pl_mod, "collect_sibling_video_episodes", None)
    except (ImportError, AttributeError):
        collect_fn = None

    if callable(collect_fn):
        try:
            raw_eps, raw_idx = collect_fn(target)
            cleaned: list[tuple[str, Path]] = []
            seen_norms: set[str] = set()
            for pair in raw_eps or ():
                if not isinstance(pair, (tuple, list)) or len(pair) < 2:
                    continue
                lbl = str(pair[0] or "").strip()
                cand_p = Path(pair[1]).resolve()
                if not cand_p.is_file():
                    continue
                if cand_p.name.lower().endswith(".og-audio" + cand_p.suffix.lower()):
                    continue
                norm = os.path.normcase(os.path.abspath(str(cand_p)))
                if norm in seen_norms:
                    continue
                seen_norms.add(norm)
                cleaned.append((lbl or cand_p.stem or cand_p.name, cand_p))
            if cleaned:
                found_idx = -1
                for idx, (_lbl, cand_p) in enumerate(cleaned):
                    if os.path.normcase(os.path.abspath(str(cand_p))) == target_norm:
                        found_idx = idx
                        break
                if found_idx < 0 and isinstance(raw_idx, int) and 0 <= raw_idx < len(cleaned):
                    if os.path.normcase(os.path.abspath(str(cleaned[raw_idx][1]))) == target_norm:
                        found_idx = raw_idx
                if found_idx >= 0:
                    if len(cleaned) == 1:
                        return [(target.name, cleaned[0][1])], 0
                    from ...core.cinema_models import extract_episode_number

                    lbls = [lbl for lbl, _p in cleaned]
                    nums = [extract_episode_number(s) for s in lbls]
                    non_none = [n for n in nums if n is not None]
                    has_collision = len(non_none) != len(set(non_none)) or len({s.casefold() for s in lbls}) != len(lbls)
                    is_mono = all(non_none[i] < non_none[i + 1] for i in range(len(non_none) - 1))
                    if has_collision or not is_mono:
                        return _label_sibling_video_paths([p for _lbl, p in cleaned], target), found_idx
                    return cleaned, found_idx
        except (OSError, TypeError, ValueError, RuntimeError):
            pass
    return _scan_sibling_local_videos(target)


class GlobalMediaKeyFilter(QObject):
    """Lightweight event filter dispatching hardware media keys to media_focus."""

    def __init__(self, window: StudioWindow):
        super().__init__(window)
        self._window = window
        self._installed_app: QCoreApplication | None = None
        self._installed_win = False
        self._prop_state: tuple[weakref.ref[QWidget], int, int] | None = None

    def install(self) -> None:
        app = QApplication.instance()
        if app is not None:
            if self._installed_app is not app:
                if self._installed_app is not None:
                    try:
                        self._installed_app.removeEventFilter(self)
                    except RuntimeError:
                        pass
                app.installEventFilter(self)
                self._installed_app = app
            return
        if not self._installed_win and self._window is not None:
            self._window.installEventFilter(self)
            self._installed_win = True

    def uninstall(self) -> None:
        self._prop_state = None
        if self._installed_app is not None:
            try:
                self._installed_app.removeEventFilter(self)
            except RuntimeError:
                pass
            self._installed_app = None
        if self._installed_win and self._window is not None:
            try:
                self._window.removeEventFilter(self)
            except RuntimeError:
                pass
            self._installed_win = False

    def _should_intercept_target(self, watched: object) -> bool:
        win = self._window
        if win is None or getattr(win, "_shut", False):
            return False
        if watched is win or watched is self._installed_app:
            return True
        if not isinstance(watched, QWidget):
            return False
        top = watched.window()
        if top is win:
            return True
        if top is getattr(win, "_mini_pill", None) or top is getattr(win, "_pip_window", None):
            return top is not None
        if top is not None and top.objectName() in ("dbPlayerWindow", "javdbPlayerWindow"):
            parent_ref = getattr(top, "_parent_ref", None)
            owner_win = parent_ref() if callable(parent_ref) else getattr(top, "_parent_window", None)
            return owner_win is None or owner_win is win
        if top is not None and top.parentWidget() is win:
            return True
        return False

    def _record_propagation_origin(self, watched: object, key_code: int, cpp_ptr: int) -> None:
        if isinstance(watched, QWidget) and not watched.isWindow():
            self._prop_state = (weakref.ref(watched), key_code, cpp_ptr)
        else:
            self._prop_state = None

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802
        ev_type = event.type()
        if ev_type != _KEY_PRESS:
            if self._prop_state is not None and ev_type == _KEY_RELEASE:
                self._prop_state = None
            return False
        if not isinstance(watched, QWidget) and watched is not self._installed_app:
            return False
        key_fn = getattr(event, "key", None)
        if not callable(key_fn):
            return False
        key_code = int(key_fn())
        cpp_ptr = _qevent_cpp_ptr(event)
        if self._prop_state is not None and isinstance(watched, QWidget):
            orig_ref, orig_key, orig_ptr = self._prop_state
            orig_leaf = orig_ref()
            if (
                orig_leaf is not None
                and watched is not orig_leaf
                and watched.isAncestorOf(orig_leaf)
                and key_code == orig_key
                and cpp_ptr == orig_ptr
            ):
                if watched.isWindow():
                    self._prop_state = None
                return False
            self._prop_state = None
        if not self._should_intercept_target(watched):
            return False
        if hasattr(event, "isAutoRepeat") and event.isAutoRepeat():
            self._record_propagation_origin(watched, key_code, cpp_ptr)
            return False
        action = _MEDIA_KEY_ACTIONS.get(key_code)
        if not action:
            return False
        if action == "play":
            nvk_fn = getattr(event, "nativeVirtualKey", None)
            if callable(nvk_fn) and int(nvk_fn() or 0) == 0xB3:
                action = "toggle_play"
        dispatch_fn = getattr(media_focus_mod, "dispatch_media_action", None)
        if not callable(dispatch_fn):
            return False
        owner_fn = getattr(media_focus_mod, "active_media_owner", None)
        active_owner = owner_fn() if callable(owner_fn) else None
        handled = bool(dispatch_fn(action))
        if not handled and action == "play" and active_owner is not None:
            handled = bool(dispatch_fn("toggle_play"))
        if handled or active_owner is not None:
            self._prop_state = None
            accept_fn = getattr(event, "accept", None)
            if callable(accept_fn):
                accept_fn()
            return True
        self._record_propagation_origin(watched, key_code, cpp_ptr)
        return False


def desktop_entry_message(previous, result, version: str, folder) -> str:
    """Toast text after a start: an update and / or a repaired desktop shortcut, with the program folder."""
    parts: list[str] = []
    prev_ver = str((previous or {}).get("version") or "") if isinstance(previous, dict) else ""
    if prev_ver and prev_ver != version:
        parts.append(f"已更新到 v{version}")
    action = str(getattr(result, "action", "") or "")
    if action in ("create", "repair"):
        parts.append("桌面已添加快捷方式" if action == "create" else "桌面快捷方式已修复")
    elif action == "failed" and prev_ver and prev_ver != version:
        parts.append("桌面快捷方式未能创建")
    if not parts:
        return ""
    return "，".join(parts) + f"。程序位置：{folder}"


class StudioWindow(QMainWindow):
    """Main unified COZONE Studio shell uniting all 22 platforms and workflows cleanly."""

    _bridge_takeover_signal = Signal(object)
    _bridge_admit_signal = Signal(str, str)
    _lan_invoke_signal = Signal(object)

    def __init__(self, settings: Settings, *, start_in_tray: bool = False, resume_restored: bool = False,
                 parent: QWidget | None = None):
        try:
            QCoreApplication.setAttribute(Qt.ApplicationAttribute.AA_DontCreateNativeWidgetSiblings, True)
        except Exception:
            pass
        super().__init__(parent)
        self.s = settings
        self._start_in_tray = bool(start_in_tray)
        self._force_quit = False
        self._shut = False
        self._closing = False
        self._db_portal: QWidget | None = None
        self._portal_shell_takeover: bool = False
        self._portal_takeover_state: dict[str, bool] = {}
        self._raising_db_portal: bool = False
        self._pending_hide_portal_close: bool = False
        self._portal_guarded_overlays: tuple[QWidget, ...] = ()
        self._rail_collapsed = False
        self._user_rail_override: bool | None = None
        self._current_workspace = "cinema"
        self._workspace_last_page: dict[str, str] = {
            "cinema": "cinema_discover",
            "grab": "capture",
            "live": "live_home",
            "music": "music_discover",
            "ebook": "ebook_discover",
        }
        self._current_page = "cinema_discover"
        self.page_cinema: CinemaHubPage | None = None
        self.page_live: LiveHubPage | None = None
        self.page_music = None
        self._page_ebook: EbookHubPage | None = None
        self._page_capture: CapturePage | None = None
        self._page_transfers: TransfersPage | None = None
        self._page_discover: DiscoverHubPage | None = None
        self._page_sniff: SniffStudioPage | None = None
        self._page_subscriptions: SubscriptionsPage | None = None
        self._page_library: LibraryPage | None = None
        self._page_control: ControlCenterPage | None = None
        self._cmd_palette: GlobalCommandPalette | None = None
        self._quick_help: QuickHelpOverlay | None = None
        self._workspace_popover: WorkspaceSwitcherPopover | None = None
        self._mini_pill: MiniFloatingPill | None = None
        self._pip_window: MiniPiPWindow | None = None
        self._auto_pip_active: bool = False
        self._auto_pip_workspace: str = ""
        self._pip_user_closed_ws: str = ""
        self._pip_user_closed_gen: int | None = None
        self._omnibar_direct_resume_wired: set[tuple[int, str]] = set()
        self._transfers_pause_sync_bound: bool = False
        self._local_playback_store = None
        self._cinema_progress_bound_ids: set[int] = set()
        self._unsub_media_focus = None
        self._bridge_bound_port: int = 0
        self._bridge_token: str = ""
        self._bridge_active: bool = False
        self._cinema_fullscreen = False
        self._live_fullscreen = False
        self._ebook_fullscreen = False
        self._db_fullscreen = False
        self._live_restore_pending = False
        self._live_radio_keep_alive = False
        self._pre_fs_maximized = False
        self._nav_buttons: dict[str, NavRailButton] = {}
        self._nav_labels: dict[str, str] = {}
        self._ws_rail_buttons: dict[str, NavRailButton] = {}
        self._ws_rail_labels: dict[str, str] = {}
        self._tray: QSystemTrayIcon | None = None
        self._tray_menu: QMenu | None = None
        self._tray_hinted = False
        self._latest_app_release = None
        self._app_update_badge_active = False
        self._app_update_worker = None
        self._active_app_update_dialog = None
        self._auto_prompted_update_version = ""
        self._net_recovery_worker = None
        self._cached_lib_new: int = 0
        win_dict = self.__dict__

        def _release_workers_on_destroy(*_args) -> None:
            from ..qthreads import disconnect_all, release

            for key in (
                "_clip_probe_worker",
                "_app_update_worker",
                "_net_recovery_worker",
                "_desktop_entry_worker",
                "_disk_worker",
            ):
                wk = win_dict.pop(key, None)
                if wk is not None:
                    try:
                        wk.cancel()
                        disconnect_all(wk.done)
                        release(wk)
                    except Exception:
                        pass

        self.destroyed.connect(_release_workers_on_destroy)
        self._cached_kw_new: int = 0
        self._disk_sample_at: float = 0.0
        self._disk_sample_gen: int = 0
        self._disk_worker = None
        self._pending_refresh_page: str = ""
        self._page_refresh_timer = QTimer(self)
        self._page_refresh_timer.setSingleShot(True)
        self._page_refresh_timer.setInterval(0)
        self._page_refresh_timer.timeout.connect(self._run_scheduled_page_refresh)
        self._nav_icon_cache: dict[int, tuple[tuple[str, str], str, str]] = {}
        self._defer_nav_icon_refresh: bool = False

        self.setObjectName("ogStudio")
        self.setWindowTitle("COZONE")
        self.resize(1260, 830)
        self.setMinimumSize(940, 620)
        self.setAcceptDrops(True)

        # Frameless integrated titlebar on real Windows desktop (native Snap/Shadow via Win32 DWM)
        app_inst = QGuiApplication.instance()
        plat_name = app_inst.platformName().lower() if app_inst is not None else ""
        self._frameless = (
            sys.platform == "win32"
            and plat_name == "windows"
            and os.environ.get("OG_NATIVE_TITLEBAR") != "1"
        )
        self._dwm_styled = False
        if self._frameless:
            self.setWindowFlags(
                Qt.Window
                | Qt.FramelessWindowHint
                | Qt.WindowMinMaxButtonsHint
                | Qt.WindowSystemMenuHint
            )

        # Ensure Studio 4.0 full appearance tokens (theme + accent + density + scale + motion feel) are active cleanly
        _mmode = str(getattr(settings, "motion_mode", "system") or "system")
        _mfeel = "reduced" if _mmode == "reduced" else ("snappy" if _mmode == "snappy" else "fluid")
        studio_theme.apply(
            getattr(settings, "theme", "obsidian"),
            accent=getattr(settings, "ui_accent", "cobalt"),
            density=getattr(settings, "ui_density", "comfortable"),
            scale=int(getattr(settings, "ui_scale", 100) or 100),
            reduced_motion=(_mmode == "reduced"),
            motion_feel=_mfeel,
        )

        # Core shared FrameClock + headless engine host
        self.frame_clock = attach_window_frame_clock(self, settings)
        self.host = StudioHost(
            settings,
            start_in_tray=start_in_tray,
            resume_restored=resume_restored,
            parent=self,
        )
        self.sched = self.host.sched

        # Root container
        self._central = QWidget(self)
        self.setCentralWidget(self._central)
        root_lay = QVBoxLayout(self._central)
        root_lay.setContentsMargins(0, 0, 0, 0)
        root_lay.setSpacing(0)

        # 1. Top OmniBar (with integrated frameless window buttons when active)
        self.omnibar = OmniBar(self.host, self._central)
        self.omnibar.set_frameless_controls(self._frameless)
        root_lay.addWidget(self.omnibar)

        # 2. Body split: Collapsible AnimatedNavRail + FadeSlideStack Main Stage
        body = QWidget(self._central)
        self._body = body
        body_lay = QHBoxLayout(body)
        body_lay.setContentsMargins(0, 0, 0, 0)
        body_lay.setSpacing(0)

        self.nav_rail = AnimatedNavRail(body)
        self.nav_rail.setFixedWidth(68)
        self._nav_lay = QVBoxLayout(self.nav_rail)
        nav_lay = self._nav_lay
        nav_lay.setContentsMargins(8, 10, 8, 10)
        nav_lay.setSpacing(4)

        # Grouped scrollable primary/sub-navigation container above pinned system footer
        self._nav_scroll = QScrollArea(self.nav_rail)
        self._nav_scroll.setObjectName("studioNavScroll")
        self._nav_scroll.setFrameShape(QFrame.NoFrame)
        self._nav_scroll.setWidgetResizable(True)
        self._nav_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._nav_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self._nav_scroll.setFocusPolicy(Qt.NoFocus)
        self._nav_scroll.viewport().setAutoFillBackground(False)
        self._nav_scroll.setStyleSheet(
            "QScrollArea#studioNavScroll, QScrollArea#studioNavScroll > QWidget > QWidget {"
            " background: transparent; border: none; }"
            "QScrollArea#studioNavScroll QScrollBar:vertical {"
            " width: 4px; margin: 0px; background: transparent; }"
        )
        self._nav_scroll_host = QWidget(self._nav_scroll)
        self._nav_scroll_host.setAutoFillBackground(False)
        self._nav_upper_lay = QVBoxLayout(self._nav_scroll_host)
        upper_lay = self._nav_upper_lay
        upper_lay.setContentsMargins(0, 0, 0, 0)
        upper_lay.setSpacing(4)

        # Always-visible 5-workspace primary switcher at top of NavRail
        for ws_idx, (ws_key, ws_full, ws_short, ws_icon) in enumerate(_WORKSPACE_RAIL_ITEMS, 1):
            wbtn = NavRailButton(f"  {ws_full}", self._nav_scroll_host)
            wbtn.set_nav_tier("primary")
            wbtn.setCheckable(True)
            wbtn.setFixedHeight(_RAIL_BTN_H_COLLAPSED)
            wbtn.setIconSize(QSize(18, 18))
            wbtn.setCursor(Qt.PointingHandCursor)
            ws_tip = (
                format_shortcut_display(f"切换到 {ws_full}（Ctrl+Shift+{ws_idx}）")
                if sys.platform == "darwin"
                else f"切换到 {ws_full}"
            )
            wbtn.setToolTip(ws_tip)
            wbtn.set_short_label(ws_short)
            wbtn.setProperty("_icon_name", ws_icon)
            wbtn.clicked.connect(lambda _c=False, w=ws_key: self.switch_workspace(w))
            upper_lay.addWidget(wbtn)
            self._ws_rail_buttons[ws_key] = wbtn
            self._ws_rail_labels[ws_key] = ws_full

        sub_nav_hdr = NavSectionHeader(_SUB_NAV_SECTION_TITLES["cinema"], self._nav_scroll_host)
        self._sub_nav_hdr = sub_nav_hdr
        self._ws_rail_div = sub_nav_hdr
        upper_lay.addWidget(sub_nav_hdr)

        for key, label, icon_name in _NAV_ITEMS:
            btn = NavRailButton(f"  {label}", self._nav_scroll_host)
            btn.set_nav_tier("secondary")
            btn.setCheckable(True)
            btn.setFixedHeight(_RAIL_BTN_H_COLLAPSED)
            btn.setIconSize(QSize(18, 18))
            btn.setCursor(Qt.PointingHandCursor)
            btn.setToolTip(label)
            btn.set_short_label(_SHORT_NAV_LABELS.get(key, label[:2]))
            btn.clicked.connect(lambda _c=False, k=key: self._on_nav_button_clicked(k))
            upper_lay.addWidget(btn)
            self._nav_buttons[key] = btn
            self._nav_labels[key] = label
            btn.setProperty("_icon_name", icon_name)

        for items in (_CINEMA_NAV_ITEMS, _LIVE_NAV_ITEMS, _MUSIC_NAV_ITEMS, _EBOOK_NAV_ITEMS):
            for key, label, icon_name in items:
                btn = NavRailButton(f"  {label}", self._nav_scroll_host)
                btn.set_nav_tier("secondary")
                btn.setCheckable(True)
                btn.setFixedHeight(_RAIL_BTN_H_COLLAPSED)
                btn.setIconSize(QSize(18, 18))
                btn.setCursor(Qt.PointingHandCursor)
                btn.setToolTip(label)
                btn.set_short_label(_SHORT_NAV_LABELS.get(key, label[:2]))
                btn.clicked.connect(lambda _c=False, k=key: self._on_nav_button_clicked(k))
                btn.hide()
                upper_lay.addWidget(btn)
                self._nav_buttons[key] = btn
                self._nav_labels[key] = label
                btn.setProperty("_icon_name", icon_name)

        # Hidden legacy quick cycle button kept for compatibility with external callers/tests
        self.ws_quick_btn = NavRailButton("  切换工作区", self._nav_scroll_host)
        self.ws_quick_btn.setFixedHeight(_RAIL_BTN_H_COLLAPSED)
        self.ws_quick_btn.setIconSize(QSize(18, 18))
        self.ws_quick_btn.setCursor(Qt.PointingHandCursor)
        self.ws_quick_btn.setToolTip("切换工作区")
        self.ws_quick_btn.set_short_label("采集")
        self.ws_quick_btn.setProperty("_icon_name", "download")
        self.ws_quick_btn.clicked.connect(self._cycle_workspace)
        self.ws_quick_btn.hide()
        upper_lay.addWidget(self.ws_quick_btn)

        upper_lay.addStretch(1)
        self._nav_scroll.setWidget(self._nav_scroll_host)
        self._nav_scroll.verticalScrollBar().valueChanged.connect(
            lambda _v=0: self.nav_rail.set_active_button(
                self._nav_buttons.get(self._current_page),
                animate=False,
            )
        )
        nav_lay.addWidget(self._nav_scroll, 1)

        # Subtle group divider separating primary workspace from pinned system tools
        rail_div = QFrame(self.nav_rail)
        rail_div.setObjectName("studioDialogDivider")
        rail_div.setFixedHeight(1)
        self._rail_div = rail_div
        nav_lay.addWidget(rail_div)

        # Persistent Mini-Now-Playing Pill when Music is playing/loaded outside Discover Music
        self.mini_player = MiniNowPlayingCard(self.nav_rail)
        nav_lay.addWidget(self.mini_player)

        # Disk storage summary capsule inside NavRail footer
        self.disk_card = QFrame(self.nav_rail)
        self.disk_card.setObjectName("studioSurfaceCard")
        dc_lay = QVBoxLayout(self.disk_card)
        dc_lay.setContentsMargins(10, 8, 10, 8)
        dc_lay.setSpacing(5)
        self.disk_lbl = QLabel("可用空间计算中…", self.disk_card)
        self.disk_lbl.setFont(mono_font(8.2))
        self.disk_lbl.setProperty("role", "subtle")
        self.disk_bar = QProgressBar(self.disk_card)
        self.disk_bar.setFixedHeight(4)
        self.disk_bar.setTextVisible(False)
        self.disk_bar.setRange(0, 100)
        dc_lay.addWidget(self.disk_lbl)
        dc_lay.addWidget(self.disk_bar)
        nav_lay.addWidget(self.disk_card)

        # Online App Update modal trigger (GitHub Releases) — always visible in left rail
        self.app_update_btn = NavRailButton("  检查更新", self.nav_rail)
        self.app_update_btn.set_nav_tier("utility")
        self.app_update_btn.setFixedHeight(_RAIL_BTN_H_COLLAPSED)
        self.app_update_btn.setIconSize(QSize(18, 18))
        self.app_update_btn.setCursor(Qt.PointingHandCursor)
        self.app_update_btn.set_short_label("更新")
        self.app_update_btn.setProperty("_icon_name", "upgrade")
        self.app_update_btn.setToolTip("检查更新")
        self.app_update_btn.clicked.connect(self.open_app_update_dialog)
        nav_lay.addWidget(self.app_update_btn)

        # Accounts & Members modal trigger (single global entry)
        self.accounts_btn = NavRailButton("  账号与会员", self.nav_rail)
        self.accounts_btn.set_nav_tier("utility")
        self.accounts_btn.setFixedHeight(_RAIL_BTN_H_COLLAPSED)
        self.accounts_btn.setIconSize(QSize(18, 18))
        self.accounts_btn.setCursor(Qt.PointingHandCursor)
        self.accounts_btn.setToolTip("账号与会员中心")
        self.accounts_btn.set_short_label("账号")
        self.accounts_btn.clicked.connect(lambda: self.open_accounts())
        self.accounts_btn.setProperty("_icon_name", "user")
        nav_lay.addWidget(self.accounts_btn)

        # Control Center nav item
        ctrl_btn = NavRailButton("  控制中心", self.nav_rail)
        ctrl_btn.set_nav_tier("utility")
        ctrl_btn.setCheckable(True)
        ctrl_btn.setFixedHeight(_RAIL_BTN_H_COLLAPSED)
        ctrl_btn.setIconSize(QSize(18, 18))
        ctrl_btn.setCursor(Qt.PointingHandCursor)
        ctrl_tip = format_shortcut_display("控制中心（Ctrl+7）") if sys.platform == "darwin" else "控制中心"
        ctrl_btn.setToolTip(ctrl_tip)
        ctrl_btn.set_short_label("设置")
        ctrl_btn.clicked.connect(lambda: self.switch_page("control"))
        ctrl_btn.setProperty("_icon_name", "settings")
        nav_lay.addWidget(ctrl_btn)
        self._nav_buttons["control"] = ctrl_btn
        self._nav_labels["control"] = "控制中心"

        body_lay.addWidget(self.nav_rail)

        # Main workspace crossfade stack (off-screen pages hydrate lazily via @property)
        self.stack = FadeSlideStack(body)
        self._pages: dict[str, QWidget] = {}

        body_lay.addWidget(self.stack, 1)
        root_lay.addWidget(body, 1)

        # 3. Overlays anchored inside central widget (heavy overlays hydrate lazily via @property)
        self.popover = self.omnibar.attach_popover(self._central)
        self.drawer = SlideDrawer(self._central, width=420)
        self.toast = ToastBanner(self._central)
        self.clip_bar = ClipboardBar(self._central)
        self.drop_overlay = DropZoneOverlay(self._central)
        self._theme_veil = WindowThemeVeil(self._central)
        self._portal_guarded_overlays = (
            self.popover,
            self.drawer,
            self.toast,
            self.clip_bar,
            self.drop_overlay,
        )
        for ov in self._portal_guarded_overlays:
            ov.installEventFilter(self)

        self._wire_signals()
        self._setup_shortcuts()
        self._setup_tray()
        self._media_key_filter = GlobalMediaKeyFilter(self)
        self._media_key_filter.install()
        self.destroyed.connect(lambda _obj=None, flt=self._media_key_filter: flt.uninstall())
        self._macos_dock_handler = None
        if sys.platform == "darwin":
            from ..app import install_macos_dock_handler

            qapp_inst = QApplication.instance()
            if isinstance(qapp_inst, QApplication):
                self._macos_dock_handler = install_macos_dock_handler(
                    qapp_inst,
                    self,
                    start_in_tray=self._start_in_tray,
                )
        self._setup_browser_bridge()
        self._setup_net_recovery()
        self._defer_nav_icon_refresh = True
        try:
            self.omnibar.set_nav_rail_visible(True)
            self._set_rail_collapsed(True)
            self.switch_workspace("cinema", target_page="cinema_discover")
        finally:
            self._defer_nav_icon_refresh = False
        self._refresh_nav_icons()
        self._refresh_lib_badge_cache()
        self._refresh_kw_badge_cache()
        self._refresh_shell_badges()
        self._unreg_update_drain = None
        QTimer.singleShot(500, self, self._register_update_drain_hook)
        if self._should_check_app_updates():
            QTimer.singleShot(1800, self, self._start_background_app_update_check)

    def _register_update_drain_hook(self) -> None:
        if self._shut or getattr(self, "_closing", False) or not _qt_valid(self):
            return
        if self._unreg_update_drain is not None:
            return
        from ...core.app_updater import register_pre_update_drain_hook

        self._unreg_update_drain = register_pre_update_drain_hook(self._drain_before_update_handoff)

    # ------------------------------------------------------------------ cold-start lazy page & overlay hydration
    @property
    def page_capture(self) -> CapturePage:
        if self._page_capture is None:
            cls = globals().get("CapturePage")
            if cls is None:
                from .page_capture import CapturePage as cls
            pg = cls(self.host, self.stack)
            pg.submitted.connect(lambda: self.switch_page("transfers"))
            pg.open_accounts_requested.connect(self.open_accounts)
            pg.scrape_web_requested.connect(self._open_web_scrape_dialog)
            pg.open_bulk_batches_requested.connect(
                lambda: (self.switch_page("transfers"), self.page_transfers.switch_sub("bulk"))
            )
            pg.open_bt_settings.connect(
                lambda: (self.switch_page("control"), self.page_control.select_tab("engines"))
            )
            if hasattr(pg, "open_network_settings"):
                pg.open_network_settings.connect(
                    lambda: (self.switch_page("control"), self.page_control.select_tab("network"))
                )
            self.stack.addWidget(pg)
            self._pages["capture"] = pg
            self._page_capture = pg
        return self._page_capture

    @page_capture.setter
    def page_capture(self, value: CapturePage | None) -> None:
        self._page_capture = value
        if value is not None:
            self._pages["capture"] = value

    @property
    def page_transfers(self) -> TransfersPage:
        if self._page_transfers is None:
            cls = globals().get("TransfersPage")
            if cls is None:
                from .page_transfers import TransfersPage as cls
            pg = cls(self.host, self.stack)
            pg.inspect_requested.connect(self._open_drawer_content)
            pg.open_in_sniff_requested.connect(self._open_url_in_sniff)
            pg.search_alt_requested.connect(lambda kw: self._search_in_discover(kw, tab="netdisk"))
            pg.open_capture_requested.connect(lambda: self.switch_page("capture"))
            pg.open_accounts_requested.connect(self.open_accounts)
            pg.open_discover_requested.connect(
                lambda: (self.switch_page("discover"), self.page_discover.ensure_tab("netdisk"))
            )
            self.stack.addWidget(pg)
            self._pages["transfers"] = pg
            self._page_transfers = pg
            if not self._transfers_pause_sync_bound:
                self._transfers_pause_sync_bound = True
                self.host.status_changed.connect(self._sync_empty_queue_pause_state)
                self.host.tasks_updated.connect(self._sync_empty_queue_pause_state)
            self._sync_empty_queue_pause_state()
        return self._page_transfers

    @page_transfers.setter
    def page_transfers(self, value: TransfersPage | None) -> None:
        self._page_transfers = value
        if value is not None:
            self._pages["transfers"] = value

    @property
    def cmd_palette(self) -> GlobalCommandPalette:
        if self._cmd_palette is None:
            from .widgets_palette import GlobalCommandPalette

            self._cmd_palette = GlobalCommandPalette(
                self._central,
                self._palette_commands,
                semantic_provider=self._palette_semantic_entries,
            )
        return self._cmd_palette

    @cmd_palette.setter
    def cmd_palette(self, value: GlobalCommandPalette | None) -> None:
        self._cmd_palette = value

    @property
    def quick_help(self) -> QuickHelpOverlay:
        if self._quick_help is None:
            from .mini_pill import QuickHelpOverlay

            self._quick_help = QuickHelpOverlay(self._central)
        return self._quick_help

    @quick_help.setter
    def quick_help(self, value: QuickHelpOverlay | None) -> None:
        self._quick_help = value

    @property
    def workspace_popover(self) -> WorkspaceSwitcherPopover:
        if self._workspace_popover is None:
            from .omnibar import WorkspaceSwitcherPopover

            pop = WorkspaceSwitcherPopover(self._central, self.omnibar.workspace_btn)
            pop.workspace_selected.connect(self.switch_workspace)
            pop.visibility_changed.connect(self.omnibar.set_workspace_open)
            pop.set_active_workspace(self._current_workspace)
            self._workspace_popover = pop
        return self._workspace_popover

    @workspace_popover.setter
    def workspace_popover(self, value: WorkspaceSwitcherPopover | None) -> None:
        self._workspace_popover = value

    def _on_mini_pill_text_dropped(self, txt: str) -> None:
        if self._shut or not _qt_valid(self):
            return
        self._submit_from_omnibar(txt, "")

    def _on_mini_pill_files_dropped(self, paths) -> None:
        if self._shut or not _qt_valid(self):
            return
        self.page_capture.handle_dropped_files(paths)

    @property
    def mini_pill(self) -> MiniFloatingPill:
        if self._mini_pill is None:
            from .mini_pill import MiniFloatingPill

            pill = MiniFloatingPill(None)
            pill.restore_requested.connect(self._restore_from_mini_pill)
            pill.toggle_pause_requested.connect(self.host.toggle_paused)
            pill.text_dropped.connect(self._on_mini_pill_text_dropped)
            pill.files_dropped.connect(self._on_mini_pill_files_dropped)
            resume_sig = getattr(pill, "resume_requested", None)
            if resume_sig is not None and callable(getattr(resume_sig, "connect", None)):
                resume_sig.connect(self._on_global_resume_requested)
            self._mini_pill = pill
            self._sync_mini_pill_resume_hint()
        return self._mini_pill

    @mini_pill.setter
    def mini_pill(self, value: MiniFloatingPill | None) -> None:
        self._mini_pill = value

    @property
    def pip_window(self) -> MiniPiPWindow:
        if self._pip_window is None:
            from .pip_window import MiniPiPWindow

            pip = MiniPiPWindow(None)
            pip.restore_requested.connect(self._restore_from_pip)
            pip.closed_by_user.connect(self._on_pip_closed_by_user)
            self._pip_window = pip
        return self._pip_window

    @pip_window.setter
    def pip_window(self, value: MiniPiPWindow | None) -> None:
        self._pip_window = value

    @property
    def page_discover(self) -> DiscoverHubPage:
        if self._page_discover is None:
            cls = globals().get("DiscoverHubPage")
            if cls is None:
                from .page_discover import DiscoverHubPage as cls
            pg = cls(self.host, self.stack)
            pg.submitted.connect(lambda: self.switch_page("transfers"))
            pg.locate_task_requested.connect(self._locate_discover_task)
            pg.open_bt_settings.connect(
                lambda: (self.switch_page("control"), self.page_control.select_tab("engines"))
            )
            if hasattr(pg, "open_network_settings"):
                pg.open_network_settings.connect(
                    lambda: (self.switch_page("control"), self.page_control.select_tab("network"))
                )
            pg.open_accounts_requested.connect(self.open_accounts)
            pg.open_in_sniff_with_code.connect(self._open_url_in_sniff)
            pg.inspect_requested.connect(self._open_drawer_content)
            pg.music_state_changed.connect(self._on_discover_music_state_changed)
            if hasattr(pg, "music_search_requested"):
                pg.music_search_requested.connect(self._search_in_music)
            if hasattr(pg, "open_music_radar_requested"):
                pg.open_music_radar_requested.connect(self._open_music_radar)
            self.stack.addWidget(pg)
            self._pages["discover"] = pg
            self._page_discover = pg
        return self._page_discover

    @page_discover.setter
    def page_discover(self, value: DiscoverHubPage | None) -> None:
        self._page_discover = value
        if value is not None:
            self._pages["discover"] = value

    @property
    def page_sniff(self) -> SniffStudioPage:
        if self._page_sniff is None:
            cls = globals().get("SniffStudioPage")
            if cls is None:
                from .page_sniff import SniffStudioPage as cls
            pg = cls(self.host, self.stack)
            pg.submitted.connect(lambda: self.switch_page("transfers"))
            pg.route_platform_url.connect(self._route_sniff_url)
            pg.scrape_web_requested.connect(self._open_web_scrape_dialog)
            pg.set_bridge_status(self._bridge_bound_port, active=self._bridge_active)
            self.stack.addWidget(pg)
            self._pages["sniff"] = pg
            self._page_sniff = pg
        return self._page_sniff

    @page_sniff.setter
    def page_sniff(self, value: SniffStudioPage | None) -> None:
        self._page_sniff = value
        if value is not None:
            self._pages["sniff"] = value

    @property
    def page_subscriptions(self) -> SubscriptionsPage:
        if self._page_subscriptions is None:
            cls = globals().get("SubscriptionsPage")
            if cls is None:
                from .page_subscriptions import SubscriptionsPage as cls
            pg = cls(self.host, self.stack)
            pg.inspect_requested.connect(self._open_drawer_content)
            pg.open_library_new.connect(
                lambda src: (self.switch_page("library"), self.page_library.show_new(src=src))
            )
            self.stack.addWidget(pg)
            self._pages["subscriptions"] = pg
            self._page_subscriptions = pg
        return self._page_subscriptions

    @page_subscriptions.setter
    def page_subscriptions(self, value: SubscriptionsPage | None) -> None:
        self._page_subscriptions = value
        if value is not None:
            self._pages["subscriptions"] = value

    @property
    def page_library(self) -> LibraryPage:
        if self._page_library is None:
            if self._local_playback_store is not None:
                try:
                    self._local_playback_store.close()
                except (OSError, RuntimeError, ValueError, TypeError):
                    pass
                self._local_playback_store = None
            cls = globals().get("LibraryPage")
            if cls is None:
                from .page_library import LibraryPage as cls
            pg = cls(self.host, self.stack)
            if hasattr(pg, "open_in_cinema_requested"):
                pg.open_in_cinema_requested.connect(self.open_local_video_in_cinema)
            if hasattr(pg, "enqueue_in_music_requested"):
                pg.enqueue_in_music_requested.connect(self.enqueue_local_audio_in_music)
            self.stack.addWidget(pg)
            self._pages["library"] = pg
            self._page_library = pg
        return self._page_library

    @page_library.setter
    def page_library(self, value: LibraryPage | None) -> None:
        self._page_library = value
        if value is not None:
            self._pages["library"] = value

    @property
    def page_control(self) -> ControlCenterPage:
        if self._page_control is None:
            cls = globals().get("ControlCenterPage")
            if cls is None:
                from .page_control_center import ControlCenterPage as cls
            pg = cls(self.host, self.stack)
            pg.settings_saved.connect(self._on_settings_saved)
            pg.lan_remote_toggled.connect(self._toggle_lan_remote)
            pg.theme_preference_changed = self._apply_theme_pref
            if self._bridge_active and self._bridge_bound_port > 0:
                pg.set_bridge_info(self._bridge_bound_port, self._bridge_token)
            self.stack.addWidget(pg)
            self._pages["control"] = pg
            self._page_control = pg
        return self._page_control

    @page_control.setter
    def page_control(self, value: ControlCenterPage | None) -> None:
        self._page_control = value
        if value is not None:
            self._pages["control"] = value

    @property
    def page_ebook(self) -> EbookHubPage:
        if self._page_ebook is None:
            cls = globals().get("EbookHubPage")
            if cls is None:
                from .page_ebook import EbookHubPage as cls
            pg = cls(self.host, self.stack)
            if hasattr(pg, "section_changed"):
                pg.section_changed.connect(self._sync_ebook_nav_selection)
            if hasattr(pg, "fullscreen_requested"):
                pg.fullscreen_requested.connect(self._set_ebook_fullscreen)
            self.stack.addWidget(pg)
            self._pages["ebook"] = pg
            self._page_ebook = pg
        return self._page_ebook

    @page_ebook.setter
    def page_ebook(self, value: EbookHubPage | None) -> None:
        self._page_ebook = value
        if value is not None:
            self._pages["ebook"] = value

    def _ensure_lazy_page(self, key: str) -> QWidget | None:
        if key == "capture":
            return self.page_capture
        if key == "transfers":
            return self.page_transfers
        if key == "discover":
            return self.page_discover
        if key == "sniff":
            return self.page_sniff
        if key == "subscriptions":
            return self.page_subscriptions
        if key == "library":
            return self.page_library
        if key == "control":
            return self.page_control
        return self._pages.get(key)

    # ------------------------------------------------------------------ compatibility properties for helpers/tests
    @property
    def library(self):
        return self.host.library

    @property
    def _lib_problem(self) -> str:
        return self.host._lib_problem

    def _adopt_library(self, lib) -> None:
        self.host.adopt_library(lib)

    def _flash_toast(
        self,
        message: str,
        duration_ms: int = 2800,
        *,
        level: str | None = None,
        action_text: str = "",
        on_action=None,
    ) -> None:
        if self._shut or getattr(self, "_closing", False):
            return
        toast = getattr(self, "toast", None)
        if not _qt_valid(toast):
            return
        try:
            toast.flash(
                message,
                duration_ms=duration_ms,
                level=level,
                action_text=action_text,
                on_action=on_action,
            )
        except RuntimeError:
            return
        if self._portal_shell_takeover:
            self._raise_active_db_portal()

    def _offer_clip_bar(
        self,
        raw_text: str,
        summary: str,
        *,
        can_pick: bool = False,
        duration_ms: int = 10000,
    ) -> None:
        if self._shut or getattr(self, "_closing", False):
            return
        bar = getattr(self, "clip_bar", None)
        if not _qt_valid(bar):
            return
        try:
            bar.offer(raw_text, summary, can_pick=can_pick, duration_ms=duration_ms)
        except RuntimeError:
            return
        if self._portal_shell_takeover:
            self._raise_active_db_portal()

    def notify(self, text: str, title: str = "", level: str = "info", tray: bool = False,
               timeout_ms: int = 3200, actions=None, key: str = "") -> None:
        self.host.notify(text, title=title or "COZONE", level=level, actions=actions or (), key=key)
        if timeout_ms >= 0:
            self._flash_toast(text, duration_ms=max(1800, timeout_ms) if timeout_ms else 3200, level=level)
        if tray and self._tray is not None and self._tray.isVisible() and not self.isVisible():
            try:
                self._tray.showMessage(title or "COZONE", text, QSystemTrayIcon.Information, 3500)
            except Exception:
                pass

    # ------------------------------------------------------------------ signal wiring
    def _wire_signals(self) -> None:
        _bind_theme_changed(self, "_on_theme_changed")
        if self._unsub_media_focus is None:
            unsub = subscribe_focus_changed(self._on_media_focus_changed)
            self._unsub_media_focus = unsub
            self.destroyed.connect(lambda _obj=None, fn=unsub: fn())

        # OmniBar interactions
        self.omnibar.toggle_rail_clicked.connect(self._toggle_rail)
        self.omnibar.workspace_toggle_clicked.connect(self._toggle_workspace_popover)
        self.omnibar.cinema_search_requested.connect(self._search_in_cinema)
        self.omnibar.live_search_requested.connect(self._search_in_live)
        self.omnibar.music_search_requested.connect(self._search_in_music)
        if hasattr(self.omnibar, "ebook_search_requested"):
            self.omnibar.ebook_search_requested.connect(self._search_in_ebook)
        self.omnibar.command_palette_clicked.connect(self._popup_cmd_palette)
        self.omnibar.bridge_clicked.connect(
            lambda: (self.switch_page("control"), self.page_control.select_tab("general"))
        )
        self.omnibar.pause_clicked.connect(self.host.toggle_paused)
        self.omnibar.notifications_clicked.connect(self._open_notifications_drawer)
        self.omnibar.theme_toggle_clicked.connect(self._cycle_theme)
        self.omnibar.mini_pill_clicked.connect(self.toggle_mini_pill)
        self.omnibar.help_clicked.connect(self._open_db_portal)
        self.omnibar.win_minimize_clicked.connect(self.showMinimized)
        self.omnibar.win_maximize_clicked.connect(self._toggle_maximize)
        self.omnibar.win_close_clicked.connect(self.close)
        self._wire_omnibar_resume_signals()

        # IntentPopover actions
        self.popover.submit_requested.connect(self._submit_from_omnibar)
        self.popover.login_requested.connect(self.open_accounts)
        self.popover.discover_requested.connect(self._search_in_discover)
        self.popover.netdisk_discover_requested.connect(lambda kw: self._search_in_discover(kw, tab="netdisk"))
        self.popover.discover_all_requested.connect(self._search_all_in_discover)
        self.popover.scrape_web_requested.connect(self._open_web_scrape_dialog)
        if hasattr(self.popover, "music_open_requested"):
            self.popover.music_open_requested.connect(self._search_in_music)
        self.clip_bar.download_clicked.connect(lambda raw: self._submit_from_omnibar(raw, ""))
        self.clip_bar.pick_clicked.connect(self._pick_from_clipboard_bar)

        # Mini-player interactions (lazy pages wire their own signals on first hydration)
        self.mini_player.play_clicked.connect(self._mini_toggle_play)
        self.mini_player.next_clicked.connect(self._mini_next_track)
        self.mini_player.jump_requested.connect(self._mini_open_music)

        # Host events
        self._bridge_takeover_signal.connect(self._on_bridge_takeover, Qt.QueuedConnection)
        self._bridge_admit_signal.connect(self._on_bridge_admit, Qt.QueuedConnection)
        self._lan_invoke_signal.connect(lambda fn: fn() if callable(fn) else None, Qt.QueuedConnection)
        self.host.toast_requested.connect(self._flash_toast)
        self.host.tasks_updated.connect(self._refresh_shell_badges)
        self.host.notices_changed.connect(self._refresh_shell_badges)
        if hasattr(self.host, "persistence_state_changed"):
            self.host.persistence_state_changed.connect(self._refresh_shell_badges)
        self.host.subscriptions_changed.connect(self._on_subscriptions_changed)
        self.host.status_changed.connect(self._refresh_shell_badges)
        self.host.library_changed.connect(self._on_library_changed)
        self.host.update_action_requested.connect(
            lambda: (self.switch_page("control"), self.page_control.select_tab("health"), self.page_control._open_updater())
        )

    def _wire_omnibar_resume_signals(self) -> None:
        bar = getattr(self, "omnibar", None)
        if bar is None or not _qt_valid(bar):
            return
        bar_id = id(bar)
        resume_sig = getattr(bar, "resume_requested", None)
        if resume_sig is not None and callable(getattr(resume_sig, "connect", None)):
            key = (bar_id, "resume_requested")
            if key not in self._omnibar_direct_resume_wired:
                resume_sig.connect(self._on_global_resume_requested)
                self._omnibar_direct_resume_wired.add(key)
        for sig_name in _OMNIBAR_DIRECT_RESUME_SIGNALS:
            sig = getattr(bar, sig_name, None)
            if sig is not None and callable(getattr(sig, "connect", None)):
                key = (bar_id, sig_name)
                if key not in self._omnibar_direct_resume_wired:
                    sig.connect(self._on_omnibar_direct_resume)
                    self._omnibar_direct_resume_wired.add(key)
        refresh_fn = getattr(bar, "refresh_resume_suggestions", None)
        if callable(refresh_fn):
            QTimer.singleShot(0, bar, refresh_fn)

    def _on_omnibar_direct_resume(self, entry_obj: object = None) -> None:
        if self._shut:
            return
        target = entry_obj
        if target is None:
            bar = getattr(self, "omnibar", None)
            entries_fn = getattr(bar, "resume_entries", None) if _qt_valid(bar) else None
            entries = entries_fn() if callable(entries_fn) else ()
            if entries:
                target = entries[0]
        if target is not None:
            self._on_global_resume_requested(target)

    def _active_db_portal_widget(self) -> QWidget | None:
        portal = getattr(self, "_db_portal", None)
        if isinstance(portal, QWidget) and _qt_valid(portal):
            try:
                if not getattr(portal, "_closing", False) and not getattr(portal, "_parked", False):
                    return portal
            except RuntimeError:
                pass
        central = getattr(self, "_central", None)
        if isinstance(central, QWidget) and _qt_valid(central):
            try:
                for w in central.findChildren(QWidget, "dbPortal"):
                    if _qt_valid(w) and not getattr(w, "_closing", False) and not getattr(w, "_parked", False):
                        return w
            except RuntimeError:
                pass
        return None

    def _raise_active_db_portal(self) -> None:
        if (
            not self._portal_shell_takeover
            or self._raising_db_portal
            or self._shut
            or getattr(self, "_closing", False)
            or not _qt_valid(self)
        ):
            return
        portal = self._active_db_portal_widget()
        if portal is None or not _qt_valid(portal):
            return
        self._raising_db_portal = True
        try:
            portal.raise_()
        except RuntimeError:
            pass
        finally:
            self._raising_db_portal = False

    def set_portal_shell_takeover(self, active: bool) -> None:
        """Hide & disable underlying shell chrome/body while DbPortalOverlay owns the window."""
        want = bool(active)
        if not _qt_valid(self) or self._shut or getattr(self, "_closing", False):
            self._portal_shell_takeover = False
            self._portal_takeover_state.clear()
            return
        was_active = bool(self._portal_shell_takeover)
        omnibar = getattr(self, "omnibar", None)
        body = getattr(self, "_body", None)
        if want:
            self._portal_shell_takeover = True
            if not was_active:
                self._portal_takeover_state = {
                    "omnibar_visible": bool(not omnibar.isHidden()) if _qt_valid(omnibar) else True,
                    "omnibar_enabled": bool(omnibar.isEnabled()) if _qt_valid(omnibar) else True,
                    "body_visible": bool(not body.isHidden()) if _qt_valid(body) else True,
                    "body_enabled": bool(body.isEnabled()) if _qt_valid(body) else True,
                    "was_shell_fs": bool(
                        self._cinema_fullscreen or self._live_fullscreen or self._ebook_fullscreen
                    ),
                }
            for ov in (
                getattr(self, "popover", None),
                getattr(self, "_workspace_popover", None),
            ):
                if _qt_valid(ov):
                    try:
                        if ov.isVisible() and hasattr(ov, "dismiss"):
                            ov.dismiss()
                    except RuntimeError:
                        pass
            for widget in (omnibar, body):
                if _qt_valid(widget):
                    try:
                        if widget.isEnabled():
                            widget.setEnabled(False)
                        if not widget.isHidden():
                            widget.hide()
                    except RuntimeError:
                        pass
            self._raise_active_db_portal()
            return

        self._portal_shell_takeover = False
        saved = dict(self._portal_takeover_state)
        self._portal_takeover_state.clear()
        if not was_active:
            return
        any_shell_fs = bool(self._cinema_fullscreen or self._live_fullscreen or self._ebook_fullscreen)
        if _qt_valid(omnibar):
            try:
                omnibar.setEnabled(bool(saved.get("omnibar_enabled", True)))
                want_omni_show = (not any_shell_fs) and (
                    bool(saved.get("omnibar_visible", True)) or bool(saved.get("was_shell_fs", False))
                )
                if want_omni_show and omnibar.isHidden():
                    omnibar.show()
            except RuntimeError:
                pass
        if _qt_valid(body):
            try:
                body.setEnabled(bool(saved.get("body_enabled", True)))
                if bool(saved.get("body_visible", True)) and body.isHidden():
                    body.show()
            except RuntimeError:
                pass

    def _open_db_portal(self) -> None:
        # E2 惰性接线：帮助手势四击后打开 DB 门户覆盖层（B1 open_portal 自带去重）
        from .db_portal import open_portal

        open_portal(self)

    def _park_db_portal(self) -> None:
        # 工作区/切页保留门户实例免销毁重建（托盘最小化/退出仍走 _close_db_portal 硬拆）
        try:
            from .db_portal import park_portal
        except ImportError:
            self._close_db_portal()
            return
        try:
            park_portal(self)
        except RuntimeError:
            self._db_portal = None
        if self._portal_shell_takeover:
            self.set_portal_shell_takeover(False)
        if self._db_fullscreen:
            self._set_db_window_fullscreen(False)

    def _close_db_portal(self) -> None:
        # E3 惰性关闭：优先走 db_portal 正规关闭路径；
        # ImportError 回退按 objectName 硬拆覆盖层，保证 hide/tray/shutdown 一定清场
        try:
            from .db_portal import close_portal
        except ImportError:
            if _qt_valid(self):
                for obj_name in ("dbPortal", "dbPortalParked"):
                    for portal in self.findChildren(QWidget, obj_name):
                        if _qt_valid(portal):
                            try:
                                portal.deleteLater()
                            except RuntimeError:
                                pass
            self._db_portal = None
            if self._portal_shell_takeover:
                self.set_portal_shell_takeover(False)
            if self._db_fullscreen:
                self._set_db_window_fullscreen(False)
            return
        try:
            close_portal(self)
        except RuntimeError:
            self._db_portal = None
        if self._portal_shell_takeover:
            self.set_portal_shell_takeover(False)
        if self._db_fullscreen:
            self._set_db_window_fullscreen(False)

    def _popup_cmd_palette(self) -> None:
        # G3 兜底：DB 门户活着时 Ctrl+K 不弹命令面板（Esc 已由 portal 拦截）
        if self._db_portal_active:
            return
        self.cmd_palette.popup()

    def _toggle_quick_help(self) -> None:
        # G3 兜底：DB 门户活着时 F1 不弹快捷帮助
        if self._db_portal_active:
            return
        self.quick_help.toggle()

    @property
    def _db_portal_active(self) -> bool:
        # E5 状态来源选择：按 objectName 扫描活动覆盖层，跳过已进入 _closing / 显式隐藏但尚未 DeferredDelete 的残影
        if not _qt_valid(self):
            return False
        for w in self.findChildren(QWidget, "dbPortal"):
            if not _qt_valid(w):
                continue
            try:
                if getattr(w, "_closing", False):
                    continue
                if w.isHidden() and (
                    hasattr(w, "_closing") or w.testAttribute(Qt.WA_WState_ExplicitShowHide)
                ):
                    continue
                return True
            except RuntimeError:
                continue
        return False

    def _setup_shortcuts(self) -> None:
        QShortcut(QKeySequence("Ctrl+K"), self, self._popup_cmd_palette)
        QShortcut(QKeySequence("Ctrl+F"), self, self._focus_page_search)
        QShortcut(QKeySequence(Qt.Key_F1), self, self._toggle_quick_help)
        self._workspace_nav_shortcuts: dict[int, QShortcut] = {}
        for idx in range(1, len(_NAV_ITEMS) + 1):
            sc = QShortcut(QKeySequence(f"Ctrl+{idx}"), self, lambda i=idx: self._switch_workspace_nav_index(i))
            self._workspace_nav_shortcuts[idx] = sc
        QShortcut(QKeySequence("Ctrl+7"), self, lambda: self.switch_page("control"))
        QShortcut(QKeySequence("Ctrl+Shift+1"), self, lambda: self.switch_workspace("cinema"))
        QShortcut(QKeySequence("Ctrl+Shift+2"), self, lambda: self.switch_workspace("live"))
        QShortcut(QKeySequence("Ctrl+Shift+3"), self, lambda: self.switch_workspace("music"))
        QShortcut(QKeySequence("Ctrl+Shift+4"), self, lambda: self.switch_workspace("grab"))
        QShortcut(QKeySequence("Ctrl+Shift+5"), self, lambda: self.switch_workspace("ebook"))
        QShortcut(QKeySequence(Qt.Key_Escape), self, self._handle_escape)

    def _workspace_nav_items(self, ws_id: str | None = None) -> tuple[tuple[str, str, str], ...]:
        ws = ws_id or self._current_workspace
        return {
            "cinema": _CINEMA_NAV_ITEMS,
            "live": _LIVE_NAV_ITEMS,
            "music": _MUSIC_NAV_ITEMS,
            "grab": _NAV_ITEMS,
            "ebook": _EBOOK_NAV_ITEMS,
        }.get(ws, _NAV_ITEMS)

    def _switch_workspace_nav_index(self, one_based_index: int) -> None:
        items = self._workspace_nav_items()
        idx = int(one_based_index) - 1
        if 0 <= idx < len(items):
            self._on_nav_button_clicked(items[idx][0])

    def _on_nav_button_clicked(self, key: str) -> None:
        if key == "cinema_watch":
            pc = self._ensure_cinema_page()
            has_active_fn = getattr(pc, "has_active_playback_or_item", None)
            if callable(has_active_fn) and has_active_fn():
                sync_ph = getattr(pc, "_sync_watch_placeholder", None)
                if callable(sync_ph):
                    sync_ph()
                pc.show_player_window()
                for k, b in self._nav_buttons.items():
                    b.setChecked(k == self._current_page)
                self.nav_rail.set_active_button(self._nav_buttons.get(self._current_page), animate=False)
                self._sync_cinema_watch_live_indicator()
                return
            activate_fn = getattr(pc, "activate_or_resume_playback", None)
            if callable(activate_fn) and activate_fn():
                for k, b in self._nav_buttons.items():
                    b.setChecked(k == self._current_page)
                self.nav_rail.set_active_button(self._nav_buttons.get(self._current_page), animate=False)
                self._sync_cinema_watch_live_indicator()
                return
            self._flash_toast("请先在片库选择影片")
            self.switch_page("cinema_discover")
            self._sync_cinema_watch_live_indicator()
            return
        if key in _EBOOK_NAV_KEYS and self._current_workspace != "ebook":
            self.switch_workspace("ebook", target_page=key)
            return
        self.switch_page(key)

    @staticmethod
    def _focus_visible_widget(widget: QWidget | None) -> bool:
        if widget is None or not widget.isVisible() or not widget.isEnabled():
            return False
        widget.setFocus(Qt.ShortcutFocusReason)
        sel_fn = getattr(widget, "selectAll", None)
        if callable(sel_fn):
            sel_fn()
        return True

    def _focus_page_search(self) -> None:
        cur = self._current_page
        if cur == "transfers":
            self._focus_visible_widget(self.page_transfers.search_box)
        elif cur == "library":
            self._focus_visible_widget(self.page_library.search_edit)
        elif cur == "discover" and hasattr(self.page_discover, "fed_input"):
            self._focus_visible_widget(self.page_discover.fed_input)
        elif cur == "sniff":
            ps = self.page_sniff
            dlg = getattr(ps, "_dlg", None) or getattr(ps, "panel", None)
            edit = (getattr(dlg, "url_edit", None) or getattr(dlg, "url_input", None)) if dlg is not None else None
            if not self._focus_visible_widget(edit):
                self.switch_page("discover")
                self._focus_visible_widget(self.page_discover.fed_input)
        elif cur == "control":
            self._focus_visible_widget(self.page_control.search_box)
        elif cur == "subscriptions" and hasattr(self.page_subscriptions, "kw_add_edit"):
            self._focus_visible_widget(self.page_subscriptions.kw_add_edit)
        elif cur == "capture":
            self._focus_visible_widget(self.page_capture.link_edit)
        elif cur in _CINEMA_NAV_KEYS or self._current_workspace == "cinema":
            if self._cinema_fullscreen:
                self._set_cinema_fullscreen(False)
            pc = self._ensure_cinema_page()
            if cur == "cinema_watchlist" and self._focus_visible_widget(getattr(pc, "wl_filter_edit", None)):
                return
            if cur == "cinema_watch" and self._focus_visible_widget(getattr(pc, "ep_filter_edit", None)):
                return
            if self._focus_visible_widget(getattr(pc, "search_edit", None)):
                return
            self.switch_page("cinema_discover")
            self._focus_visible_widget(getattr(pc, "search_edit", None))
        elif cur in _MUSIC_NAV_KEYS or self._current_workspace == "music":
            pm = self._ensure_music_page()
            if self._focus_visible_widget(getattr(pm, "search_input", None)):
                return
            self.switch_page("music_discover")
            self._focus_visible_widget(getattr(pm, "search_input", None))
        elif cur in _LIVE_NAV_KEYS or self._current_workspace == "live":
            pl = self._ensure_live_page()
            if self._live_fullscreen:
                if self._focus_visible_widget(getattr(pl, "_fs_search_edit", None)):
                    return
                self._set_live_fullscreen(False)
            if self._focus_visible_widget(getattr(pl, "search_edit", None)):
                return
            self.switch_page("live_home")
            self._focus_visible_widget(getattr(pl, "search_edit", None))
        elif cur in _EBOOK_NAV_KEYS or self._current_workspace == "ebook":
            if self._ebook_fullscreen:
                self._set_ebook_fullscreen(False)
            pe = self.page_ebook
            sec = str(getattr(pe, "_current_section", cur) or cur)
            if sec == "ebook_sources" and self._focus_visible_widget(getattr(pe, "source_filter_edit", None)):
                return
            if sec in ("ebook_discover", "ebook_shelf") and hasattr(pe, "focus_search"):
                pe.focus_search()
                fw = QApplication.focusWidget()
                if fw is not None and fw.isVisible():
                    return
            self.switch_page("ebook_discover")
            if hasattr(pe, "focus_search"):
                pe.focus_search()

    def _handle_escape(self) -> None:
        if self._ebook_fullscreen:
            self._set_ebook_fullscreen(False)
            return
        if self._live_fullscreen:
            self._set_live_fullscreen(False)
            return
        if self._cinema_fullscreen and self.page_cinema is not None:
            self.page_cinema.exit_fullscreen()
            return
        if self._quick_help is not None and self._quick_help.isVisible():
            self._quick_help.dismiss()
        elif self._cmd_palette is not None and self._cmd_palette.isVisible():
            self._cmd_palette.dismiss()
        elif self._workspace_popover is not None and self._workspace_popover.isVisible():
            self._workspace_popover.dismiss()
        elif self.popover.isVisible():
            self.popover.dismiss()
        elif self.drawer.isVisible():
            self.drawer.dismiss()
        elif (
            self._page_transfers is not None
            and self.stack.currentWidget() is self._page_transfers
            and self._page_transfers.inline_code_bar.isVisible()
        ):
            self._page_transfers.inline_code_bar.hide()
        elif (
            self._page_transfers is not None
            and self.stack.currentWidget() is self._page_transfers
            and self._page_transfers.split_inspector.isVisible()
        ):
            self._page_transfers.hide_split_inspector()
        elif self._page_library is not None and self.stack.currentWidget() is self._page_library and self._page_library.stage_stack.currentIndex() == 1:
            self._page_library._close_lightbox()
        elif (
            self._current_workspace == "cinema"
            and self._current_page == "cinema_watch"
            and self.page_cinema is not None
        ):
            if not self._is_pip_keeping("cinema"):
                try:
                    self.page_cinema.pause_if_playing()
                except RuntimeError:
                    pass
            self.switch_page("cinema_discover")

    # ------------------------------------------------------------------ navigation & overlays
    def _toggle_workspace_popover(self) -> None:
        self.workspace_popover.toggle()

    def _on_cinema_player_window_closed(self) -> None:
        self._flush_local_playback_store()
        self._sync_cinema_watch_live_indicator(False)

    def _on_cinema_player_window_back(self) -> None:
        self._flush_local_playback_store()
        self._sync_cinema_watch_live_indicator()

    @staticmethod
    def _cinema_watch_built(pg: object | None) -> bool:
        if pg is None:
            return False
        pg_dict = getattr(pg, "__dict__", {})
        return bool(pg_dict.get("_watch_built", True))

    @classmethod
    def _peek_cinema_player_win(cls, pg: object | None):
        if pg is None:
            return None
        pg_dict = getattr(pg, "__dict__", {})
        if "_player_win" in pg_dict:
            return pg_dict.get("_player_win")
        if not cls._cinema_watch_built(pg):
            return None
        return getattr(pg, "_player_win", None)

    @classmethod
    def _peek_cinema_player(cls, pg: object | None):
        if pg is None:
            return None
        pg_dict = getattr(pg, "__dict__", {})
        if "player" in pg_dict:
            return pg_dict.get("player")
        if not cls._cinema_watch_built(pg):
            return None
        return getattr(pg, "player", None)

    def _on_cinema_watch_view_built(self, pg) -> None:
        if self._shut or pg is None or not _qt_valid(pg):
            return
        self._bind_cinema_player_window(pg)
        self._sync_cinema_watch_live_indicator()

    def _sync_cinema_hero_banner_timer(self) -> None:
        pc = self.page_cinema
        if pc is None or not _qt_valid(pc):
            return
        hb = pc.__dict__.get("hero_banner")
        if hb is None or not _qt_valid(hb):
            return
        paused = (
            self._shut
            or getattr(self, "_closing", False)
            or bool(self.windowState() & Qt.WindowMinimized)
            or self.isMinimized()
            or self.isHidden()
            or not self.isVisible()
        )
        if paused:
            pause_fn = getattr(hb, "pause_auto_advance", None)
            if callable(pause_fn):
                pause_fn()
            else:
                tmr = getattr(hb, "_auto_timer", None)
                if _qt_valid(tmr):
                    tmr.stop()
        else:
            sync_fn = getattr(hb, "_sync_auto_timer", None)
            if callable(sync_fn):
                sync_fn()

    def _bind_cinema_local_progress_sync(self, pg, *, force: bool = False) -> None:
        if pg is None or self._shut or not _qt_valid(pg):
            return
        watch_built = self._cinema_watch_built(pg)
        pg_dict = getattr(pg, "__dict__", {})
        candidates: list[object] = []

        if "player" in pg_dict:
            p_direct = pg_dict.get("player")
            if p_direct is not None:
                candidates.append(p_direct)
        elif watch_built or force:
            p_direct = getattr(pg, "player", None)
            if p_direct is not None:
                candidates.append(p_direct)

        if "_player_win" in pg_dict:
            pwin = pg_dict.get("_player_win")
        elif watch_built or force:
            pwin = getattr(pg, "_player_win", None)
        else:
            pwin = None

        if pwin is not None and _qt_valid(pwin):
            candidates.append(pwin)
            pwin_player = getattr(pwin, "player", None)
            if pwin_player is not None:
                candidates.append(pwin_player)

        for target in candidates:
            if target is None or not _qt_valid(target):
                continue
            oid = id(target)
            if oid in self._cinema_progress_bound_ids:
                continue
            sig = getattr(target, "progress_snapshot", None)
            if sig is None or not callable(getattr(sig, "connect", None)):
                continue
            try:
                sig.connect(self._on_cinema_progress_snapshot_for_library)
            except (RuntimeError, TypeError, AttributeError):
                continue
            self._cinema_progress_bound_ids.add(oid)
            dest = getattr(target, "destroyed", None)
            if dest is not None and callable(getattr(dest, "connect", None)):
                try:
                    dest.connect(lambda _o=None, key=oid: self._cinema_progress_bound_ids.discard(key))
                except (RuntimeError, TypeError):
                    pass

    def _get_or_create_local_playback_store(self):
        lib = self._page_library
        if lib is not None and _qt_valid(lib):
            live_store = getattr(lib, "_playback_store", None)
            if live_store is not None:
                return live_store
        if self._local_playback_store is None:
            from .page_library import LibraryPlaybackStore

            self._local_playback_store = LibraryPlaybackStore()
        return self._local_playback_store

    def _flush_local_playback_store(self) -> None:
        lib = self._page_library
        if lib is not None and _qt_valid(lib):
            live_store = getattr(lib, "_playback_store", None)
            flush_fn = getattr(live_store, "flush", None)
            if callable(flush_fn):
                try:
                    flush_fn()
                except (OSError, RuntimeError, ValueError, TypeError):
                    pass
        if self._local_playback_store is not None:
            flush_fn = getattr(self._local_playback_store, "flush", None)
            if callable(flush_fn):
                try:
                    flush_fn()
                except (OSError, RuntimeError, ValueError, TypeError):
                    pass

    def _get_local_resume_ms(self, file_path: str) -> int:
        raw = str(file_path or "").strip()
        if not raw:
            return 0
        try:
            store = self._get_or_create_local_playback_store()
            get_fn = getattr(store, "get_resume_ms", None)
            if callable(get_fn):
                return max(0, int(get_fn(raw) or 0))
        except (OSError, RuntimeError, ValueError, TypeError):
            pass
        return 0

    def _notify_library_playback_updated(self, lib, local_path: str, pos_ms: int, dur_ms: int) -> None:
        if lib is None or not _qt_valid(lib):
            return
        for hook_name in ("on_external_playback_progress", "notify_playback_progress", "refresh_playback_badges"):
            hook = getattr(lib, hook_name, None)
            if callable(hook):
                try:
                    hook(local_path, pos_ms, dur_ms)
                except TypeError:
                    try:
                        hook(local_path)
                    except (TypeError, RuntimeError):
                        pass
                except RuntimeError:
                    pass
                break

        model = getattr(lib, "model", None)
        rows = getattr(model, "rows", None) if model is not None else None
        if isinstance(rows, list) and rows:
            target_norm = os.path.normcase(os.path.abspath(local_path))
            target_dir = os.path.normcase(os.path.dirname(os.path.abspath(local_path)))
            matched_ids: set[int] = set()
            for row in rows:
                if not isinstance(row, dict):
                    continue
                rid = int(row.get("id") or 0)
                if rid <= 0:
                    continue
                for col in ("first_video", "first_file"):
                    cand = str(row.get(col) or "").strip()
                    if not cand:
                        continue
                    cand_abs = os.path.abspath(cand)
                    if (
                        os.path.normcase(cand_abs) == target_norm
                        or os.path.normcase(os.path.dirname(cand_abs)) == target_dir
                    ):
                        matched_ids.add(rid)
                        break
            if matched_ids:
                notify_fn = getattr(model, "notify_ids", None)
                if callable(notify_fn):
                    try:
                        notify_fn(matched_ids)
                    except RuntimeError:
                        pass
                view = getattr(lib, "view", None)
                if view is not None and _qt_valid(view):
                    vp_fn = getattr(view, "viewport", None)
                    vp = vp_fn() if callable(vp_fn) else None
                    if vp is not None and _qt_valid(vp):
                        try:
                            vp.update()
                        except RuntimeError:
                            pass

    def _record_local_file_playback_progress(
        self,
        file_url_or_path: str,
        pos_ms: int,
        dur_ms: int = 0,
    ) -> bool:
        if self._shut:
            return False
        raw = str(file_url_or_path or "").strip()
        if not raw:
            return False
        local_path = _file_url_to_local_path(raw) if raw.lower().startswith("file:") else os.path.normpath(raw)
        if not local_path:
            return False
        pos = max(0, int(pos_ms or 0))
        dur = max(0, int(dur_ms or 0))
        completed = bool(dur > 0 and pos >= max(dur - 3000, int(dur * 0.95)))
        if pos < _LOCAL_PROGRESS_RESUME_MIN_MS and not completed:
            return False

        wrote = False
        lib = self._page_library
        live_store = getattr(lib, "_playback_store", None) if (lib is not None and _qt_valid(lib)) else None

        try:
            from . import page_library as _pl_mod
        except ImportError:
            _pl_mod = None

        live_is_custom = False
        if live_store is not None:
            if hasattr(live_store, "_base_dir"):
                live_is_custom = getattr(live_store, "_base_dir", None) is not None
            else:
                default_store_path = (app_dir() / "library_playback.json").resolve()
                try:
                    live_p = Path(getattr(live_store, "path", default_store_path)).resolve()
                    live_is_custom = live_p != default_store_path
                except (OSError, TypeError, ValueError):
                    live_is_custom = False

        if live_store is not None and live_is_custom:
            rec_fn = getattr(live_store, "record_local_file_progress", None)
            if callable(rec_fn):
                rec_fn(local_path, pos, dur)
                wrote = True
            elif callable(getattr(live_store, "save_position", None)):
                live_store.save_position(local_path, pos, dur)
                wrote = True
        else:
            mod_record_fn = getattr(_pl_mod, "record_library_file_progress", None) if _pl_mod is not None else None
            if callable(mod_record_fn):
                mod_record_fn(local_path, pos, dur)
                wrote = True
                for st in (live_store, self._local_playback_store):
                    if st is None:
                        continue
                    try:
                        expected_resume = 0 if completed else pos
                        if st.get_resume_ms(local_path) != expected_resume:
                            save_fn = getattr(st, "save_position", None)
                            if callable(save_fn):
                                save_fn(local_path, pos, dur)
                    except (OSError, RuntimeError, ValueError, TypeError):
                        pass
            else:
                store = self._get_or_create_local_playback_store()
                rec_fn = getattr(store, "record_local_file_progress", None)
                if callable(rec_fn):
                    rec_fn(local_path, pos, dur)
                    wrote = True
                elif callable(getattr(store, "save_position", None)):
                    store.save_position(local_path, pos, dur)
                    wrote = True

        if wrote and lib is not None and _qt_valid(lib):
            self._notify_library_playback_updated(lib, local_path, pos, dur)
        return wrote

    def _on_cinema_progress_snapshot_for_library(
        self,
        item: object,
        route_name: str = "",
        ep_index: int = 0,
        ep_name: str = "",
        ep_url: str = "",
        pos_ms: int = 0,
        dur_ms: int = 0,
    ) -> bool:
        if self._shut:
            return False
        target_url = str(ep_url or "").strip()
        if not target_url and item is not None:
            routes = getattr(item, "routes", ()) or ()
            for rt in routes:
                if route_name and str(getattr(rt, "name", "") or "") != route_name:
                    continue
                eps = getattr(rt, "episodes", ()) or ()
                idx_i = int(ep_index or 0)
                if 0 <= idx_i < len(eps):
                    cand_u = str(getattr(eps[idx_i], "url", "") or "").strip()
                    if cand_u:
                        target_url = cand_u
                        break
        if not target_url.lower().startswith("file:"):
            return False
        return self._record_local_file_playback_progress(target_url, int(pos_ms or 0), int(dur_ms or 0))

    def _bind_cinema_player_window(self, pg) -> None:
        if pg is None or not _qt_valid(pg):
            return
        if not self._cinema_watch_built(pg):
            return
        self._bind_cinema_local_progress_sync(pg)
        pwin = self._peek_cinema_player_win(pg)
        if pwin is None or not _qt_valid(pwin) or getattr(pwin, "_studio_win_bound", False):
            return
        try:
            pwin._studio_win_bound = True
        except Exception:
            pass
        inst_fn = getattr(pwin, "installEventFilter", None)
        if callable(inst_fn):
            inst_fn(self)
        if hasattr(pwin, "closed_by_user"):
            pwin.closed_by_user.connect(self._on_cinema_player_window_closed)
        if hasattr(pwin, "back_requested"):
            pwin.back_requested.connect(self._on_cinema_player_window_back)
        self._bind_cinema_local_progress_sync(pg)

    def _ensure_cinema_page(self) -> CinemaHubPage:
        if self.page_cinema is None:
            cls = globals().get("CinemaHubPage")
            if cls is None:
                from .page_cinema import CinemaHubPage as cls
            pg = cls(self.host, self.stack)
            pg.download_links_requested.connect(self._admit_from_cinema)
            pg.watchlist_badge_changed.connect(self._set_cinema_watchlist_badge)
            pg.section_changed.connect(self._sync_cinema_nav_selection)
            pg.fullscreen_requested.connect(self._set_cinema_fullscreen)
            if hasattr(pg, "pip_requested"):
                pg.pip_requested.connect(lambda: self._toggle_pip("cinema"))
            if hasattr(pg, "search_4k_requested"):
                pg.search_4k_requested.connect(self._search_4k_from_cinema)
            watch_sig = getattr(pg, "watch_view_built", None)
            if watch_sig is not None and callable(getattr(watch_sig, "connect", None)):
                watch_sig.connect(lambda p=pg: self._on_cinema_watch_view_built(p))
            if self._cinema_watch_built(pg):
                self._bind_cinema_player_window(pg)
            self.stack.addWidget(pg)
            self.page_cinema = pg
            self._sync_cinema_watch_live_indicator()
        return self.page_cinema

    def _ensure_live_page(self) -> LiveHubPage:
        if self.page_live is None:
            cls = globals().get("LiveHubPage")
            if cls is None:
                from .page_live import LiveHubPage as cls
            pg = cls(self.host, self.stack)
            pg.fullscreen_requested.connect(self._set_live_fullscreen)
            if hasattr(pg, "live_nav_mode_changed"):
                pg.live_nav_mode_changed.connect(self._sync_live_nav_selection)
            if hasattr(pg, "pip_requested"):
                pg.pip_requested.connect(lambda: self._toggle_pip("live"))
            pg.installEventFilter(self)
            self.stack.addWidget(pg)
            self.page_live = pg
        return self.page_live

    def _ensure_music_page(self):
        if self.page_music is None:
            from .page_music import MusicHubPage

            pg = MusicHubPage(self.host, self.stack)
            if hasattr(pg, "section_changed"):
                pg.section_changed.connect(self._sync_music_nav_selection)
            if hasattr(pg, "open_accounts_requested"):
                pg.open_accounts_requested.connect(self.open_accounts)
            if hasattr(pg, "submitted"):
                pg.submitted.connect(lambda: (self.switch_workspace("grab"), self.switch_page("transfers")))
            if hasattr(pg, "_sig_summary_update"):
                pg._sig_summary_update.connect(self._on_music_download_summary_updated)
            self.stack.addWidget(pg)
            self.page_music = pg
        return self.page_music

    def _on_music_download_summary_updated(self, summary: object) -> None:
        if self._shut or summary is None:
            return
        active = int(getattr(summary, "active", 0) or 0)
        queued = int(getattr(summary, "queued", 0) or 0)
        done = int(getattr(summary, "done", 0) or 0) + int(getattr(summary, "skipped", 0) or 0)
        failed = int(getattr(summary, "failed", 0) or 0)
        speed_bps = float(getattr(summary, "total_speed_bps", 0.0) or 0.0)
        recent_title = ""
        quality_label = ""
        pm = self.page_music
        if pm is not None:
            hist_store = getattr(pm, "_history_store", None)
            if hist_store is not None:
                try:
                    rows = None
                    if callable(getattr(hist_store, "records", None)):
                        rows = hist_store.records()
                    elif callable(getattr(hist_store, "entries", None)):
                        rows = hist_store.entries()
                    if rows:
                        top = rows[0]
                        if isinstance(top, dict):
                            recent_title = str(top.get("title") or "")
                            quality_label = str(
                                top.get("quality_label")
                                or top.get("actual_quality")
                                or top.get("quality")
                                or ""
                            )
                        else:
                            recent_title = str(getattr(top, "title", "") or "")
                            quality_label = str(
                                getattr(top, "quality_label", "")
                                or getattr(top, "quality", "")
                                or ""
                            )
                except (AttributeError, IndexError, KeyError, RuntimeError, TypeError):
                    pass
        if hasattr(self, "omnibar") and hasattr(self.omnibar, "set_music_download_queue"):
            self.omnibar.set_music_download_queue(
                active=active,
                queued=queued,
                done=done,
                failed=failed,
                speed_bps=speed_bps,
                recent_title=recent_title,
                quality_label=quality_label,
            )
        if self._mini_pill is not None and hasattr(self._mini_pill, "set_music_download_hint"):
            self._mini_pill.set_music_download_hint(
                active=active,
                queued=queued,
                done=done,
                failed=failed,
                speed_bps=speed_bps,
                recent_title=recent_title,
                quality_label=quality_label,
            )

    def _is_pip_keeping(self, ws_id: str) -> bool:
        return bool(
            self._pip_window is not None
            and self._pip_window.is_active
            and self._pip_window.owner_workspace == ws_id
        )

    def _player_for_workspace(self, ws_id: str):
        if ws_id == "live" and self.page_live is not None and _qt_valid(self.page_live):
            return getattr(self.page_live, "_player", None) or getattr(self.page_live, "player", None)
        if ws_id == "cinema" and self.page_cinema is not None and _qt_valid(self.page_cinema):
            return self._peek_cinema_player(self.page_cinema)
        return None

    def _player_playback_generation(self, ws_id: str, player: object | None) -> int | None:
        if ws_id == "live" and self.page_live is not None and _qt_valid(self.page_live):
            gen = getattr(self.page_live, "_player_generation", None)
            if isinstance(gen, int) and gen >= 0:
                return gen
        if player is not None and _qt_valid(player):
            for attr in ("_generation", "_playback_gen", "playback_generation"):
                val = getattr(player, attr, None)
                if isinstance(val, int) and val >= 0:
                    return val
        return None

    @staticmethod
    def _is_player_actively_playing(player: object | None) -> bool:
        if player is None or not _qt_valid(player):
            return False
        try:
            is_playing_fn = getattr(player, "is_playing", None)
            if callable(is_playing_fn):
                return bool(is_playing_fn())
            playing_attr = getattr(player, "playing", None)
            if isinstance(playing_attr, bool):
                return playing_attr
        except RuntimeError:
            return False
        return False

    def _active_in_window_video_for_pip(self) -> tuple[str, object, str] | None:
        if self._db_portal_active:
            return None
        ws = self._current_workspace
        if ws == "live" and self.page_live is not None and _qt_valid(self.page_live):
            pg = self.page_live
            player = self._player_for_workspace("live")
            if not self._is_player_actively_playing(player):
                return None
            cur_ch = getattr(pg, "_current_channel", None)
            is_radio_fn = getattr(pg, "_is_radio_channel", None)
            if callable(is_radio_fn) and cur_ch is not None:
                try:
                    if is_radio_fn(cur_ch):
                        return None
                except (RuntimeError, TypeError, AttributeError):
                    pass
            sink = player.video_sink() if hasattr(player, "video_sink") else None
            if sink is None:
                return None
            now_lbl = getattr(player, "now_lbl", None)
            title = (
                now_lbl.text().strip()
                if (_qt_valid(now_lbl) and hasattr(now_lbl, "text"))
                else ""
            )
            if not title and cur_ch is not None:
                title = str(getattr(cur_ch, "name", "") or "").strip()
            return ("live", player, title or "直播")
        if ws == "cinema" and self.page_cinema is not None and _qt_valid(self.page_cinema):
            if self._has_standalone_cinema_window():
                return None
            player = self._player_for_workspace("cinema")
            if not self._is_player_actively_playing(player):
                return None
            sink = player.video_sink() if hasattr(player, "video_sink") else None
            if sink is None:
                return None
            now_lbl = getattr(player, "now_lbl", None)
            title = (
                now_lbl.text().strip()
                if (_qt_valid(now_lbl) and hasattr(now_lbl, "text"))
                else ""
            )
            return ("cinema", player, title or "影院")
        return None

    def _maybe_enter_auto_pip_on_minimize(self) -> bool:
        if self._shut or getattr(self, "_closing", False):
            return False
        if self._pip_window is not None and self._pip_window.is_active:
            return False
        candidate = self._active_in_window_video_for_pip()
        if candidate is None:
            return False
        ws_id, player, title = candidate
        cur_gen = self._player_playback_generation(ws_id, player)
        if self._pip_user_closed_ws == ws_id:
            if self._pip_user_closed_gen is None or cur_gen is None or cur_gen == self._pip_user_closed_gen:
                return False
            self._pip_user_closed_ws = ""
            self._pip_user_closed_gen = None
        if self._live_fullscreen:
            self._set_live_fullscreen(False)
        if self._cinema_fullscreen:
            self._set_cinema_fullscreen(False)
        if self.page_live is not None:
            self.page_live._pip_keep_alive = (ws_id == "live")
        if self.page_cinema is not None:
            self.page_cinema._pip_keep_alive = (ws_id == "cinema")
        self.pip_window.attach(ws_id, player, title or "小窗")
        self._auto_pip_active = True
        self._auto_pip_workspace = ws_id
        return True

    def _pause_cinema_on_media_focus_preempted(self) -> None:
        pg = getattr(self, "page_cinema", None)
        if pg is None or not _qt_valid(pg):
            return
        cb = getattr(pg, "_pause_on_media_focus_preempted", None)
        if callable(cb):
            cb()
            return
        fallback = getattr(pg, "pause_if_playing", None)
        if callable(fallback):
            fallback()

    def _exit_auto_pip_on_restore(self) -> bool:
        if not self._auto_pip_active:
            return False
        ws = self._auto_pip_workspace or (
            self._pip_window.owner_workspace
            if (self._pip_window is not None and _qt_valid(self._pip_window))
            else self._current_workspace
        )
        self._auto_pip_active = False
        self._auto_pip_workspace = ""
        self._close_pip()
        if ws == "cinema" and self.page_cinema is not None and _qt_valid(self.page_cinema):
            if self._current_workspace != "cinema":
                self.switch_workspace("cinema", target_page="cinema_watch")
            player = self._player_for_workspace("cinema")
            if self._is_player_actively_playing(player):
                try:
                    claim_media_focus("cinema", self._pause_cinema_on_media_focus_preempted)
                except RuntimeError:
                    pass
        elif ws == "live" and self.page_live is not None and _qt_valid(self.page_live):
            if self._current_workspace != "live":
                self.switch_workspace("live", target_page="live_home")
            player = self._player_for_workspace("live")
            if self._is_player_actively_playing(player):
                try:
                    claim_media_focus("live", self.page_live.pause_if_playing)
                except RuntimeError:
                    pass
        return True

    def _toggle_pip(self, ws_id: str) -> None:
        if self._pip_window is not None and self._pip_window.is_active and self._pip_window.owner_workspace == ws_id:
            self._close_pip()
            return
        if self._pip_window is not None and self._pip_window.is_active:
            self._close_pip()
        if ws_id == "cinema":
            pg = self._ensure_cinema_page()
            player = self._peek_cinema_player(pg)
            title = player.now_lbl.text().strip() if (player is not None and hasattr(player, "now_lbl")) else "影院"
        elif ws_id == "live":
            pg = self._ensure_live_page()
            player = getattr(pg, "_player", None) or getattr(pg, "player", None)
            title = player.now_lbl.text().strip() if hasattr(player, "now_lbl") else "直播"
        else:
            return
        sink = player.video_sink() if hasattr(player, "video_sink") else None
        if sink is None:
            self._flash_toast("播放后可打开小窗")
            return
        if self._live_fullscreen:
            self._set_live_fullscreen(False)
        if self._cinema_fullscreen:
            self._set_cinema_fullscreen(False)
        if self.page_live is not None:
            self.page_live._pip_keep_alive = (ws_id == "live")
        if self.page_cinema is not None:
            self.page_cinema._pip_keep_alive = (ws_id == "cinema")
        self._auto_pip_active = False
        self._auto_pip_workspace = ""
        self._pip_user_closed_ws = ""
        self._pip_user_closed_gen = None
        self.pip_window.attach(ws_id, player, title or "小窗")
        self._flash_toast("小窗已打开，切换页面后仍会播放")

    def _on_pip_closed_by_user(self, ws_id: str) -> None:
        # the button reads 「关闭小窗并停止播放」: the window is gone, its player must not go on unseen
        player = self._player_for_workspace(ws_id)
        self._pip_user_closed_ws = str(ws_id or "")
        self._pip_user_closed_gen = self._player_playback_generation(ws_id, player)
        self._close_pip()
        if ws_id == "live":
            self._stop_live_playback()
        elif ws_id == "cinema" and self.page_cinema is not None:
            left_watch = self._current_workspace != "cinema" or self._current_page != "cinema_watch"
            stop_fn = getattr(self.page_cinema, "stop_and_cancel_playback", None)
            if left_watch and callable(stop_fn):
                stop_fn()
            else:
                self.page_cinema.pause_if_playing()

    def _restore_from_pip(self, ws_id: str = "") -> None:
        if self._pip_window is None:
            return
        # the window has detached (owner cleared) before it emits: the owner comes with the signal
        ws = ws_id or self._pip_window.owner_workspace or self._current_workspace
        self._close_pip()
        if ws == "cinema":
            self.switch_workspace("cinema", target_page="cinema_watch")
            if self.page_cinema is not None:
                player = self._peek_cinema_player(self.page_cinema)
                is_playing_fn = getattr(player, "is_playing", None)
                try:
                    if callable(is_playing_fn) and is_playing_fn():
                        claim_media_focus("cinema", self._pause_cinema_on_media_focus_preempted)
                except RuntimeError:
                    pass
        elif ws == "live":
            self.switch_workspace("live", target_page="live_home")
            if self.page_live is not None:
                player = getattr(self.page_live, "_player", None) or getattr(self.page_live, "player", None)
                is_playing_fn = getattr(player, "is_playing", None)
                try:
                    if callable(is_playing_fn) and is_playing_fn():
                        claim_media_focus("live", self.page_live.pause_if_playing)
                except RuntimeError:
                    pass
        self._show_from_tray()

    def _close_pip(self) -> None:
        self._auto_pip_active = False
        self._auto_pip_workspace = ""
        if self._pip_window is not None:
            try:
                self._pip_window.detach()
            except Exception:
                pass
        if self.page_live is not None:
            self.page_live._pip_keep_alive = False
        if self.page_cinema is not None:
            self.page_cinema._pip_keep_alive = False

    def _stop_library_lightbox(self) -> None:
        lib = self._page_library
        if lib is None:
            return
        stop_fn = getattr(lib, "stop_lightbox_playback", None)
        if callable(stop_fn):
            try:
                stop_fn()
            except RuntimeError:
                pass
            return
        try:
            lb = lib.__dict__.get("lightbox") if hasattr(lib, "__dict__") else None
            if (
                hasattr(lib, "stage_stack")
                and lib.stage_stack.currentIndex() == 1
                and lb is not None
                and hasattr(lb, "stop_media")
            ):
                lb.stop_media()
        except RuntimeError:
            pass

    def _has_standalone_cinema_window(self) -> bool:
        pc = self.page_cinema
        if pc is None:
            return False
        pwin = self._peek_cinema_player_win(pc)
        if pwin is None:
            return False
        try:
            if getattr(pwin, "_shut", False):
                return False
            if getattr(pwin, "is_standalone", True) is False:
                return False
            is_vis_fn = getattr(pwin, "isVisible", None)
            is_vis = bool(is_vis_fn()) if callable(is_vis_fn) else bool(getattr(pwin, "visible", False))
            if not is_vis:
                return False
            is_win_fn = getattr(pwin, "isWindow", None)
            if callable(is_win_fn):
                return bool(is_win_fn())
            return True
        except RuntimeError:
            return False

    def _sync_cinema_watch_live_indicator(self, active: bool | None = None) -> None:
        if self.page_cinema is not None:
            self._bind_cinema_player_window(self.page_cinema)
        btn = self._nav_buttons.get("cinema_watch")
        if btn is None:
            return
        want = self._has_standalone_cinema_window() if active is None else bool(active)
        btn.set_live_playing(want)

    def _pause_cinema_for_exit(self, *, force: bool = False) -> None:
        if self._cinema_fullscreen:
            self._set_cinema_fullscreen(False)
        if self.page_cinema is None or self._is_pip_keeping("cinema"):
            return
        if (
            not force
            and not self._shut
            and not self._force_quit
            and not getattr(self, "_in_hide_event", False)
            and self._has_standalone_cinema_window()
        ):
            self._sync_cinema_watch_live_indicator()
            return
        try:
            self.page_cinema.pause_if_playing()
        except RuntimeError:
            pass
        self._sync_cinema_watch_live_indicator()

    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        if watched is self.page_live and event.type() == QEvent.Hide:
            if not self._is_pip_keeping("live"):
                self._stop_live_playback()
        elif (
            not self._shut
            and self.page_cinema is not None
            and watched is self._peek_cinema_player_win(self.page_cinema)
            and event.type() in (QEvent.Show, QEvent.Hide, QEvent.Close)
        ):
            if event.type() == QEvent.Close:
                self._sync_cinema_watch_live_indicator(False)
            else:
                self._sync_cinema_watch_live_indicator()
        elif (
            self._portal_shell_takeover
            and not self._shut
            and not getattr(self, "_closing", False)
            and event.type() in (QEvent.Show, QEvent.ZOrderChange)
            and watched in self._portal_guarded_overlays
        ):
            self._raise_active_db_portal()
        return super().eventFilter(watched, event)

    def _cycle_workspace(self) -> None:
        order = ("cinema", "live", "music", "grab", "ebook")
        index = order.index(self._current_workspace) if self._current_workspace in order else 0
        self.switch_workspace(order[(index + 1) % len(order)])

    def _search_in_live(self, keyword: str) -> None:
        self.switch_workspace("live", target_page="live_home")
        if self.page_live is not None:
            target = keyword.strip()
            if target.lower().startswith(("http://", "https://")) and ".m3u" in target.lower():
                self.page_live.import_edit.setText(target)
                self.page_live.import_playlist()
            else:
                self.page_live.search_keyword(target)

    def _set_live_fullscreen(self, active: bool) -> None:
        want = bool(active)
        if want == self._live_fullscreen:
            return
        if want and self._cinema_fullscreen:
            self._set_cinema_fullscreen(False)
        if want and self._ebook_fullscreen:
            self._set_ebook_fullscreen(False)
        self._live_fullscreen = want
        if want:
            self._live_restore_pending = False
            self._pre_fs_maximized = self.isMaximized()
            self.omnibar.hide()
            self.nav_rail.hide()
            self.omnibar.set_nav_rail_visible(False)
            if self._workspace_popover is not None:
                self._workspace_popover.dismiss()
            if self.page_live is not None:
                self.page_live.set_fullscreen_mode(True)
            self.showFullScreen()
        else:
            if self.page_live is not None:
                self.page_live.set_fullscreen_mode(False)
            if not self._portal_shell_takeover:
                self.omnibar.show()
            self.nav_rail.show()
            self.omnibar.set_nav_rail_visible(True)
            if self.isVisible() and not self.isMinimized():
                self._restore_live_window_mode()
            else:
                state = self.windowState()
                if state & Qt.WindowFullScreen:
                    self.setWindowState(state & ~Qt.WindowFullScreen)
                self._live_restore_pending = True

    def _restore_live_window_mode(self) -> None:
        self._live_restore_pending = False
        if self._pre_fs_maximized:
            self.showMaximized()
        else:
            self.showNormal()

    def _stop_live_playback(self, *, force: bool = False) -> None:
        self._set_live_fullscreen(False)
        if not force and self._is_pip_keeping("live"):
            return
        self._live_radio_keep_alive = False
        if self.page_live is not None:
            if not self._is_pip_keeping("live"):
                self.page_live._pip_keep_alive = False
            self.page_live.stop_playback()

    def _set_cinema_fullscreen(self, active: bool) -> None:
        want = bool(active)
        if want == self._cinema_fullscreen:
            return
        if want and self._live_fullscreen:
            self._set_live_fullscreen(False)
        if want and self._ebook_fullscreen:
            self._set_ebook_fullscreen(False)
        self._cinema_fullscreen = want
        if want:
            self._live_restore_pending = False
            self._pre_fs_maximized = self.isMaximized()
            self.omnibar.hide()
            self.nav_rail.hide()
            self.omnibar.set_nav_rail_visible(False)
            if self._workspace_popover is not None:
                self._workspace_popover.dismiss()
            if self.page_cinema is not None:
                self.page_cinema.set_fullscreen_mode(True)
            self.showFullScreen()
        else:
            if not self._portal_shell_takeover:
                self.omnibar.show()
            self.nav_rail.show()
            self.omnibar.set_nav_rail_visible(True)
            if self.page_cinema is not None:
                self.page_cinema.set_fullscreen_mode(False)
            if self.isVisible() and not self.isMinimized() and not getattr(self, "_in_hide_event", False):
                if self._pre_fs_maximized:
                    self.showMaximized()
                else:
                    self.showNormal()
            elif self.windowState() & Qt.WindowFullScreen:
                self.setWindowState(self.windowState() & ~Qt.WindowFullScreen)

    def _set_db_window_fullscreen(self, active: bool) -> None:
        # FS 全屏三态（B1 T7 duck-call 契约名，板块发全屏请求时门户会调本方法）。
        # 单向互斥仲裁：进入 db 全屏时若 cinema/live 全屏活着先退（调既有退出方法）；
        # 退出 db 全屏不自动恢复其他全屏。门户自身 bar 的显隐由 db_portal._set_chrome_visible 处理。
        want = bool(active)
        if want == self._db_fullscreen:
            return
        self._db_fullscreen = want
        if want:
            if self._cinema_fullscreen:
                self._set_cinema_fullscreen(False)
            if self._live_fullscreen:
                self._set_live_fullscreen(False)
            if self._ebook_fullscreen:
                self._set_ebook_fullscreen(False)
            self._pre_fs_maximized = self.isMaximized()
            self.showFullScreen()
        else:
            if (
                not self._shut
                and not getattr(self, "_closing", False)
                and self.isVisible()
                and not self.isMinimized()
                and not getattr(self, "_in_hide_event", False)
            ):
                if self._pre_fs_maximized:
                    self.showMaximized()
                else:
                    self.showNormal()
            elif self.windowState() & Qt.WindowFullScreen:
                self.setWindowState(self.windowState() & ~Qt.WindowFullScreen)

    def _set_cinema_watchlist_badge(self, count: int) -> None:
        btn = self._nav_buttons.get("cinema_watchlist")
        if btn is not None:
            btn.set_badge(int(count or 0), "accent")

    def _sync_cinema_nav_selection(self, section: str) -> None:
        if self._current_workspace != "cinema" or section not in _CINEMA_NAV_KEYS:
            self._sync_cinema_watch_live_indicator()
            return
        self._current_page = section
        self._workspace_last_page["cinema"] = section
        for k, btn in self._nav_buttons.items():
            btn.setChecked(k == section)
        self.nav_rail.set_active_button(self._nav_buttons.get(section), animate=True)
        self._sync_cinema_watch_live_indicator()
        if not self._defer_nav_icon_refresh:
            self._refresh_nav_icons()

    def _sync_live_nav_selection(self, section: str) -> None:
        if self._current_workspace != "live" or section not in _LIVE_NAV_KEYS:
            return
        btn_target = self._nav_buttons.get(section)
        if self._current_page == section and btn_target is not None and btn_target.isChecked():
            return
        self._current_page = section
        self._workspace_last_page["live"] = section
        for k, btn in self._nav_buttons.items():
            btn.setChecked(k == section)
        self.nav_rail.set_active_button(btn_target, animate=True)
        self._refresh_nav_icons()

    def _admit_from_cinema(self, raw_links: str) -> None:
        self.switch_workspace("grab", target_page="capture")
        self._submit_from_omnibar(raw_links, "")

    def _search_in_cinema(self, keyword: str) -> None:
        self.switch_workspace("cinema", target_page="cinema_discover")
        if self.page_cinema is not None:
            self.page_cinema.search_keyword(keyword)

    def _search_4k_from_cinema(self, title: str) -> None:
        kw = f"{str(title or '').strip()} 4K".strip()
        if not kw:
            return
        self.switch_workspace("grab", target_page="discover")
        self.page_discover.search_keyword(kw, tab="netdisk")

    def _set_ebook_fullscreen(self, active: bool) -> None:
        want = bool(active)
        if want == self._ebook_fullscreen:
            return
        if want and self._cinema_fullscreen:
            self._set_cinema_fullscreen(False)
        if want and self._live_fullscreen:
            self._set_live_fullscreen(False)
        self._ebook_fullscreen = want
        if want:
            self._live_restore_pending = False
            self._pre_fs_maximized = self.isMaximized()
            self.omnibar.hide()
            self.nav_rail.hide()
            self.omnibar.set_nav_rail_visible(False)
            if self._workspace_popover is not None:
                self._workspace_popover.dismiss()
            if self._page_ebook is not None and hasattr(self._page_ebook, "set_fullscreen_mode"):
                self._page_ebook.set_fullscreen_mode(True)
            self.showFullScreen()
        else:
            if not self._portal_shell_takeover:
                self.omnibar.show()
            self.nav_rail.show()
            self.omnibar.set_nav_rail_visible(True)
            if self._page_ebook is not None and hasattr(self._page_ebook, "set_fullscreen_mode"):
                self._page_ebook.set_fullscreen_mode(False)
            if self.isVisible() and not self.isMinimized() and not getattr(self, "_in_hide_event", False):
                if self._pre_fs_maximized:
                    self.showMaximized()
                else:
                    self.showNormal()
            elif self.windowState() & Qt.WindowFullScreen:
                self.setWindowState(self.windowState() & ~Qt.WindowFullScreen)

    def _sync_ebook_nav_selection(self, section: str) -> None:
        if self._current_workspace != "ebook" or section not in _EBOOK_NAV_KEYS:
            return
        btn_target = self._nav_buttons.get(section)
        if self._current_page == section and btn_target is not None and btn_target.isChecked():
            return
        self._current_page = section
        self._workspace_last_page["ebook"] = section
        for k, btn in self._nav_buttons.items():
            btn.setChecked(k == section)
        self.nav_rail.set_active_button(btn_target, animate=True)
        self._refresh_nav_icons()

    def _search_in_ebook(self, keyword: str) -> None:
        self.switch_workspace("ebook", target_page="ebook_discover")
        pg = self.page_ebook
        if pg is not None and hasattr(pg, "search_books"):
            pg.search_books(keyword)

    def _sync_music_nav_selection(self, section: str) -> None:
        if section in ("music_sources", "music_cnhifi", "music_player", "music_library"):
            section = "music_discover"
        if self._current_workspace != "music" or section not in _MUSIC_NAV_KEYS:
            return
        self._current_page = section
        self._workspace_last_page["music"] = section
        for k, btn in self._nav_buttons.items():
            btn.setChecked(k == section)
        self.nav_rail.set_active_button(self._nav_buttons.get(section), animate=True)
        self._refresh_nav_icons()

    def _search_in_music(self, keyword: str) -> None:
        text = str(keyword or "").strip()
        self.switch_workspace("music", target_page="music_discover")
        pg = self._ensure_music_page()
        if pg is None:
            return
        if hasattr(pg, "search_keyword"):
            pg.search_keyword(text)

    def _open_music_radar(self) -> None:
        self.switch_workspace("music", target_page="music_discover")

    def _play_stream_in_cinema(self, url: str) -> None:
        target = str(url or "").strip()
        if not target:
            return
        if self._is_pip_keeping("live"):
            self._close_pip()
            self._stop_live_playback()
        self.switch_workspace("cinema", target_page="cinema_watch")
        pg = self._ensure_cinema_page()
        from ...core.cinema_models import CinemaItem, PlayEpisode, PlayRoute, is_direct_stream_url, make_item_key

        if is_direct_stream_url(target) and hasattr(pg, "_play_direct_url"):
            pg._play_direct_url(target)
            return
        ep = PlayEpisode(name="直链播放", url=target, index=0)
        rt = PlayRoute(name="用户直链", source_id="direct", source_name="用户直链", episodes=(ep,))
        title = target.rsplit("/", 1)[-1].split("?", 1)[0] or "直链视频"
        item = CinemaItem(
            key=make_item_key(title, "", target),
            title=title,
            source_id="direct",
            source_name="用户直链",
            routes=(rt,),
        )
        pg.open_item(item, auto_play=True)

    def _open_m3u_in_live(self, url: str) -> None:
        target = str(url or "").strip()
        self.switch_workspace("live", target_page="live_sources")
        pg = self._ensure_live_page()
        if target and pg is not None and hasattr(pg, "import_edit"):
            pg.import_edit.setText(target)

    def open_local_video_in_cinema(self, file_path: str, resume_ms: int = 0) -> bool:
        """Hand off a local library video and its naturally sorted sibling episodes cleanly to Cinema."""
        raw = str(file_path or "").strip()
        if not raw:
            return False
        if raw.lower().startswith("file:"):
            raw = _file_url_to_local_path(raw) or raw
        fp = Path(raw).resolve()
        if not fp.is_file():
            self._flash_toast("未找到本地视频文件")
            return False
        if self._is_pip_keeping("live"):
            self._close_pip()
            self._stop_live_playback()
        self._stop_library_lightbox()
        self.switch_workspace("cinema", target_page="cinema_watch")
        pg = self._ensure_cinema_page()
        from ...core.cinema_models import CinemaItem, PlayEpisode, PlayRoute, make_item_key
        from ...core.cinema_store import WatchHistoryEntry

        siblings, active_idx = _collect_local_video_episodes(fp)
        episodes = tuple(
            PlayEpisode(name=label, url=_local_file_to_url(ep_path), index=idx)
            for idx, (label, ep_path) in enumerate(siblings)
        )
        clicked_ep = episodes[active_idx]
        if len(episodes) > 1:
            parent_title = fp.parent.name.strip()
            title = parent_title or fp.stem or fp.name
            item_key = make_item_key(title, "", str(fp.parent))
        else:
            title = fp.stem or fp.name
            item_key = make_item_key(title, "", str(fp))
        route = PlayRoute(
            name="本地作品库",
            source_id="direct",
            source_name="本地作品库",
            episodes=episodes,
            is_direct_stream=True,
        )
        item = CinemaItem(
            key=item_key,
            title=title,
            source_id="direct",
            source_name="本地作品库",
            routes=(route,),
        )
        eff_resume_ms = max(0, int(resume_ms or 0))
        if eff_resume_ms <= 0:
            eff_resume_ms = self._get_local_resume_ms(str(fp))
        resume_entry = WatchHistoryEntry(
            item_key=item.key,
            title=item.title,
            poster_url="",
            source_id="direct",
            vod_id="",
            detail_url="",
            route_name=route.name,
            episode_index=active_idx,
            episode_name=clicked_ep.name,
            episode_url=clicked_ep.url,
            position_ms=eff_resume_ms,
            duration_ms=0,
            updated_at=time.time(),
        )
        self._bind_cinema_local_progress_sync(pg)
        pg.open_item(item, auto_play=True, resume_entry=resume_entry)
        self._bind_cinema_player_window(pg)
        self._bind_cinema_local_progress_sync(pg, force=True)
        if len(episodes) > 1:
            self._flash_toast(f"已在影院打开：{fp.name}（共 {len(episodes)} 集）")
        else:
            self._flash_toast(f"已在影院打开：{fp.name}")
        return True

    def enqueue_local_audio_in_music(self, file_paths: object) -> int:
        """Hand off one or more local library audio files cleanly into MusicHubPage's playback queue."""
        raw_list = [file_paths] if isinstance(file_paths, (str, Path)) else list(file_paths or ())
        resolved: list[Path] = []
        for item in raw_list:
            s = str(item or "").strip()
            if not s:
                continue
            fp = Path(s).resolve()
            if fp.is_file():
                resolved.append(fp)
        if not resolved:
            self._flash_toast("未找到本地音频文件")
            return 0
        # Music playback was intentionally removed (music workspace is now a pure downloader).
        # Open the local audio file cleanly in the user's system default player instead.
        try:
            os.startfile(str(resolved[0]))  # type: ignore[attr-defined]
            self._flash_toast(f"已调用系统播放器打开：{resolved[0].name}")
            return len(resolved)
        except Exception:
            self._flash_toast("音乐板块已精简为下载器，请在本地文件夹使用系统播放器打开")
            return 0

    def _open_library_item_from_palette(self, item_id: int, fallback_query: str = "") -> None:
        self.switch_page("library")
        if hasattr(self.page_library, "focus_item"):
            self.page_library.focus_item(item_id, fallback_text=fallback_query, open_lightbox=True)
        elif fallback_query:
            self.page_library.search_edit.setText(fallback_query)
            self.page_library.refresh()

    def _apply_workspace_rail(self, ws_id: str) -> None:
        nav_sets = {
            "cinema": _CINEMA_NAV_KEYS,
            "grab": _GRAB_NAV_KEYS,
            "live": _LIVE_NAV_KEYS,
            "music": _MUSIC_NAV_KEYS,
            "ebook": _EBOOK_NAV_KEYS,
        }
        visible_keys = nav_sets.get(ws_id, _GRAB_NAV_KEYS)
        for wk, wbtn in self._ws_rail_buttons.items():
            wbtn.setChecked(wk == ws_id)
        if hasattr(self, "_sub_nav_hdr"):
            self._sub_nav_hdr.setText(_SUB_NAV_SECTION_TITLES.get(ws_id, "功能视图"))
        for k, btn in self._nav_buttons.items():
            btn.setVisible(k in visible_keys or k == "control")
        self._sync_cinema_watch_live_indicator()
        next_workspace = {
            "cinema": "live",
            "live": "music",
            "music": "grab",
            "grab": "ebook",
            "ebook": "cinema",
        }.get(ws_id, "cinema")
        next_labels = {
            "cinema": "影院",
            "live": "直播",
            "music": "音乐",
            "grab": "采集",
            "ebook": "电子书",
        }
        next_icons = {
            "cinema": "film",
            "live": "tv",
            "music": "music",
            "grab": "download",
            "ebook": "book",
        }
        if hasattr(self, "ws_quick_btn"):
            self.ws_quick_btn.set_short_label(next_labels[next_workspace])
            self.ws_quick_btn.setProperty("_icon_name", next_icons[next_workspace])
            if not self._rail_collapsed:
                self.ws_quick_btn.setText(f"  {next_labels[next_workspace]}")
            if not self._defer_nav_icon_refresh:
                self._refresh_nav_icons()
        self.omnibar.set_workspace_mode(ws_id)
        self.omnibar.set_nav_rail_visible(not self.nav_rail.isHidden())
        if self._workspace_popover is not None:
            self._workspace_popover.set_active_workspace(ws_id)
        self._apply_adaptive_rail_metrics()

    def switch_workspace(self, ws_id: str, *, target_page: str | None = None) -> None:
        norm = str(ws_id or "").strip().lower()
        if norm not in {"cinema", "grab", "live", "music", "ebook"}:
            norm = "grab"
        # E5 清场守卫：门户活着时切页先停泊门户，避免销毁重建卡顿
        if self._db_portal_active:
            self._park_db_portal()
        if self._current_workspace == "live" and norm != "live":
            self._stop_live_playback()
        if self._current_workspace == "cinema" and norm != "cinema":
            self._pause_cinema_for_exit()
        if self._current_workspace == "ebook" and norm != "ebook" and self._ebook_fullscreen:
            self._set_ebook_fullscreen(False)
        if norm != "grab":
            self._stop_library_lightbox()
        if self._pip_user_closed_ws and norm != self._pip_user_closed_ws:
            self._pip_user_closed_ws = ""
            self._pip_user_closed_gen = None
        self._current_workspace = norm
        if norm == "cinema":
            self._ensure_cinema_page()
        elif norm == "live":
            self._ensure_live_page()
        elif norm == "music":
            self._ensure_music_page()
        elif norm == "ebook":
            _ = self.page_ebook
        prev_defer = bool(self._defer_nav_icon_refresh)
        self._defer_nav_icon_refresh = True
        try:
            self._apply_workspace_rail(norm)
            defaults = {
                "cinema": "cinema_discover",
                "grab": "capture",
                "live": "live_home",
                "music": "music_discover",
                "ebook": "ebook_discover",
            }
            dest = target_page or self._workspace_last_page.get(norm) or defaults[norm]
            self.switch_page(dest)
        finally:
            self._defer_nav_icon_refresh = prev_defer
        if not self._defer_nav_icon_refresh:
            self._refresh_nav_icons()

    def switch_page(self, key: str) -> None:
        # E5 清场守卫：门户活着时切页先停泊门户，避免销毁重建卡顿
        if self._db_portal_active:
            self._park_db_portal()
        raw_music_key = ""
        if key in ("music_sources", "music_cnhifi", "music_player", "music_library"):
            raw_music_key = key
            key = "music_discover"
        if self._pending_refresh_page and self._pending_refresh_page != key:
            self._pending_refresh_page = ""
            self._page_refresh_timer.stop()
        if key != "library":
            self._stop_library_lightbox()
        if self._ebook_fullscreen and key not in _EBOOK_NAV_KEYS:
            self._set_ebook_fullscreen(False)
        if key in _LIVE_NAV_KEYS:
            if self._current_workspace != "live":
                self._pause_cinema_for_exit()
                self._current_workspace = "live"
                prev_defer = bool(self._defer_nav_icon_refresh)
                self._defer_nav_icon_refresh = True
                try:
                    self._apply_workspace_rail("live")
                finally:
                    self._defer_nav_icon_refresh = prev_defer
            pg = self._ensure_live_page()
            self._current_page = key
            self._workspace_last_page["live"] = key
            for k, btn in self._nav_buttons.items():
                btn.setChecked(k == key)
            self.nav_rail.set_active_button(self._nav_buttons.get(key), animate=True)
            self.stack.setCurrentWidget(pg)
            if key == "live_fav" and hasattr(pg, "show_favorites_view"):
                pg.show_favorites_view()
            elif key == "live_sources" and hasattr(pg, "show_sources_view"):
                pg.show_sources_view()
            elif key == "live_tv" and hasattr(pg, "show_famelack_mode"):
                pg.show_famelack_mode("tv")
            elif key == "live_radio" and hasattr(pg, "show_famelack_mode"):
                pg.show_famelack_mode("radio")
            elif key == "live_webcams" and hasattr(pg, "show_famelack_mode"):
                pg.show_famelack_mode("webcams")
            elif key == "live_home" and hasattr(pg, "show_home_view"):
                pg.show_home_view()
            if not self._defer_nav_icon_refresh:
                self._refresh_nav_icons()
            self._refresh_mini_player()
            return
        if self._current_workspace == "live" and key not in _LIVE_NAV_KEYS:
            self._stop_live_playback()
        if key in _EBOOK_NAV_KEYS:
            if self._current_workspace != "ebook":
                self._pause_cinema_for_exit()
                self._current_workspace = "ebook"
                prev_defer = bool(self._defer_nav_icon_refresh)
                self._defer_nav_icon_refresh = True
                try:
                    self._apply_workspace_rail("ebook")
                finally:
                    self._defer_nav_icon_refresh = prev_defer
            pg = self.page_ebook
            self._current_page = key
            self._workspace_last_page["ebook"] = key
            for k, btn in self._nav_buttons.items():
                btn.setChecked(k == key)
            self.nav_rail.set_active_button(self._nav_buttons.get(key), animate=True)
            self.stack.setCurrentWidget(pg)
            if hasattr(pg, "switch_section"):
                pg.switch_section(key)
            elif hasattr(pg, "set_section"):
                pg.set_section(key)
            self._sync_cinema_watch_live_indicator()
            if not self._defer_nav_icon_refresh:
                self._refresh_nav_icons()
            self._refresh_mini_player()
            return
        if key in _MUSIC_NAV_KEYS:
            if self._current_workspace != "music":
                self._pause_cinema_for_exit()
                self._current_workspace = "music"
                prev_defer = bool(self._defer_nav_icon_refresh)
                self._defer_nav_icon_refresh = True
                try:
                    self._apply_workspace_rail("music")
                finally:
                    self._defer_nav_icon_refresh = prev_defer
            pg = self._ensure_music_page()
            self._current_page = key
            self._workspace_last_page["music"] = key
            for k, btn in self._nav_buttons.items():
                btn.setChecked(k == key)
            self.nav_rail.set_active_button(self._nav_buttons.get(key), animate=True)
            self.stack.setCurrentWidget(pg)
            if hasattr(pg, "set_section"):
                pg.set_section(raw_music_key or key)
            self._sync_cinema_watch_live_indicator()
            if not self._defer_nav_icon_refresh:
                self._refresh_nav_icons()
            self._refresh_mini_player()
            return
        if key in _CINEMA_NAV_KEYS:
            if self._current_workspace != "cinema":
                self._current_workspace = "cinema"
                prev_defer = bool(self._defer_nav_icon_refresh)
                self._defer_nav_icon_refresh = True
                try:
                    self._apply_workspace_rail("cinema")
                finally:
                    self._defer_nav_icon_refresh = prev_defer
            pg = self._ensure_cinema_page()
            self._current_page = key
            self._workspace_last_page["cinema"] = key
            for k, btn in self._nav_buttons.items():
                btn.setChecked(k == key)
            self.nav_rail.set_active_button(self._nav_buttons.get(key), animate=True)
            self.stack.setCurrentWidget(pg)
            pg.set_section(key)
            self._sync_cinema_watch_live_indicator()
            if not self._defer_nav_icon_refresh:
                self._refresh_nav_icons()
            self._refresh_mini_player()
            return
        just_created = False
        if key in _LAZY_PAGE_KEYS:
            was_hydrated = key in self._pages
            self._ensure_lazy_page(key)
            just_created = (not was_hydrated) and (key in self._pages)
        if key not in self._pages:
            return
        if key == "control":
            self._pause_cinema_for_exit()
        elif key in _GRAB_NAV_KEYS and self._current_workspace != "grab":
            self._pause_cinema_for_exit()
            self._current_workspace = "grab"
            prev_defer = bool(self._defer_nav_icon_refresh)
            self._defer_nav_icon_refresh = True
            try:
                self._apply_workspace_rail("grab")
            finally:
                self._defer_nav_icon_refresh = prev_defer
        self._current_page = key
        if key in _GRAB_NAV_KEYS:
            self._workspace_last_page["grab"] = key
        for k, btn in self._nav_buttons.items():
            btn.setChecked(k == key)
        self.nav_rail.set_active_button(self._nav_buttons.get(key), animate=True)
        w = self._pages[key]
        self.stack.setCurrentWidget(w)
        if key == "discover":
            self.page_discover.ensure_tab()
        elif key == "sniff":
            self.page_sniff.ensure_initialized()
        elif key == "transfers":
            if not just_created:
                self._schedule_page_refresh("transfers")
            self._sync_empty_queue_pause_state()
        elif key == "subscriptions":
            if not just_created:
                self._schedule_page_refresh("subscriptions")
        elif key == "library":
            if not just_created:
                self._schedule_page_refresh("library")
        elif key == "control":
            if not just_created:
                self._schedule_page_refresh("control")
        if not self._defer_nav_icon_refresh:
            self._refresh_nav_icons()
        self._refresh_mini_player()

    def _schedule_page_refresh(self, key: str) -> None:
        if self._shut:
            return
        self._pending_refresh_page = str(key or "")
        self._page_refresh_timer.start(0)

    def _run_scheduled_page_refresh(self) -> None:
        if self._shut:
            return
        key = self._pending_refresh_page
        self._pending_refresh_page = ""
        if not key or key != self._current_page:
            return
        try:
            if key == "transfers" and self._page_transfers is not None:
                self._page_transfers.refresh()
                self._sync_empty_queue_pause_state()
            elif key == "subscriptions" and self._page_subscriptions is not None:
                self._page_subscriptions.refresh()
            elif key == "library" and self._page_library is not None:
                self._page_library.refresh()
            elif key == "control" and self._page_control is not None:
                self._page_control.refresh_health_and_updates(force=False)
        except RuntimeError:
            pass

    def _unsubscribe_media_focus(self) -> None:
        unsub = getattr(self, "_unsub_media_focus", None)
        if callable(unsub):
            self._unsub_media_focus = None
            try:
                unsub()
            except Exception:
                pass

    def _pause_discover_music(self) -> None:
        if getattr(self, "_shut", False):
            return
        disc = self._page_discover
        if disc is None:
            return
        try:
            ws = disc.music_workspace() if hasattr(disc, "music_workspace") else None
            player = getattr(ws, "player", None) if ws is not None else None
            if player is not None:
                playing = False
                if hasattr(player, "mini_state") and callable(player.mini_state):
                    state = player.mini_state()
                    playing = bool(state[2]) if isinstance(state, (tuple, list)) and len(state) >= 3 else False
                elif isinstance(getattr(player, "playing", None), bool):
                    playing = bool(player.playing)
                if playing:
                    pause_if_fn = getattr(player, "pause_if_playing", None)
                    pause_fn = getattr(player, "pause", None)
                    toggle_fn = getattr(player, "toggle", None)
                    inner = getattr(player, "player", None)
                    if callable(pause_if_fn):
                        pause_if_fn()
                    elif callable(pause_fn):
                        pause_fn()
                    elif callable(toggle_fn):
                        toggle_fn()
                    elif inner is not None and callable(getattr(inner, "pause", None)):
                        inner.pause()
        except RuntimeError:
            return
        try:
            self._refresh_mini_player()
        except RuntimeError:
            pass

    def _on_discover_music_state_changed(self) -> None:
        if getattr(self, "_shut", False):
            return
        disc = self._page_discover
        if disc is not None:
            try:
                ws = disc.music_workspace() if hasattr(disc, "music_workspace") else None
                player = getattr(ws, "player", None) if ws is not None else None
                if player is not None and hasattr(player, "mini_state") and callable(player.mini_state):
                    state = player.mini_state()
                    if isinstance(state, (tuple, list)) and len(state) >= 3 and bool(state[2]):
                        claim_media_focus("discover_music", self._pause_discover_music)
            except RuntimeError:
                return
        try:
            self._refresh_mini_player()
        except RuntimeError:
            pass

    def _on_media_focus_changed(self, owner: str | None) -> None:
        if getattr(self, "_shut", False):
            return
        try:
            pip = self._pip_window
            if (
                owner is not None
                and owner != "pip"
                and pip is not None
                and pip.is_active
                and owner != getattr(pip, "owner_workspace", "")
            ):
                if owner == "cinema" and getattr(pip, "owner_workspace", "") == "live":
                    pip.pause_if_playing()
                    self._close_pip()
                    self._stop_live_playback()
                else:
                    pip.pause_if_playing()
        except RuntimeError:
            pass
        if owner in ("music", "discover_music"):
            if self.page_cinema is not None and not self._cinema_fullscreen:
                try:
                    self.page_cinema.pause_if_playing()
                except RuntimeError:
                    pass
            if self.page_live is not None and not self._live_fullscreen:
                try:
                    self.page_live.pause_if_playing()
                except RuntimeError:
                    pass
        try:
            self._refresh_mini_player()
        except RuntimeError:
            pass

    def _refresh_mini_player(self) -> None:
        if not hasattr(self, "mini_player"):
            return
        was_hidden = self.mini_player.isHidden()
        try:
            self._refresh_mini_player_inner()
        finally:
            if self.mini_player.isHidden() != was_hidden:
                self._apply_adaptive_rail_metrics()

    @staticmethod
    def _music_page_active_track(pg: object) -> object | None:
        if pg is None:
            return None
        getter = getattr(pg, "_active_track", None)
        if callable(getter):
            try:
                return getter()
            except Exception:
                pass
        queue = getattr(pg, "_queue", None)
        idx = getattr(pg, "_queue_index", -1)
        if isinstance(queue, (list, tuple)) and isinstance(idx, int) and 0 <= idx < len(queue):
            return queue[idx]
        return None

    @classmethod
    def _music_page_track_invalid(cls, pg: object) -> tuple[bool, str]:
        tr = cls._music_page_active_track(pg)
        if tr is None:
            return (False, "")
        tid = str(getattr(tr, "track_id", "") or "").strip()
        invalid = bool(getattr(tr, "playback_invalid", False))
        reason = str(getattr(tr, "invalid_reason", "") or "").strip()
        return (invalid or _has_raw_playback_error(reason), tid)

    def _sync_omnibar_music_state(
        self,
        *,
        playing: bool,
        title: str = "",
        track_id: str = "",
        invalid: bool = False,
    ) -> None:
        bar = getattr(self, "omnibar", None)
        if bar is not None and hasattr(bar, "sync_music_playback_state"):
            try:
                bar.sync_music_playback_state(
                    playing=playing,
                    title=title,
                    track_id=track_id,
                    invalid=invalid,
                )
            except RuntimeError:
                pass

    def _refresh_mini_player_inner(self) -> None:
        if self.page_music is not None:
            pg = self.page_music
            playing = bool(pg.is_playing()) if hasattr(pg, "is_playing") else False
            raw_sum = pg.current_track_summary() if hasattr(pg, "current_track_summary") else None
            title, sub, has_track, pct = "", "", False, 0.0
            summary_invalid = False
            track_invalid, track_id = self._music_page_track_invalid(pg)
            if isinstance(raw_sum, dict):
                title = str(raw_sum.get("title") or "")
                sub = str(raw_sum.get("sub") or raw_sum.get("artist") or "")
                has_track = bool(raw_sum.get("has_track", bool(title)))
                pct = float(raw_sum.get("progress_pct", 0.0) or 0.0)
                if "playing" in raw_sum:
                    playing = bool(raw_sum.get("playing"))
                if not track_id:
                    track_id = str(raw_sum.get("track_id") or raw_sum.get("item_id") or "").strip()
                summary_invalid = (
                    bool(raw_sum.get("playback_invalid"))
                    or bool(raw_sum.get("invalid"))
                    or bool(raw_sum.get("failed"))
                    or bool(raw_sum.get("error"))
                    or str(raw_sum.get("status") or "").strip().lower() in ("error", "failed", "invalid")
                )
            elif isinstance(raw_sum, (tuple, list)):
                if len(raw_sum) >= 4:
                    title, sub = str(raw_sum[0] or ""), str(raw_sum[1] or "")
                    playing = bool(raw_sum[2])
                    has_track = bool(raw_sum[3])
                    if len(raw_sum) >= 5:
                        pct = float(raw_sum[4] or 0.0)
                elif len(raw_sum) >= 2:
                    title, sub = str(raw_sum[0] or ""), str(raw_sum[1] or "")
                    has_track = bool(title)
                elif len(raw_sum) == 1:
                    title = str(raw_sum[0] or "")
                    has_track = bool(title)
            elif isinstance(raw_sum, str) and raw_sum.strip():
                title = raw_sum.strip()
                has_track = True

            raw_error_in_copy = _has_raw_playback_error(title) or _has_raw_playback_error(sub)
            is_invalid = track_invalid or summary_invalid or raw_error_in_copy
            if is_invalid:
                self.mini_player.set_track_state("", "", False, False, progress_pct=0.0)
                if self._mini_pill is not None:
                    if hasattr(self._mini_pill, "set_music_standby"):
                        self._mini_pill.set_music_standby(clear_music_resume=True)
                    else:
                        self._mini_pill.set_now_playing_hint("", playing=False)
                    self._sync_mini_pill_hifi_badge(False)
                self._sync_omnibar_music_state(
                    playing=False,
                    title=title,
                    track_id=track_id,
                    invalid=True,
                )
                return

            if has_track:
                on_music_ws = self._current_workspace == "music"
                self.mini_player.set_track_state(
                    title,
                    sub,
                    playing,
                    bool(has_track and not on_music_ws),
                    progress_pct=pct,
                )
                if self._mini_pill is not None:
                    self._mini_pill.set_now_playing_hint(title if playing else "", playing=playing)
                    self._sync_mini_pill_hifi_badge(playing)
                self._sync_omnibar_music_state(
                    playing=playing,
                    title=title,
                    track_id=track_id,
                    invalid=False,
                )
                return
        disc = self._page_discover
        ws = disc.music_workspace() if disc is not None else None
        player = getattr(ws, "player", None) if ws is not None else None
        if player is None or not hasattr(player, "mini_state"):
            self.mini_player.set_track_state("", "", False, False, progress_pct=0.0)
            if self._mini_pill is not None:
                self._mini_pill.set_now_playing_hint("", playing=False)
                self._sync_mini_pill_hifi_badge(False)
            self._sync_omnibar_music_state(playing=False, invalid=False)
            return
        if hasattr(player, "position_pct_changed") and getattr(self, "_mini_progress_player", None) is not player:
            self._mini_progress_player = player
            player.position_pct_changed.connect(self.mini_player.set_progress_pct)
        title, sub, playing, has_track = player.mini_state()
        pct = float(getattr(player, "progress_pct", 0.0) or 0.0)
        if _has_raw_playback_error(title) or _has_raw_playback_error(sub):
            self.mini_player.set_track_state("", "", False, False, progress_pct=0.0)
            if self._mini_pill is not None:
                if hasattr(self._mini_pill, "set_music_standby"):
                    self._mini_pill.set_music_standby(clear_music_resume=True)
                else:
                    self._mini_pill.set_now_playing_hint("", playing=False)
                self._sync_mini_pill_hifi_badge(False)
            self._sync_omnibar_music_state(playing=False, title=str(title or ""), invalid=True)
            return
        on_music_view = (
            self._current_workspace == "music"
            or (self._current_page == "discover" and disc is not None and disc.current_tab() == "music")
        )
        self.mini_player.set_track_state(title, sub, playing, bool(has_track and not on_music_view), progress_pct=pct)
        if self._mini_pill is not None:
            self._mini_pill.set_now_playing_hint(title if playing else "", playing=bool(playing))
            self._sync_mini_pill_hifi_badge(False)
        self._sync_omnibar_music_state(playing=bool(playing), title=str(title or ""), invalid=False)

    def _sync_mini_pill_hifi_badge(self, playing: bool) -> None:
        pill = self._mini_pill
        if pill is None or not hasattr(pill, "set_hifi_badge"):
            return
        pg = self.page_music
        if not playing or pg is None:
            try:
                pill.set_hifi_badge("", False)
            except RuntimeError:
                pass
            return
        try:
            track_invalid, _tid = self._music_page_track_invalid(pg)
            if track_invalid:
                pill.set_hifi_badge("", False)
                return
            hifi_pill = getattr(pg, "hifi_pill", None)
            st = getattr(hifi_pill, "_signal_state", None)
            st = st if isinstance(st, dict) else {}
            tel = getattr(pg, "_hifi_telemetry", None)
            tel = tel if isinstance(tel, dict) else {}
            if (
                bool(st.get("error"))
                or bool(st.get("standby"))
                or ("active" in st and not bool(st.get("active")))
                or ("playing" in st and not bool(st.get("playing")))
                or bool(tel.get("error"))
                or ("active" in tel and not bool(tel.get("active")))
            ):
                pill.set_hifi_badge("", False)
                return
            sr = int(st.get("sample_rate") or tel.get("sample_rate") or 0)
            bd = int(st.get("bit_depth") or tel.get("bit_depth") or 0)
            dsd = str(st.get("dsd_label") or "").strip()
            dop = bool(tel.get("dop_active", False))
            bp = bool(st.get("bit_perfect", tel.get("bit_perfect", False)))
            src_fmt = str(tel.get("source_format") or "").strip()
            badge = ""
            if dsd or dop:
                badge = f"DoP {dsd.upper() if dsd else 'DSD64'}"
            elif sr > 0 and bd > 0:
                if sr >= 1000 and sr % 1000 == 0:
                    rate_s = f"{sr // 1000}k"
                elif sr >= 1000:
                    rate_s = f"{sr / 1000:.1f}".rstrip("0").rstrip(".") + "k"
                else:
                    rate_s = f"{sr}Hz"
                spec = f"{bd}bit/{rate_s}"
                if bp:
                    badge = f"Bit-Perfect {spec}"
                elif sr > 48000 or bd > 16:
                    badge = f"Hi-Res {spec}"
                else:
                    badge = f"FLAC {spec}"
            elif src_fmt and any(k in src_fmt.upper() for k in ("FLAC", "ALAC", "WAV", "DSD", "HI-RES", "24BIT", "16BIT", "APE")):
                badge = src_fmt[:24]
            elif bp:
                badge = "Bit-Perfect"
            if _has_raw_playback_error(badge):
                badge = ""
                bp = False
            pill.set_hifi_badge(badge, bp and bool(badge))
        except (RuntimeError, TypeError, ValueError):
            pass

    def _mini_toggle_play(self) -> None:
        if self.page_music is not None and hasattr(self.page_music, "toggle_play"):
            self.page_music.toggle_play()
            return
        disc = self._page_discover
        ws = disc.music_workspace() if disc is not None else None
        player = getattr(ws, "player", None) if ws is not None else None
        if player is not None and hasattr(player, "toggle"):
            player.toggle()

    def _mini_next_track(self) -> None:
        if self.page_music is not None and hasattr(self.page_music, "next_track"):
            self.page_music.next_track()
            return
        disc = self._page_discover
        ws = disc.music_workspace() if disc is not None else None
        player = getattr(ws, "player", None) if ws is not None else None
        if player is not None and hasattr(player, "next_requested"):
            player.next_requested.emit()

    def _mini_open_music(self) -> None:
        self.switch_workspace("music")

    def _apply_adaptive_rail_metrics(self) -> None:
        if not hasattr(self, "nav_rail") or not hasattr(self, "_nav_lay"):
            return
        win_h = max(0, int(self.height() or 0))
        collapsed = bool(self._rail_collapsed)
        ideal_h = _RAIL_BTN_H_COLLAPSED if collapsed else _RAIL_BTN_H_EXPANDED
        compact = win_h < 760
        spacing = 2 if compact else 4
        v_pad = 4 if win_h < 700 else (6 if compact else (10 if collapsed else 12))
        margins = (8, v_pad, 8, v_pad) if collapsed else ((10, v_pad, 10, v_pad) if compact else (12, 12, 10, 12))

        upper_btns: list[NavRailButton] = list(self._ws_rail_buttons.values()) + [
            b for k, b in self._nav_buttons.items() if k != "control"
        ]
        if hasattr(self, "ws_quick_btn"):
            upper_btns.append(self.ws_quick_btn)
        footer_btns: list[NavRailButton] = []
        if hasattr(self, "app_update_btn"):
            footer_btns.append(self.app_update_btn)
        if hasattr(self, "accounts_btn"):
            footer_btns.append(self.accounts_btn)
        ctrl_btn = self._nav_buttons.get("control")
        if ctrl_btn is not None:
            footer_btns.append(ctrl_btn)
        all_btns = upper_btns + footer_btns
        vis_btns = [b for b in all_btns if not b.isHidden()]

        floor_btn_h = min(
            (b.minimum_rail_height(collapsed=collapsed) for b in vis_btns),
            default=(35 if collapsed else 28),
        )
        pref_min_h = max(
            (b.minimum_rail_height(collapsed=collapsed) for b in vis_btns),
            default=(35 if collapsed else 28),
        )

        self._nav_lay.setContentsMargins(*margins)
        self._nav_lay.setSpacing(spacing)
        if hasattr(self, "_nav_upper_lay"):
            self._nav_upper_lay.setSpacing(spacing)

        rail_h = int(self.nav_rail.height() or 0)
        bar_h = int(self.omnibar.height() or 48) if (hasattr(self, "omnibar") and not self.omnibar.isHidden()) else 0
        avail_h = rail_h if rail_h >= 200 else max(200, win_h - bar_h)

        vis_upper = sum(1 for b in upper_btns if not b.isHidden())
        vis_footer = sum(1 for b in footer_btns if not b.isHidden())
        vis_total = vis_upper + vis_footer

        def _fixed_overhead(include_disk: bool) -> int:
            hdr = getattr(self, "_sub_nav_hdr", None) or getattr(self, "_ws_rail_div", None)
            hdr_vis = hdr is not None and not hdr.isHidden()
            hdr_h = (
                int(
                    hdr.minimumHeight()
                    if hdr.minimumHeight() > 0
                    else (hdr.sizeHint().height() or hdr.height() or (10 if collapsed else 22))
                )
                if hdr_vis
                else 0
            )
            upper_items = vis_upper + (1 if hdr_vis else 0)
            upper_fixed = hdr_h + max(0, upper_items - 1) * spacing
            mini_vis = hasattr(self, "mini_player") and not self.mini_player.isHidden()
            mini_h = int(self.mini_player.sizeHint().height() or self.mini_player.height() or 48) if mini_vis else 0
            disk_h = (
                int(self.disk_card.sizeHint().height() or self.disk_card.height() or 44)
                if (include_disk and hasattr(self, "disk_card"))
                else 0
            )
            div_vis = hasattr(self, "_rail_div") and not self._rail_div.isHidden()
            footer_items = vis_footer + (1 if div_vis else 0) + (1 if mini_vis else 0) + (1 if include_disk else 0)
            footer_fixed = (1 if div_vis else 0) + mini_h + disk_h + max(0, footer_items - 1) * spacing
            return margins[1] + margins[3] + upper_fixed + spacing + footer_fixed

        want_disk = (not collapsed) and hasattr(self, "disk_card")
        if want_disk and vis_total > 0 and (avail_h - _fixed_overhead(True)) < (vis_total * ideal_h):
            want_disk = False
        if hasattr(self, "disk_card"):
            self.disk_card.setVisible(want_disk)

        fixed_h = _fixed_overhead(want_disk)
        fit_h = ((avail_h - fixed_h) // vis_total) if vis_total > 0 else ideal_h
        if fit_h >= pref_min_h:
            btn_h = min(ideal_h, fit_h)
        else:
            btn_h = max(floor_btn_h, min(ideal_h, fit_h))

        for b in all_btns:
            b.setFixedHeight(btn_h)
        if hasattr(self, "_nav_upper_lay"):
            self._nav_upper_lay.activate()
        self._nav_lay.activate()
        active_btn = self._nav_buttons.get(getattr(self, "_current_page", ""))
        if active_btn is not None and not active_btn.isHidden():
            if hasattr(self, "_nav_scroll") and active_btn in upper_btns:
                self._nav_scroll.ensureWidgetVisible(active_btn, 0, 4)
            self.nav_rail.set_active_button(active_btn, animate=False)

    def _set_rail_collapsed(self, collapsed: bool) -> None:
        self._rail_collapsed = bool(collapsed)
        target_w = 68 if self._rail_collapsed else 208
        was_updates = self.updatesEnabled()
        self.setUpdatesEnabled(False)
        try:
            if self._rail_collapsed:
                for wbtn in self._ws_rail_buttons.values():
                    wbtn.setText("")
                    wbtn.set_collapsed(True)
                for btn in self._nav_buttons.values():
                    btn.setText("")
                    btn.set_collapsed(True)
                if hasattr(self, "ws_quick_btn"):
                    self.ws_quick_btn.setText("")
                    self.ws_quick_btn.set_collapsed(True)
                if hasattr(self, "app_update_btn"):
                    self.app_update_btn.setText("")
                    self.app_update_btn.set_collapsed(True)
                self.accounts_btn.setText("")
                self.accounts_btn.set_collapsed(True)
            else:
                for wk, wlbl in self._ws_rail_labels.items():
                    wbtn = self._ws_rail_buttons[wk]
                    wbtn.setText(f"  {wlbl}")
                    wbtn.set_collapsed(False)
                for k, base_lbl in self._nav_labels.items():
                    self._nav_buttons[k].setText(f"  {base_lbl}")
                    self._nav_buttons[k].set_collapsed(False)
                if hasattr(self, "ws_quick_btn"):
                    next_workspace = {
                        "cinema": "live",
                        "live": "music",
                        "music": "grab",
                        "grab": "ebook",
                        "ebook": "cinema",
                    }.get(self._current_workspace, "cinema")
                    next_labels = {
                        "cinema": "影院",
                        "live": "直播",
                        "music": "音乐",
                        "grab": "采集",
                        "ebook": "电子书",
                    }
                    self.ws_quick_btn.setText(f"  {next_labels[next_workspace]}")
                    self.ws_quick_btn.set_collapsed(False)
                if hasattr(self, "app_update_btn"):
                    self.app_update_btn.setText("  检查更新")
                    self.app_update_btn.set_collapsed(False)
                self.accounts_btn.setText("  账号与会员")
                self.accounts_btn.set_collapsed(False)
            if hasattr(self, "_sub_nav_hdr"):
                self._sub_nav_hdr.set_collapsed(self._rail_collapsed)
            if hasattr(self, "mini_player"):
                self.mini_player.set_collapsed(self._rail_collapsed)
            self.nav_rail.setFixedWidth(target_w)
            self._apply_adaptive_rail_metrics()
            self.nav_rail.set_active_button(
                self._nav_buttons.get(self._current_page),
                animate=motion_enabled(self),
            )
            if not self._defer_nav_icon_refresh:
                self._refresh_nav_icons()
        finally:
            self.setUpdatesEnabled(was_updates)
        if not self._rail_collapsed and not self.disk_card.isHidden():
            self._refresh_disk_bar()

    def _toggle_rail(self) -> None:
        target = not self._rail_collapsed
        self._user_rail_override = target
        self._set_rail_collapsed(target)

    def _toggle_maximize(self) -> None:
        if self.isMaximized():
            self.showNormal()
        else:
            self.showMaximized()

    def _apply_win32_frameless_style(self) -> None:
        """Enable Windows 11 native resize frame, Snap Layouts & subtle drop shadow on frameless window."""
        if not self._frameless or self._dwm_styled or sys.platform != "win32":
            return
        try:
            hwnd = int(self.winId())
            if not hwnd:
                return
            user32 = ctypes.windll.user32
            dwmapi = ctypes.windll.dwmapi
            GWL_STYLE = -16
            WS_THICKFRAME = 0x00040000
            WS_CAPTION = 0x00C00000
            WS_MAXIMIZEBOX = 0x00010000
            WS_MINIMIZEBOX = 0x00020000
            style = user32.GetWindowLongW(hwnd, GWL_STYLE)
            user32.SetWindowLongW(hwnd, GWL_STYLE, style | WS_THICKFRAME | WS_CAPTION | WS_MAXIMIZEBOX | WS_MINIMIZEBOX)

            class _MARGINS(ctypes.Structure):
                _fields_ = [("left", ctypes.c_int), ("right", ctypes.c_int), ("top", ctypes.c_int), ("bottom", ctypes.c_int)]

            m = _MARGINS(0, 0, 1, 0)
            dwmapi.DwmExtendFrameIntoClientArea(hwnd, ctypes.byref(m))
            user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, 0x0027)
            self._dwm_styled = True
        except Exception:
            pass

    def _is_titlebar_drag_point(self, pos: QPoint) -> bool:
        """True when client pos may initiate Win32 frameless caption drag."""
        portal = getattr(self, "_db_portal", None)
        try:
            if not (isinstance(portal, QWidget) and _qt_valid(portal) and portal.isVisible()):
                portal = next(
                    (w for w in self.findChildren(QWidget, "dbPortal") if _qt_valid(w) and w.isVisible()),
                    None,
                )
        except RuntimeError:
            portal = next(
                (w for w in self.findChildren(QWidget, "dbPortal") if _qt_valid(w) and w.isVisible()),
                None,
            )
        if portal is not None and _qt_valid(portal):
            fn = getattr(portal, "is_drag_region", None)
            return bool(fn(portal.mapFrom(self, pos))) if callable(fn) else False
        for ov in (
            getattr(self, "_quick_help", None),
            getattr(self, "_cmd_palette", None),
            getattr(self, "drawer", None),
            getattr(self, "drop_overlay", None),
        ):
            if _qt_valid(ov) and ov.isVisible() and ov.geometry().contains(pos):
                return False
        if not _qt_valid(getattr(self, "omnibar", None)) or not self.omnibar.isVisible():
            return False
        return self.omnibar.is_drag_region(self.omnibar.mapFrom(self, pos))

    def nativeEvent(self, eventType, message):  # noqa: N802
        if self._frameless and sys.platform == "win32" and eventType in (b"windows_generic_MSG", "windows_generic_MSG"):
            try:
                from ctypes import wintypes

                msg = wintypes.MSG.from_address(int(message))
                if msg.message == 0x0083 and msg.wParam:  # WM_NCCALCSIZE
                    if self.isMaximized() and not self.isFullScreen():
                        user32 = ctypes.windll.user32
                        pad = user32.GetSystemMetrics(32) + user32.GetSystemMetrics(92)  # SM_CXSIZEFRAME + SM_CXPADDEDBORDER
                        rect = ctypes.cast(msg.lParam, ctypes.POINTER(wintypes.RECT)).contents
                        rect.left += pad
                        rect.top += pad
                        rect.right -= pad
                        rect.bottom -= pad
                    return True, 0
                if msg.message == 0x0084:  # WM_NCHITTEST
                    if self.isFullScreen():
                        return True, 1  # HTCLIENT: no edge resize handles in fullscreen cinema mode
                    x = ctypes.c_short(msg.lParam & 0xFFFF).value
                    y = ctypes.c_short((msg.lParam >> 16) & 0xFFFF).value
                    dpr = float(self.devicePixelRatioF() or 1.0)
                    lx = int(round(x / dpr)) - self.geometry().left()
                    ly = int(round(y / dpr)) - self.geometry().top()
                    w, h = self.width(), self.height()
                    b = 6
                    if not self.isMaximized():
                        left = lx < b
                        right = lx >= w - b
                        top = ly < b
                        bottom = ly >= h - b
                        if top and left:
                            return True, 13  # HTTOPLEFT
                        if top and right:
                            return True, 14  # HTTOPRIGHT
                        if bottom and left:
                            return True, 16  # HTBOTTOMLEFT
                        if bottom and right:
                            return True, 17  # HTBOTTOMRIGHT
                        if left:
                            return True, 10  # HTLEFT
                        if right:
                            return True, 11  # HTRIGHT
                        if top:
                            return True, 12  # HTTOP
                        if bottom:
                            return True, 15  # HTBOTTOM
                    bar_h = max(self.omnibar.height(), 48)
                    if 0 <= ly < bar_h and self._is_titlebar_drag_point(QPoint(lx, ly)):
                        return True, 2  # HTCAPTION
            except Exception:
                pass
        return super().nativeEvent(eventType, message)

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        if self._shut or getattr(self, "_closing", False):
            return
        if event.type() == QEvent.WindowStateChange and _qt_valid(getattr(self, "omnibar", None)):
            self.omnibar.set_maximized(self.isMaximized())
            if self.isMinimized():
                if self._db_portal_active or getattr(self, "_db_portal", None) is not None:
                    self._close_db_portal()
                if self._ebook_fullscreen:
                    self._set_ebook_fullscreen(False)
                self._maybe_enter_auto_pip_on_minimize()
                if self._live_fullscreen or self._current_workspace == "live":
                    self._stop_live_playback()
                self._pause_cinema_for_exit(force=True)
                self._stop_library_lightbox()
                self._sync_cinema_hero_banner_timer()
            elif not self.isMinimized():
                if self._auto_pip_active:
                    self._exit_auto_pip_on_restore()
                if (
                    self._live_restore_pending
                    and not self._live_fullscreen
                    and self.isVisible()
                ):
                    self._restore_live_window_mode()
                self._sync_cinema_hero_banner_timer()

    def _close_db_portal_if_still_hidden(self) -> None:
        self._pending_hide_portal_close = False
        if self._shut or getattr(self, "_closing", False) or not _qt_valid(self):
            return
        if not (self.isHidden() or not self.isVisible()):
            return
        if self._db_portal_active or getattr(self, "_db_portal", None) is not None:
            self._in_hide_event = True
            try:
                self._close_db_portal()
            finally:
                self._in_hide_event = False

    def hideEvent(self, event) -> None:  # noqa: N802
        if not self._shut and not getattr(self, "_closing", False):
            self._in_hide_event = True
            try:
                # Defer portal teardown to the next event-loop tick so Qt6 qwindows
                # RasterSurface -> Direct3DSurface HWND recreation (triggered by the
                # first QWebEngineView inside DbPortalOverlay) never destroys the
                # web view mid-upgrade with a synchronous 0xC0000005 crash.
                if self._db_portal_active or getattr(self, "_db_portal", None) is not None:
                    if not getattr(self, "_pending_hide_portal_close", False):
                        self._pending_hide_portal_close = True
                        QTimer.singleShot(0, self, self._close_db_portal_if_still_hidden)
                if self._ebook_fullscreen:
                    self._set_ebook_fullscreen(False)
                self._stop_live_playback()
                self._pause_cinema_for_exit(force=True)
                self._stop_library_lightbox()
                self._sync_cinema_hero_banner_timer()
            finally:
                self._in_hide_event = False
        super().hideEvent(event)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if self._shut or getattr(self, "_closing", False):
            return
        self._sync_cinema_hero_banner_timer()
        if not self.isMinimized() and self._auto_pip_active:
            self._exit_auto_pip_on_restore()
        if self._live_restore_pending and not self._live_fullscreen and not self.isMinimized():
            self._restore_live_window_mode()
        self._apply_win32_frameless_style()
        apply_windows_titlebar(self)
        if self._portal_shell_takeover:
            self._raise_active_db_portal()
        QTimer.singleShot(
            0,
            self,
            lambda: None
            if self._shut or getattr(self, "_closing", False) or not _qt_valid(getattr(self, "nav_rail", None))
            else self.nav_rail.set_active_button(self._nav_buttons.get(self._current_page), animate=False),
        )

    def _open_drawer_content(self, title: str, widget: QWidget) -> None:
        self.drawer.show_content(title, widget)

    def _locate_discover_task(self, task_id: str) -> None:
        self.switch_page("transfers")
        if self.page_transfers.locate_task(task_id):
            self.drawer.dismiss()
        else:
            self.host.toast_requested.emit("该任务已不在传输队列中")

    def _position_drawer(self) -> None:
        self.drawer.place()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self._shut or getattr(self, "_closing", False) or not _qt_valid(self):
            return
        narrow = self.width() < 1080
        if _qt_valid(getattr(self, "omnibar", None)):
            self.omnibar.set_compact(narrow)
        if self._user_rail_override is False and narrow and not self._rail_collapsed:
            self._set_rail_collapsed(True)
        else:
            self._apply_adaptive_rail_metrics()
            if _qt_valid(getattr(self, "nav_rail", None)):
                self.nav_rail.set_active_button(self._nav_buttons.get(self._current_page), animate=False)
        for ov in (
            getattr(self, "drawer", None),
            getattr(self, "popover", None),
            getattr(self, "_workspace_popover", None),
            getattr(self, "toast", None),
            getattr(self, "clip_bar", None),
            getattr(self, "_cmd_palette", None),
            getattr(self, "_quick_help", None),
        ):
            if _qt_valid(ov):
                try:
                    if ov.isVisible():
                        ov.place()
                except RuntimeError:
                    pass
        # G4 兜底：门户覆盖层跟随窗口尺寸（portal 自挂事件过滤器，此处显式兜底无害）
        portal = self._active_db_portal_widget()
        if portal is not None and _qt_valid(portal) and hasattr(portal, "sync_geometry"):
            try:
                portal.sync_geometry()
                if self._portal_shell_takeover:
                    self._raise_active_db_portal()
            except RuntimeError:
                pass

    # ------------------------------------------------------------------ OmniBar / Discover / Accounts
    def _submit_from_omnibar(self, raw: str, code: str) -> None:
        info = self.host.analyse_text(raw)
        if info.get("has_bt"):
            from ...core.bt_policy import bt_enabled
            from .. import bt_notice
            if bt_enabled() and bt_notice.need_notice(self.host.s):
                choice = bt_notice.ask_notice(self, self.host.s)
                if choice == bt_notice.SETTINGS:
                    self.switch_page("control")
                    self.page_control.select_tab("engines")
                    return
                if choice != bt_notice.GO:
                    return
        s = self.host.s
        added, dup, errs = self.host.admit_text(
            raw,
            images=bool(getattr(s, "images", True)),
            videos=bool(getattr(s, "videos", True)),
            audios=bool(getattr(s, "audios", True)),
            documents=bool(getattr(s, "documents", True)),
            captions=bool(getattr(s, "captions", False)),
            stop_on_existing=max(1, int(getattr(s, "stop_on_existing", 10) or 10)) if getattr(s, "incremental", True) else 0,
            max_items=int(getattr(s, "default_max_items", 0) or 0),
            access_code=code,
        )
        if added > 0 or dup > 0:
            self.omnibar.input.clear()
            self.switch_page("transfers")
            if errs:
                self._flash_toast(errs[0])
        elif errs:
            self._flash_toast(errs[0])
        else:
            self._flash_toast("未识别到下载链接，可搜索关键词")

    def _search_in_discover(self, keyword: str, tab: str | None = None) -> None:
        self.switch_page("discover")
        self.page_discover.search_keyword(keyword, tab=tab)

    def _search_all_in_discover(self, keyword: str) -> None:
        self.switch_page("discover")
        self.page_discover.search_all_tabs(keyword)

    def _open_recent_search_history_view(self) -> None:
        self.switch_page("discover")
        pg = self.page_discover
        hbar = getattr(pg, "search_history_bar", None)
        if hbar is not None and hasattr(hbar, "refresh"):
            try:
                hbar.refresh()
            except Exception:
                pass
        self._focus_visible_widget(getattr(pg, "fed_input", None))

    def _open_control_section_from_palette(self, tab_key: str, raw_term: str = "") -> None:
        self.switch_page("control")
        pc = self.page_control
        section_names = {
            "general": ("general", "常规与外观", "常规", "外观", "设置", "控制中心"),
            "network": ("network", "网络与策略", "网络", "策略", "网络与代理"),
            "engines": ("engines", "引擎与 bt", "引擎", "引擎与bt"),
            "health": ("health", "清理与健康", "健康", "清理与查重"),
        }
        norm_t = str(raw_term or "").strip().lower()
        all_sec_tokens = {tok for vals in section_names.values() for tok in vals}
        is_section_alias = (not norm_t) or (norm_t in all_sec_tokens) or any(
            norm_t in full_lbl for full_lbl in ("常规与外观", "网络与策略", "引擎与 bt", "清理与健康")
            if len(norm_t) >= 2 and norm_t not in ("bt", "代理")
        )
        effective_filter = ""
        if not is_section_alias:
            sec_page = getattr(pc, "_section_pages", {}).get(tab_key)
            card_text_fn = getattr(pc, "_card_search_text", None)
            if sec_page is not None and callable(card_text_fn):
                from .widgets import StudioCard

                if any(norm_t in card_text_fn(card) for card in sec_page.findChildren(StudioCard)):
                    effective_filter = str(raw_term).strip()
        if pc.search_box.text() != effective_filter:
            pc.search_box.setText(effective_filter)
        elif hasattr(pc, "_on_search"):
            pc._on_search(effective_filter)
        pc.select_tab(tab_key)
        self._focus_visible_widget(pc.search_box)

    def clear_all_search_histories(self) -> int:
        cleared, failed_scopes = clear_all_workspace_search_history_report()
        if self._page_discover is not None and hasattr(self._page_discover, "_widgets"):
            nd = self._page_discover._widgets.get("netdisk")
            nd_store = getattr(nd, "_store", None) if nd is not None else None
            if nd_store is not None and hasattr(nd_store, "load_history") and hasattr(nd_store, "clear_history"):
                try:
                    rem = nd_store.load_history()
                    if rem:
                        nd_store.clear_history()
                        cleared += len(rem)
                except Exception:
                    if "网盘搜源记录" not in failed_scopes:
                        failed_scopes.append("网盘搜源记录")
        pm = getattr(self, "page_music", None)
        pe = getattr(self, "_page_ebook", None)
        pe_disc = getattr(pe, "discover_sec", None) if pe is not None else None
        pages = (
            getattr(self, "page_cinema", None),
            getattr(self, "page_live", None),
            pm,
            pe,
            pe_disc,
            getattr(self, "_page_cinema", None),
            getattr(self, "_page_live", None),
            getattr(self, "_page_music", None),
            self._page_discover,
            self._page_library,
        )
        seen_ids: set[int] = set()
        for pg in pages:
            if pg is None or id(pg) in seen_ids:
                continue
            seen_ids.add(id(pg))
            fn = getattr(pg, "refresh_search_history", None)
            if callable(fn):
                try:
                    fn()
                except Exception:
                    pass
        pe_hbar = getattr(pe_disc, "history_bar", None) if pe_disc is not None else None
        if pe_hbar is not None and hasattr(pe_hbar, "refresh"):
            try:
                pe_hbar.refresh()
            except Exception:
                pass
        pop = getattr(self, "popover", None)
        hbar = getattr(pop, "history_bar", None) if pop is not None else None
        if hbar is not None and hasattr(hbar, "refresh"):
            try:
                hbar.refresh()
            except Exception:
                pass
        if hasattr(self, "toast"):
            if failed_scopes:
                scope_desc = "、".join(failed_scopes)
                self._flash_toast(f"搜索记录清空失败（未清空：{scope_desc}），原有记录已保留")
            else:
                self._flash_toast("已清空全站搜索历史（播放历史与收藏已保留）")
        return cleared

    def _recall_search_history(self, scope: str, keyword: str) -> None:
        sc = str(scope or "").strip().lower()
        kw = str(keyword or "").strip()
        if not kw:
            return
        if sc == "cinema":
            self._search_in_cinema(kw)
        elif sc == "live":
            self._search_in_live(kw)
        elif sc == "music":
            self._search_in_music(kw)
        elif sc == "ebook":
            self.switch_workspace("ebook", target_page="ebook_discover")
            self.page_ebook.search_books(kw)
        elif sc == "library":
            self.switch_page("library")
            pg = self.page_library
            pg.search_edit.setText(kw)
            if hasattr(pg, "_search_timer"):
                pg._search_timer.stop()
            pg.refresh()
        else:
            self._search_in_discover(kw)

    def _open_web_scrape_dialog(self, url: str) -> None:
        target = str(url or "").strip()
        if not target:
            return
        from PySide6.QtWidgets import QDialog
        from ...core.input_analysis import apply_netdisk_code
        from .web_scrape_dialog import WebScrapePickerDialog

        dlg = WebScrapePickerDialog(target, proxy=self.host.s.proxy_for("sites"), parent=self)
        try:
            if dlg.exec() == QDialog.Accepted:
                picks = dlg.selected_shares()
                if picks:
                    blocks = []
                    for it in picks:
                        u = apply_netdisk_code(it.url, it.access_code) if it.access_code else it.url
                        lines = [u]
                        if it.unpack_password:
                            lines.append(f"解压密码：{it.unpack_password}")
                        blocks.append("\n".join(lines))
                    joined = "\n\n".join(blocks)
                    s = self.host.s
                    added, dup, errs = self.host.admit_text(
                        joined,
                        images=bool(getattr(s, "images", True)),
                        videos=bool(getattr(s, "videos", True)),
                        audios=bool(getattr(s, "audios", True)),
                        documents=bool(getattr(s, "documents", True)),
                        captions=bool(getattr(s, "captions", False)),
                        stop_on_existing=max(1, int(getattr(s, "stop_on_existing", 10) or 10)) if getattr(s, "incremental", True) else 0,
                        max_items=int(getattr(s, "default_max_items", 0) or 0),
                    )
                    if added > 0:
                        self.omnibar.input.clear()
                        self.switch_page("transfers")
                        self._flash_toast(f"已从网页批量添加 {added} 个有效分享" + (f"（跳过 {dup} 个重复）" if dup else ""))
                    elif dup > 0:
                        self._flash_toast(f"选中的 {dup} 个分享均已在活跃队列中")
                    elif errs:
                        self._flash_toast(errs[0])
        finally:
            dlg.deleteLater()

    def _route_sniff_url(self, url: str) -> None:
        self.page_capture.link_edit.setPlainText(url)
        self.page_capture._refresh_analysis()
        self.switch_page("capture")
        self._flash_toast("链接已导入采集")

    def _open_url_in_sniff(self, url: str, password: str = "") -> None:
        self.switch_page("sniff")
        self.page_sniff.open_url(url, password=password)
        pwd_note = f"（提取码：{password} 已置顶）" if password else ""
        self._flash_toast(f"已打开网页{pwd_note}，点击网页下载按钮可接管下载")

    def offer_clipboard_text(self, text: str | None = None, *, async_probe: bool = True, probe_fn=None) -> bool:
        """Analyze copied text and show ClipboardBar immediately, then refine async if short/netdisk link."""
        if text is None:
            cb = QApplication.clipboard()
            md = cb.mimeData() if cb is not None else None
            if cb is None or md is None or not md.hasText():
                return False
            raw_in = cb.text() or ""
        elif hasattr(text, "hasText") and callable(getattr(text, "hasText", None)):
            if not text.hasText():
                return False
            raw_in = str(text.text() if callable(getattr(text, "text", None)) else "")
        else:
            raw_in = str(text or "")
        if len(raw_in) > 65_536:
            return False
        raw = raw_in.strip()
        if not raw:
            return False
        info = self.host.analyse_text(raw)
        if int(info.get("count") or 0) <= 0:
            return False
        plats = list(info.get("platforms") or ())
        p0 = plats[0] if plats else "sites"
        from ...core import platforms as PF
        from ...core import router as _rt
        from ...core.share_extract import _NETDISK_PLATFORMS

        lbl = PF.label(p0) if PF.is_known(p0) else ("网页链接" if p0 in ("", "unknown", "sites") else p0)
        can_pick = int(info.get("count") or 0) == 1 and p0 in ALL_NETDISK_SET
        summary = f"检测到 {lbl} 链接（{info['count']} 条）"
        upwds = tuple(info.get("unpack_passwords") or ())
        if upwds:
            summary += f" · 解压码: {upwds[0]}"
        self._offer_clip_bar(raw, summary, can_pick=can_pick)

        gen = getattr(self, "_clip_probe_gen", 0) + 1
        self._clip_probe_gen = gen
        prev_cw = getattr(self, "_clip_probe_worker", None)
        if prev_cw is not None:
            self._clip_probe_worker = None
            try:
                from ..qthreads import disconnect_all, release

                prev_cw.cancel()
                disconnect_all(prev_cw.done)
                release(prev_cw)
            except Exception:
                pass
        cands = list(info.get("candidates") or ())
        if async_probe and (probe_fn is not None or os.environ.get("OG_INTENT_PROBE", "1") != "0") and len(cands) == 1 and (p0 in _NETDISK_PLATFORMS or _rt.is_short_url(cands[0].url)):
            from ...core.intent_probe import probe_input_intent
            from ..qthreads import FnWorker, release

            fn = probe_fn or probe_input_intent
            settings_obj = self.host.s

            def _work(stop):
                return fn(raw, settings=settings_obj, stop=stop)

            w = FnWorker(_work, abandon=True)
            self._clip_probe_worker = w

            def _done(res, err, g=gen, wk=w):
                if wk is not None and wk is self.__dict__.get("_clip_probe_worker"):
                    self._clip_probe_worker = None
                release(wk)
                if not _qt_valid(self) or getattr(self, "_shut", False):
                    return
                if (
                    g != getattr(self, "_clip_probe_gen", 0)
                    or err
                    or res is None
                    or not _qt_valid(getattr(self, "clip_bar", None))
                    or not self.clip_bar.isVisible()
                ):
                    return
                res_lbl = (
                    PF.label(res.platform)
                    if PF.is_known(res.platform)
                    else ("网页链接" if res.platform in ("", "unknown", "sites") else res.platform)
                )
                if res.dead_alert:
                    msg = f"该 {res_lbl} 分享已取消或失效" + (f"：《{res.title[:26]}》" if res.title else "")
                else:
                    bits = [f"检测到 {res_lbl}"]
                    if res.title:
                        bits.append(f"《{res.title[:26]}》")
                    if res.size_text:
                        bits.append(res.size_text)
                    if res.tier_reason:
                        bits.append(res.tier_reason)
                    msg = " · ".join(bits)
                offered_raw = raw
                res_code = str(getattr(res, "access_code", "") or "").strip()
                resolved_url = str(getattr(res, "resolved_url", "") or "").strip()
                if res_code:
                    from ...core.input_analysis import apply_netdisk_code
                    from ...core.netdisk_pwd import pwd_from_query, text_pwd

                    if resolved_url and resolved_url != raw and not pwd_from_query(resolved_url):
                        offered_raw = apply_netdisk_code(resolved_url, res_code)
                    elif not pwd_from_query(raw) and not text_pwd(raw):
                        if raw.lower().startswith(("http://", "https://")) and "\n" not in raw and " " not in raw:
                            offered_raw = apply_netdisk_code(raw, res_code)
                        else:
                            offered_raw = f"{raw}\n提取码：{res_code}"
                elif resolved_url and resolved_url != raw and res.platform in ALL_NETDISK_SET:
                    offered_raw = resolved_url
                if upwds and upwds[0] not in offered_raw:
                    offered_raw = f"{offered_raw}\n解压密码：{upwds[0]}"
                can_pick_now = res.platform in ALL_NETDISK_SET
                self._offer_clip_bar(offered_raw, msg, can_pick=can_pick_now)

            QObject.connect(
                w,
                SIGNAL("done(PyObject,PyObject)"),
                self,
                _done,
                Qt.QueuedConnection,
            )
            w.start()
        return True

    def _pick_from_clipboard_bar(self, raw: str) -> None:
        self.switch_page("capture")
        self.page_capture.link_edit.setPlainText(raw)
        self.page_capture._refresh_analysis()
        self.page_capture._pick_netdisk_files()

    def _on_settings_saved(self) -> None:
        sync_window_motion_policy(self, self.s)
        dock_h = getattr(self, "_macos_dock_handler", None)
        if dock_h is not None and hasattr(dock_h, "sync_quit_policy"):
            dock_h.sync_quit_policy()
        if self._page_capture is not None:
            self._page_capture.refresh_bt_state()
        if self._page_discover is not None:
            self._page_discover.refresh_contexts(reload_sources=False)
        if self._page_sniff is not None:
            self._page_sniff.refresh_proxy()
        self._disk_sample_at = 0.0
        if not self._rail_collapsed:
            self._refresh_disk_bar()

    def open_accounts(self, focus_platform: str = "") -> None:
        cls = globals().get("AccountsDialog")
        if cls is None:
            from .accounts_overlay import AccountsDialog as cls
        dlg = cls(self.host, self, focus_platform=focus_platform or "")
        try:
            dlg.exec()
        finally:
            dlg.deleteLater()
        self.host.refresh_queued_specs()
        self._on_settings_saved()

    def _quit_for_app_update(self) -> None:
        self._force_quit = True
        self.close()

    def _apply_app_release_visibility(self, info) -> None:
        if info is not None:
            self._latest_app_release = info
        has_update = bool(info is not None and getattr(info, "update_available", False))
        prev_has_update = bool(getattr(self, "_app_update_badge_active", False))
        self._app_update_badge_active = has_update
        if hasattr(self, "app_update_btn"):
            self.app_update_btn.setVisible(True)
            if has_update:
                tag = str(getattr(info, "tag_name", "") or "").strip()
                if not tag and getattr(info, "version", ""):
                    tag = f"v{getattr(info, 'version')}"
                self.app_update_btn.set_badge(1, "accent")
                self.app_update_btn.setToolTip(f"可更新至 {tag}"[:18])
            else:
                self.app_update_btn.set_badge(0, "muted")
                self.app_update_btn.setToolTip("检查更新")
        if has_update != prev_has_update:
            self._refresh_nav_icons()

    def open_app_update_dialog(self, checked: bool = False, *, auto_popup: bool = False) -> None:
        _ = checked
        from .app_update_dialog import AppUpdateDialog

        existing = getattr(self, "_active_app_update_dialog", None)
        if existing is not None:
            try:
                if existing.isVisible():
                    existing.raise_()
                    existing.activateWindow()
                    return
            except RuntimeError:
                self._active_app_update_dialog = None

        dlg = AppUpdateDialog(
            self.host,
            self,
            preloaded_info=self._latest_app_release,
            request_app_quit=self._quit_for_app_update,
        )
        dlg.release_checked.connect(self._apply_app_release_visibility)
        self._active_app_update_dialog = dlg
        win_ref = weakref.ref(self)
        dlg_ref = weakref.ref(dlg)

        def _clear_active(_res: int = 0) -> None:
            w = win_ref()
            d = dlg_ref()
            if w is not None and getattr(w, "_active_app_update_dialog", None) is d:
                w._active_app_update_dialog = None

        dlg.finished.connect(_clear_active)
        if auto_popup:
            dlg.finished.connect(dlg.deleteLater)
            dlg.open()
            return
        try:
            dlg.exec()
        finally:
            if getattr(self, "_active_app_update_dialog", None) is dlg:
                self._active_app_update_dialog = None
            dlg.deleteLater()

    def _should_check_app_updates(self) -> bool:
        if self._shut or not bool(getattr(self.s, "check_updates", False)):
            return False
        if (
            os.environ.get("PYTEST_CURRENT_TEST")
            or os.environ.get("OG_SKIP_UPDATE_CHECK") == "1"
            or os.environ.get("OG_BT_LOOPBACK") == "1"
        ):
            return False
        return True

    def _start_background_app_update_check(self) -> None:
        if not self._should_check_app_updates():
            return
        from ..qthreads import FnWorker

        proxy = ""
        try:
            proxy = str(self.s.proxy_for("sites") or getattr(self.s, "proxy", "") or "")
        except Exception:
            proxy = ""

        def _work(_stop):
            from ...core.app_updater import check_latest_release

            return check_latest_release(proxy=proxy)

        w = FnWorker(_work, abandon=True)
        self._app_update_worker = w
        QObject.connect(
            w,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, wk=w: self._on_background_app_update_checked(wk, res, err),
            Qt.QueuedConnection,
        )
        w.start()

    def _on_background_app_update_checked(self, worker, info, err) -> None:
        from ..qthreads import release

        if worker is not None and worker is self.__dict__.get("_app_update_worker"):
            self._app_update_worker = None
        release(worker)
        if not _qt_valid(self) or getattr(self, "_shut", False) or err or info is None:
            return
        self._apply_app_release_visibility(info)
        if bool(getattr(info, "update_available", False)) and not self._shut:
            ver = str(getattr(info, "version", "") or "")
            if ver and ver != getattr(self, "_auto_prompted_update_version", ""):
                self._auto_prompted_update_version = ver
                if not os.environ.get("PYTEST_CURRENT_TEST") or getattr(
                    self, "_enable_auto_update_popup_in_test", False
                ):
                    self.open_app_update_dialog(auto_popup=True)

    def _open_notifications_drawer(self) -> None:
        panel = QWidget()
        lay = QVBoxLayout(panel)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 8)
        mark_btn = QPushButton("全部标为已读", panel)
        mark_btn.setProperty("tier", "ghost")
        mark_btn.setCursor(Qt.PointingHandCursor)
        mark_btn.clicked.connect(lambda: (self.host.mark_all_notices_read(), self._open_notifications_drawer()))
        top.addStretch(1)
        top.addWidget(mark_btn)
        lay.addLayout(top)

        notices = self.host.notifications
        if not notices:
            empty = QLabel("当前没有未处理通知，一切运行平稳。", panel)
            empty.setProperty("role", "muted")
            lay.addWidget(empty)
        level_labels = {
            "info": "提示",
            "warn": "注意",
            "warning": "注意",
            "error": "异常",
            "err": "异常",
        }
        for n in notices:
            div = QFrame(panel)
            div.setObjectName("studioDialogDivider")
            div.setFixedHeight(1)
            lay.addWidget(div)
            row = QWidget(panel)
            rl = QVBoxLayout(row)
            rl.setContentsMargins(2, 10, 2, 10)
            rl.setSpacing(6)
            head = QHBoxLayout()
            head.setContentsMargins(0, 0, 0, 0)
            head.setSpacing(8)
            title_lbl = QLabel(n.title or "通知", row)
            title_font = title_lbl.font()
            title_font.setBold(True)
            title_lbl.setFont(title_font)
            head.addWidget(title_lbl, 1)
            lvl_key = str(n.level or "info").strip().lower()
            role = "err" if lvl_key in ("error", "err") else ("warn" if lvl_key in ("warn", "warning") else "accent")
            badge_text = "已读" if n.read else level_labels.get(lvl_key, "提示")
            head.addWidget(StatusBadge(badge_text, "muted" if n.read else role, row))
            rl.addLayout(head)
            msg = QLabel(n.text, row)
            msg.setWordWrap(True)
            msg.setProperty("role", "muted")
            rl.addWidget(msg)
            if n.actions:
                arow = QHBoxLayout()
                arow.setContentsMargins(0, 2, 0, 0)
                arow.setSpacing(6)
                for a_idx, (albl, cb) in enumerate(n.actions):
                    ab = QPushButton(albl, row)
                    if a_idx == 0:
                        ab.setProperty("tier", "primary")
                    ab.setCursor(Qt.PointingHandCursor)
                    ab.clicked.connect(lambda _c=False, fn=cb: fn())
                    arow.addWidget(ab)
                arow.addStretch(1)
                rl.addLayout(arow)
            lay.addWidget(row)
        self._open_drawer_content("通知与异常中心", panel)
        self.host.mark_all_notices_read()

    def _palette_commands(self) -> list[tuple[str, str, callable]]:
        fmt = format_shortcut_display
        cmds: list[tuple[str, str, callable]] = [
            ("影院", fmt("Ctrl+Shift+1"), lambda: self.switch_workspace("cinema")),
            ("直播", fmt("Ctrl+Shift+2"), lambda: self.switch_workspace("live")),
            ("音乐", fmt("Ctrl+Shift+3"), lambda: self.switch_workspace("music", target_page="music_discover")),
            ("采集工作区", fmt("Ctrl+Shift+4"), lambda: self.switch_workspace("grab")),
            ("电子书", fmt("Ctrl+Shift+5"), lambda: self.switch_workspace("ebook")),
            ("聚合书城", "电子书 · 多源全本检索与分类浏览", lambda: self.switch_workspace("ebook", target_page="ebook_discover")),
            ("离线书架", "电子书 · 本地藏书管理与离线阅读", lambda: self.switch_workspace("ebook", target_page="ebook_shelf")),
            ("书源与导出", "电子书 · 书源测速与多格式离线导出", lambda: self.switch_workspace("ebook", target_page="ebook_sources")),
            ("采集", fmt("Ctrl+1"), lambda: self.switch_page("capture")),
            ("全网搜源", fmt("Ctrl+2"), lambda: self.switch_page("discover")),
            ("网页嗅探", fmt("Ctrl+3"), lambda: self.switch_page("sniff")),
            ("传输", fmt("Ctrl+4"), lambda: self.switch_page("transfers")),
            ("订阅追更", fmt("Ctrl+5"), lambda: self.switch_page("subscriptions")),
            ("作品库", fmt("Ctrl+6"), lambda: self.switch_page("library")),
            ("控制中心", fmt("Ctrl+7"), lambda: self._open_control_section_from_palette("general", "")),
            ("音乐 · 音乐下载", "聚合多平台搜索与多档音质本地下载", lambda: self.switch_workspace("music", target_page="music_discover")),
            ("影院 · 追剧与历史", "追剧单与观看播放历史续播", lambda: self.switch_workspace("cinema", target_page="cinema_watchlist")),
            ("直播 · 我的收藏", "常看电视频道与电台收藏", lambda: self.switch_workspace("live", target_page="live_fav")),
            ("直播 · 全球电视（29 分类）", "全球 175 国 7,392 个公开电视频道", lambda: self.switch_workspace("live", target_page="live_tv")),
            ("直播 · 全球电台（29 分类）", "全球 227 国 26,498 个公开广播电台", lambda: self.switch_workspace("live", target_page="live_radio")),
            ("直播 · 实景镜头（20 分类）", "全球 93 国 3,812 路公开实时实景镜头", lambda: self.switch_workspace("live", target_page="live_webcams")),
            ("搜索历史 · 查看最近搜索记录", "浏览与重搜各工作台搜索词（不影响播放历史与收藏）", self._open_recent_search_history_view),
            ("检查更新", f"当前版本 v{__version__}", self.open_app_update_dialog),
            ("账号与会员", "登录和管理会员凭据", lambda: self.open_accounts()),
            ("网络与代理", "控制中心",
             lambda: self._open_control_section_from_palette("network", "")),
            ("搜索音乐", "音乐",
             lambda: self.switch_workspace("music", target_page="music_discover")),
            ("通知", "查看警告与恢复操作", self._open_notifications_drawer),
            ("暂停 / 继续下载", "传输", self.host.toggle_paused),
            ("切换下载浮条", "可拖入下载链接", self.toggle_mini_pill),
            ("快捷键", "F1", lambda: self.quick_help.popup()),
            ("切换主题", "深色 / 浅色（磨砂暖砂）", self._cycle_theme),
            ("清理与查重", "清理缓存、孤立 BT 分片与 SHA-256 重复大文件",
             lambda: (self._open_control_section_from_palette("health", ""), self.page_control.scan_cleanup())),
            ("搜索历史 · 清空全站搜索记录", "仅清理各工作台搜索词，保留播放历史与收藏（需确认）", self.clear_all_search_histories),
        ]
        if hasattr(self.host, "queue_persistence_status"):
            qp_st = self.host.queue_persistence_status()
            retry_fn = getattr(self.host, "retry_persistence", None) or getattr(self.host, "retry_queue_persistence", None)
            if callable(retry_fn) and (qp_st.get("readonly") or qp_st.get("tasks_readonly") or qp_st.get("archive_error") or qp_st.get("save_error")):
                cmds.insert(0, (
                    "队列 · 重试队列与归档持久化",
                    str(qp_st.get("action_label") or "恢复队列文件并合并增量"),
                    retry_fn,
                ))
        active_owner = media_focus_mod.active_media_owner()
        if active_owner is not None:
            owner_labels = {
                "cinema": "影院",
                "live": "直播",
                "music": "音乐",
                "discover_music": "音乐",
                "pip": "小窗画中画",
                "library": "作品库",
                "portal": "媒体",
            }
            owner_hint = owner_labels.get(active_owner, "当前媒体")
            cmds.append((
                "媒体 · 暂停 / 继续当前播放",
                f"{owner_hint}播放控制",
                lambda: media_focus_mod.dispatch_media_action("toggle_play"),
            ))
            cmds.append((
                "媒体 · 下一曲 / 下一集",
                f"{owner_hint}切换下一项",
                lambda: media_focus_mod.dispatch_media_action("next"),
            ))
            pip_ws = (
                self._pip_window.owner_workspace
                if (self._pip_window is not None and self._pip_window.is_active)
                else (active_owner if active_owner in ("cinema", "live") else "")
            )
            if pip_ws in ("cinema", "live"):
                cmds.append((
                    "媒体 · 切换小窗画中画",
                    f"{owner_labels.get(pip_ws, '视频')}小窗模式",
                    lambda ws=pip_ws: self._toggle_pip(ws),
                ))
        return cmds

    def _palette_semantic_entries(self, raw: str) -> list[tuple[str, str, callable]]:
        from ...core import platforms as _PF
        from ...core import router as _router
        from .omnibar import is_music_url
        from .widgets_palette import looks_like_url_or_share

        q_raw = (raw or "").strip()
        prefix = q_raw[0] if q_raw[:1] in ("@", "#", "!", "?") else ""
        term = (q_raw[1:] if prefix else q_raw).strip().lower()
        out: list[tuple[str, str, callable]] = []

        is_url_or_share = (not prefix) and bool(q_raw) and looks_like_url_or_share(q_raw)
        if is_url_or_share:
            info = self.host.analyse_text(q_raw)
            cands = list(info.get("candidates") or ())
            low = q_raw.lower()
            urls = _router.extract_urls(q_raw)
            first_url = urls[0] if urls else (cands[0].url if cands else q_raw)
            has_netdisk = any(c.platform in ALL_NETDISK_SET for c in cands)
            has_bt = any(c.platform == "bt" for c in cands) or "magnet:?" in low
            has_m3u = (
                not has_netdisk
                and not has_bt
                and first_url.lower().startswith(("http://", "https://"))
                and (".m3u8" in first_url.lower() or ".m3u" in first_url.lower())
            )
            is_music_share = (
                not has_netdisk
                and not has_bt
                and not has_m3u
                and (
                    any(d in low for d in ("y.qq.com", "music.163.com", "kugou.com", "kuwo.cn", "music.apple.com", "open.spotify.com", "ximalaya.com", "xiaoyuzhoufm.com"))
                    or (first_url.lower().startswith(("http://", "https://")) and is_music_url(first_url))
                )
            )
            if has_m3u:
                out.append((
                    "在影院直接播放该流",
                    first_url[:48],
                    lambda u=first_url: self._play_stream_in_cinema(u),
                ))
                out.append((
                    "前往直播源管理",
                    "导入 / 管理 M3U 直播源",
                    lambda u=first_url: self._open_m3u_in_live(u),
                ))
            elif is_music_share:
                out.append((
                    "在音乐下载器打开链接",
                    "解析音乐 / 歌单链接",
                    lambda t=q_raw: self._search_in_music(t),
                ))
            elif has_netdisk or has_bt:
                plats = list(info.get("platforms") or ())
                plat_txt = " · ".join(_PF.label(p) if _PF.is_known(p) else p for p in plats[:3]) or "网盘 / 磁力"
                upwds = tuple(info.get("unpack_passwords") or ())
                if upwds:
                    plat_txt += f" · 解压码 {upwds[0]}"
                out.append((
                    "立即加入传输队列（自动提取码与解压密码库）",
                    plat_txt,
                    lambda t=q_raw: self._submit_from_omnibar(t, ""),
                ))
                if has_netdisk:
                    out.append((
                        "预览网盘目录并选文件下载…",
                        "浏览目录并按需勾选文件",
                        lambda t=q_raw: self._pick_from_clipboard_bar(t),
                    ))
            else:
                web_cand = next(
                    (
                        c.url
                        for c in cands
                        if c.platform in ("unknown", "sites")
                        and str(c.url or "").lower().startswith(("http://", "https://"))
                    ),
                    "",
                )
                if not web_cand and first_url.lower().startswith(("http://", "https://")) and not cands:
                    web_cand = first_url
                if web_cand:
                    out.append((
                        "提取网页内全部网盘 / 磁力分享…",
                        web_cand[:48],
                        lambda u=web_cand: self._open_web_scrape_dialog(u),
                    ))
                    out.append((
                        "通用采集下载",
                        "网页链接直接加入传输队列",
                        lambda t=q_raw: self._submit_from_omnibar(t, ""),
                    ))
                elif cands:
                    plats = list(info.get("platforms") or ())
                    plat_txt = " · ".join(_PF.label(p) if _PF.is_known(p) else "网页链接" for p in plats[:3])
                    out.append((
                        "立即加入传输队列（自动提取码与解压密码库）",
                        plat_txt,
                        lambda t=q_raw: self._submit_from_omnibar(t, ""),
                    ))

        if prefix in ("", "@"):
            all_tasks = list(self.sched.tasks.items())[::-1]
            total_all = len(all_tasks)
            status_labels = {
                "running": "下载中",
                "queued": "排队中",
                "paused": "已暂停",
                "done": "已完成",
                "completed": "已完成",
                "failed": "失败",
                "error": "失败",
                "cancelled": "已取消",
                "canceled": "已取消",
            }
            title_counts: dict[str, int] = {}
            task_meta: list[tuple[str, object, str, str, str, str]] = []
            for tid, st in all_tasks:
                tid_s = str(tid)
                title = str(st.cur_name or getattr(st.spec, "url", "") or tid_s).strip()
                plat = str(getattr(st.spec, "platform", "") or "").strip()
                plat_lbl = (_PF.label(plat) if (plat and _PF.is_known(plat)) else plat) or "通用"
                raw_st = str(getattr(st, "status", "") or "").strip()
                st_lbl = status_labels.get(raw_st.lower(), raw_st or "未知")
                norm_t = title.casefold()
                title_counts[norm_t] = title_counts.get(norm_t, 0) + 1
                task_meta.append((tid_s, st, title, plat, plat_lbl, st_lbl))

            matched_tasks: list[tuple[str, object, str, str, str, str]] = []
            for tid_s, st, title, plat, plat_lbl, st_lbl in task_meta:
                if term:
                    raw_st = str(getattr(st, "status", "") or "")
                    hay = f"{title} {plat} {plat_lbl} {st_lbl} {raw_st} {tid_s}".lower()
                    if term not in hay:
                        continue
                matched_tasks.append((tid_s, st, title, plat, plat_lbl, st_lbl))

            total_matched = len(matched_tasks)
            max_task_rows = 10 if prefix == "@" else 6
            for tid_s, _st, title, _plat, plat_lbl, st_lbl in matched_tasks[:max_task_rows]:
                is_dup = title_counts.get(title.casefold(), 0) > 1
                short_id = tid_s[-6:] if len(tid_s) > 6 else tid_s
                if is_dup:
                    lbl_txt = f"@ 任务 · {title[:26]} · #{short_id}"
                else:
                    lbl_txt = f"@ 任务 · {title[:36]}"
                hint_txt = f"{plat_lbl} · {st_lbl}（匹配 {total_matched}/{total_all}）"
                out.append((
                    lbl_txt,
                    hint_txt,
                    lambda id_=tid_s: (self.switch_page("transfers"), self.page_transfers.locate_task(id_)),
                ))
            if (prefix == "@" and total_all > 0) or (prefix == "@" and not term) or (total_matched > max_task_rows):
                summary_lbl = (
                    f"@ 查看全部任务（匹配 {total_matched} / 共 {total_all} 条）"
                    if term
                    else f"@ 查看全部传输任务（共 {total_all} 条）"
                )
                out.append((
                    summary_lbl,
                    "打开传输队列并筛选" if term else "打开传输队列",
                    lambda q=term: (
                        self.switch_page("transfers"),
                        self.page_transfers.search_box.setText(q),
                    ),
                ))

        if prefix in ("", "#") and self.host.library is not None:
            try:
                rows = self.host.library.search(text=term or "", limit=12) or ()
            except Exception:
                rows = ()
            for r in list(rows)[:10]:
                author = str(r.get("author") or "").strip()
                raw_cap = str(r.get("caption") or "").strip()
                first_cap = raw_cap.splitlines()[0].strip() if raw_cap else ""
                work_id = str(r.get("work_id") or "").strip()
                item_id = int(r.get("id") or 0)
                title = first_cap or author or work_id or f"作品 #{item_id}"
                plat = str(r.get("platform", "") or "")
                plat_lbl = _PF.label(plat) if _PF.is_known(plat) else plat
                hint = f"{plat_lbl} · {author}" if (author and author != title) else plat_lbl
                fallback_q = work_id or author or title
                out.append((
                    f"# 作品库 · {title[:44]}",
                    hint,
                    lambda rid=item_id, fq=fallback_q: self._open_library_item_from_palette(rid, fq),
                ))

        if prefix in ("", "!"):
            sections = (
                ("常规与外观", "主题、强调色、下载目录、动效等级", "general"),
                ("网络与策略", "代理、分平台限速、定时下载", "network"),
                ("引擎与 BT", "画质上限、yt-dlp、BT 端口与 DHT", "engines"),
                ("清理与健康", "缓存清理、去重扫盘、内核升级与诊断", "health"),
            )
            for lbl, hint, key in sections:
                if term and term not in lbl.lower() and term not in hint.lower() and term not in key:
                    continue
                out.append((
                    f"! 设置 · {lbl}",
                    hint,
                    lambda k=key, t=term: self._open_control_section_from_palette(k, t),
                ))

        if prefix in ("", "?"):
            for p in _PF.REGISTRY:
                if term and term not in p.label.lower() and term not in p.key.lower():
                    continue
                out.append((
                    f"? 平台 · {p.label}",
                    p.key,
                    lambda pk=p.key, has_login=bool(p.login): (
                        self.switch_page("capture"),
                        self.open_accounts(pk) if (has_login or bool(self.host.s.cookie_spec(pk))) else None,
                    ),
                ))

        if not prefix and q_raw and not is_url_or_share:
            for sc, hist_kw in shared_search_history_store().list_global_recent(prefix=q_raw, limit=4):
                scope_lbl = SCOPE_LABELS.get(sc, sc)
                out.append((
                    f"最近搜索 · {hist_kw}",
                    f"在{scope_lbl}重新搜索",
                    lambda s_=sc, kw_=hist_kw: self._recall_search_history(s_, kw_),
                ))
            short_q = q_raw[:28]
            out.append((
                f"在影院搜影片『{short_q}』",
                "影院免登检索",
                lambda kw=q_raw: self._search_in_cinema(kw),
            ))
            out.append((
                f"在音乐搜『{short_q}』",
                "聚合多平台无损音乐下载",
                lambda kw=q_raw: self._search_in_music(kw),
            ))
            out.append((
                f"在电子书搜『{short_q}』",
                "聚合书城全本检索",
                lambda kw=q_raw: self._search_in_ebook(kw),
            ))
            out.append((
                f"全网三源齐搜『{short_q}』",
                "磁力 · 网盘 · 电子书齐搜",
                lambda kw=q_raw: self._search_all_in_discover(kw),
            ))
        return out[:48]

    # ------------------------------------------------------------------ Mini Floating Pill & Theme handling
    def _sync_mini_pill_resume_hint(self) -> None:
        pill = self._mini_pill
        if pill is None or not _qt_valid(pill) or not hasattr(pill, "set_resume_hint"):
            return
        if hasattr(pill, "active_resume_hint") and pill.active_resume_hint() is not None:
            return
        bar = getattr(self, "omnibar", None)
        if bar is None or not _qt_valid(bar) or not hasattr(bar, "resume_entries"):
            return
        entries = bar.resume_entries()
        if entries:
            try:
                pill.set_resume_hint(entries[0])
            except RuntimeError:
                pass

    def toggle_mini_pill(self) -> None:
        if self._mini_pill is not None and self._mini_pill.isVisible():
            self._mini_pill.hide()
            return
        pill = self.mini_pill
        self._sync_mini_pill_resume_hint()
        self._update_mini_pill_metrics()
        self._refresh_mini_player()
        pill.show()
        pill.raise_()

    def _restore_from_mini_pill(self) -> None:
        self._show_from_tray()
        self.switch_page("transfers")

    def _effective_queue_paused(self, tasks: list | None = None) -> bool:
        if not bool(self.sched.paused):
            return False
        ts = list(self.sched.tasks.values()) if tasks is None else tasks
        running_n = sum(1 for t in ts if t.status == RUNNING)
        queued_n = sum(1 for t in ts if t.status == QUEUED)
        return running_n > 0 or queued_n > 0

    def _sync_empty_queue_pause_state(self, tasks: list | None = None) -> None:
        if self._shut:
            return
        ts = list(self.sched.tasks.values()) if tasks is None else tasks
        running_n = sum(1 for t in ts if t.status == RUNNING)
        queued_n = sum(1 for t in ts if t.status == QUEUED)
        if running_n > 0 or queued_n > 0:
            return
        if bool(self.sched.paused):
            bar = getattr(self, "omnibar", None)
            speed_btn = getattr(bar, "speed_btn", None) if _qt_valid(bar) else None
            if _qt_valid(speed_btn):
                speed_btn.setText("空闲")
                speed_btn.hide()
            tr = self._page_transfers
            if tr is not None and _qt_valid(tr):
                paused_plats = (
                    dict(self.sched.paused_platforms() or {})
                    if hasattr(self.sched, "paused_platforms")
                    else {}
                )
                has_paused_tasks = any(getattr(t, "status", "") == "paused" for t in ts)
                if not paused_plats and not has_paused_tasks:
                    banner = getattr(tr, "pause_banner", None)
                    if _qt_valid(banner) and not banner.isHidden():
                        banner.hide()
                        if hasattr(tr, "_paused_banner_sig"):
                            tr._paused_banner_sig = ("clear",)

    def _update_mini_pill_metrics(self) -> None:
        if self._mini_pill is None:
            return
        tasks = list(self.sched.tasks.values())
        running = [t for t in tasks if t.status == RUNNING]
        queued = sum(1 for t in tasks if t.status == QUEUED)
        speed = sum(float(getattr(t, "speed", 0) or 0) for t in running)
        pcts = []
        for t in running:
            ct = float(getattr(t, "cur_total", 0) or 0)
            cd = float(getattr(t, "cur_done", 0) or 0)
            if ct > 0:
                pcts.append(min(100.0, 100.0 * cd / ct))
            else:
                pcts.append(float(getattr(t, "pct", 0.0) or 0.0))
        avg_pct = (sum(pcts) / len(pcts)) if pcts else 0.0
        effective_paused = bool(self.sched.paused) and (len(running) > 0 or queued > 0)
        self._mini_pill.update_metrics(
            speed_bps=speed,
            running=len(running),
            queued=queued,
            avg_pct=avg_pct,
            paused=effective_paused,
        )
        pm = self.page_music
        if pm is not None and hasattr(pm, "_queue") and hasattr(pm._queue, "summary"):
            try:
                self._on_music_download_summary_updated(pm._queue.summary())
            except (AttributeError, RuntimeError):
                pass

    def _cycle_theme(self) -> None:
        order = ("obsidian", "alabaster")
        cur = studio_theme.name if studio_theme.name in order else "obsidian"
        nxt = order[(order.index(cur) + 1) % len(order)]
        self._apply_theme_pref(nxt)

    def _apply_theme_pref(self, pref: str) -> None:
        raw = str(pref or "obsidian").strip().lower()
        norm = {"midnight": "obsidian", "paper": "alabaster", "warm_paper": "alabaster", "warm": "alabaster"}.get(
            raw, raw
        )
        if norm in ("dark", "light", "system", "obsidian", "alabaster"):
            self.s.theme = norm
            try:
                self.s.save()
            except Exception:
                pass
        mmode = str(getattr(self.s, "motion_mode", "system") or "system")
        mfeel = "reduced" if mmode == "reduced" else ("snappy" if mmode == "snappy" else "fluid")

        def _do_apply() -> None:
            studio_theme.apply(
                norm,
                accent=getattr(self.s, "ui_accent", "cobalt"),
                density=getattr(self.s, "ui_density", "comfortable"),
                scale=int(getattr(self.s, "ui_scale", 100) or 100),
                reduced_motion=(mmode == "reduced"),
                motion_feel=mfeel,
            )

        if hasattr(self, "_theme_veil"):
            self._theme_veil.capture_and_run(_do_apply)
        else:
            _do_apply()
        sync_window_motion_policy(self, self.s)

    def _on_theme_changed(self, _name: str = "") -> None:
        if self._shut:
            return
        try:
            apply_windows_titlebar(self)
            self._nav_icon_cache.clear()
            self._apply_adaptive_rail_metrics()
            if not self._defer_nav_icon_refresh:
                self._refresh_nav_icons()
            self.nav_rail.update()
            if self._page_transfers is not None:
                self._page_transfers.list_view.doItemsLayout()
        except RuntimeError:
            return

    def _set_cached_nav_icon(self, btn: QPushButton, icon_name: str, role: str, theme_sig: tuple[str, str]) -> None:
        cache_key = (theme_sig, icon_name, role)
        bid = id(btn)
        if self._nav_icon_cache.get(bid) == cache_key:
            return
        self._nav_icon_cache[bid] = cache_key
        btn.setIcon(studio_theme.icon(icon_name, role=role, size=18))

    def _refresh_nav_icons(self) -> None:
        theme_sig = (str(studio_theme.name or ""), str(getattr(studio_theme, "accent_key", "") or ""))
        for wk, wbtn in self._ws_rail_buttons.items():
            icon_name = wbtn.property("_icon_name")
            if icon_name:
                role = "accent" if wk == self._current_workspace else "muted"
                self._set_cached_nav_icon(wbtn, str(icon_name), role, theme_sig)
        for k, btn in self._nav_buttons.items():
            icon_name = btn.property("_icon_name")
            if icon_name:
                role = "text" if k == self._current_page else "muted"
                self._set_cached_nav_icon(btn, str(icon_name), role, theme_sig)
        if hasattr(self, "ws_quick_btn"):
            w_ic = str(self.ws_quick_btn.property("_icon_name") or "download")
            self._set_cached_nav_icon(self.ws_quick_btn, w_ic, "muted", theme_sig)
        if hasattr(self, "app_update_btn"):
            upd_role = "accent" if (self._latest_app_release is not None and getattr(self._latest_app_release, "update_available", False)) else "muted"
            self._set_cached_nav_icon(self.app_update_btn, "upgrade", upd_role, theme_sig)
        self._set_cached_nav_icon(self.accounts_btn, "user", "muted", theme_sig)
        if hasattr(self, "mini_player"):
            self.mini_player.refresh_icons()

    # ------------------------------------------------------------------ Live badge & storage updates
    def _refresh_lib_badge_cache(self) -> None:
        if self.host.library is not None:
            try:
                self._cached_lib_new = int(self.host.library.count_new() or 0)
            except Exception:
                self._cached_lib_new = 0
        else:
            self._cached_lib_new = 0

    def _refresh_kw_badge_cache(self) -> None:
        try:
            base = app_dir()
            if not (base / "keyword_watches.json").exists():
                self._cached_kw_new = 0
                return
            from ...core.keyword_watch import KeywordWatchStore

            self._cached_kw_new = sum(
                len(getattr(w, "new_hits", None) or getattr(w, "new_items", ()))
                for w in KeywordWatchStore(base).load()
            )
        except Exception:
            self._cached_kw_new = 0

    def _on_library_changed(self) -> None:
        if self._shut:
            return
        self._refresh_lib_badge_cache()
        self._refresh_shell_badges()

    def _on_subscriptions_changed(self) -> None:
        if self._shut:
            return
        self._refresh_kw_badge_cache()
        self._refresh_shell_badges()

    def _refresh_shell_badges(self) -> None:
        if self._shut:
            return
        self.omnibar.refresh_status()
        tasks = list(self.sched.tasks.values())
        attention = sum(1 for t in tasks if t.status in (FAILED, NEED_LOGIN, NEED_VERIFY))
        active = sum(1 for t in tasks if t.status in (RUNNING, QUEUED, NEED_LOGIN, NEED_VERIFY))
        n_new = self._cached_lib_new
        kw_new = self._cached_kw_new
        sub_total = n_new + kw_new

        if "transfers" in self._nav_buttons:
            self._nav_buttons["transfers"].set_badge(
                attention if attention else active,
                "err" if attention else "accent",
            )
        if "subscriptions" in self._nav_buttons:
            self._nav_buttons["subscriptions"].set_badge(sub_total, "err")
        if "library" in self._nav_buttons:
            self._nav_buttons["library"].set_badge(n_new, "accent")

        self._sync_empty_queue_pause_state(tasks)
        self._update_mini_pill_metrics()
        self._refresh_disk_bar()
        self._sync_net_recovery_timer()

    @staticmethod
    def _sample_disk_usage(root: str) -> tuple[int, int] | None:
        try:
            probe = root if os.path.exists(root) else os.path.dirname(root) or os.path.expanduser("~")
            usage = shutil.disk_usage(probe)
            used_pct = int((usage.used / max(1, usage.total)) * 100)
            return used_pct, int(usage.free)
        except OSError:
            return None

    def _apply_disk_usage(self, sample: tuple[int, int] | None) -> None:
        if sample is None:
            self.disk_bar.setValue(0)
            self.disk_lbl.setText("磁盘空间未知")
            return
        used_pct, free_bytes = sample
        self.disk_bar.setValue(used_pct)
        self.disk_lbl.setText(f"磁盘剩余 {fmt_bytes(free_bytes)}")

    def _refresh_disk_bar(self, sync: bool = False) -> None:
        if self._shut:
            return
        root = str(self.s.out_dir or "").strip() or os.path.expanduser("~")
        now = time.monotonic()
        if sync:
            self._disk_sample_at = now
            self._apply_disk_usage(self._sample_disk_usage(root))
            return
        if self._rail_collapsed or self.disk_card.isHidden():
            return
        if self._disk_sample_at > 0.0 and (now - self._disk_sample_at) < 30.0:
            return
        if self._disk_worker is not None:
            return
        from ..qthreads import FnWorker

        self._disk_sample_at = now
        self._disk_sample_gen += 1
        gen = self._disk_sample_gen
        sample_fn = self._sample_disk_usage

        def _work(_stop):
            return sample_fn(root)

        w = FnWorker(_work, abandon=True)
        self._disk_worker = w
        QObject.connect(
            w,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, g=gen, wk=w: self._on_disk_sampled(g, wk, res, err),
            Qt.QueuedConnection,
        )
        w.start()

    def _on_disk_sampled(self, gen: int, worker, sample, err) -> None:
        from ..qthreads import release

        if worker is not None and worker is self.__dict__.get("_disk_worker"):
            self._disk_worker = None
        release(worker)
        if not _qt_valid(self) or getattr(self, "_shut", False) or gen != self._disk_sample_gen:
            return
        if err:
            self._apply_disk_usage(None)
            return
        self._apply_disk_usage(sample)

    # ------------------------------------------------------------------ Drag & Drop anywhere
    def dragEnterEvent(self, event: QDragEnterEvent) -> None:  # noqa: N802
        md = event.mimeData()
        if md.hasUrls() or md.hasImage() or md.hasText():
            if hasattr(self, "drop_overlay"):
                self.drop_overlay.show_over()
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dragLeaveEvent(self, event) -> None:  # noqa: N802
        if hasattr(self, "drop_overlay"):
            self.drop_overlay.dismiss()
        super().dragLeaveEvent(event)

    @staticmethod
    def _is_ebook_drop_candidate(path_str: str) -> bool:
        fp = Path(str(path_str or ""))
        ext = fp.suffix.lower()
        if ext not in _DROPPED_EBOOK_EXTS:
            return False
        try:
            if fp.exists() and fp.is_dir():
                return False
        except OSError:
            return False
        if ext != ".txt":
            return True
        name_low = fp.name.lower()
        if "cookie" in name_low:
            return False
        try:
            if not fp.is_file():
                return name_low not in {"urls.txt", "links.txt"}
            with fp.open("rb") as fh:
                raw_head = fh.read(16384)
        except OSError:
            return False
        text_head = ""
        for enc in ("utf-8-sig", "gb18030", "latin-1"):
            try:
                text_head = raw_head.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        head_low = text_head.lower()
        if "netscape http cookie" in head_low or "# http cookie file" in head_low:
            return False
        non_comment: list[str] = []
        for raw_ln in text_head.splitlines():
            ln = raw_ln.strip()
            if not ln or ln.startswith("#"):
                continue
            if ln.count("\t") >= 6:
                up = f"\t{ln.upper()}\t"
                if "\tTRUE\t" in up or "\tFALSE\t" in up:
                    return False
            non_comment.append(ln)
        if not non_comment:
            return True
        url_markers = ("http://", "https://", "magnet:?", "thunder://", "ed2k://", "ftp://")
        url_lines = sum(1 for ln in non_comment if any(m in ln.lower() for m in url_markers))
        if url_lines == len(non_comment):
            return False
        if url_lines >= 1 and (url_lines * 2 >= len(non_comment)) and sum(len(ln) for ln in non_comment) < 600:
            return False
        return True

    def _is_pure_ebook_file_drop(self, paths: list[str], urls: list) -> bool:
        if not paths or not urls:
            return False
        if not all(u.isLocalFile() and u.toLocalFile() for u in urls):
            return False
        return all(self._is_ebook_drop_candidate(p) for p in paths)

    def dropEvent(self, event: QDropEvent) -> None:  # noqa: N802
        if hasattr(self, "drop_overlay"):
            self.drop_overlay.dismiss()
        md = event.mimeData()
        if md.hasUrls():
            urls = list(md.urls())
            paths = [u.toLocalFile() for u in urls if u.isLocalFile() and u.toLocalFile()]
            if paths:
                if self._is_pure_ebook_file_drop(paths, urls):
                    self.switch_workspace("ebook")
                    self.page_ebook.import_and_open_paths(paths)
                    event.acceptProposedAction()
                    return
                self.page_capture.handle_dropped_files(paths)
                self.switch_page("capture")
                event.acceptProposedAction()
                return
        if md.hasImage():
            from PySide6.QtGui import QImage
            img = md.imageData()
            if isinstance(img, QImage) and not img.isNull():
                self.page_capture.handle_dropped_image(img)
                self.switch_page("capture")
                event.acceptProposedAction()
                return
        if md.hasText():
            txt = md.text().strip()
            if txt:
                self.page_capture.link_edit.setPlainText(txt)
                self.switch_page("capture")
                event.acceptProposedAction()
                return
        super().dropEvent(event)

    # ------------------------------------------------------------------ Tray & Lifecycle (app.py contract)
    def _setup_tray(self) -> None:
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        tray = QSystemTrayIcon(self)
        icon = self.windowIcon()
        if icon.isNull():
            base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[3]))
            png = base / "assets" / "cozone.png"
            if png.exists():
                icon = QIcon(str(png))
            else:
                icon = studio_theme.icon("bolt", role="accent", size=24)
        tray.setIcon(icon)
        tray.setToolTip("COZONE")

        old_menu = getattr(self, "_tray_menu", None)
        if old_menu is not None:
            self._tray_menu = None
            if _qt_valid(old_menu):
                try:
                    old_menu.deleteLater()
                except RuntimeError:
                    pass
        menu = QMenu(self)
        menu.addAction("显示 COZONE", self._show_from_tray)
        menu.addAction("影院", lambda: (self._show_from_tray(), self.switch_workspace("cinema", target_page="cinema_discover")))
        menu.addAction("直播", lambda: (self._show_from_tray(), self.switch_workspace("live", target_page="live_home")))
        menu.addAction("音乐", lambda: (self._show_from_tray(), self.switch_workspace("music", target_page="music_discover")))
        menu.addAction("采集", lambda: (self._show_from_tray(), self.switch_page("capture")))
        menu.addAction("搜索网盘", lambda: (self._show_from_tray(), self.switch_page("discover"), self.page_discover.ensure_tab("netdisk")))
        menu.addAction("传输", lambda: (self._show_from_tray(), self.switch_page("transfers")))
        menu.addSeparator()
        menu.addAction("立即下载剪贴板链接", self._tray_download_clipboard)
        menu.addAction("显示 / 隐藏迷你悬浮球", self.toggle_mini_pill)
        menu.addAction("切换看剧限速 (2 MB/s)", lambda: self.page_transfers.watch_limit_btn.toggle())
        menu.addAction("暂停 / 继续全部队列", self.host.toggle_paused)
        menu.addSeparator()
        menu.addAction("退出 COZONE", lambda: self.quit_app(force=False))
        tray.setContextMenu(menu)
        tray.activated.connect(
            lambda reason: self._show_from_tray() if reason == QSystemTrayIcon.Trigger else None
        )
        tray.show()
        self._tray = tray
        self._tray_menu = menu

    def _run_deferred_library_restore(self) -> None:
        if not _qt_valid(self) or getattr(self, "_shut", False):
            return
        _resolve_lazy_export("offer_library_restore")(self)

    def show_initial(self) -> None:
        if self._start_in_tray and self._tray is not None and self._tray.isVisible():
            if sys.platform == "win32":
                self.winId()  # Hidden tray instances must receive native session-end messages.
            self.hide()
        else:
            self.show()
        QTimer.singleShot(300, self, self._run_deferred_library_restore)
        QTimer.singleShot(2500, self, self._ensure_desktop_entry)
        if self.s.onboarding_state == "pending" and not self.s.read_only:
            self.s.onboarding_state = "done"
            try:
                self.s.save()
            except OSError:
                self.s.onboarding_state = "pending"

    def _ensure_desktop_entry(self) -> None:
        """Packaged Windows build: keep a working desktop shortcut and say where the program lives.

        Testers updated in place and then could not find the program again. The new version
        repairs a missing or broken desktop shortcut on start (never one that opens another
        working copy) and reports an update with the program location.
        """
        if self._shut or getattr(self, "_desktop_entry_worker", None) is not None:
            return
        from ...core import desktop_shortcut
        from ...core.external_test_profile import external_test_active

        if not desktop_shortcut.auto_shortcut_allowed():
            return
        from ..qthreads import FnWorker

        exe = Path(sys.executable).resolve()
        args = "--test-profile" if external_test_active() else ""
        state_dir = app_dir()

        def _work(_stop):
            previous = desktop_shortcut.record_launch(state_dir, __version__, exe)
            if desktop_shortcut.shortcut_opted_out(exe.parent):
                result = desktop_shortcut.ShortcutResult(None, "skip", "opt-out")
            else:
                result = desktop_shortcut.ensure_desktop_shortcut(exe, args=args, allow_secondary=False)
            try:
                from ...core.app_updater import cleanup_staging_leftovers

                cleanup_staging_leftovers(keep_exe=exe)
            except OSError:
                pass
            return previous, result

        w = FnWorker(_work, abandon=True)
        self._desktop_entry_worker = w
        QObject.connect(
            w,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, wk=w: self._on_desktop_entry_checked(wk, res, err),
            Qt.QueuedConnection,
        )
        w.start()

    def _on_desktop_entry_checked(self, worker, res, err) -> None:
        from ..qthreads import release

        if worker is not None and worker is self.__dict__.get("_desktop_entry_worker"):
            self._desktop_entry_worker = None
        release(worker)
        if not _qt_valid(self) or getattr(self, "_shut", False) or err or not res:
            return
        previous, result = res
        message = desktop_entry_message(previous, result, __version__, Path(sys.executable).resolve().parent)
        if not message:
            return
        folder = str(Path(sys.executable).resolve().parent)

        def _open_folder(path: str = folder) -> None:
            from PySide6.QtCore import QUrl
            from PySide6.QtGui import QDesktopServices

            QDesktopServices.openUrl(QUrl.fromLocalFile(path))

        updated = bool(previous and str(previous.get("version") or "") not in ("", __version__))
        self.notify(
            message,
            title="更新完成" if updated else "桌面快捷方式",
            level="ok",
            timeout_ms=9000,
            actions=[("打开程序位置", _open_folder)],
        )

    def _show_from_tray(self) -> None:
        self.setWindowState((self.windowState() & ~Qt.WindowMinimized) | Qt.WindowActive)
        self.show()
        self.raise_()
        self.activateWindow()

    def _session_end(self) -> None:
        try:
            self.s.save()
        except Exception:
            pass
        self.host.save_tasks(force=True)
        self.host._save_waits()

    def _internal_error(self, title: str, message: str = "") -> None:
        text = message or title or "内部发生异常"
        self.notify(text, title=title or "程序异常", level="error")

    def quit_app(self, force: bool = False) -> None:
        if not force:
            running = self.sched.running_count() if hasattr(self.sched, "running_count") else 0
            op = self._page_library.op_running() if self._page_library is not None else False
            if running or op:
                if not studio_confirm(
                    self,
                    "确认退出",
                    f"当前仍有 {running} 个活跃传输或作品库整理正在运行，确定停止并保存进度后退出？",
                    ok_text="停止并退出",
                    cancel_text="继续下载",
                    danger=True,
                    default_ok=False,
                ):
                    return
        self._close_pip()
        self._stop_live_playback(force=True)
        self._force_quit = True
        self.shutdown()
        self.close()
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802
        tray_or_dock_available = (
            (self._tray is not None and self._tray.isVisible())
            or sys.platform == "darwin"
        )
        if (
            not self._force_quit
            and not self._shut
            and bool(getattr(self.s, "minimize_to_tray", False))
            and tray_or_dock_available
        ):
            if self._db_portal_active or getattr(self, "_db_portal", None) is not None:
                self._close_db_portal()
            self._stop_live_playback()
            self._pause_cinema_for_exit(force=True)
            self._stop_library_lightbox()
            event.ignore()
            self.hide()
            if not self._tray_hinted and self._tray is not None and self._tray.isVisible():
                self._tray_hinted = True
                try:
                    self._tray.showMessage("COZONE", "窗口已最小化至系统托盘继续运行", QSystemTrayIcon.Information, 2500)
                except Exception:
                    pass
            return
        self._closing = True
        self._close_pip()
        self._stop_live_playback(force=True)
        self._pause_cinema_for_exit(force=True)
        self._stop_library_lightbox()
        self._unsubscribe_media_focus()
        self.shutdown()
        event.accept()

    def _setup_browser_bridge(self) -> None:
        self._bridge_server = None
        self._bridge_bound_port = 0
        self._bridge_token = ""
        self._bridge_active = False
        if os.environ.get("OG_DISABLE_BRIDGE", "").strip() == "1":
            if self._page_sniff is not None:
                self._page_sniff.set_bridge_status(0, active=False)
            return
        try:
            from ...core.browser_bridge import BrowserBridgeServer, DEFAULT_BRIDGE_PORT
            from ...core.settings import app_dir

            port = int(os.environ.get("OG_BRIDGE_PORT", str(DEFAULT_BRIDGE_PORT)) or DEFAULT_BRIDGE_PORT)
            srv = BrowserBridgeServer(
                on_takeover=lambda payload: self._bridge_takeover_signal.emit(payload),
                on_admit=lambda text, pwd: self._bridge_admit_signal.emit(text, pwd),
                port=port,
                base_dir=app_dir(),
            )
            bound_port = srv.start()
            self._bridge_server = srv
            self._bridge_bound_port = bound_port
            self._bridge_token = srv.token
            self._bridge_active = True
            if self._page_control is not None:
                self._page_control.set_bridge_info(bound_port, srv.token)
            self.omnibar.set_bridge_status(bound_port)
            if self._page_sniff is not None:
                self._page_sniff.set_bridge_status(bound_port, active=True)
        except Exception:
            self._bridge_server = None
            self._bridge_bound_port = 0
            self._bridge_token = ""
            self._bridge_active = False
            if self._page_sniff is not None:
                self._page_sniff.set_bridge_status(0, active=False)

    def _tray_download_clipboard(self) -> None:
        cb = QApplication.clipboard()
        md = cb.mimeData() if cb is not None else None
        if cb is None or md is None or not md.hasText():
            self._flash_toast("剪贴板为空")
            return
        txt = (cb.text() or "").strip()
        if not txt:
            self._flash_toast("剪贴板为空")
            return
        self._submit_from_omnibar(txt, "")

    def _toggle_lan_remote(self, enabled: bool) -> None:
        cur = getattr(self, "_lan_remote", None)
        if not enabled:
            if cur is not None:
                cur.stop()
                self._lan_remote = None
            self.page_control.set_lan_remote_state(False)
            self._flash_toast("局域网手机遥控已关闭")
            return
        if cur is not None and cur.running:
            self.page_control.set_lan_remote_state(True, cur.access_url, cur.pin)
            return
        try:
            from ...core.lan_remote import DEFAULT_LAN_PORT, LanRemoteServer
            from ...core.netdisk_search_adapters import search_netdisk_sources
            from ...core.netdisk_search_models import rank_netdisk_hits
            from ...core.netdisk_search_store import NetdiskSourceStore
            from ...core.scheduler import DONE, QUEUED, RUNNING
            from ...core.settings import app_dir

            def _status_snap() -> dict:
                tasks = list(self.host.sched.tasks.values())
                bps = sum(float(getattr(t, "speed", 0) or 0) for t in tasks if t.status == RUNNING)
                running_n = sum(1 for t in tasks if t.status == RUNNING)
                queued_n = sum(1 for t in tasks if t.status == QUEUED)
                return {
                    "running": running_n,
                    "queued": queued_n,
                    "done": sum(1 for t in tasks if t.status == DONE),
                    "paused": bool(self.host.sched.paused) and (running_n > 0 or queued_n > 0),
                    "speed_text": f"{fmt_bytes(bps)}/s" if bps > 0 else "空闲",
                }

            def _phone_search(kw: str) -> list[dict]:
                srcs = NetdiskSourceStore(app_dir()).load()
                hits, _st = search_netdisk_sources(srcs, kw, proxy=self.host.s.proxy_for("sites"), timeout=15.0)
                return [
                    {
                        "platform": h.platform,
                        "platform_label": h.platform_label,
                        "title": h.title,
                        "password": h.password,
                        "source_name": h.source_name,
                        "admit_line": h.admit_line(),
                    }
                    for h in rank_netdisk_hits(hits)[:30]
                ]

            def _toggle_pause() -> bool:
                target = not bool(self.host.sched.paused)
                self.host.sched.set_paused(target)
                self._lan_invoke_signal.emit(
                    lambda: (
                        setattr(self.host, "_idle_status_settled", False),
                        self.host.status_changed.emit(),
                    )
                    if not self._shut
                    else None
                )
                return target

            def _lan_tasks() -> list[dict]:
                from ...core import task_display as _TD

                rows: list[dict] = []
                for tid, st in list(self.host.sched.tasks.items())[-24:]:
                    title = str(st.cur_name or getattr(st.spec, "url", "") or tid).strip()
                    if len(title) > 72:
                        title = title[:69] + "…"
                    done, total = int(st.ok or 0), int(st.total or 0)
                    if total > 0:
                        prog = f"{done}/{total} · {fmt_bytes(int(st.bytes_done or 0))}"
                    elif st.bytes_done:
                        prog = fmt_bytes(int(st.bytes_done))
                    else:
                        prog = str(st.message or "")[:48] or _TD.LABELS.get(st.status, st.status)
                    rows.append({
                        "id": tid,
                        "status": st.status,
                        "status_label": _TD.LABELS.get(_TD.display_status(st), st.status),
                        "title": title,
                        "platform": getattr(st.spec, "platform", ""),
                        "platform_label": _TD.platform_text(st),
                        "progress_text": prog,
                        "updated_at": float(getattr(st, "ended", 0) or getattr(st, "started", 0) or 0),
                    })
                rows.reverse()
                return rows

            def _lan_task_action(tid: str, action: str) -> dict:
                st = self.host.sched.tasks.get(tid)
                if st is None:
                    return {"ok": False, "error": "task_not_found"}
                if action == "retry":
                    if st.status in (RUNNING, QUEUED):
                        return {"ok": False, "error": "task_already_active"}
                    self.host.sched.retry(tid)
                    ok = st.status == QUEUED
                    if ok:
                        def _emit_retry() -> None:
                            if not self._shut:
                                self.host._tasks_dirty = True
                                self.host._idle_status_settled = False
                                self.host.tasks_updated.emit()
                                self.host.status_changed.emit()

                        self._lan_invoke_signal.emit(_emit_retry)
                    return {"ok": ok, "id": tid, "action": "retry"}
                if action == "cancel":
                    ok = bool(self.host.sched.cancel(tid))
                    if ok:
                        def _emit_cancel() -> None:
                            if not self._shut:
                                self.host._tasks_dirty = True
                                self.host._idle_status_settled = False
                                self.host.tasks_updated.emit()
                                self.host.status_changed.emit()

                        self._lan_invoke_signal.emit(_emit_cancel)
                    return {"ok": ok, "id": tid, "action": "cancel"}
                return {"ok": False, "error": "unsupported_action"}

            port = int(os.environ.get("OG_LAN_PORT", str(DEFAULT_LAN_PORT)) or DEFAULT_LAN_PORT)
            bind_host = os.environ.get("OG_LAN_BIND", "0.0.0.0")
            srv = LanRemoteServer(
                on_admit=lambda text: self._bridge_admit_signal.emit(text, ""),
                on_toggle_pause=_toggle_pause,
                status_provider=_status_snap,
                search_provider=_phone_search,
                tasks_provider=_lan_tasks,
                task_action_handler=_lan_task_action,
                media_root_provider=lambda: str(getattr(self.host.s, "out_dir", "") or ""),
                port=port,
                bind_host=bind_host,
            )
            url, pin = srv.start()
            self._lan_remote = srv
            self.page_control.set_lan_remote_state(True, url, pin)
            self._flash_toast(f"局域网手机遥控已开启（PIN：{pin}）")
        except Exception as exc:
            self._lan_remote = None
            self.page_control.set_lan_remote_state(False)
            self._flash_toast(f"启动局域网遥控失败：{exc}")

    def _on_bridge_takeover(self, payload: dict) -> None:
        if self._shut:
            return
        self.page_sniff._on_browser_download_takeover(payload)

    def _on_bridge_admit(self, text: str, password: str) -> None:
        if self._shut:
            return
        self._submit_from_omnibar(text, password)

    def _setup_net_recovery(self) -> None:
        self._net_recovery_timer = QTimer(self)
        self._net_recovery_timer.setInterval(45_000)
        self._net_recovery_timer.timeout.connect(self._check_network_recovery)
        self._sync_net_recovery_timer()

    def _sync_net_recovery_timer(self) -> None:
        tmr = getattr(self, "_net_recovery_timer", None)
        if tmr is None or not _qt_valid(tmr):
            return
        if self._shut or getattr(self, "_closing", False):
            if tmr.isActive():
                tmr.stop()
            return
        has_candidates = bool(self._net_recovery_candidates())
        if has_candidates and not tmr.isActive():
            tmr.start()
        elif not has_candidates and tmr.isActive():
            tmr.stop()

    def _net_recovery_candidates(self) -> list[str]:
        from ...core.scheduler import FAILED

        net_markers = ("网络不可用", "connection", "timed out", "timeout", "dns", "断开", "reset")
        return [
            t.id
            for t in self.host.sched.tasks.values()
            if t.status == FAILED and any(m in (t.message or "").lower() for m in net_markers)
        ]

    def _on_net_recovery_worker_done(self, ok, err, worker=None) -> None:
        wk = worker
        if wk is None and _qt_valid(self):
            try:
                wk = self.sender()
            except RuntimeError:
                wk = None
        if wk is None:
            wk = self.__dict__.get("_net_recovery_worker")
        self._on_net_recovery_probed(wk, ok, err)

    def _on_net_recovery_probed(self, worker, ok, err) -> None:
        from ..qthreads import release

        if worker is not None and worker is self.__dict__.get("_net_recovery_worker"):
            self._net_recovery_worker = None
        release(worker)
        if not _qt_valid(self) or getattr(self, "_shut", False):
            return
        if self.host.sched.paused or err or not ok:
            return
        candidates = self._net_recovery_candidates()
        if not candidates:
            return
        resumed = self.host.retry_tasks(candidates)
        if resumed > 0:
            self._flash_toast(f"网络已恢复，自动续传 {resumed} 个因断网中断的任务")

    def _check_network_recovery(self, *, probe_fn=None) -> int:
        """Auto-resume tasks that failed due to transient network drops once connectivity recovers."""
        if self._shut or self.host.sched.paused:
            return 0
        candidates = self._net_recovery_candidates()
        if not candidates:
            self._sync_net_recovery_timer()
            return 0
        if callable(probe_fn):
            try:
                ok = bool(probe_fn())
            except Exception:
                ok = False
            if not ok:
                return 0
            resumed = self.host.retry_tasks(candidates)
            if resumed > 0:
                self._flash_toast(f"网络已恢复，自动续传 {resumed} 个因断网中断的任务")
            return resumed

        if getattr(self, "_net_recovery_worker", None) is not None:
            return 0
        from ..qthreads import FnWorker

        def _probe_work(_stop):
            import socket
            try:
                socket.getaddrinfo("www.baidu.com", 443, type=socket.SOCK_STREAM)
                return True
            except OSError:
                return False

        w = FnWorker(_probe_work, abandon=True)
        self._net_recovery_worker = w
        QObject.connect(
            w,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda ok, err, wk=w: self._on_net_recovery_worker_done(ok, err, wk),
            Qt.QueuedConnection,
        )
        w.start()
        return 0

    @staticmethod
    def _lookup_builtin_live_channel(keys: tuple[str, ...]):
        if not keys:
            return None
        try:
            from ...core import live_catalog as _lc
        except (ImportError, AttributeError, TypeError):
            return None
        key_set = set(keys)
        groups = [
            getattr(_lc, "FEATURED_LIVE_CHANNELS", ()),
            getattr(_lc, "MAINLAND_VERIFIED_CHANNELS", ()),
            getattr(_lc, "RADIO_COMPANION_CHANNELS", ()),
        ]
        regional = getattr(_lc, "REGIONAL_VERIFIED_CHANNELS", {})
        if isinstance(regional, dict):
            groups.extend(regional.values())
        elif isinstance(regional, (tuple, list)):
            groups.append(regional)
        by_key = {}
        for group in groups:
            for ch in group:
                ck = str(getattr(ch, "key", "") or "").strip()
                if ck in key_set and ck not in by_key:
                    by_key[ck] = ch
        for k in keys:
            if k in by_key:
                return by_key[k]
        return None

    @staticmethod
    def _build_live_channel_from_payload(
        ch_dict: dict,
        payload: dict,
        data: dict,
        keys: tuple[str, ...],
        stream_url: str,
    ):
        from ...core.live_catalog import LiveChannel

        def _pick(*vals: object, default: str = "") -> str:
            for v in vals:
                s = str(v or "").strip()
                if s:
                    return s
            return default

        key = _pick(
            ch_dict.get("active_line_key"),
            ch_dict.get("key"),
            ch_dict.get("channel_key"),
            ch_dict.get("channel_id"),
            ch_dict.get("id"),
            *keys,
            default=stream_url,
        )
        name = _pick(
            ch_dict.get("name"),
            ch_dict.get("channel_name"),
            payload.get("channel_name"),
            payload.get("name"),
            data.get("title"),
            default=key,
        )
        raw_src_type = _pick(
            ch_dict.get("source_type"),
            payload.get("source_type"),
        ).lower()
        if raw_src_type not in {"hls", "stream", "youtube_live"}:
            url_low = stream_url.lower()
            if "youtube.com/" in url_low or "youtu.be/" in url_low:
                raw_src_type = "youtube_live"
            elif ".m3u8" in url_low:
                raw_src_type = "hls"
            else:
                raw_src_type = "stream"
        raw_backups = (
            ch_dict.get("backup_urls")
            if ch_dict.get("backup_urls") is not None
            else payload.get("backup_urls")
        )
        if isinstance(raw_backups, (list, tuple)):
            backup_urls = tuple(str(u).strip() for u in raw_backups if str(u or "").strip())
        else:
            backup_urls = ()
        merged = {
            "key": key,
            "name": name,
            "provider": _pick(
                ch_dict.get("provider"),
                payload.get("provider"),
                ch_dict.get("source_id"),
                payload.get("source_id"),
                ch_dict.get("source_key"),
                payload.get("source_key"),
                default="直播",
            ),
            "country": _pick(ch_dict.get("country"), payload.get("country")),
            "language": _pick(ch_dict.get("language"), payload.get("language")),
            "category": _pick(
                ch_dict.get("category"),
                payload.get("category"),
                ch_dict.get("group"),
                payload.get("group"),
            ),
            "url": stream_url,
            "source_type": raw_src_type,
            "logo": _pick(ch_dict.get("logo"), payload.get("logo")),
            "group": _pick(ch_dict.get("group"), payload.get("group")),
            "availability": _pick(ch_dict.get("availability"), payload.get("availability"), default="unknown"),
            "auth_required": bool(ch_dict.get("auth_required", payload.get("auth_required", False))),
            "premium": bool(ch_dict.get("premium", payload.get("premium", False))),
            "notes": _pick(ch_dict.get("notes"), payload.get("notes")),
            "referrer": _pick(ch_dict.get("referrer"), payload.get("referrer")),
            "user_agent": _pick(ch_dict.get("user_agent"), payload.get("user_agent")),
            "tvg_id": _pick(ch_dict.get("tvg_id"), payload.get("tvg_id")),
            "backup_urls": backup_urls,
        }
        return LiveChannel.from_dict(merged)

    def _resume_live_channel_from_payload(self, pg, data: dict, payload: dict) -> bool:
        if pg is None or not _qt_valid(pg):
            return False
        play_fn = getattr(pg, "play_channel", None)
        scroll_fn = getattr(pg, "scroll_to_current_channel", None)

        for obj_key in ("last_watched_channel", "channel"):
            raw_obj = payload.get(obj_key)
            if (
                raw_obj is not None
                and not isinstance(raw_obj, dict)
                and hasattr(raw_obj, "url")
                and hasattr(raw_obj, "key")
                and callable(play_fn)
            ):
                play_fn(raw_obj)
                if callable(scroll_fn):
                    scroll_fn()
                return True

        nested = payload.get("last_watched_channel")
        if not isinstance(nested, dict):
            nested = payload.get("channel")
        ch_dict = dict(nested) if isinstance(nested, dict) else {}

        raw_keys = (
            ch_dict.get("active_line_key"),
            ch_dict.get("key"),
            ch_dict.get("channel_key"),
            ch_dict.get("channel_id"),
            ch_dict.get("id"),
            payload.get("active_line_key"),
            payload.get("channel_key"),
            payload.get("key"),
            payload.get("channel_id"),
            payload.get("id"),
            data.get("item_id"),
        )
        seen_k: set[str] = set()
        keys_list: list[str] = []
        for rk in raw_keys:
            ks = str(rk or "").strip()
            if ks and ks not in seen_k:
                seen_k.add(ks)
                keys_list.append(ks)
        keys = tuple(keys_list)

        stream_url = ""
        for cand_u in (
            ch_dict.get("url"),
            ch_dict.get("stream_url"),
            payload.get("url"),
            payload.get("stream_url"),
        ):
            us = str(cand_u or "").strip()
            if us.lower().startswith(("http://", "https://")):
                stream_url = us
                break

        loaded_channels = tuple(getattr(pg, "_channels", ()) or ())
        if loaded_channels and callable(play_fn):
            by_key = {str(getattr(ch, "key", "") or ""): ch for ch in loaded_channels}
            for k in keys:
                hit = by_key.get(k)
                if hit is not None:
                    hit_url = str(getattr(hit, "url", "") or "").strip()
                    if not stream_url or not hit_url or hit_url == stream_url:
                        play_fn(hit)
                        if callable(scroll_fn):
                            scroll_fn()
                        return True
            if stream_url:
                for ch in loaded_channels:
                    if str(getattr(ch, "url", "") or "").strip() == stream_url:
                        play_fn(ch)
                        if callable(scroll_fn):
                            scroll_fn()
                        return True

        if stream_url and callable(play_fn):
            try:
                built = self._build_live_channel_from_payload(ch_dict, payload, data, keys, stream_url)
            except (TypeError, ValueError, KeyError):
                built = None
            if built is not None:
                play_fn(built)
                if callable(scroll_fn):
                    scroll_fn()
                return True

        resolve_recent = getattr(pg, "_resolve_recent_channel", None)
        if callable(resolve_recent) and callable(play_fn):
            for k in keys:
                hit = resolve_recent(k)
                if hit is not None:
                    play_fn(hit)
                    if callable(scroll_fn):
                        scroll_fn()
                    return True

        last_fn = getattr(pg, "last_watched_channel", None)
        restore_fn = getattr(pg, "restore_last_watched_channel", None)
        if callable(last_fn):
            lw = last_fn()
            if lw is not None:
                lw_keys = {str(getattr(lw, "key", "") or "")}
                snap_fn = getattr(pg, "last_watched_channel_snapshot", None)
                snap = snap_fn() if callable(snap_fn) else None
                if isinstance(snap, dict):
                    lw_keys.add(str(snap.get("key") or ""))
                    lw_keys.add(str(snap.get("active_line_key") or ""))
                lw_keys.discard("")
                if not keys or any(k in lw_keys for k in keys):
                    if callable(restore_fn) and restore_fn(auto_play=True) is not None:
                        return True
                    if callable(play_fn):
                        play_fn(lw)
                        return True

        if keys and callable(play_fn):
            builtin_ch = self._lookup_builtin_live_channel(keys)
            if builtin_ch is not None:
                play_fn(builtin_ch)
                if callable(scroll_fn):
                    scroll_fn()
                return True

        play_by_key = getattr(pg, "_play_channel_by_key", None)
        if keys and callable(play_by_key):
            play_by_key(keys[0])
            return True
        if callable(restore_fn):
            return restore_fn(auto_play=True) is not None
        return False

    def _on_global_resume_requested(self, entry_obj: object) -> None:
        data = (
            entry_obj.to_dict()
            if hasattr(entry_obj, "to_dict")
            else (entry_obj if isinstance(entry_obj, dict) else {})
        )
        ws = str(data.get("workspace") or "").strip().lower()
        payload = data.get("payload") if isinstance(data.get("payload"), dict) else {}
        if self.isMinimized() or (
            self._mini_pill is not None
            and _qt_valid(self._mini_pill)
            and self._mini_pill.isVisible()
            and not self.isVisible()
        ):
            self._show_from_tray()
        self._pip_user_closed_ws = ""
        self._pip_user_closed_gen = None
        if ws == "cinema":
            from ...core.cinema_store import WatchHistoryEntry

            self.switch_workspace("cinema", target_page="cinema_discover")
            pg = self._ensure_cinema_page()
            wh = WatchHistoryEntry(
                item_key=str(payload.get("item_key") or data.get("item_id") or ""),
                title=str(payload.get("title") or data.get("title") or ""),
                poster_url=str(payload.get("poster_url") or ""),
                source_id=str(payload.get("source_id") or ""),
                vod_id=str(payload.get("vod_id") or ""),
                detail_url=str(payload.get("detail_url") or ""),
                route_name=str(payload.get("route_name") or ""),
                episode_index=int(payload.get("episode_index") or 0),
                episode_name=str(payload.get("episode_name") or ""),
                episode_url=str(payload.get("episode_url") or ""),
                position_ms=int(payload.get("position_ms") or 0),
                duration_ms=int(payload.get("duration_ms") or 0),
                updated_at=float(data.get("updated_at") or 0.0),
            )
            if hasattr(pg, "_resume_history_entry"):
                pg._resume_history_entry(wh)
            self._bind_cinema_local_progress_sync(pg)
        elif ws == "ebook":
            self.switch_workspace("ebook", target_page="ebook_reader")
            bid = str(payload.get("book_id") or data.get("item_id") or "")
            if bid and hasattr(self.page_ebook, "open_book_by_id"):
                self.page_ebook.open_book_by_id(bid)
        elif ws == "music":
            self.switch_workspace("music", target_page="music_discover")
        elif ws == "live":
            self.switch_workspace("live", target_page="live_home")
            pg = self._ensure_live_page()
            self._resume_live_channel_from_payload(pg, data, payload)

    def _drain_before_update_handoff(self) -> None:
        from PySide6.QtCore import QMetaObject, QThread

        if QThread.currentThread() is self.thread():
            self.shutdown()
        else:
            QMetaObject.invokeMethod(self, "shutdown", Qt.BlockingQueuedConnection)

    def shutdown(self) -> None:
        if self._shut:
            return
        self._shut = True
        unreg = getattr(self, "_unreg_update_drain", None)
        self._unreg_update_drain = None
        if callable(unreg):
            try:
                unreg()
            except Exception:
                pass
        self._closing = True
        self._portal_shell_takeover = False
        self._pending_hide_portal_close = False
        self._portal_takeover_state.clear()
        for ov in tuple(getattr(self, "_portal_guarded_overlays", ())):
            if _qt_valid(ov):
                try:
                    ov.removeEventFilter(self)
                except RuntimeError:
                    pass
        self._portal_guarded_overlays = ()
        self._pending_refresh_page = ""
        if _qt_valid(getattr(self, "_page_refresh_timer", None)):
            try:
                self._page_refresh_timer.stop()
            except Exception:
                pass
        upd_dlg = getattr(self, "_active_app_update_dialog", None)
        if upd_dlg is not None:
            self._active_app_update_dialog = None
            if _qt_valid(upd_dlg):
                try:
                    upd_dlg.close()
                    upd_dlg.deleteLater()
                except Exception:
                    pass
        mkf = getattr(self, "_media_key_filter", None)
        if mkf is not None:
            mkf.uninstall()
        dock_h = getattr(self, "_macos_dock_handler", None)
        if dock_h is not None:
            self._macos_dock_handler = None
            try:
                dock_h.close()
            except Exception:
                pass
        unbind_theme = getattr(self, "_unbind_theme", None)
        if callable(unbind_theme):
            unbind_theme()
        self._unsubscribe_media_focus()
        if _qt_valid(getattr(self, "toast", None)):
            try:
                clear_fn = getattr(self.toast, "clear", None)
                if callable(clear_fn):
                    clear_fn()
                else:
                    for it in list(getattr(self.toast, "_items", ())):
                        if not _qt_valid(it):
                            continue
                        tmr = getattr(it, "_timer", None)
                        if _qt_valid(tmr):
                            tmr.stop()
                        it.hide()
                        it.deleteLater()
                    items = getattr(self.toast, "_items", None)
                    if isinstance(items, list):
                        items.clear()
                    bc = getattr(self.toast, "_bar_clock", None)
                    if bc is not None:
                        bc.set_active(False)
                    self.toast.hide()
            except Exception:
                pass
        if _qt_valid(getattr(self, "clip_bar", None)):
            try:
                tmr = getattr(self.clip_bar, "_timer", None)
                if _qt_valid(tmr):
                    tmr.stop()
                self.clip_bar.hide()
            except Exception:
                pass
        if _qt_valid(getattr(self, "omnibar", None)):
            try:
                self.omnibar.shutdown()
            except Exception:
                pass
        if self._page_discover is not None:
            release_media_focus("discover_music")
        if self._db_portal_active or getattr(self, "_db_portal", None) is not None:
            self._close_db_portal()
        self._close_pip()
        self._stop_live_playback(force=True)
        if _qt_valid(getattr(self, "_net_recovery_timer", None)):
            try:
                self._net_recovery_timer.stop()
            except Exception:
                pass
        if getattr(self, "_lan_remote", None) is not None:
            try:
                self._lan_remote.stop()
            except Exception:
                pass
            self._lan_remote = None
        if getattr(self, "_bridge_server", None) is not None:
            try:
                self._bridge_server.stop()
            except Exception:
                pass
            self._bridge_server = None
        if _qt_valid(getattr(self, "drawer", None)):
            try:
                self.drawer.dismiss()
                self.drawer.clear_body()
            except Exception:
                pass
        pill = self._mini_pill
        self._mini_pill = None
        if pill is not None:
            try:
                unbind_fn = getattr(pill, "_unbind_theme", None)
                if callable(unbind_fn):
                    unbind_fn()
                shutdown_fn = getattr(pill, "shutdown", None)
                if callable(shutdown_fn):
                    shutdown_fn()
                if _qt_valid(pill):
                    stop_animations_for(pill)
                    pill.hide()
                    pill.close()
                    pill.deleteLater()
            except Exception:
                pass
        pip = self._pip_window
        self._pip_window = None
        if pip is not None:
            try:
                if _qt_valid(pip):
                    stop_animations_for(pip)
                    if hasattr(pip, "shutdown"):
                        pip.shutdown()
                    else:
                        pip.detach()
                    pip.hide()
                    pip.close()
                    pip.deleteLater()
            except Exception:
                pass
        local_store = getattr(self, "_local_playback_store", None)
        if local_store is not None:
            self._local_playback_store = None
            close_fn = getattr(local_store, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except (OSError, RuntimeError, ValueError, TypeError):
                    pass
        self._cinema_progress_bound_ids.clear()
        for pg in (
            self._page_capture,
            self._page_transfers,
            self._page_library,
            self._page_discover,
            self._page_sniff,
            self._page_subscriptions,
            self._page_control,
            self._page_ebook,
            self.page_cinema,
            self.page_live,
            self.page_music,
        ):
            if pg is None or not _qt_valid(pg):
                continue
            fn = getattr(pg, "shutdown", None)
            if callable(fn):
                try:
                    fn()
                except Exception:
                    pass
        self._clip_probe_gen = getattr(self, "_clip_probe_gen", 0) + 1
        from ..qthreads import disconnect_all, release

        for attr in ("_clip_probe_worker", "_app_update_worker", "_net_recovery_worker", "_desktop_entry_worker"):
            wk = getattr(self, attr, None)
            if wk is not None:
                setattr(self, attr, None)
                try:
                    wk.cancel()
                except Exception:
                    pass
                try:
                    disconnect_all(wk.done)
                except Exception:
                    pass
                try:
                    release(wk)
                except Exception:
                    pass
        self._disk_sample_gen += 1
        dw = getattr(self, "_disk_worker", None)
        if dw is not None:
            self._disk_worker = None
            try:
                dw.cancel()
            except Exception:
                pass
            try:
                disconnect_all(dw.done)
            except Exception:
                pass
            try:
                release(dw)
            except Exception:
                pass
        if _qt_valid(getattr(self, "popover", None)):
            try:
                self.popover.dismiss()
            except Exception:
                pass
        if self._workspace_popover is not None:
            try:
                unbind_fn = getattr(self._workspace_popover, "_unbind_theme", None)
                if callable(unbind_fn):
                    unbind_fn()
                if _qt_valid(self._workspace_popover):
                    self._workspace_popover.dismiss()
            except Exception:
                pass
        if _qt_valid(self._cmd_palette):
            try:
                if self._cmd_palette.isVisible():
                    self._cmd_palette.dismiss()
            except Exception:
                pass
        if _qt_valid(self._quick_help):
            try:
                if self._quick_help.isVisible():
                    self._quick_help.dismiss()
            except Exception:
                pass
        if getattr(self, "frame_clock", None) is not None:
            try:
                self.frame_clock.close()
            except Exception:
                pass
        pol = getattr(self, "_og_motion_policy", None)
        if pol is not None:
            try:
                pol.close()
            except Exception:
                pass
        try:
            self.host.shutdown()
        except Exception:
            pass
        if self._tray is not None:
            try:
                self._tray.setContextMenu(None)
                self._tray.hide()
            except Exception:
                pass
            self._tray = None
        tray_menu = getattr(self, "_tray_menu", None)
        if tray_menu is not None:
            self._tray_menu = None
            if _qt_valid(tray_menu):
                try:
                    tray_menu.deleteLater()
                except RuntimeError:
                    pass
