"""Standalone player window of the portal (v0.90, layout A): the isolated player host, a tool row and a side panel.

Top-level and parentless on purpose: the video widget is built here and never moves between windows.  The window
never keeps the application alive, shows the movie number only (no film title, no site name) and forgets queue,
candidates and context when it closes.  Persisted state: geometry and the on-top flag, nothing else.
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace
import os
from pathlib import Path
import re
import time
import warnings
import weakref

from PySide6.QtCore import QByteArray, QEvent, QPoint, QRect, QSettings, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QCursor, QFont, QFontMetrics, QGuiApplication, QImage, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from ...core.cinema_models import CinemaItem
from ...core.db_diag import log_step
from ...core.javdb_models import JavdbPageState, JavdbStreamCandidate
from .cinema_player import _SEEK_STEP_MS as _CINEMA_SEEK_STEP_MS
from .javdb_player_host import JavdbPlayerHost, apply_frame_transform_to_image
try:
    from . import media_focus as media_focus_mod
    from .media_focus import claim_media_focus, release_media_focus
except ImportError:
    media_focus_mod = None  # type: ignore[assignment]

    def claim_media_focus(owner_key: str, pause_cb=None) -> None:
        return None

    def release_media_focus(owner_key: str) -> None:
        return None
from .db_detail_sections import ensure_wcag_fg
from .motion import CollapsibleSection
from .pip_window import MiniPiPWindow
from .player_tools import AbLoop, BookmarkList, FrameStepper, FrameTransform, ResumeMemory, SleepTimer
from .theme import apply_windows_titlebar, mono_font, studio_theme
from .widgets import FlowLayout, ToastBanner, _BackdropScrim, apply_studio_chrome

MIN_SIZE = QSize(720, 480)
_DOCKED_MIN_SIZE = QSize(320, 240)
PANEL_MIN_WIDTH = 960           # narrower windows fold the side panel away
PANEL_WIDTH = 310
_CONTROLS_IDLE_MS = 3000
_SEEK_STEP_MS = int(_CINEMA_SEEK_STEP_MS or 5_000)
_BOOST_HOLD_MS = 320
_BOOST_MIN_HOLD_S = 0.28
_BOOST_OSD_DURATION_MS = 60_000
_QUEUE_SYNC_CAP = 30
_QUEUE_BATCH_SIZE = 24
_QUEUE_PREWARM_RATIO = 0.85
_QUEUE_PREWARM_TAIL_MS = 60_000
_GEOMETRY_KEY = "db_player/geometry"
_GEOMETRY_RECT_KEY = "db_player/geometry_rect"
_ONTOP_KEY = "db_player/on_top"
_NUMBER_RE = re.compile(r"^[A-Za-z0-9]+(?:[-_][A-Za-z0-9]+)+$")
_SAFE_WIN_TITLE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{1,23}$")
_SAFE_KEY_RE = re.compile(r"^[A-Za-z0-9:_.-]{1,80}$")
_HIDDEN_ACTIONS = frozenset({"online_subtitle", "copy_url", "download", "retry_sources", "record", "widescreen"})
_LOGIN_STATES = {JavdbPageState.UNAUTHENTICATED.value, JavdbPageState.SESSION_EXPIRED.value}
_ACTIVE_PORTAL_PLAYERS: weakref.WeakSet[JavdbPlayerWindow] = weakref.WeakSet()


def _has_other_active_portal_player(exclude: JavdbPlayerWindow | None = None) -> bool:
    for player in list(_ACTIVE_PORTAL_PLAYERS):
        if player is exclude:
            continue
        try:
            if not getattr(player, "_shut", False) and not getattr(player, "_closing", False):
                return True
        except RuntimeError:
            _ACTIVE_PORTAL_PLAYERS.discard(player)
    return False


def claim_portal_playback(owner: JavdbPlayerWindow) -> None:
    """Register ``owner`` as the sole active portal player, stopping/closing all others."""
    if not getattr(owner, "_shut", False):
        _ACTIVE_PORTAL_PLAYERS.add(owner)
    for other in list(_ACTIVE_PORTAL_PLAYERS):
        if other is owner:
            continue
        try:
            if getattr(other, "_shut", False):
                _ACTIVE_PORTAL_PLAYERS.discard(other)
                continue
            other.stop_and_close()
        except RuntimeError:
            _ACTIVE_PORTAL_PLAYERS.discard(other)
        except Exception as exc:  # noqa: BLE001
            log_step("player", "claim_stop_other", False, type(exc).__name__)

SHORTCUTS: tuple[tuple[str, str], ...] = (
    ("空格", "播放 / 暂停"),
    ("← / →", "后退 / 前进 5 秒（长按 → 2.5x 快进）"),
    ("Shift + ← / →", "后退 / 前进 3 秒"),
    ("↑ / ↓", "音量"),
    (", / .", "上一步 / 下一步（暂停后步进）"),
    ("X / C / Z", "减速 / 加速 / 重置 1x"),
    ("M", "静音"),
    ("F / 双击画面", "全屏"),
    ("Esc", "退出全屏"),
    ("Alt + P", "置顶小窗"),
    ("N / P", "队列下一部 / 上一部"),
    ("S", "隐私截图（仅复制剪贴板）"),
    ("A", "切换画面比例（5 模式）"),
    ("I", "技术信息"),
    ("[ / ] / \\", "字幕 ±0.1s / Shift ±0.5s / 重置"),
    ("Ctrl + [ / ] / \\", "音频偏移 ±0.1s / 重置"),
    ("Ctrl + L", "AB 循环：设 A → 设 B → 清除"),
    ("B / Ctrl + B", "添加书签"),
    ("Ctrl + E", "切换面板"),
    ("F1", "快捷键一览"),
)


def movie_number(item: object) -> str:
    """The number (``ABC-123``) of an item; its id when the texts carry none.  Never the film title."""
    for text in (getattr(item, "remarks", ""), getattr(item, "title", "")):
        words = str(text or "").split()
        if words and _NUMBER_RE.match(words[0]):
            return words[0]
    return str(getattr(item, "vod_id", "") or "").strip()


def _safe_window_title(item: object | None, fallback: str = "播放窗口") -> str:
    num = movie_number(item) if item is not None else ""
    return num if _SAFE_WIN_TITLE_RE.match(num) else fallback


def _key(item: object) -> str:
    vod_id = str(getattr(item, "vod_id", "") or "").strip()
    if vod_id and _SAFE_KEY_RE.match(vod_id):
        return vod_id
    raw_key = str(getattr(item, "key", "") or "").strip()
    if raw_key and _SAFE_KEY_RE.match(raw_key):
        return raw_key
    return vod_id or raw_key


def _norm_title_token(item: object | None) -> str:
    if item is None:
        return ""
    raw = str(getattr(item, "title", "") or "").strip()
    if not raw:
        return ""
    return re.sub(r"\s+", " ", raw).casefold()


def _explicit_movie_code(item: object | None) -> str:
    if item is None:
        return ""
    for text in (getattr(item, "remarks", ""), getattr(item, "title", "")):
        words = str(text or "").split()
        if words and _NUMBER_RE.match(words[0]):
            return words[0].upper()
    return ""


def _is_same_title_cross_source(old_item: object | None, new_item: object | None) -> bool:
    """Return True when *old_item* and *new_item* represent the same video across sources."""
    if old_item is None or new_item is None:
        return False
    old_key = _key(old_item)
    new_key = _key(new_item)
    if old_key and old_key == new_key:
        return True
    old_code = _explicit_movie_code(old_item)
    new_code = _explicit_movie_code(new_item)
    if old_code and new_code:
        return old_code == new_code
    old_title = _norm_title_token(old_item)
    new_title = _norm_title_token(new_item)
    if len(old_title) >= 2 and old_title == new_title:
        old_src = str(getattr(old_item, "source_id", "") or "").strip().casefold()
        new_src = str(getattr(new_item, "source_id", "") or "").strip().casefold()
        if old_src != new_src:
            return True
    return False


def _fmt(ms: int) -> str:
    sec = max(0, int(ms)) // 1000
    return f"{sec // 3600:02d}:{sec // 60 % 60:02d}:{sec % 60:02d}"


def _clear(layout) -> None:
    while layout.count():
        w = layout.takeAt(0).widget()
        if w is not None:
            w.hide()
            w.setParent(None)
            w.deleteLater()


def _plain(text: str, parent: QWidget, role: str = "", *, wrap: bool = False) -> QLabel:
    lbl = QLabel(str(text), parent)
    lbl.setTextFormat(Qt.PlainText)
    lbl.setWordWrap(wrap)
    if role:
        lbl.setProperty("role", role)
    return lbl


def _parse_geometry_rect(raw: object) -> QRect | None:
    """Parse a persisted ``x,y,w,h`` integer rectangle string, returning None if malformed."""
    if raw is None:
        return None
    parts = [p.strip() for p in str(raw).split(",")]
    if len(parts) != 4:
        return None
    try:
        x, y, w, h = (int(p) for p in parts)
    except ValueError:
        return None
    if w <= 0 or h <= 0:
        return None
    return QRect(x, y, w, h)


def _format_geometry_rect(rect: QRect) -> str:
    return f"{int(rect.left())},{int(rect.top())},{int(rect.width())},{int(rect.height())}"


def clamp_window_rect_to_screens(
    rect: QRect,
    screen_rects: Sequence[QRect],
    *,
    fallback_rect: QRect | None = None,
    min_size: QSize = MIN_SIZE,
) -> QRect:
    """Clamp *rect* inside the best matching available screen geometry (multi-monitor & High-DPI safe)."""
    valid_screens = [QRect(sr) for sr in screen_rects if isinstance(sr, QRect) and sr.isValid() and sr.width() > 64 and sr.height() > 64]
    if fallback_rect is not None and fallback_rect.isValid() and fallback_rect.width() > 64 and fallback_rect.height() > 64:
        fb = QRect(fallback_rect)
        if fb not in valid_screens:
            valid_screens.insert(0, fb)
    else:
        fb = valid_screens[0] if valid_screens else None

    if not valid_screens:
        base_w = max(min_size.width(), rect.width() if rect.isValid() else 1120)
        base_h = max(min_size.height(), rect.height() if rect.isValid() else 680)
        return QRect(rect.left() if rect.isValid() else 0, rect.top() if rect.isValid() else 0, base_w, base_h)

    chosen: QRect | None = None
    recenter = not rect.isValid()
    if rect.isValid():
        center = rect.center()
        for sr in valid_screens:
            if sr.contains(center):
                chosen = sr
                break
        if chosen is None:
            best_area = 0
            best_sr: QRect | None = None
            for sr in valid_screens:
                inter = rect.intersected(sr)
                if inter.isValid():
                    area = max(0, inter.width()) * max(0, inter.height())
                    if area > best_area:
                        best_area = area
                        best_sr = sr
            if best_sr is not None and best_area >= 64 * 64:
                chosen = best_sr
            else:
                chosen = fb or valid_screens[0]
                recenter = True
    else:
        chosen = fb or valid_screens[0]

    avail = chosen
    eff_min_w = min(max(1, min_size.width()), avail.width())
    eff_min_h = min(max(1, min_size.height()), avail.height())
    raw_w = rect.width() if rect.isValid() and rect.width() > 0 else min(1120, avail.width())
    raw_h = rect.height() if rect.isValid() and rect.height() > 0 else min(680, avail.height())
    w = max(eff_min_w, min(raw_w, avail.width()))
    h = max(eff_min_h, min(raw_h, avail.height()))

    out = QRect(rect.left() if rect.isValid() else avail.left(), rect.top() if rect.isValid() else avail.top(), w, h)
    inter = out.intersected(avail)
    if recenter or not inter.isValid() or inter.width() < min(64, w) or inter.height() < min(48, h):
        out.moveCenter(avail.center())

    max_left = avail.left() + max(0, avail.width() - w)
    max_top = avail.top() + max(0, avail.height() - h)
    out.moveLeft(max(avail.left(), min(out.left(), max_left)))
    out.moveTop(max(avail.top(), min(out.top(), max_top)))
    return out


class _ElidedRowButton(QPushButton):
    """Single-line left-aligned row button that elides long labels without overflowing scroll viewports."""

    def __init__(self, text: str, parent: QWidget | None = None) -> None:
        super().__init__("", parent)
        self._full_text = str(text or "")
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.setMinimumWidth(0)
        self.setFixedHeight(30)
        self._sync_elide()

    def setIcon(self, icon) -> None:  # noqa: N802
        super().setIcon(icon)
        self._sync_elide()

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return QSize(40, 30)

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(160, 30)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._sync_elide()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._sync_elide()

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        if event.type() in (QEvent.EnabledChange, QEvent.FontChange, QEvent.StyleChange):
            self._sync_elide()

    def _sync_elide(self) -> None:
        width = self.width() if self.width() > 36 else 180
        pad = 24 + (22 if not self.icon().isNull() else 0)
        budget = max(24, width - pad)
        measure_font = QFont(self.font())
        if not self.isEnabled():
            measure_font.setWeight(QFont.Weight.DemiBold)
        elided = QFontMetrics(measure_font).elidedText(self._full_text, Qt.ElideRight, budget)
        if self.text() != elided:
            super().setText(elided)


class _PanelSection(QWidget):
    """One collapsible row of the side panel: a header button with a summary plus a ``CollapsibleSection``."""

    def __init__(self, title: str, name: str, parent: QWidget, *, expanded: bool = False) -> None:
        super().__init__(parent)
        self._title = title
        self._hint = ""
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(2)
        self.header = QPushButton(self)
        self.header.setObjectName(name)
        self.header.setProperty("tier", "ghost")
        self.header.setProperty("panelHeader", True)
        self.header.setAutoDefault(False)
        self.header.setFocusPolicy(Qt.NoFocus)
        self.header.setCursor(Qt.PointingHandCursor)
        self.header.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.header.setMinimumWidth(0)
        self.header.setFixedHeight(32)
        self.header.clicked.connect(lambda: self.set_expanded(not self.section.is_expanded))
        lay.addWidget(self.header)
        self.content = QWidget(self)
        self.body = QVBoxLayout(self.content)
        self.body.setContentsMargins(4, 2, 4, 8)
        self.body.setSpacing(6)
        self.section = CollapsibleSection(self.content, self, expanded=expanded)
        lay.addWidget(self.section)
        self._sync()

    def set_expanded(self, on: bool) -> None:
        self.section.set_expanded(on)
        self._sync()

    def set_hint(self, hint: str) -> None:
        self._hint = str(hint)
        self._sync()

    def _sync(self) -> None:
        name = "chevron_down" if self.section.is_expanded else "chevron_right"
        self.header.setIcon(studio_theme.icon(name, "muted", 13))
        self.header.setText(f" {self._title}" + (f"　{self._hint}" if self._hint else ""))


class _ShortcutCard(QFrame):
    """Shortcut overview in the look of the studio's quick help card."""

    def __init__(self, host: QWidget) -> None:
        super().__init__(host)
        self.setObjectName("studioModalCard")
        self._scrim = _BackdropScrim(host)
        self._scrim.clicked.connect(self.dismiss)
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 14, 20, 16)
        root.setSpacing(10)
        head = QHBoxLayout()
        head.addWidget(_plain("播放器快捷键", self, "title"), 1)
        self.close_btn = QPushButton("关闭", self)
        self.close_btn.setObjectName("dbPlayerHelpClose")
        self.close_btn.setProperty("tier", "ghost")
        self.close_btn.clicked.connect(self.dismiss)
        head.addWidget(self.close_btn)
        root.addLayout(head)
        grid = QGridLayout()
        grid.setHorizontalSpacing(18)
        grid.setVerticalSpacing(4)
        half = (len(SHORTCUTS) + 1) // 2
        for i, (keys, what) in enumerate(SHORTCUTS):
            k = _plain(keys, self, "section")
            k.setFont(mono_font(9.0, bold=True))
            grid.addWidget(k, i % half, (i // half) * 2)
            grid.addWidget(_plain(what, self, "muted"), i % half, (i // half) * 2 + 1)
        root.addLayout(grid)
        self.hide()

    def toggle(self) -> None:
        if self.isVisible():
            self.dismiss()
            return
        self.place()
        self._scrim.fade_in()
        self.show()
        self.raise_()

    def dismiss(self) -> None:
        self._scrim.fade_out()
        self.hide()

    def place(self) -> None:
        p = self.parentWidget()
        self._scrim.setGeometry(p.rect())
        size = self.sizeHint().boundedTo(QSize(p.width() - 20, p.height() - 20))
        self.setGeometry((p.width() - size.width()) // 2, (p.height() - size.height()) // 2, size.width(), size.height())


class JavdbPlayerWindow(QWidget):
    """The one standalone player window.  Owned by the workspace controller (call :meth:`shutdown`)."""

    resolve_requested = Signal(object)     # queue entry that needs its stream addresses
    next_item_prewarm_requested = Signal(object)  # next queued entry for 85% background prewarm
    closed = Signal()
    send_magnet_requested = Signal(str)
    status_message = Signal(str)
    login_requested = Signal()
    cache_requested = Signal()

    def __init__(self, proxy_getter: Callable[[], str | None], parent_window: QWidget | None = None) -> None:
        super().__init__(None, Qt.Window)
        self.setObjectName("dbPlayerWindow")
        self.setAttribute(Qt.WA_QuitOnClose, False)
        self.setAttribute(Qt.WA_DeleteOnClose, False)
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setMinimumSize(MIN_SIZE)
        self.resize(1120, 680)
        self.setWindowTitle("播放窗口")
        self._parent_ref = weakref.ref(parent_window) if parent_window is not None else (lambda: None)

        self._item: CinemaItem | None = None
        self._candidates: tuple[JavdbStreamCandidate, ...] = ()
        self._cand_index = 0
        self._tried_cand_indices: set[int] = set()
        self._last_pos_ms = 0
        self._pending_switch_seek_ms = 0
        self._pending_switch_seek_attempts = 0
        self._is_preview = False
        self._headers_for: Callable[[str], dict] = lambda _url: {}
        self._queue: list[CinemaItem] = []
        self._queue_pos = -1
        self._queue_signature: tuple[tuple[tuple[str, str, str], ...], int] | None = None
        self._queue_render_gen = 0
        self._prewarmed_next_pair: tuple[str, str] | None = None
        self._placed = False
        self._closing = False
        self._shut = False
        self._fullscreen = False
        self._was_maximized = False
        self._panel_wanted = True
        self._wide = True
        self._hooked_mp: object | None = None
        self._filtered_video_widget: object | None = None
        self._filtered_viewport: object | None = None
        self._advanced_gen = -1
        self._shot_confirmed = False
        self._pip: MiniPiPWindow | None = None
        self._context_pixmap_for: Callable[[str], object] | None = None
        self._cache_ctx: dict[str, object] | None = None
        self._docked_portal_ref: Callable[[], object | None] = lambda: None
        self._undocked_geometry: QRect | None = None
        self._undocked_on_top = False
        self._pre_fullscreen_geometry: QRect | None = None
        self._screen_hooked_handle: object | None = None
        self._screen_signals_bound = False
        self._controls_auto_hidden = False
        self._showing_controls_chrome = False
        self._hiding_controls_chrome = False
        self._right_key_down = False
        self._right_press_ts = 0.0
        self._temp_boost_active = False
        self._pre_boost_rate = 1.0
        self._active_boost_rate = 2.5
        self._minimized_suspended = False
        self._minimized_controls_timer = False
        self._minimized_sleep_active = False
        self._minimized_sub_state: tuple[bool, str] = (False, "")
        self._minimized_tool_overlays: list[weakref.ReferenceType[QWidget]] = []
        self._controls_idle_timer = QTimer(self)
        self._controls_idle_timer.setSingleShot(True)
        self._controls_idle_timer.setInterval(_CONTROLS_IDLE_MS)
        self._controls_idle_timer.timeout.connect(self._on_controls_idle_timeout)
        self._boost_hold_timer = QTimer(self)
        self._boost_hold_timer.setSingleShot(True)
        self._boost_hold_timer.setInterval(_BOOST_HOLD_MS)
        self._boost_hold_timer.timeout.connect(self._begin_temp_boost)

        self.setMouseTracking(True)
        self.setAttribute(Qt.WA_Hover, True)

        self.bookmarks = BookmarkList(self)
        self.resume = ResumeMemory(self.bookmarks)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        self.splitter = QSplitter(Qt.Horizontal, self)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.setHandleWidth(2)
        root.addWidget(self.splitter, 1)

        left = QWidget(self.splitter)
        left.setMouseTracking(True)
        left.setAttribute(Qt.WA_Hover, True)
        self._left_pane = left
        ll = QVBoxLayout(left)
        ll.setContentsMargins(8, 6, 8, 6)
        ll.setSpacing(4)
        self._left_lay = ll

        self._top_strip = QWidget(left)
        self._top_strip.setObjectName("dbPlayerTopStrip")
        self._top_strip.setMouseTracking(True)
        ts_lay = QHBoxLayout(self._top_strip)
        ts_lay.setContentsMargins(0, 0, 0, 0)
        ts_lay.setSpacing(4)
        self.back_btn = QPushButton("← 返回", self._top_strip)
        self.back_btn.setObjectName("dbPlayerBackBtn")
        self.back_btn.setProperty("chrome", "tool")
        self.back_btn.setProperty("tier", "ghost")
        self.back_btn.setAutoDefault(False)
        self.back_btn.setFocusPolicy(Qt.NoFocus)
        self.back_btn.setCursor(Qt.PointingHandCursor)
        self.back_btn.setFixedHeight(28)
        self.back_btn.setToolTip("停止并返回")
        self.back_btn.setAccessibleName("返回")
        self.back_btn.clicked.connect(self._on_back_clicked)
        ts_lay.addWidget(self.back_btn)
        ts_lay.addStretch(1)
        self._cache_hint_lbl = QLabel("", self._top_strip)
        self._cache_hint_lbl.setObjectName("dbPlayerCacheHint")
        self._cache_hint_lbl.setTextFormat(Qt.PlainText)
        self._cache_hint_lbl.setFixedHeight(26)
        self._cache_hint_lbl.hide()
        ts_lay.addWidget(self._cache_hint_lbl)

        self.cache_btn = QPushButton("缓存本片", self._top_strip)
        self.cache_btn.setObjectName("dbPlayerCache")
        self.cache_btn.setProperty("chrome", "tool")
        self.cache_btn.setProperty("tier", "ghost")
        self.cache_btn.setProperty("_tool_icon", "download")
        self.cache_btn.setAutoDefault(False)
        self.cache_btn.setFocusPolicy(Qt.NoFocus)
        self.cache_btn.setCursor(Qt.PointingHandCursor)
        self.cache_btn.setFixedHeight(28)
        self.cache_btn.setIconSize(QSize(14, 14))
        self.cache_btn.setIcon(studio_theme.icon("download", "muted", 14))
        self.cache_btn.setToolTip("缓存当前视频到本地")
        self.cache_btn.setAccessibleName("缓存本片")
        self.cache_btn.clicked.connect(self._on_cache_clicked)
        ts_lay.addWidget(self.cache_btn)

        self.dock_btn = QPushButton("嵌入门户", self._top_strip)
        self.dock_btn.setObjectName("dbPlayerDockToggle")
        self.dock_btn.setProperty("chrome", "tool")
        self.dock_btn.setProperty("tier", "ghost")
        self.dock_btn.setAutoDefault(False)
        self.dock_btn.setFocusPolicy(Qt.NoFocus)
        self.dock_btn.setCursor(Qt.PointingHandCursor)
        self.dock_btn.setFixedHeight(28)
        self.dock_btn.setToolTip("切换内嵌或独立窗")
        self.dock_btn.setAccessibleName("切换内嵌或独立窗")
        self.dock_btn.clicked.connect(self.toggle_portal_dock)
        self.dock_btn.hide()
        ts_lay.addWidget(self.dock_btn)

        self.dock_close_btn = QPushButton("关闭", self._top_strip)
        self.dock_close_btn.setObjectName("dbPlayerDockClose")
        self.dock_close_btn.setProperty("chrome", "tool")
        self.dock_close_btn.setProperty("tier", "ghost")
        self.dock_close_btn.setAutoDefault(False)
        self.dock_close_btn.setFocusPolicy(Qt.NoFocus)
        self.dock_close_btn.setCursor(Qt.PointingHandCursor)
        self.dock_close_btn.setFixedHeight(28)
        self.dock_close_btn.setToolTip("关闭播放器")
        self.dock_close_btn.setAccessibleName("关闭播放器")
        self.dock_close_btn.clicked.connect(self.close)
        self.dock_close_btn.hide()
        ts_lay.addWidget(self.dock_close_btn)
        ll.addWidget(self._top_strip)

        self.host = JavdbPlayerHost(proxy_getter, left, standalone=True)
        self.host.setMouseTracking(True)
        self.host.setAttribute(Qt.WA_Hover, True)
        ll.addWidget(self.host, 1)
        self.tool_row = QWidget(left)
        self.tool_row.setObjectName("dbPlayerTools")
        self.tool_row.setAttribute(Qt.WA_StyledBackground, True)
        self.tool_row.setProperty("floatingOverlay", False)
        self.tool_row.setMouseTracking(True)
        self.tool_row.setAttribute(Qt.WA_Hover, True)
        ll.addWidget(self.tool_row)
        self.splitter.addWidget(left)
        self.player = self.host.player
        self.player.setMouseTracking(True)
        self.player.setAttribute(Qt.WA_Hover, True)
        self.player._stage_stack.setAttribute(Qt.WA_Hover, True)
        self._left_pane.installEventFilter(self)
        self.player.installEventFilter(self)
        self.player._stage_stack.installEventFilter(self)
        self.player._ctrl_bar.installEventFilter(self)
        self.player._top_bar.installEventFilter(self)
        self.tool_row.installEventFilter(self)
        self.host.installEventFilter(self)

        self.ab = AbLoop(self._set_position, self)
        self.stepper = FrameStepper(lambda: self.player)
        self.transform = FrameTransform(lambda: self.player, self)
        self.sleep = SleepTimer(self._on_sleep_fired, self)

        self._build_tools()
        self._build_panel()
        self.splitter.setStretchFactor(0, 1)
        self.splitter.setStretchFactor(1, 0)
        self.toast = ToastBanner(self)
        self.help_card = _ShortcutCard(self)
        self._configure_player()
        self._wire()
        self._setup_shortcuts()
        self._theme_bound = True
        studio_theme.theme_changed.connect(self._apply_theme)
        self._apply_theme()
        apply_studio_chrome(self, animate=False)
        self._load_window_state()
        self._refresh_queue()
        self._refresh_bookmarks()
        self.set_context(None)
        self._sync_dock_ui()
        self._sync_panel()

    # ---------------------------------------------------------------- construction
    def _button(
        self,
        text: str,
        name: str,
        slot,
        tip: str = "",
        *,
        checkable: bool = False,
        icon_name: str = "",
        icon_only: bool = False,
        accessible: str = "",
    ) -> QPushButton:
        btn = QPushButton("" if icon_only else text, self.tool_row)
        btn.setObjectName(name)
        btn.setProperty("chrome", "tool")
        btn.setProperty("tier", "ghost")
        btn.setAutoDefault(False)
        btn.setCheckable(checkable)
        btn.setFocusPolicy(Qt.NoFocus)          # the keys stay with the player
        btn.setCursor(Qt.PointingHandCursor)
        if icon_only:
            btn.setProperty("iconOnly", True)
            btn.setFixedSize(28, 28)
        else:
            btn.setFixedHeight(28)
        if icon_name:
            btn.setProperty("_tool_icon", icon_name)
            btn.setIconSize(QSize(14, 14))
            btn.setIcon(studio_theme.icon(icon_name, "muted", 14))
        btn.setToolTip(tip or accessible or text)
        if accessible or text:
            btn.setAccessibleName(accessible or text)
        btn.clicked.connect(slot)
        if checkable and icon_name:
            btn.toggled.connect(lambda _c=False: self._refresh_tool_icons())
        self._flow.addWidget(btn)
        return btn

    @staticmethod
    def _repolish_widget(widget: QWidget) -> None:
        st = widget.style()
        if st is not None:
            st.unpolish(widget)
            st.polish(widget)

    @staticmethod
    def _repolish_btn(btn: QPushButton) -> None:
        st = btn.style()
        if st is not None:
            st.unpolish(btn)
            st.polish(btn)

    def _build_tools(self) -> None:
        self._flow = FlowLayout(self.tool_row, 0, 4)
        self._flow.setContentsMargins(0, 4, 0, 0)
        self.line_combo = QComboBox(self.tool_row)
        self.line_combo.setObjectName("dbPlayerLine")
        self.line_combo.setToolTip("切换线路")
        self.line_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.line_combo.setMinimumContentsLength(6)
        self.line_combo.setMaximumWidth(112)
        self.quality_combo = QComboBox(self.tool_row)
        self.quality_combo.setObjectName("dbPlayerQuality")
        self.quality_combo.setToolTip("切换画质")
        self.quality_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.quality_combo.setMinimumContentsLength(4)
        self.quality_combo.setMaximumWidth(80)
        for combo, slot in ((self.line_combo, self._on_line), (self.quality_combo, self._on_quality)):
            combo.setFixedHeight(28)
            combo.setFocusPolicy(Qt.NoFocus)
            combo.hide()
            combo.activated.connect(slot)
            self._flow.addWidget(combo)
        b = self._button
        self.login_btn = b("登录账号", "dbPlayerLogin", self.login_requested.emit, "登录账号")
        self.login_btn.hide()
        self.ab_btn = b(
            "AB",
            "dbPlayerAb",
            self._on_ab,
            "设 A、B 或清除 (Ctrl+L)",
            checkable=True,
            accessible="AB 循环",
        )
        self.ab_btn.setFont(mono_font(8.8, bold=True))
        self.step_back_btn = b(
            "",
            "dbPlayerStepBack",
            lambda: self._step(-1),
            "上一帧 (,)",
            icon_name="step_back",
            icon_only=True,
            accessible="上一帧",
        )
        self.step_btn = b(
            "",
            "dbPlayerStep",
            lambda: self._step(1),
            "下一帧 (.)",
            icon_name="step_forward",
            icon_only=True,
            accessible="下一帧",
        )
        self.rotate_btn = b(
            "",
            "dbPlayerRotate",
            lambda: self.transform.rotate(),
            "顺时针旋转 90°",
            icon_name="rotate_cw",
            accessible="旋转画面",
        )
        self.rotate_btn.setProperty("iconOnly", True)
        self.rotate_btn.setFixedSize(28, 28)
        self.mirror_btn = b(
            "",
            "dbPlayerMirror",
            lambda: self.transform.toggle_mirror(),
            "左右镜像",
            checkable=True,
            icon_name="flip_h",
            icon_only=True,
            accessible="左右镜像",
        )
        self.sleep_btn = b(
            "定时关闭",
            "dbPlayerSleep",
            self._open_sleep_menu,
            "定时关闭",
            icon_name="timer",
            accessible="定时关闭",
        )
        self.remember_btn = b(
            "",
            "dbPlayerRemember",
            self._on_remember,
            "记住位置（仅存编号时间）",
            checkable=True,
            icon_name="history",
            icon_only=True,
            accessible="记住观看位置",
        )
        self.remember_btn.setAccessibleDescription(
            "观看位置和书签只在本机保存编号和时间，关闭即删除。默认关闭。",
        )
        self.remember_btn.setChecked(self.remember)
        self.ontop_btn = b(
            "",
            "dbPlayerOnTop",
            lambda: self.set_on_top(self.ontop_btn.isChecked()),
            "窗口置顶",
            checkable=True,
            icon_name="pin",
            icon_only=True,
            accessible="窗口置顶",
        )
        self.help_btn = b(
            "",
            "dbPlayerHelp",
            lambda: self.help_card.toggle(),
            "快捷键一览 (F1)",
            icon_name="keyboard",
            icon_only=True,
            accessible="快捷键一览",
        )
        self.panel_btn = b(
            "",
            "dbPlayerPanel",
            self._toggle_panel,
            "切换面板 (Ctrl+E)",
            checkable=True,
            icon_name="sidebar",
            icon_only=True,
            accessible="切换面板",
        )
        self.sleep_menu = QMenu(self)
        self.sleep_menu.aboutToHide.connect(self._on_popup_menu_closed)
        for label, value in (("关闭定时", 0), ("15 分钟", 15), ("30 分钟", 30), ("60 分钟", 60), ("90 分钟", 90),
                             ("播完本片", "end")):
            self.sleep_menu.addAction(label).triggered.connect(lambda _c=False, v=value: self.sleep.set(v))

    def _build_panel(self) -> None:
        self.panel = QScrollArea(self.splitter)
        self.panel.setObjectName("dbPlayerPanelArea")
        self.panel.setWidgetResizable(True)
        self.panel.setFrameShape(QFrame.NoFrame)
        self.panel.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.panel.setMinimumWidth(240)
        inner = QWidget(self.panel)
        lay = QVBoxLayout(inner)
        lay.setContentsMargins(6, 8, 8, 8)
        lay.setSpacing(4)
        self.queue_sec = _PanelSection("播放队列", "dbPlayerSecQueue", inner, expanded=True)
        self.bookmark_sec = _PanelSection("书签", "dbPlayerSecBookmarks", inner)
        self.preview_sec = _PanelSection("预览图", "dbPlayerSecPreviews", inner)
        self.review_sec = _PanelSection("评论", "dbPlayerSecReviews", inner)
        self.magnet_sec = _PanelSection("磁力", "dbPlayerSecMagnets", inner)
        for sec in (self.queue_sec, self.bookmark_sec, self.preview_sec, self.review_sec, self.magnet_sec):
            lay.addWidget(sec)
        lay.addStretch(1)
        self.add_bookmark_btn = QPushButton("在当前位置加书签", self.bookmark_sec.content)
        self.add_bookmark_btn.setObjectName("dbPlayerAddBookmark")
        self.add_bookmark_btn.setProperty("tier", "subtle")
        self.add_bookmark_btn.setFixedHeight(28)
        self.add_bookmark_btn.setIconSize(QSize(13, 13))
        self.add_bookmark_btn.setIcon(studio_theme.icon("bookmark", "muted", 13))
        self.add_bookmark_btn.setCursor(Qt.PointingHandCursor)
        self.add_bookmark_btn.setFocusPolicy(Qt.NoFocus)
        self.add_bookmark_btn.setToolTip("添加书签 (Ctrl+B)")
        self.add_bookmark_btn.clicked.connect(self.add_bookmark)
        self.bookmark_sec.body.addWidget(self.add_bookmark_btn)
        self._rows: dict[_PanelSection, QVBoxLayout] = {}
        for sec in (self.queue_sec, self.bookmark_sec, self.preview_sec, self.review_sec, self.magnet_sec):
            rows = QWidget(sec.content)
            rl = QVBoxLayout(rows)
            rl.setContentsMargins(0, 0, 0, 0)
            rl.setSpacing(2 if sec in (self.queue_sec, self.bookmark_sec) else 6)
            sec.body.addWidget(rows)
            self._rows[sec] = rl
        self.panel.setWidget(inner)
        self.panel.installEventFilter(self)
        self.splitter.addWidget(self.panel)

    def _configure_player(self) -> None:
        pl = self.player
        if hasattr(pl, "set_hidden_actions"):
            pl.set_hidden_actions(set(_HIDDEN_ACTIONS))
        if not hasattr(pl, "toggle_mute") and hasattr(pl, "mute_btn"):
            pl.toggle_mute = pl.mute_btn.toggle
        pl.screenshot_name_for = lambda: (movie_number(self._item) if self._item is not None else "")
        pl.screenshot_confirm = self._confirm_screenshot
        pl._privacy_screenshot_handler = self.capture_privacy_screenshot
        pl.fs_drawer_btn.setText("面板")
        pl.fs_drawer_btn.setToolTip("切换面板")
        pl.fs_drawer_btn.hide()
        if hasattr(pl, "mute_btn"):
            pl.mute_btn.setToolTip("静音 / 取消静音 (M)")
        if hasattr(pl, "rate_btn"):
            pl.rate_btn.setToolTip("倍速 (X/C/Z)")
        fs_tmr = getattr(pl, "_fs_hide_timer", None)
        if fs_tmr is not None:
            fs_tmr.setInterval(_CONTROLS_IDLE_MS)
            hide_slot = getattr(pl, "_hide_fullscreen_chrome", None)
            if callable(hide_slot):
                try:
                    fs_tmr.timeout.disconnect(hide_slot)
                except (RuntimeError, TypeError):
                    pass
            try:
                fs_tmr.timeout.connect(self._on_controls_idle_timeout)
            except (RuntimeError, TypeError):
                pass
        for child_name in (
            "play_btn",
            "next_ep_btn",
            "seek_slider",
            "rate_btn",
            "mute_btn",
            "vol_slider",
            "settings_btn",
            "pip_btn",
            "fs_btn",
            "top_back_btn",
            "fs_drawer_btn",
        ):
            child = getattr(pl, child_name, None)
            if isinstance(child, QWidget):
                child.installEventFilter(self)
        pl.set_auto_next(True, announce=False)

    def _wire(self) -> None:
        pl, host = self.player, self.host
        pl.pip_requested.connect(self.toggle_pip)
        pl.next_episode_requested.connect(lambda: self._step_queue(1))
        pl.prev_episode_requested.connect(lambda: self._step_queue(-1))
        pl.episode_finished.connect(self._on_episode_finished)
        pl.status_message.connect(self._on_status)
        pl.back_to_discover_requested.connect(self.close)
        pl.progress_snapshot.connect(self._on_progress)
        if hasattr(pl, "prewarm_next_requested"):
            pl.prewarm_next_requested.connect(self._on_player_prewarm_next_requested)
        pl.fullscreen_drawer_requested.connect(self._toggle_panel)
        pl.playback_generation_changed.connect(self._on_playback_generation_changed)
        host.fullscreen_toggled.connect(self._on_fullscreen)
        host.playback_error_classified.connect(self._on_playback_error)
        self.ab.changed.connect(self._sync_ab)
        self.bookmarks.changed.connect(lambda _k: self._refresh_bookmarks())
        self.transform.transform_changed.connect(self._on_transform)
        self.sleep.changed.connect(lambda _m: self._sync_sleep())
        self.sleep.tick.connect(lambda _s: self._sync_sleep())

    def _setup_shortcuts(self) -> None:
        def _guard_sc(cb):
            def _wrapped() -> None:
                if self._shut or self._closing or self._shortcut_input_focused():
                    return
                cb()

            return _wrapped

        self._shortcuts: list[QShortcut] = []
        for seq, fn in (
            (",", lambda: self._step(-1)),
            (".", lambda: self._step(1)),
            ("Ctrl+L", self._on_ab),
            ("Ctrl+B", self.add_bookmark),
            ("Ctrl+E", self._toggle_panel),
            ("F1", lambda: self.help_card.toggle()),
        ):
            sc = QShortcut(QKeySequence(seq), self)
            sc.setContext(Qt.WidgetWithChildrenShortcut)
            sc.activated.connect(_guard_sc(fn))
            self._shortcuts.append(sc)

    def _refresh_tool_icons(self) -> None:
        if self._shut:
            return
        for container in (self.tool_row, self._top_strip):
            for btn in container.findChildren(QPushButton):
                icon_name = btn.property("_tool_icon")
                if not icon_name:
                    continue
                active = bool(btn.isChecked() or btn.property("active"))
                btn.setIcon(studio_theme.icon(str(icon_name), "accent" if active else "muted", 14))
        self.add_bookmark_btn.setIcon(studio_theme.icon("bookmark", "muted", 13))
        for btn in self.panel.findChildren(QPushButton, "dbPlayerQueueRemove"):
            btn.setIcon(studio_theme.icon("x", "muted", 13))
        for btn in self.panel.findChildren(QPushButton, "dbPlayerBookmarkRemove"):
            btn.setIcon(studio_theme.icon("x", "muted", 13))
        for btn in self.panel.findChildren(QPushButton, "dbPlayerQueueItem"):
            if not btn.isEnabled():
                btn.setIcon(studio_theme.icon("play", "accent", 12))

    def apply_theme(self) -> None:
        """Public 4-theme refresh entry point matching Studio theme contract."""
        self._apply_theme()

    def _apply_theme(self, *_args) -> None:
        if self._shut:
            return
        t = studio_theme.token
        bg = t("bg")
        surface = t("surface")
        card = t("card")
        card2 = t("card2")
        hover = t("hover")
        pressed = t("pressed")
        divider = t("divider")
        border = t("border")
        border_strong = t("border_strong")
        qss_border = t("qss_border")
        qss_border_strong = t("qss_border_strong")
        accent_bg = t("accent_bg")
        menu_bg = t("menu")

        text_bg = ensure_wcag_fg(t("text"), bg, min_ratio=4.5)
        muted_bg = ensure_wcag_fg(t("muted"), bg, min_ratio=4.5)
        text_hover = ensure_wcag_fg(t("text"), hover, min_ratio=4.5)
        text_pressed = ensure_wcag_fg(t("text"), pressed, min_ratio=4.5)
        accent_on_accent_bg = ensure_wcag_fg(t("accent"), accent_bg, min_ratio=4.5)
        text_card = ensure_wcag_fg(t("text"), card, min_ratio=4.5)
        muted_card = ensure_wcag_fg(t("muted"), card, min_ratio=4.5)
        text_card2 = ensure_wcag_fg(t("text"), card2, min_ratio=4.5)
        text_surface = ensure_wcag_fg(t("text"), surface, min_ratio=4.5)
        muted_surface = ensure_wcag_fg(t("muted"), surface, min_ratio=4.5)
        text_menu = ensure_wcag_fg(t("text"), menu_bg, min_ratio=4.5)

        overlay_base = studio_theme.color("bg" if studio_theme.is_dark else "card")
        overlay_alpha = 228 if studio_theme.is_dark else 242
        overlay_bd_col = studio_theme.color("border_strong")
        overlay_bg_rgba = f"rgba({overlay_base.red()}, {overlay_base.green()}, {overlay_base.blue()}, {overlay_alpha})"
        overlay_bd_rgba = f"rgba({overlay_bd_col.red()}, {overlay_bd_col.green()}, {overlay_bd_col.blue()}, 140)"
        alpha_f = overlay_alpha / 255.0
        worst_overlay_hex = QColor(
            int(round(overlay_base.red() * alpha_f)),
            int(round(overlay_base.green() * alpha_f)),
            int(round(overlay_base.blue() * alpha_f)),
        ).name()
        overlay_btn_fg = ensure_wcag_fg(
            t("muted" if studio_theme.is_dark else "text"),
            worst_overlay_hex,
            min_ratio=4.5,
        )

        self.setStyleSheet(
            f"QWidget#dbPlayerWindow {{ background: {bg}; color: {text_bg}; }}"
            f"QWidget#dbPlayerTopStrip {{ background: transparent; }}"
            f"QWidget#dbPlayerTools {{ border-top: 1px solid {divider}; background: transparent; }}"
            f'QWidget#dbPlayerTools[floatingOverlay="true"] {{'
            f"  border-top: 1px solid {overlay_bd_rgba}; background: {overlay_bg_rgba};"
            f"}}"
            f'QWidget#dbPlayerTools[floatingOverlay="true"] QPushButton[chrome="tool"] {{'
            f"  color: {overlay_btn_fg};"
            f"}}"
            f"QLabel#dbPlayerCacheHint {{ color: {muted_bg}; background: transparent; padding: 0 6px; font-weight: 500; }}"
            f'QWidget#dbPlayerWindow QPushButton[chrome="tool"] {{'
            f"  background: transparent; color: {muted_bg}; border: none; border-radius: 6px;"
            f"  padding: 0 7px; font-weight: 500;"
            f"}}"
            f'QWidget#dbPlayerWindow QPushButton[chrome="tool"][iconOnly="true"] {{ padding: 0px; }}'
            f'QWidget#dbPlayerWindow QPushButton[chrome="tool"]:hover {{'
            f"  background: {hover}; color: {text_hover};"
            f"}}"
            f'QWidget#dbPlayerWindow QPushButton[chrome="tool"]:pressed {{'
            f"  background: {pressed}; color: {text_pressed};"
            f"}}"
            f'QWidget#dbPlayerWindow QPushButton[chrome="tool"]:checked,'
            f'QWidget#dbPlayerWindow QPushButton[chrome="tool"][active="true"] {{'
            f"  background: {accent_bg}; color: {accent_on_accent_bg}; font-weight: 600;"
            f"}}"
            f'QWidget#dbPlayerWindow QPushButton[tier="subtle"] {{'
            f"  background: {card2}; color: {text_card2}; border: 1px solid {qss_border};"
            f"  border-radius: 6px; padding: 0 10px; font-weight: 500;"
            f"}}"
            f'QWidget#dbPlayerWindow QPushButton[tier="subtle"]:hover {{'
            f"  background: {hover}; border-color: {qss_border_strong};"
            f"}}"
            f"QWidget#dbPlayerTools QComboBox {{"
            f"  background: {card}; color: {text_card}; border: 1px solid {qss_border};"
            f"  border-radius: 6px; padding: 1px 6px;"
            f"}}"
            f"QWidget#dbPlayerTools QComboBox::drop-down {{ width: 18px; border: none; }}"
            f"QScrollArea#dbPlayerPanelArea {{"
            f"  background: {surface}; border: none; border-left: 1px solid {divider};"
            f"}}"
            f"QScrollArea#dbPlayerPanelArea > QWidget > QWidget {{ background: {surface}; border: none; }}"
            f'QScrollArea#dbPlayerPanelArea QPushButton[panelHeader="true"] {{'
            f"  background: transparent; color: {text_surface}; border: none; border-radius: 6px;"
            f"  text-align: left; padding: 0 6px; font-weight: 600;"
            f"}}"
            f'QScrollArea#dbPlayerPanelArea QPushButton[panelHeader="true"]:hover {{'
            f"  background: {hover}; color: {text_hover};"
            f"}}"
            f'QScrollArea#dbPlayerPanelArea QLabel[role="section"] {{'
            f"  color: {text_surface}; font-weight: 600; background: transparent;"
            f"}}"
            f'QScrollArea#dbPlayerPanelArea QLabel[role="muted"] {{'
            f"  color: {muted_surface}; background: transparent;"
            f"}}"
            f"QFrame#studioModalCard {{"
            f"  background: {card}; border: 1px solid {border_strong}; border-radius: 12px;"
            f"}}"
            f'QFrame#studioModalCard QLabel[role="title"] {{'
            f"  color: {text_card}; font-weight: 700; background: transparent;"
            f"}}"
            f'QFrame#studioModalCard QLabel[role="section"] {{'
            f"  color: {text_card}; font-weight: 600; background: transparent;"
            f"}}"
            f'QFrame#studioModalCard QLabel[role="muted"] {{'
            f"  color: {muted_card}; background: transparent;"
            f"}}"
            f"QFrame#studioModalCard QPushButton#dbPlayerHelpClose {{"
            f"  background: {card2}; color: {text_card2}; border: 1px solid {border};"
            f"  border-radius: 6px; padding: 3px 10px;"
            f"}}"
            f"QFrame#studioModalCard QPushButton#dbPlayerHelpClose:hover {{"
            f"  background: {hover}; border-color: {border_strong};"
            f"}}"
            f"QPushButton#dbPlayerQueueItem, QPushButton#dbPlayerBookmark {{"
            f"  background: transparent; color: {text_surface}; border: none; border-radius: 6px;"
            f"  text-align: left; padding: 0 8px; font-weight: 400;"
            f"}}"
            f"QPushButton#dbPlayerQueueItem:hover, QPushButton#dbPlayerBookmark:hover {{"
            f"  background: {hover}; color: {text_hover};"
            f"}}"
            f"QPushButton#dbPlayerQueueItem:disabled {{"
            f"  background: {accent_bg}; color: {accent_on_accent_bg}; font-weight: 600;"
            f"}}"
            f"QPushButton#dbPlayerQueueRemove, QPushButton#dbPlayerBookmarkRemove {{"
            f"  background: transparent; border: none; border-radius: 6px; padding: 0px;"
            f"}}"
            f"QPushButton#dbPlayerQueueRemove:hover, QPushButton#dbPlayerBookmarkRemove:hover {{"
            f"  background: {hover};"
            f"}}"
        )
        if hasattr(self, "sleep_menu") and self.sleep_menu is not None:
            self.sleep_menu.setStyleSheet(
                f"QMenu {{ background: {menu_bg}; color: {text_menu}; border: 1px solid {border}; border-radius: 8px; padding: 4px; }}"
                f"QMenu::item {{ padding: 6px 14px; border-radius: 5px; }}"
                f"QMenu::item:selected {{ background: {hover}; color: {text_hover}; }}"
            )
        if self.isWindow():
            try:
                apply_windows_titlebar(self)
            except (AttributeError, OSError, RuntimeError) as exc:
                log_step("player", "titlebar_theme", False, type(exc).__name__)
        for sec in (self.queue_sec, self.bookmark_sec, self.preview_sec, self.review_sec, self.magnet_sec):
            sec._sync()
        self._refresh_tool_icons()
        if self._fullscreen:
            self._position_fullscreen_tool_row()

    # ---------------------------------------------------------------- window state
    @staticmethod
    def _ui_settings() -> QSettings:
        from ...core.settings import app_dir
        from ..viewer_media import UI_STATE_FILE

        return QSettings(str(app_dir() / UI_STATE_FILE), QSettings.IniFormat)

    def _available_screen_rects(self) -> tuple[list[QRect], QRect | None]:
        parent = self._parent_ref()
        fallback_screen = None
        if parent is not None:
            try:
                pwin = parent.window() if isinstance(parent, QWidget) else parent
                fallback_screen = pwin.screen() if pwin is not None else parent.screen()
            except RuntimeError:
                fallback_screen = None
        if fallback_screen is None:
            fallback_screen = QApplication.primaryScreen()
        fallback_rect = fallback_screen.availableGeometry() if fallback_screen is not None else None
        rects: list[QRect] = []
        for scr in QGuiApplication.screens():
            try:
                ag = scr.availableGeometry()
                if ag.isValid() and ag not in rects:
                    rects.append(ag)
            except RuntimeError:
                continue
        if fallback_rect is not None and fallback_rect.isValid() and fallback_rect not in rects:
            rects.insert(0, fallback_rect)
        return rects, fallback_rect

    def clamp_to_available_screen(self, candidate: QRect | None = None) -> QRect | None:
        """Clamp *candidate* (or current geometry) onto an available screen without overflow."""
        return self._clamp_to_available_screen(candidate)

    def _clamp_to_available_screen(self, candidate: QRect | None = None) -> QRect | None:
        """Clamp *candidate* (or current window geometry) onto active screen availableGeometry()."""
        if self.is_docked_in_portal or self._fullscreen or self.isMaximized():
            return None
        rects, fallback_rect = self._available_screen_rects()
        if not rects:
            return None
        src = candidate if (candidate is not None and candidate.isValid()) else self.geometry()
        clamped = clamp_window_rect_to_screens(
            src,
            rects,
            fallback_rect=fallback_rect,
            min_size=MIN_SIZE,
        )
        eff_min = QSize(
            min(MIN_SIZE.width(), clamped.width()),
            min(MIN_SIZE.height(), clamped.height()),
        )
        if self.minimumSize() != eff_min and (clamped.width() < MIN_SIZE.width() or clamped.height() < MIN_SIZE.height()):
            self.setMinimumSize(eff_min)
        elif clamped.width() >= MIN_SIZE.width() and clamped.height() >= MIN_SIZE.height() and self.minimumSize() != MIN_SIZE:
            self.setMinimumSize(MIN_SIZE)
        if self.geometry() != clamped:
            self.setGeometry(clamped)
        return clamped

    def _hook_screen_changes(self) -> None:
        if self._shut:
            return
        if not self._screen_signals_bound:
            app = QGuiApplication.instance()
            if app is not None:
                for sig_name in ("screenRemoved", "primaryScreenChanged"):
                    sig = getattr(app, sig_name, None)
                    if sig is not None:
                        try:
                            sig.connect(self._on_window_screen_changed)
                        except (AttributeError, RuntimeError, TypeError):
                            pass
                self._screen_signals_bound = True
        if not self.isWindow():
            return
        handle = self.windowHandle()
        if handle is None or handle is self._screen_hooked_handle:
            return
        self._screen_hooked_handle = handle
        try:
            handle.screenChanged.connect(self._on_window_screen_changed)
        except (AttributeError, RuntimeError, TypeError):
            pass

    def _on_window_screen_changed(self, _screen=None) -> None:
        if self._shut or self._closing or self.is_docked_in_portal or self._fullscreen:
            return
        self._clamp_to_available_screen()
        self._refresh_tool_icons()

    def _load_window_state(self) -> None:
        try:
            st = self._ui_settings()
            restored = False
            geo = st.value(_GEOMETRY_KEY)
            if isinstance(geo, (QByteArray, bytes, bytearray)) and len(geo) > 0:
                ba = geo if isinstance(geo, QByteArray) else QByteArray(bytes(geo))
                if self.restoreGeometry(ba):
                    restored = True
                    self._placed = True
                    self._clamp_to_available_screen()
            if not restored:
                fallback_rect = _parse_geometry_rect(st.value(_GEOMETRY_RECT_KEY))
                if fallback_rect is not None:
                    self._placed = True
                    self._clamp_to_available_screen(fallback_rect)
            if str(st.value(_ONTOP_KEY, "")).lower() in ("1", "true"):
                self._undocked_on_top = True
                self.ontop_btn.setChecked(True)
                self.setWindowFlag(Qt.WindowStaysOnTopHint, True)
        except Exception as exc:  # noqa: BLE001 - remembering the size must never break the window
            log_step("player", "window_state_load", False, type(exc).__name__)

    def _save_window_state(self) -> None:
        if not self._placed:
            return
        try:
            st = self._ui_settings()
            if not self._fullscreen and self.isWindow() and not self.isMinimized():
                if self.isMaximized():
                    normal_rect = self.normalGeometry()
                    if normal_rect.isValid():
                        rects, fb = self._available_screen_rects()
                        safe_rect = clamp_window_rect_to_screens(
                            normal_rect, rects, fallback_rect=fb, min_size=MIN_SIZE
                        )
                        st.setValue(_GEOMETRY_RECT_KEY, _format_geometry_rect(safe_rect))
                else:
                    clamped = self._clamp_to_available_screen() or self.geometry()
                    if clamped.isValid():
                        st.setValue(_GEOMETRY_RECT_KEY, _format_geometry_rect(clamped))
                st.setValue(_GEOMETRY_KEY, self.saveGeometry())
            elif self._fullscreen and self._pre_fullscreen_geometry is not None and self._pre_fullscreen_geometry.isValid():
                rects, fb = self._available_screen_rects()
                safe_rect = clamp_window_rect_to_screens(
                    self._pre_fullscreen_geometry, rects, fallback_rect=fb, min_size=MIN_SIZE
                )
                st.setValue(_GEOMETRY_RECT_KEY, _format_geometry_rect(safe_rect))
            elif self.is_docked_in_portal and self._undocked_geometry is not None and self._undocked_geometry.isValid():
                rects, fb = self._available_screen_rects()
                safe_rect = clamp_window_rect_to_screens(
                    self._undocked_geometry, rects, fallback_rect=fb, min_size=MIN_SIZE
                )
                st.setValue(_GEOMETRY_RECT_KEY, _format_geometry_rect(safe_rect))
            on_top_flag = self._undocked_on_top if self.is_docked_in_portal else self.on_top
            st.setValue(_ONTOP_KEY, "1" if on_top_flag else "0")
            st.sync()
        except Exception as exc:  # noqa: BLE001
            log_step("player", "window_state_save", False, type(exc).__name__)

    def _place(self) -> None:
        """Centre on the parent window the first time, clamped to its screen."""
        if self._placed:
            return
        self._placed = True
        parent = self._parent_ref()
        rects, fallback_rect = self._available_screen_rects()
        if not rects or fallback_rect is None:
            return
        avail = fallback_rect
        eff_min = QSize(min(MIN_SIZE.width(), avail.width()), min(MIN_SIZE.height(), avail.height()))
        size = self.size().boundedTo(avail.size()).expandedTo(eff_min)
        center = parent.frameGeometry().center() if parent is not None and parent.isVisible() else avail.center()
        rect = QRect(0, 0, size.width(), size.height())
        rect.moveCenter(center)
        self._clamp_to_available_screen(rect)

    def _present(self) -> None:
        if self.is_docked_in_portal:
            portal = self._docked_portal_ref()
            if portal is not None:
                portal.theater_stage.show()
            self.show()
            self._sync_dock_ui()
            self.player.setFocus()
            return
        if not self._placed:
            self._place()
        else:
            self._clamp_to_available_screen()
        if self.isMinimized():
            self.showNormal()
        else:
            self.show()
        self._hook_screen_changes()
        self.raise_()
        self.activateWindow()
        self._sync_dock_ui()
        self.player.setFocus()

    @property
    def on_top(self) -> bool:
        return bool(self.windowFlags() & Qt.WindowStaysOnTopHint)

    def set_on_top(self, on: bool) -> None:
        self._undocked_on_top = bool(on)
        self.ontop_btn.setChecked(bool(on))
        if self.is_docked_in_portal:
            self._save_window_state()
            return
        visible = self.isVisible()
        self.setWindowFlag(Qt.WindowStaysOnTopHint, bool(on))    # hides the window
        if visible:
            self.show()
        self._save_window_state()

    # ---------------------------------------------------------------- portal split theater dock
    @property
    def is_docked_in_portal(self) -> bool:
        portal = self._docked_portal_ref()
        if portal is None:
            return False
        try:
            stage = getattr(portal, "theater_stage", None)
            return stage is not None and self.parentWidget() is stage and not self.isWindow()
        except RuntimeError:
            self._docked_portal_ref = lambda: None
            return False

    @staticmethod
    def _is_live_portal(obj: object) -> bool:
        if obj is None or not hasattr(obj, "dock_player_window") or not hasattr(obj, "theater_stage"):
            return False
        if getattr(obj, "_closing", False):
            return False
        try:
            return bool(obj.isVisible())
        except RuntimeError:
            return False

    def _find_visible_portal(self):
        docked = self._docked_portal_ref()
        if self._is_live_portal(docked):
            return docked
        parent = self._parent_ref()
        if parent is not None:
            try:
                if self._is_live_portal(parent):
                    return parent
                win = parent.window() if isinstance(parent, QWidget) else None
                if win is not None:
                    attr = getattr(win, "_db_portal", None)
                    if self._is_live_portal(attr):
                        return attr
                    for candidate in win.findChildren(QWidget, "dbPortal"):
                        if self._is_live_portal(candidate):
                            return candidate
            except RuntimeError:
                pass
        for tlw in QApplication.topLevelWidgets():
            try:
                if self._is_live_portal(tlw):
                    return tlw
                attr = getattr(tlw, "_db_portal", None)
                if self._is_live_portal(attr):
                    return attr
                for candidate in tlw.findChildren(QWidget, "dbPortal"):
                    if self._is_live_portal(candidate):
                        return candidate
            except RuntimeError:
                continue
        return None

    def _on_back_clicked(self) -> None:
        if self.isVisible():
            self.close()
        else:
            self.stop_and_close()
            self.closed.emit()

    def _sync_dock_ui(self) -> None:
        if self._shut:
            return
        docked = self.is_docked_in_portal
        portal = self._docked_portal_ref() if docked else self._find_visible_portal()
        can_dock = docked or portal is not None
        self.back_btn.setVisible(not self._fullscreen)
        self.cache_btn.setVisible(not self._fullscreen)
        self.dock_btn.setText("弹出窗口" if docked else "嵌入门户")
        self.dock_btn.setToolTip("切换内嵌或独立窗")
        self.dock_btn.setVisible(can_dock)
        self.dock_close_btn.setVisible(docked)
        self.ontop_btn.setVisible(not docked)
        self._top_strip.setVisible(not self._fullscreen and not self._controls_auto_hidden)

    def dock_into_portal(self, portal: object | None = None) -> bool:
        """Reparent into ``DbPortalOverlay.theater_stage`` without stopping QMediaPlayer."""
        if self._shut:
            return False
        target = portal if portal is not None else self._find_visible_portal()
        if target is None or getattr(target, "_closing", False) or not hasattr(target, "_attach_docked_widget"):
            return False
        if self.is_docked_in_portal:
            cur_portal = self._docked_portal_ref()
            if cur_portal is target:
                target.theater_stage.show()
                self.show()
                self._sync_dock_ui()
                return True
            self.undock_to_window(restore_window=False)
        if self._pip is not None and self._pip.is_active:
            self._pip.detach()
        if self._fullscreen:
            self.player.exit_fullscreen()
        if self.isWindow():
            self._undocked_on_top = self.on_top
            if self.isVisible() or self._placed:
                self._undocked_geometry = QRect(self.geometry())
            self._save_window_state()
        self.setMinimumSize(_DOCKED_MIN_SIZE)
        self.setParent(target.theater_stage, Qt.Widget)
        self.setAttribute(Qt.WA_StyledBackground, True)
        self._docked_portal_ref = weakref.ref(target)
        target._attach_docked_widget(self)
        self.ontop_btn.hide()
        self.show()
        self._sync_dock_ui()
        self._sync_panel()
        self.player.setFocus()
        return True

    def undock_to_window(self, *, restore_window: bool = True) -> bool:
        """Pop back out into a standalone top-level window at remembered geometry."""
        if not self.is_docked_in_portal:
            return False
        if self._fullscreen:
            self.player.exit_fullscreen()
        portal = self._docked_portal_ref()
        self._docked_portal_ref = lambda: None
        try:
            focus_child = self.focusWidget()
            if focus_child is not None:
                focus_child.clearFocus()
            self.clearFocus()
        except RuntimeError:
            pass
        if portal is not None and hasattr(portal, "_detach_docked_widget"):
            portal._detach_docked_widget(self)
        flags = Qt.Window
        if self._undocked_on_top:
            flags |= Qt.WindowStaysOnTopHint
        self.setParent(None, flags)
        self.setAttribute(Qt.WA_QuitOnClose, False)
        self.setAttribute(Qt.WA_DeleteOnClose, False)
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setMinimumSize(MIN_SIZE)
        self.ontop_btn.show()
        self.ontop_btn.setChecked(self.on_top)
        apply_studio_chrome(self, animate=False)
        if restore_window:
            if self._undocked_geometry is not None and self._undocked_geometry.isValid():
                self._clamp_to_available_screen(self._undocked_geometry)
                self._placed = True
            else:
                self._placed = False
                self._place()
            self.show()
            self._hook_screen_changes()
            self.raise_()
            self.activateWindow()
            self.player.setFocus()
        else:
            self.hide()
        self._sync_dock_ui()
        self._sync_panel()
        return True

    def toggle_portal_dock(self) -> bool:
        """Toggle between embedded portal theater stage and standalone window."""
        if self.is_docked_in_portal:
            return self.undock_to_window()
        return self.dock_into_portal()

    # ---------------------------------------------------------------- playing
    def pause_if_playing(self) -> None:
        """Pause active portal playback when another media surface claims global audio focus."""
        if self._shut or self._closing:
            return
        try:
            player = self.player
        except RuntimeError:
            return
        if self._pip is not None and self._pip.is_active:
            pip_pause = getattr(self._pip, "pause_if_playing", None)
            if callable(pip_pause):
                try:
                    pip_pause()
                except RuntimeError:
                    pass
        pause_fn = getattr(player, "pause_if_playing", None)
        if callable(pause_fn):
            try:
                pause_fn()
            except RuntimeError:
                pass
            return
        try:
            if player.is_playing():
                player.toggle_play()
                return
            mp = getattr(player, "_mp", None)
            if mp is not None and not hasattr(mp, "playbackState") and hasattr(mp, "pause"):
                if not getattr(mp, "paused", False):
                    mp.pause()
        except RuntimeError:
            return

    def _media_focus_pause_cb(self) -> Callable[[], None]:
        return self.pause_if_playing

    def _is_media_playing(self) -> bool:
        try:
            player = self.player
        except RuntimeError:
            return False
        try:
            if player.is_playing():
                return True
            mp = getattr(player, "_mp", None)
            if mp is not None and not hasattr(mp, "playbackState"):
                return not bool(getattr(mp, "paused", False))
        except RuntimeError:
            return False
        return False

    def _media_toggle_play(self) -> None:
        if self._shut or self._closing:
            return
        try:
            player = self.player
        except RuntimeError:
            return
        mp = getattr(player, "_mp", None)
        if (
            mp is not None
            and not hasattr(mp, "playbackState")
            and "toggle_play" not in getattr(player, "__dict__", {})
        ):
            if not getattr(mp, "paused", False) and hasattr(mp, "pause"):
                mp.pause()
                return
        toggle_fn = getattr(player, "toggle_play", None)
        if callable(toggle_fn):
            toggle_fn()

    def _media_play(self) -> None:
        if self._shut or self._closing or self._item is None:
            return
        if not self._is_media_playing():
            self._media_toggle_play()

    def _media_toggle_mute(self) -> None:
        if self._shut or self._closing:
            return
        try:
            player = self.player
        except RuntimeError:
            return
        toggle_mute_fn = getattr(player, "toggle_mute", None)
        if callable(toggle_mute_fn):
            toggle_mute_fn()
            return
        mute_btn = getattr(player, "mute_btn", None)
        if mute_btn is not None:
            mute_btn.toggle()

    def _portal_media_actions(self) -> dict[str, Callable[[], object]]:
        return {
            "toggle_play": self._media_toggle_play,
            "play": self._media_play,
            "pause": self.pause_if_playing,
            "next": lambda: self._step_queue(1),
            "previous": lambda: self._step_queue(-1),
            "toggle_mute": self._media_toggle_mute,
            "stop": self.stop_and_close,
        }

    def _register_portal_media_actions(self) -> None:
        register_fn = getattr(media_focus_mod, "register_media_actions", None)
        if callable(register_fn):
            register_fn("portal", self._portal_media_actions())

    def _claim_portal_media_focus(self) -> None:
        claim_media_focus("portal", self._media_focus_pause_cb())
        self._register_portal_media_actions()

    def current_position_ms(self) -> int:
        """Return active playback timestamp in ms, preserving last valid position during error/failover."""
        player_pos = 0
        try:
            player_pos = max(0, int(self.player.current_position_ms() or 0))
        except (AttributeError, RuntimeError, TypeError, ValueError):
            player_pos = 0
        if player_pos > 0:
            return player_pos
        mp = getattr(self.player, "_mp", None)
        mp_pos = 0
        if mp is not None:
            try:
                mp_pos = max(0, int(mp.position() or 0))
            except (AttributeError, RuntimeError, TypeError, ValueError):
                mp_pos = 0
        if mp_pos > 0:
            return mp_pos
        last_valid = 0
        last_valid_fn = getattr(self.player, "last_valid_position_ms", None)
        if callable(last_valid_fn):
            try:
                last_valid = max(0, int(last_valid_fn() or 0))
            except (AttributeError, RuntimeError, TypeError, ValueError):
                last_valid = 0
        return max(0, int(self._last_pos_ms or 0), last_valid)

    def _current_resume_pos_ms(self) -> int:
        return self.current_position_ms()

    def play(
        self,
        item: CinemaItem,
        candidates: Sequence[JavdbStreamCandidate],
        *,
        index: int = 0,
        is_preview: bool = False,
        headers_for: Callable[[str], dict],
        resume_ms: int | None = None,
    ) -> bool:
        """Show the window and play ``candidates[index]``; the current title is replaced, the queue stays."""
        cands = tuple(candidates)
        if self._shut or item is None or not cands:
            return False
        claim_portal_playback(self)
        self._claim_portal_media_focus()
        prev_item = self._item
        prev_was_preview = self._is_preview
        prev_pos = self.current_position_ms() if (prev_item is not None and not prev_was_preview) else 0
        cross_source_same = (
            not bool(is_preview)
            and not prev_was_preview
            and _is_same_title_cross_source(prev_item, item)
        )
        self._save_progress()
        if _key(item) != _key(self._item):
            self.ab.clear()
            self._prewarmed_next_pair = None
            self.set_context(item)
        self._item = item
        self._candidates = cands
        self._cand_index = max(0, min(int(index), len(cands) - 1))
        self._tried_cand_indices = {self._cand_index}
        self._is_preview = bool(is_preview)
        self._headers_for = headers_for
        self._adopt_into_queue(item)
        num = movie_number(item)
        self.setWindowTitle(num if _SAFE_WIN_TITLE_RE.match(num) else "播放窗口")
        self.login_btn.hide()
        self._fill_combos()
        self._refresh_bookmarks()
        self._present()
        if resume_ms is not None:
            effective_resume = max(0, int(resume_ms))
        else:
            effective_resume = 0
            if not self._is_preview:
                if cross_source_same and prev_pos > 0:
                    effective_resume = prev_pos
                else:
                    effective_resume = max(0, int(self.resume.get(_key(item)) or 0))
        self._last_pos_ms = effective_resume
        is_switch = bool(effective_resume > 0 and not self._is_preview and (cross_source_same or prev_item is not None))
        started = self._start(effective_resume, is_stream_switch=is_switch)
        return started

    def switch_source(
        self,
        item: CinemaItem,
        candidates: Sequence[JavdbStreamCandidate],
        *,
        index: int = 0,
        headers_for: Callable[[str], dict],
        resume_ms: int | None = None,
    ) -> bool:
        """Switch to an alternate source while preserving the current playback timestamp."""
        target_ms = self.current_position_ms() if resume_ms is None else max(0, int(resume_ms))
        return self.play(
            item,
            candidates,
            index=index,
            is_preview=False,
            headers_for=headers_for,
            resume_ms=target_ms,
        )

    def _start(self, resume_ms: int, *, is_stream_switch: bool = False) -> bool:
        cand = self._candidates[self._cand_index]
        target_ms = max(0, int(resume_ms or 0))
        self._pending_switch_seek_ms = target_ms if (is_stream_switch and target_ms > 0 and not self._is_preview) else 0
        self._pending_switch_seek_attempts = 0
        safe = replace(self._item, title=movie_number(self._item) or "播放", poster_url="", summary="", routes=())
        ok = self.host.play_candidate(
            safe,
            cand,
            headers=self._headers_for(cand.url),
            is_preview=self._is_preview,
            resume_ms=target_ms,
        )
        self._hook_media_player()
        self.transform.sync()
        if ok and self._pending_switch_seek_ms > 0:
            self._arm_pending_switch_seek()
        if not self._shut and not self._closing:
            self._register_portal_media_actions()
        log_step("player", "start", bool(ok), f"lines={len(self._candidates)} resume={target_ms > 0}")
        return bool(ok)

    def _arm_pending_switch_seek(self) -> None:
        target = int(self._pending_switch_seek_ms or 0)
        if target <= 0 or self._shut or self._closing:
            return
        mp = getattr(self.player, "_mp", None)
        cur_mp_pos = 0
        if mp is not None:
            try:
                cur_mp_pos = max(0, int(mp.position() or 0))
            except (AttributeError, RuntimeError, TypeError, ValueError):
                cur_mp_pos = 0
        if cur_mp_pos >= max(1, target - 3000):
            self._pending_switch_seek_ms = 0
            self._pending_switch_seek_attempts = 0
            self._last_pos_ms = cur_mp_pos
            return
        if hasattr(self.player, "_pending_seek_ms") and int(getattr(self.player, "_pending_seek_ms", 0) or 0) <= 0:
            self.player._pending_seek_ms = target
        if hasattr(self.player, "_auto_failover_seeking"):
            self.player._auto_failover_seeking = True
        if hasattr(self.player, "_last_valid_pos_ms"):
            self.player._last_valid_pos_ms = max(
                int(getattr(self.player, "_last_valid_pos_ms", 0) or 0),
                target,
            )
        arm_fn = getattr(self.player, "_maybe_arm_pending_resume", None)
        if callable(arm_fn):
            try:
                arm_fn(immediate_on_loaded=False)
            except (AttributeError, RuntimeError, TypeError):
                pass

    def _apply_pending_switch_seek(self) -> None:
        target = int(self._pending_switch_seek_ms or 0)
        if target <= 0 or self._shut or self._closing:
            return
        mp = getattr(self.player, "_mp", None)
        if mp is None:
            return
        dur = max(0, int(getattr(self.player, "_dur_ms", 0) or 0))
        if dur <= 0 and hasattr(mp, "duration"):
            try:
                dur = max(0, int(mp.duration() or 0))
            except (AttributeError, RuntimeError, TypeError, ValueError):
                dur = 0
        if dur > 0 and target >= dur:
            if dur <= 1000:
                self._pending_switch_seek_ms = 0
                return
            target = max(0, dur - 1000)
            self._pending_switch_seek_ms = target
        arm_fn = getattr(self.player, "_maybe_arm_pending_resume", None)
        if callable(arm_fn):
            try:
                arm_fn(immediate_on_loaded=True)
            except (AttributeError, RuntimeError, TypeError):
                pass
        cur_pos = 0
        try:
            cur_pos = max(0, int(mp.position() or 0))
        except (AttributeError, RuntimeError, TypeError, ValueError):
            cur_pos = 0
        if cur_pos >= max(1, target - 3000):
            self._pending_switch_seek_ms = 0
            self._pending_switch_seek_attempts = 0
            self._last_pos_ms = cur_pos
            return
        if self._pending_switch_seek_attempts >= 3:
            self._pending_switch_seek_ms = 0
            return
        self._pending_switch_seek_attempts += 1
        try:
            mp.setPosition(target)
        except (AttributeError, RuntimeError, TypeError) as exc:
            log_step("player", "switch_seek", False, type(exc).__name__)
            return
        try:
            landed = max(0, int(mp.position() or 0))
        except (AttributeError, RuntimeError, TypeError, ValueError):
            landed = 0
        if landed >= max(1, target - 3000):
            self._pending_switch_seek_ms = 0
            self._pending_switch_seek_attempts = 0
            self._last_pos_ms = landed
            if hasattr(self.player, "_last_valid_pos_ms"):
                self.player._last_valid_pos_ms = landed
            if hasattr(self.player, "_pending_seek_ms"):
                self.player._pending_seek_ms = 0
            if hasattr(self.player, "_auto_failover_seeking"):
                self.player._auto_failover_seeking = False

    def _fill_combos(self) -> None:
        self.line_combo.clear()
        for i, cand in enumerate(self._candidates):
            self.line_combo.addItem(cand.label or f"线路 {i + 1}", i)
        self.line_combo.setCurrentIndex(self._cand_index)
        self.line_combo.setVisible(len(self._candidates) > 1)
        self.quality_combo.clear()
        for q in dict.fromkeys(c.quality for c in self._candidates if c.quality):
            self.quality_combo.addItem(q, q)
        current = self._candidates[self._cand_index].quality if self._candidates else ""
        self.quality_combo.setCurrentIndex(self.quality_combo.findData(current))
        self.quality_combo.setVisible(self.quality_combo.count() > 1)
        self._sync_tool_row_geometry()

    def _on_line(self, row: int) -> None:
        self._switch(int(row))

    def _on_quality(self, row: int) -> None:
        want = self.quality_combo.itemData(row)
        for i, cand in enumerate(self._candidates):
            if cand.quality == want:
                self._switch(i)
                return

    def _switch(self, index: int) -> None:
        if not 0 <= index < len(self._candidates) or index == self._cand_index:
            return
        pos = self.current_position_ms()
        self._last_pos_ms = pos
        self._cand_index = index
        self._tried_cand_indices = {index}
        active_fn = getattr(media_focus_mod, "active_media_owner", None)
        if callable(active_fn) and active_fn() not in ("portal", "pip"):
            self._claim_portal_media_focus()
        self._fill_combos()
        self._start(pos, is_stream_switch=(pos > 0))

    def _set_position(self, ms: int) -> None:
        target = max(0, int(ms))
        self._pending_switch_seek_ms = 0
        self._pending_switch_seek_attempts = 0
        self._last_pos_ms = target
        mp = self.player._mp
        if mp is not None:
            mp.setPosition(target)

    def _on_playback_generation_changed(self, _gen: int = 0) -> None:
        if self._shut:
            return
        self._hook_media_player()
        QTimer.singleShot(0, self, self._hook_media_player)

    def _unhook_media_player(self) -> None:
        old_mp = self._hooked_mp
        self._hooked_mp = None
        if old_mp is None:
            return
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            for sig_name, slot in (
                ("positionChanged", self._on_position),
                ("mediaStatusChanged", self._on_media_status),
                ("playbackStateChanged", self._on_playback_state_changed),
            ):
                sig = getattr(old_mp, sig_name, None)
                if sig is not None:
                    try:
                        sig.disconnect(slot)
                    except (RuntimeError, TypeError):
                        pass

    def _hook_media_player(self) -> None:
        if self._shut:
            return
        if not self._closing and self._item is not None:
            active_fn = getattr(media_focus_mod, "active_media_owner", None)
            if callable(active_fn) and active_fn() in ("portal", "pip"):
                self._register_portal_media_actions()
        vw = getattr(self.player, "_video_widget", None)
        if vw is not None and vw is not self._filtered_video_widget:
            try:
                vw.setMouseTracking(True)
                vw.setAttribute(Qt.WA_Hover, True)
                vw.installEventFilter(self)
                self._filtered_video_widget = vw
            except RuntimeError:
                pass
        vp = getattr(self.player, "_portal_viewport", None) or getattr(self.player, "_video_viewport", None)
        if vp is not None and vp is not self._filtered_viewport:
            try:
                vp.setMouseTracking(True)
                vp.setAttribute(Qt.WA_Hover, True)
                vp.installEventFilter(self)
                self._filtered_viewport = vp
            except RuntimeError:
                pass
        mp = self.player._mp
        if mp is self._hooked_mp:
            return
        self._unhook_media_player()
        if mp is None:
            return
        self._hooked_mp = mp
        mp.positionChanged.connect(self._on_position)
        mp.mediaStatusChanged.connect(self._on_media_status)
        if hasattr(mp, "playbackStateChanged"):
            mp.playbackStateChanged.connect(self._on_playback_state_changed)
        self._on_playback_state_changed(None)

    def _is_real_playing(self) -> bool:
        mp = getattr(self.player, "_mp", None)
        if mp is None:
            return False
        try:
            from PySide6.QtMultimedia import QMediaPlayer
        except ImportError:
            return False
        if not isinstance(mp, QMediaPlayer):
            return False
        try:
            return mp.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        except (AttributeError, RuntimeError):
            return False

    def _has_active_popup_or_menu(self) -> bool:
        if QApplication.activePopupWidget() is not None:
            return True
        if QApplication.activeModalWidget() is not None:
            return True
        if getattr(self, "sleep_menu", None) is not None and self.sleep_menu.isVisible():
            return True
        if getattr(self, "help_card", None) is not None and self.help_card.isVisible():
            return True
        for combo in (getattr(self, "line_combo", None), getattr(self, "quality_combo", None)):
            if combo is not None:
                try:
                    view = combo.view()
                    if view is not None and view.isVisible():
                        return True
                except RuntimeError:
                    continue
        for menu in self.findChildren(QMenu):
            try:
                if menu.isVisible():
                    return True
            except RuntimeError:
                continue
        return False

    def _pointer_over_controls(self) -> bool:
        if self._has_active_popup_or_menu():
            return True
        if getattr(self.player, "_dragging", False):
            return True
        try:
            gpos = QCursor.pos()
            for w in (self.tool_row, self._top_strip, self.player._ctrl_bar, self.panel):
                if w is not None and w.isVisible() and w.rect().contains(w.mapFromGlobal(gpos)):
                    return True
        except RuntimeError:
            return False
        return False

    def _stop_all_idle_timers(self) -> None:
        self._controls_idle_timer.stop()
        fs_tmr = getattr(self.player, "_fs_hide_timer", None)
        if fs_tmr is not None:
            try:
                fs_tmr.stop()
            except RuntimeError:
                pass

    def _show_controls_chrome(self, *, restart_timer: bool = True) -> None:
        if self._shut or self._closing or self._showing_controls_chrome or self._hiding_controls_chrome:
            return
        self._showing_controls_chrome = True
        try:
            self._stop_all_idle_timers()
            self._controls_auto_hidden = False
            if not self._fullscreen:
                if self.tool_row.isHidden():
                    self.tool_row.show()
                self._sync_dock_ui()
                return
            reveal_fn = getattr(self.player, "_reveal_fullscreen_chrome", None)
            if callable(reveal_fn):
                reveal_fn()
            else:
                if self.player._top_bar.isHidden():
                    self.player._top_bar.show()
                if self.player._ctrl_bar.isHidden():
                    self.player._ctrl_bar.show()
            self._sync_queue_next_btn()
            self._position_fullscreen_tool_row()
            if self.tool_row.isHidden():
                self.tool_row.show()
            self.tool_row.raise_()
            fs_tmr = getattr(self.player, "_fs_hide_timer", None)
            if fs_tmr is not None:
                try:
                    fs_tmr.stop()
                    fs_tmr.setInterval(_CONTROLS_IDLE_MS)
                except RuntimeError:
                    pass
            if restart_timer and self._is_media_playing():
                self._controls_idle_timer.start(_CONTROLS_IDLE_MS)
        finally:
            self._showing_controls_chrome = False

    def wake_fullscreen_controls(self, *, restart_timer: bool = True) -> None:
        """Reveal fullscreen tool_row and transport controls and restart the 3000ms idle timer."""
        self._show_controls_chrome(restart_timer=restart_timer)

    def _on_popup_menu_closed(self) -> None:
        if self._shut or self._closing or not self._fullscreen:
            return
        if self._is_media_playing() and not self._controls_auto_hidden:
            self._controls_idle_timer.start(_CONTROLS_IDLE_MS)

    def _on_controls_idle_timeout(self) -> None:
        self._stop_all_idle_timers()
        if self._shut or self._closing or not self._fullscreen or not self.isVisible():
            self._controls_auto_hidden = False
            return
        if not self._is_media_playing():
            self._show_controls_chrome(restart_timer=False)
            return
        if self._has_active_popup_or_menu() or self._pointer_over_controls():
            self._controls_idle_timer.start(_CONTROLS_IDLE_MS)
            return
        self._hiding_controls_chrome = True
        try:
            self._controls_auto_hidden = True
            self.tool_row.hide()
            if self._top_strip.isVisible():
                self._top_strip.hide()
            hide_fn = getattr(self.player, "_hide_fullscreen_chrome", None)
            if callable(hide_fn):
                hide_fn()
            if not self.player._top_bar.isHidden():
                self.player._top_bar.hide()
            if not self.player._ctrl_bar.isHidden():
                self.player._ctrl_bar.hide()
            vw = getattr(self.player, "_video_widget", None)
            if vw is not None:
                try:
                    vw.setCursor(Qt.BlankCursor)
                except RuntimeError:
                    pass
            self._stop_all_idle_timers()
        finally:
            self._hiding_controls_chrome = False

    def _on_playback_state_changed(self, _state: object) -> None:
        if self._shut or self._closing:
            return
        if self._item is not None and self.player.is_playing():
            self._claim_portal_media_focus()
        if not self._fullscreen:
            self._show_controls_chrome(restart_timer=False)
        elif not self._is_media_playing():
            self._show_controls_chrome(restart_timer=False)
        elif not self._controls_auto_hidden:
            self._controls_idle_timer.start(_CONTROLS_IDLE_MS)

    def event(self, ev) -> bool:  # noqa: N802
        if ev is not None:
            etype = ev.type()
            if etype == QEvent.ShortcutOverride and self._handle_shortcut_override(ev):
                return True
            if etype in (QEvent.HoverMove, QEvent.HoverEnter) and self._fullscreen:
                self._show_controls_chrome(restart_timer=True)
            elif etype == QEvent.WindowDeactivate and (self._temp_boost_active or self._right_key_down):
                self._end_temp_boost()
        return super().event(ev)

    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        etype = event.type()
        if etype == QEvent.ShortcutOverride and self._handle_shortcut_override(event):
            return True
        if etype == QEvent.KeyPress:
            if self._handle_portal_media_key(event):
                return True
            if self._handle_player_shortcut_key(event):
                return True
        elif etype == QEvent.KeyRelease:
            if self._handle_player_shortcut_release(event):
                return True
        elif etype == QEvent.Resize and watched in (self._left_pane, self.host):
            if self._fullscreen:
                self._position_fullscreen_tool_row()
        elif etype == QEvent.FocusOut:
            if self._temp_boost_active or self._right_key_down:
                self._end_temp_boost()
        if etype in (
            QEvent.MouseMove,
            QEvent.HoverMove,
            QEvent.HoverEnter,
            QEvent.MouseButtonPress,
            QEvent.Wheel,
            QEvent.Enter,
        ):
            if self._fullscreen:
                self._show_controls_chrome(restart_timer=True)
            elif self._controls_auto_hidden:
                self._show_controls_chrome(restart_timer=False)
        return super().eventFilter(watched, event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._fullscreen:
            self._show_controls_chrome(restart_timer=True)
        elif self._controls_auto_hidden:
            self._show_controls_chrome(restart_timer=False)
        super().mouseMoveEvent(event)

    def enterEvent(self, event) -> None:  # noqa: N802
        if self._fullscreen:
            self._show_controls_chrome(restart_timer=True)
        elif self._controls_auto_hidden:
            self._show_controls_chrome(restart_timer=False)
        super().enterEvent(event)

    def focusOutEvent(self, event) -> None:  # noqa: N802
        if self._temp_boost_active or self._right_key_down:
            self._end_temp_boost()
        super().focusOutEvent(event)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._hook_screen_changes()
        self._sync_dock_ui()
        if not self._fullscreen:
            self.player.fs_drawer_btn.hide()

    def _on_position(self, ms: int) -> None:
        pos = int(ms or 0)
        if self._pending_switch_seek_ms > 0:
            if pos >= max(1, self._pending_switch_seek_ms - 3000):
                self._pending_switch_seek_ms = 0
                self._pending_switch_seek_attempts = 0
                self._last_pos_ms = pos
            elif pos > 0:
                self._apply_pending_switch_seek()
        elif pos > 0:
            self._last_pos_ms = pos
        self.ab.on_position(ms)
        if pos > 0 and self._pending_switch_seek_ms <= 0:
            self._maybe_emit_next_item_prewarm(pos, self._current_duration_ms())

    def _on_media_status(self, status: object) -> None:
        status_name = str(getattr(status, "name", status) or "")
        if status_name == "EndOfMedia":
            self.sleep.notify_finished()
        elif self._pending_switch_seek_ms > 0 and any(
            tok in status_name for tok in ("LoadedMedia", "BufferedMedia", "BufferingMedia")
        ):
            self._apply_pending_switch_seek()

    def _on_progress(self, _item, _route, _idx, _name, _url, pos: int, dur: int) -> None:
        if int(pos or 0) > 0:
            self._last_pos_ms = int(pos)
        if self._item is not None and not self._is_preview:
            self.resume.put(_key(self._item), pos, dur)
            if int(pos or 0) > 0 and self._pending_switch_seek_ms <= 0:
                self._maybe_emit_next_item_prewarm(int(pos), int(dur or 0))

    def _save_progress(self) -> None:
        if self._item is not None and not self._is_preview and self.player._mp is not None:
            self.resume.put(_key(self._item), self.player.current_position_ms(), self.player._dur_ms)

    def _on_playback_error(self, state: str, _text: str) -> None:
        if self._shut or self._closing:
            return
        is_login_err = str(state) in _LOGIN_STATES
        if not is_login_err and self._item is not None and len(self._candidates) > 1:
            self._tried_cand_indices.add(self._cand_index)
            next_idx: int | None = None
            for offset in range(1, len(self._candidates)):
                cand_idx = (self._cand_index + offset) % len(self._candidates)
                if cand_idx not in self._tried_cand_indices:
                    next_idx = cand_idx
                    break
            if next_idx is not None:
                resume_pos = self.current_position_ms()
                self._last_pos_ms = resume_pos
                self._cand_index = next_idx
                self._tried_cand_indices.add(next_idx)
                self.login_btn.hide()
                self._fill_combos()
                ok = self._start(resume_pos, is_stream_switch=(resume_pos > 0))
                if ok and self._cand_index == next_idx and not self.host._last_error:
                    msg = "线路异常，已切备线"
                    self._flash(msg, level="warn")
                    self.status_message.emit(msg)
                return
        self.login_btn.setVisible(is_login_err)

    def _flash(self, text: str, level: str | None = None) -> None:
        if self.host.evidence_snapshot().started and self.player.isVisible():
            self.player.show_osd(str(text), duration_ms=1600)   # over the video, never over the controls
            return
        self.toast.flash(text, 1600, level=level)

    def _on_cache_clicked(self) -> None:
        if not self._shut:
            self.cache_requested.emit()

    def set_cache_context(
        self,
        *,
        section_key: str,
        source_key: str,
        item_id: str,
        title: str,
        stream_url: str,
        headers: dict[str, str] | None = None,
        cover_url: str = "",
        cover_fetcher: Callable[[], bytes | None] | None = None,
        is_preview: bool = False,
        is_local: bool = False,
    ) -> None:
        """Record active stream metadata used when the user clicks 「缓存本片」."""
        clean_url = str(stream_url or "").strip()
        local_flag = bool(is_local) or clean_url.lower().startswith("file:")
        self._cache_ctx = {
            "section_key": str(section_key or "").strip() or "vhub",
            "source_key": str(source_key or "").strip(),
            "item_id": str(item_id or "").strip(),
            "title": str(title or "").strip(),
            "stream_url": clean_url,
            "headers": dict(headers or {}),
            "cover_url": str(cover_url or "").strip(),
            "cover_fetcher": cover_fetcher,
            "is_preview": bool(is_preview),
            "is_local": local_flag,
        }
        self._sync_cache_button_state(is_local=local_flag)
        if hasattr(self, "_cache_hint_lbl"):
            self._cache_hint_lbl.setText("")
            self._cache_hint_lbl.hide()

    def cache_context(self) -> dict[str, object] | None:
        """Return a snapshot of the active stream's cache context, synced with the chosen candidate."""
        if self._cache_ctx is None:
            return None
        ctx = dict(self._cache_ctx)
        if not ctx.get("is_local") and self._candidates and 0 <= self._cand_index < len(self._candidates):
            cand = self._candidates[self._cand_index]
            cand_url = str(getattr(cand, "url", "") or "").strip()
            if cand_url:
                ctx["stream_url"] = cand_url
                if cand_url.lower().startswith("file:"):
                    ctx["is_local"] = True
                elif callable(self._headers_for):
                    try:
                        hdrs = self._headers_for(cand_url)
                        if isinstance(hdrs, dict) and hdrs:
                            ctx["headers"] = dict(hdrs)
                    except Exception as exc:  # noqa: BLE001
                        log_step("player", "cache_headers", False, type(exc).__name__)
        return ctx

    def set_cache_status_hint(self, text: str, *, level: str | None = None) -> None:
        """Show non-blocking cache feedback inline in the toolbar and via OSD/toast."""
        if self._shut:
            return
        clean = str(text or "").strip()
        lbl = getattr(self, "_cache_hint_lbl", None)
        if lbl is not None:
            if clean:
                lbl.setText(clean)
                lbl.show()
            else:
                lbl.setText("")
                lbl.hide()
            self._top_strip.updateGeometry()
        if clean:
            self._flash(clean, level=level)

    def _sync_cache_button_state(self, *, is_local: bool = False) -> None:
        btn = getattr(self, "cache_btn", None)
        if btn is None:
            return
        btn.setProperty("active", bool(is_local))
        btn.setProperty("_tool_icon", "check" if is_local else "download")
        btn.setToolTip("当前已是本地缓存文件" if is_local else "缓存当前视频到本地")
        self._repolish_btn(btn)
        self._refresh_tool_icons()

    def _on_status(self, text: str) -> None:
        self._flash(text)
        self.status_message.emit(str(text))

    # ---------------------------------------------------------------- queue
    def _adopt_into_queue(self, item: CinemaItem) -> None:
        keys = [_key(q) for q in self._queue]
        if _key(item) in keys:
            self._queue_pos = keys.index(_key(item))
            self._queue[self._queue_pos] = item
        elif 0 <= self._queue_pos < len(self._queue):
            self._queue[self._queue_pos] = item
        else:
            self._queue.insert(0, item)
            self._queue_pos = 0
        self._refresh_queue()

    def enqueue(self, item: CinemaItem) -> bool:
        if self._shut or item is None or _key(item) in [_key(q) for q in self._queue]:
            return False
        self._queue.append(item)
        self._refresh_queue()
        self._flash(f"已加入队列：{movie_number(item)}")
        return True

    def has_queue_next(self) -> bool:
        return 0 <= self._queue_pos + 1 < len(self._queue)

    def next_queue_item(self) -> CinemaItem | None:
        """Return the next queued item when queue mode has a successor, else None."""
        if not self.has_queue_next():
            return None
        return self._queue[self._queue_pos + 1]

    def _current_duration_ms(self) -> int:
        dur = max(0, int(getattr(self.player, "_dur_ms", 0) or 0))
        if dur > 0:
            return dur
        mp = getattr(self.player, "_mp", None)
        if mp is not None and hasattr(mp, "duration"):
            try:
                dur = max(0, int(mp.duration() or 0))
            except (AttributeError, RuntimeError, TypeError, ValueError):
                dur = 0
        if dur > 0:
            return dur
        return max(0, int(getattr(self.host, "_duration_ms", 0) or 0))

    def _maybe_emit_next_item_prewarm(self, pos_ms: int, dur_ms: int = 0) -> bool:
        """Emit ``next_item_prewarm_requested`` once per item at >=85% or <=60s remaining."""
        if self._shut or self._closing or self._is_preview:
            return False
        if self._item is None or self.sleep.mode == "end":
            return False
        next_item = self.next_queue_item()
        if next_item is None:
            return False
        pos = max(0, int(pos_ms or 0))
        dur = max(0, int(dur_ms or 0)) or self._current_duration_ms()
        if dur <= 0 or pos <= 0:
            return False
        if not (pos >= int(dur * _QUEUE_PREWARM_RATIO) or (dur - pos) <= _QUEUE_PREWARM_TAIL_MS):
            return False
        pair = (_key(self._item), _key(next_item))
        if pair == self._prewarmed_next_pair:
            return False
        self._prewarmed_next_pair = pair
        self.next_item_prewarm_requested.emit(next_item)
        return True

    def _on_player_prewarm_next_requested(self) -> None:
        self._maybe_emit_next_item_prewarm(self.current_position_ms(), self._current_duration_ms())

    def prewarm_next_stream(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        episode_name: str = "",
    ) -> str:
        """Forward a resolved next-queue stream URL to the isolated proxy prewarm pool."""
        return self.host.prewarm_next_stream(url, headers=headers, episode_name=episode_name)

    def _sync_queue_next_btn(self) -> None:
        has_next = self.has_queue_next()
        self.player.next_ep_btn.setToolTip("队列下一部 (N)")
        sync_fn = getattr(self.player, "set_queue_next_available", None)
        if callable(sync_fn):
            sync_fn(has_next)
        else:
            self.player.next_ep_btn.setVisible(has_next)

    def _step_queue(self, delta: int) -> bool:
        target = self._queue_pos + delta
        if not 0 <= target < len(self._queue):
            self._flash("队列里没有下一部" if delta > 0 else "队列里没有上一部", level="info")
            return False
        self.play_queue_row(target)
        return True

    def play_queue_row(self, row: int) -> None:
        """Ask the owner to resolve the entry (addresses expire, so the queue holds ids only)."""
        if 0 <= row < len(self._queue):
            self._flash(f"正在解析：{movie_number(self._queue[row])}", level="info")
            self.resolve_requested.emit(self._queue[row])

    def remove_queue_row(self, row: int) -> None:
        if not 0 <= row < len(self._queue) or row == self._queue_pos:
            return
        del self._queue[row]
        if row < self._queue_pos:
            self._queue_pos -= 1
        self._refresh_queue()

    def _on_episode_finished(self) -> None:
        gen = self.player._playback_generation
        if gen == self._advanced_gen:
            return
        self._advanced_gen = gen
        if self.sleep.notify_finished() or self._is_preview:
            return
        if self.has_queue_next():
            self._step_queue(1)

    def _add_queue_row(self, rows: QVBoxLayout, index: int, item: CinemaItem) -> None:
        w = QWidget()
        w.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        w.setMinimumWidth(0)
        h = QHBoxLayout(w)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(4)
        label = movie_number(item) or "未知编号"
        b = _ElidedRowButton(label, w)
        if index == self._queue_pos:
            b.setIconSize(QSize(12, 12))
            b.setIcon(studio_theme.icon("play", "accent", 12))
        b.setObjectName("dbPlayerQueueItem")
        b.setAccessibleName(label)
        b.setCursor(Qt.PointingHandCursor)
        b.setFocusPolicy(Qt.NoFocus)
        b.setEnabled(index != self._queue_pos)
        b.clicked.connect(lambda _c=False, r=index: self.play_queue_row(r))
        h.addWidget(b, 1)
        if index != self._queue_pos:
            x = QPushButton("", w)
            x.setObjectName("dbPlayerQueueRemove")
            x.setProperty("chrome", "tool")
            x.setProperty("tier", "ghost")
            x.setProperty("iconOnly", True)
            x.setIcon(studio_theme.icon("x", "muted", 13))
            x.setIconSize(QSize(13, 13))
            x.setFixedSize(26, 26)
            x.setCursor(Qt.PointingHandCursor)
            x.setToolTip("移除")
            x.setAccessibleName("移除")
            x.setFocusPolicy(Qt.NoFocus)
            x.clicked.connect(lambda _c=False, r=index: self.remove_queue_row(r))
            h.addWidget(x, 0, Qt.AlignVCenter)
        rows.addWidget(w)

    def _append_queue_batch(self, gen: int, start: int) -> None:
        if self._shut or gen != self._queue_render_gen:
            return
        rows = self._rows[self.queue_sec]
        end = min(len(self._queue), start + _QUEUE_BATCH_SIZE)
        for i in range(start, end):
            self._add_queue_row(rows, i, self._queue[i])
        if end < len(self._queue):
            QTimer.singleShot(0, self, lambda g=gen, nxt=end: self._append_queue_batch(g, nxt))

    def _refresh_queue(self) -> None:
        sig = (
            tuple((_key(it), movie_number(it) or "未知编号", str(getattr(it, "title", "") or "")) for it in self._queue),
            int(self._queue_pos),
        )
        self._sync_queue_next_btn()
        if sig == self._queue_signature:
            return
        self._queue_signature = sig
        self._queue_render_gen += 1
        gen = self._queue_render_gen
        rows = self._rows[self.queue_sec]
        _clear(rows)
        sync_end = min(len(self._queue), _QUEUE_SYNC_CAP)
        for i in range(sync_end):
            self._add_queue_row(rows, i, self._queue[i])
        if sync_end < len(self._queue):
            QTimer.singleShot(0, self, lambda g=gen, nxt=sync_end: self._append_queue_batch(g, nxt))
        if not self._queue:
            rows.addWidget(_plain("队列为空", self, "muted"))
        self.queue_sec.set_hint(f"{len(self._queue)} 部" if self._queue else "空")

    # ---------------------------------------------------------------- bookmarks
    def add_bookmark(self) -> bool:
        if self._item is None or self.player._mp is None:
            self._flash("当前没有正在播放的影片", level="info")
            return False
        ok = self.bookmarks.add(_key(self._item), self.player.current_position_ms())
        self._flash("已加入书签" if ok else "这里已有书签", level="ok" if ok else "info")
        if ok:
            self.bookmark_sec.set_expanded(True)
        return ok

    def _refresh_bookmarks(self) -> None:
        rows = self._rows[self.bookmark_sec]
        _clear(rows)
        key = _key(self._item)
        marks = self.bookmarks.list(key)
        for ms in marks:
            w = QWidget()
            w.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
            w.setMinimumWidth(0)
            h = QHBoxLayout(w)
            h.setContentsMargins(0, 0, 0, 0)
            h.setSpacing(4)
            go = QPushButton(_fmt(ms), w)
            go.setObjectName("dbPlayerBookmark")
            go.setFont(mono_font(9.0))
            go.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
            go.setMinimumWidth(0)
            go.setFixedHeight(28)
            go.setCursor(Qt.PointingHandCursor)
            go.setFocusPolicy(Qt.NoFocus)
            go.clicked.connect(lambda _c=False, m=ms: self._set_position(m))
            x = QPushButton("", w)
            x.setObjectName("dbPlayerBookmarkRemove")
            x.setProperty("chrome", "tool")
            x.setProperty("tier", "ghost")
            x.setProperty("iconOnly", True)
            x.setIcon(studio_theme.icon("x", "muted", 13))
            x.setIconSize(QSize(13, 13))
            x.setFixedSize(26, 26)
            x.setCursor(Qt.PointingHandCursor)
            x.setToolTip("删除")
            x.setAccessibleName("删除")
            x.setFocusPolicy(Qt.NoFocus)
            x.clicked.connect(lambda _c=False, m=ms, k=key: self.bookmarks.remove(k, m))
            h.addWidget(go, 1)
            h.addWidget(x, 0, Qt.AlignVCenter)
            rows.addWidget(w)
        self.bookmark_sec.set_hint(f"{len(marks)} 个" if marks else "无")

    # ---------------------------------------------------------------- context (reviews, magnets, previews)
    def set_context(
        self,
        item: CinemaItem | None,
        *,
        reviews: Sequence = (),
        magnets: Sequence = (),
        preview_urls: Sequence[str] = (),
        pixmap_for: Callable[[str], object] | None = None,
    ) -> None:
        """Side panel content of ``item``; ignored when another title is playing.  Empty blocks are hidden."""
        if item is not None and self._item is not None and _key(item) != _key(self._item) and self.isVisible():
            return
        self._context_pixmap_for = pixmap_for
        rows = self._rows[self.preview_sec]
        _clear(rows)
        for url in preview_urls:
            pix = pixmap_for(url) if pixmap_for is not None else None
            if pix is None or pix.isNull():
                continue
            lbl = QLabel()
            lbl.setObjectName("dbPlayerPreview")
            lbl.setPixmap(pix.scaledToWidth(min(pix.width(), PANEL_WIDTH - 50), Qt.SmoothTransformation))
            rows.addWidget(lbl)
        self._set_block(self.preview_sec, rows.count(), "张")

        rows = self._rows[self.review_sec]
        _clear(rows)
        for r in reviews:
            rows.addWidget(_plain(getattr(r, "username", "") or "匿名", self, "section"))
            rows.addWidget(_plain(getattr(r, "content", ""), self, "muted", wrap=True))
        self._set_block(self.review_sec, len(reviews), "条")

        rows = self._rows[self.magnet_sec]
        _clear(rows)
        for m in magnets:
            uri = str(getattr(m, "magnet_uri", "") or "")
            if not uri:
                continue
            rows.addWidget(_plain(getattr(m, "name", "") or "磁力", self, "section", wrap=True))
            w = QWidget()
            h = QHBoxLayout(w)
            h.setContentsMargins(0, 0, 0, 0)
            h.setSpacing(6)
            copy = QPushButton("复制", w)
            copy.setObjectName("dbPlayerMagnetCopy")
            copy.setProperty("tier", "subtle")
            copy.setFixedHeight(26)
            copy.setCursor(Qt.PointingHandCursor)
            copy.clicked.connect(lambda _c=False, u=uri: self._copy_magnet(u))
            send = QPushButton("发送到下载", w)
            send.setObjectName("dbPlayerMagnetSend")
            send.setProperty("tier", "subtle")
            send.setFixedHeight(26)
            send.setCursor(Qt.PointingHandCursor)
            send.clicked.connect(lambda _c=False, u=uri: self.send_magnet_requested.emit(u))
            for btn in (copy, send):
                btn.setFocusPolicy(Qt.NoFocus)
                h.addWidget(btn)
            h.addStretch(1)
            rows.addWidget(w)
        self._set_block(self.magnet_sec, rows.count() // 2, "条")

    @staticmethod
    def _set_block(sec: _PanelSection, count: int, unit: str) -> None:
        sec.set_hint(f"{count} {unit}")
        sec.setVisible(count > 0)

    def _copy_magnet(self, uri: str) -> None:
        QApplication.clipboard().setText(uri)
        self._flash("已复制磁力链接")

    # ---------------------------------------------------------------- tools
    def _on_ab(self) -> None:
        if self.player._mp is not None and self._item is not None:
            before = self.ab.state
            if self.ab.mark(self.player.current_position_ms()) == before == "a":
                self._flash("B 点离 A 点太近（至少 0.5 秒）", level="info")
        self._sync_ab()

    def _sync_ab(self, *_args) -> None:
        a, b = self.ab.points
        self.ab_btn.setText("AB" if a is None else (f"A {_fmt(a)}" if b is None else f"{_fmt(a)}–{_fmt(b)}"))
        self.ab_btn.setChecked(self.ab.state != "none")
        self._sync_tool_row_geometry()

    def _step(self, direction: int) -> None:
        pos = self.stepper.step(direction)
        if pos >= 0:
            self.player.show_osd(_fmt(pos) + f".{pos % 1000:03d}")

    def _on_transform(self, rotation: int, mirrored: bool) -> None:
        if rotation:
            self.rotate_btn.setProperty("iconOnly", False)
            self.rotate_btn.setProperty("active", True)
            self.rotate_btn.setMinimumWidth(28)
            self.rotate_btn.setMaximumWidth(16777215)
            self.rotate_btn.setFixedHeight(28)
            self.rotate_btn.setText(f"{rotation}°")
        else:
            self.rotate_btn.setProperty("iconOnly", True)
            self.rotate_btn.setProperty("active", False)
            self.rotate_btn.setText("")
            self.rotate_btn.setFixedSize(28, 28)
        self._repolish_btn(self.rotate_btn)
        self.mirror_btn.setChecked(mirrored)
        self._refresh_tool_icons()
        self._sync_tool_row_geometry()
        self.host._attach_media_player_hooks(self.player._mp)
        if self._pip is not None and self._pip.is_active:
            self._pip.attach("javdb", self.player, _safe_window_title(self._item, "小窗"))

    def _open_sleep_menu(self) -> None:
        self.sleep_menu.popup(self.sleep_btn.mapToGlobal(self.sleep_btn.rect().topLeft()))

    def _sync_sleep(self) -> None:
        left = self.sleep.remaining()
        mode = self.sleep.mode
        self.sleep_btn.setText(
            "定时关闭" if mode == "off" else ("播完即停" if mode == "end" else f"剩余 {left // 60:02d}:{left % 60:02d}")
        )
        self.sleep_btn.setProperty("active", mode != "off")
        self._repolish_btn(self.sleep_btn)
        self._refresh_tool_icons()
        self._sync_tool_row_geometry()

    def _on_sleep_fired(self) -> None:
        # leave the signal of the timer / media player first
        QTimer.singleShot(0, self, self.close)

    @property
    def remember(self) -> bool:
        return self.resume.persistent

    def set_remember(self, on: bool) -> bool:
        res = self.resume.set_persistent(bool(on))
        self.remember_btn.setChecked(res.enabled)
        if not res.ok:
            self._flash("设置失败，未能写入本机", level="err")
        elif res.enabled:
            self._flash("已开启：观看位置和书签会存到本机", level="ok")
        else:
            self._flash(f"已关闭，并删除 {res.deleted_positions} 条观看位置"
                             + ("和书签文件" if res.deleted_bookmarks else ""), level="ok")
        return res.enabled

    def _on_remember(self) -> None:
        self.set_remember(self.remember_btn.isChecked())

    def _confirm_screenshot(self, path: str) -> bool:
        if self._shot_confirmed:
            return True
        ans = QMessageBox.question(self, "保存截图", f"截图将保存到：\n{Path(path).parent}\n\n继续？本次打开期间不再询问。")
        self._shot_confirmed = ans == QMessageBox.StandardButton.Yes
        return self._shot_confirmed

    def _active_frame_transform(self) -> tuple[int, bool]:
        rot = int(getattr(self.transform, "rotation", 0) or 0)
        mir = bool(getattr(self.transform, "mirrored", False))
        p_xf = getattr(self.player, "_frame_transform", None)
        if p_xf is not None and not rot and not mir:
            rot = int(getattr(p_xf, "rotation", 0) or 0)
            mir = bool(getattr(p_xf, "mirrored", False))
        return rot, mir

    def _grab_clean_native_frame(self) -> QImage | None:
        mp = getattr(self.player, "_mp", None)
        if mp is not None and hasattr(mp, "videoSink"):
            try:
                sink = mp.videoSink()
                if sink is not None and hasattr(sink, "videoFrame"):
                    vf = sink.videoFrame()
                    if vf is not None and (not hasattr(vf, "isValid") or vf.isValid()):
                        cand = vf.toImage()
                        if isinstance(cand, QImage) and not cand.isNull():
                            return cand
            except (AttributeError, RuntimeError, TypeError) as exc:
                log_step("player", "privacy_shot_mp_sink", False, type(exc).__name__)
        xf_sink = getattr(self.transform, "_sink", None)
        if xf_sink is not None and hasattr(xf_sink, "videoFrame"):
            try:
                vf = xf_sink.videoFrame()
                if vf is not None and (not hasattr(vf, "isValid") or vf.isValid()):
                    cand = vf.toImage()
                    if isinstance(cand, QImage) and not cand.isNull():
                        return cand
            except (AttributeError, RuntimeError, TypeError) as exc:
                log_step("player", "privacy_shot_xf_sink", False, type(exc).__name__)
        grab_fn = getattr(self.player, "grab_native_frame_image", None)
        if callable(grab_fn):
            return grab_fn(rotate_deg=0, mirror_h=False)
        return None

    def capture_privacy_screenshot(self) -> bool:
        """Capture native frame with FrameTransform applied to clipboard ONLY (zero dialog, zero disk file)."""
        if self._shut or self._closing:
            return False
        raw_img = self._grab_clean_native_frame()
        if raw_img is None or raw_img.isNull():
            msg = "截图失败：画面尚未就绪"
            if self.player.isVisible():
                self.player.show_osd(msg, duration_ms=1600)
            else:
                self.toast.flash(msg, 1600, level="info")
            return False
        rot, mir = self._active_frame_transform()
        final_img = apply_frame_transform_to_image(raw_img, rotate_deg=rot, mirror_h=mir)
        if final_img is None or final_img.isNull():
            return False
        cb = QGuiApplication.clipboard()
        if cb is None:
            return False
        cb.setImage(final_img)
        msg = "已复制截图到剪贴板"
        if self.player.isVisible():
            self.player.show_osd(msg, duration_ms=1600)
        else:
            self.toast.flash(msg, 1600, level="ok")
        return True

    def cycle_aspect_mode(self) -> str:
        """Cycle through the 5 aspect modes (适应 / 铺满裁切 / 16:9 / 4:3 / 21:9) without reparenting."""
        if self._shut or self._closing:
            return "fit"
        cycle_fn = getattr(self.player, "cycle_aspect_mode", None)
        if callable(cycle_fn):
            return str(cycle_fn() or "fit")
        self.player._cycle_aspect()
        return str(self.player._ASPECTS[self.player._aspect_idx][0])

    def toggle_tech_hud(self) -> bool:
        """Toggle technical playback info overlay (I key)."""
        if self._shut or self._closing:
            return False
        self.player._toggle_tech_hud()
        shown = bool(getattr(self.player, "_show_tech_hud", False))
        if not self._fullscreen:
            self.player._top_bar.setVisible(shown)
        return shown

    def adjust_subtitle_sync(self, delta_ms: int) -> int:
        if self._shut or self._closing:
            return 0
        return int(self.player.adjust_subtitle_offset(int(delta_ms)))

    def reset_subtitle_sync(self) -> int:
        if self._shut or self._closing:
            return 0
        reset_fn = getattr(self.player, "reset_subtitle_offset", None)
        if callable(reset_fn):
            return int(reset_fn())
        cur = int(getattr(self.player, "_sub_offset_ms", 0) or 0)
        return int(self.player.adjust_subtitle_offset(-cur))

    def adjust_audio_sync(self, delta_ms: int) -> int:
        if self._shut or self._closing:
            return 0
        adj_fn = getattr(self.player, "adjust_audio_offset", None)
        if callable(adj_fn):
            return int(adj_fn(int(delta_ms)))
        return 0

    def reset_audio_sync(self) -> int:
        if self._shut or self._closing:
            return 0
        reset_fn = getattr(self.player, "reset_audio_offset", None)
        if callable(reset_fn):
            return int(reset_fn())
        return 0

    # ---------------------------------------------------------------- mini window
    def toggle_pip(self) -> None:
        if self._pip is not None and self._pip.is_active:
            self._restore_from_pip()
            return
        if self.player.video_sink() is None or self._item is None:
            self._flash("请先开始播放", level="info")
            return
        if self._fullscreen:
            self.player.exit_fullscreen()
        if self._pip is None:
            self._pip = MiniPiPWindow(None)
            self._pip.setAttribute(Qt.WA_QuitOnClose, False)
            self._pip.restore_requested.connect(lambda _ws: self._restore_from_pip())
            self._pip.closed_by_user.connect(lambda _ws: self.close())
        self._pip.attach("javdb", self.player, _safe_window_title(self._item, "小窗"))
        if os.environ.get("QT_QPA_PLATFORM", "").lower() != "offscreen":
            self.showMinimized()

    def _restore_from_pip(self) -> None:
        if self._pip is not None:
            self._pip.detach()
        self._present()

    # ---------------------------------------------------------------- side panel / fullscreen
    @property
    def panel_shown(self) -> bool:
        return not self.panel.isHidden()

    def set_panel_wanted(self, wanted: bool) -> None:
        """Set whether the side panel should open when window width allows."""
        self._panel_wanted = bool(wanted)
        self._sync_panel()

    def _toggle_panel(self) -> None:
        self._panel_wanted = not self.panel_shown
        self._sync_panel(forced=True)

    def _sync_panel(self, *, forced: bool = False) -> None:
        if self._fullscreen:
            show = forced and self._panel_wanted
        else:
            show = self._panel_wanted and (forced or self.width() >= PANEL_MIN_WIDTH)
        self.panel.setVisible(show)
        self.panel_btn.setChecked(show)
        self.player.fs_drawer_btn.setVisible(bool(self._fullscreen))
        if show and (forced or self.panel.width() < 200):
            # the panel never pushes the player below its minimum: on narrow windows it takes what is left
            w = min(PANEL_WIDTH, max(self.panel.minimumWidth(), self.width() - 640))
            self.splitter.setSizes([max(1, self.width() - w), w])
        if self._fullscreen:
            self._position_fullscreen_tool_row()

    def _sync_tool_row_geometry(self) -> None:
        if self._shut:
            return
        if self._fullscreen:
            self._position_fullscreen_tool_row()
        else:
            self.tool_row.updateGeometry()

    def _detach_tool_row_for_fullscreen(self) -> None:
        if self._left_lay.indexOf(self.tool_row) >= 0:
            self._left_lay.removeWidget(self.tool_row)
        self.tool_row.setProperty("floatingOverlay", True)
        self._repolish_widget(self.tool_row)
        self._flow.setContentsMargins(12, 4, 12, 4)
        self._left_lay.setContentsMargins(0, 0, 0, 0)
        self._left_lay.setSpacing(0)
        self._left_lay.activate()
        self._position_fullscreen_tool_row()

    def _attach_tool_row_to_layout(self) -> None:
        self.tool_row.setProperty("floatingOverlay", False)
        self._repolish_widget(self.tool_row)
        self._flow.setContentsMargins(0, 4, 0, 0)
        self._left_lay.setContentsMargins(8, 6, 8, 6)
        self._left_lay.setSpacing(4)
        if self._left_lay.indexOf(self.tool_row) < 0:
            self._left_lay.addWidget(self.tool_row)
        self._left_lay.activate()

    def _position_fullscreen_tool_row(self) -> None:
        """Stack detached translucent tool_row directly above player._ctrl_bar with 0px stage jump."""
        if self._shut or not self._fullscreen:
            return
        if self._left_lay.indexOf(self.tool_row) >= 0:
            return
        pos_fn = getattr(self.player, "_position_fullscreen_overlays", None)
        if callable(pos_fn):
            pos_fn()
        host_rect = self.host.geometry()
        if not host_rect.isValid() or host_rect.width() <= 0 or host_rect.height() <= 0:
            host_rect = self._left_pane.rect()
        w = max(1, host_rect.width())
        flow_h = self._flow.heightForWidth(w) if self._flow.hasHeightForWidth() else self.tool_row.sizeHint().height()
        tool_h = max(36, int(flow_h or 36))
        ctrl_bar = self.player._ctrl_bar
        ctrl_h = ctrl_bar.height()
        if ctrl_h <= 0:
            ctrl_h = max(62, ctrl_bar.sizeHint().height())
        ctrl_top_y = ctrl_bar.mapTo(self._left_pane, QPoint(0, 0)).y()
        if ctrl_top_y <= host_rect.top() or ctrl_top_y > host_rect.bottom() + 1:
            ctrl_top_y = host_rect.top() + max(0, host_rect.height() - ctrl_h)
        y = max(host_rect.top(), ctrl_top_y - tool_h)
        self.tool_row.setGeometry(host_rect.left(), y, w, min(tool_h, max(1, host_rect.height())))
        self.tool_row.raise_()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        wide = event.size().width() >= PANEL_MIN_WIDTH
        if hasattr(self, "panel") and wide != self._wide:
            self._wide = wide
            self._sync_panel()
        if getattr(self, "_fullscreen", False):
            self._position_fullscreen_tool_row()
        if hasattr(self, "toast"):
            self.toast.place()
        if hasattr(self, "help_card") and self.help_card.isVisible():
            self.help_card.place()

    def _on_fullscreen(self, entering: bool) -> None:
        entering = bool(entering)
        if entering == self._fullscreen:
            return
        self._fullscreen = entering
        self._stop_all_idle_timers()
        fs_tmr = getattr(self.player, "_fs_hide_timer", None)
        if fs_tmr is not None:
            try:
                fs_tmr.setInterval(_CONTROLS_IDLE_MS)
            except RuntimeError:
                pass
        self._controls_auto_hidden = bool(entering)
        self.player.fs_drawer_btn.setVisible(entering)
        if entering:
            self._detach_tool_row_for_fullscreen()
            self.tool_row.hide()
        else:
            self._attach_tool_row_to_layout()
            self.tool_row.show()
        if self.is_docked_in_portal:
            portal = self._docked_portal_ref()
            if portal is not None and hasattr(portal, "_set_docked_fullscreen"):
                portal._set_docked_fullscreen(entering)
        elif entering:
            self._was_maximized = self.isMaximized()
            base_rect = self.normalGeometry() if self._was_maximized else self.geometry()
            if base_rect.isValid():
                self._pre_fullscreen_geometry = QRect(base_rect)
            self.showFullScreen()
        elif not self._closing and self.isVisible():
            if self._was_maximized:
                self.showMaximized()
            else:
                self.showNormal()
                if self._pre_fullscreen_geometry is not None and self._pre_fullscreen_geometry.isValid():
                    self._clamp_to_available_screen(self._pre_fullscreen_geometry)
        self._sync_queue_next_btn()
        self._sync_dock_ui()
        self._sync_panel()
        if entering:
            self._position_fullscreen_tool_row()
        else:
            self._show_controls_chrome(restart_timer=False)

    def _handle_portal_media_key(self, event) -> bool:
        key = event.key()
        if key == Qt.Key_MediaTogglePlayPause:
            action = "toggle_play"
        elif key == Qt.Key_MediaPlay:
            action = "toggle_play" if event.nativeVirtualKey() == 0xB3 else "play"
        elif key == Qt.Key_MediaPause:
            action = "pause"
        elif key == Qt.Key_MediaNext:
            action = "next"
        elif key == Qt.Key_MediaPrevious:
            action = "previous"
        elif key == Qt.Key_MediaStop:
            action = "stop"
        elif key == Qt.Key_VolumeMute:
            action = "toggle_mute"
        else:
            return False

        if event.isAutoRepeat():
            event.accept()
            return True

        active_fn = getattr(media_focus_mod, "active_media_owner", None)
        active_owner = active_fn() if callable(active_fn) else None
        if active_owner is not None and active_owner != "portal":
            dispatch_fn = getattr(media_focus_mod, "dispatch_media_action", None)
            if callable(dispatch_fn):
                dispatch_fn(action)
            event.accept()
            return True

        if action == "toggle_play":
            self._media_toggle_play()
        elif action == "play":
            self._media_play()
        elif action == "pause":
            self.pause_if_playing()
        elif action == "next":
            self._step_queue(1)
        elif action == "previous":
            self._step_queue(-1)
        elif action == "stop":
            self.stop_and_close()
        elif action == "toggle_mute":
            self._media_toggle_mute()
        event.accept()
        return True

    def _shortcut_input_focused(self) -> bool:
        if QApplication.activePopupWidget() is not None:
            return True
        fw = QApplication.focusWidget()
        return isinstance(fw, (QLineEdit, QPlainTextEdit, QComboBox))

    def _step_playback_rate(self, delta: int) -> None:
        if self._shut or self._closing:
            return
        rates = getattr(self.player, "_RATES", (0.5, 0.75, 1.0, 1.25, 1.5, 2.0, 2.5, 3.0))
        cur_idx = max(0, min(len(rates) - 1, int(getattr(self.player, "_rate_idx", 2))))
        nxt_idx = max(0, min(len(rates) - 1, cur_idx + int(delta)))
        if nxt_idx == cur_idx:
            self.player.show_osd(f"倍速：{rates[cur_idx]:g}x")
            return
        step_fn = getattr(self.player, "_step_rate", None)
        if callable(step_fn):
            step_fn(int(delta))
        else:
            self.player._rate_idx = nxt_idx
            apply_fn = getattr(self.player, "_apply_current_rate", None)
            if callable(apply_fn):
                apply_fn()

    def _reset_playback_rate(self) -> None:
        if self._shut or self._closing:
            return
        rates = getattr(self.player, "_RATES", (0.5, 0.75, 1.0, 1.25, 1.5, 2.0, 2.5, 3.0))
        try:
            idx_1x = list(rates).index(1.0)
        except ValueError:
            idx_1x = 2 if len(rates) > 2 else 0
        self.player._rate_idx = idx_1x
        apply_fn = getattr(self.player, "_apply_current_rate", None)
        if callable(apply_fn):
            apply_fn()
        else:
            if hasattr(self.player, "rate_btn"):
                self.player.rate_btn.setText("1x")
            mp = getattr(self.player, "_mp", None)
            if mp is not None and hasattr(mp, "setPlaybackRate"):
                mp.setPlaybackRate(1.0)
            self.player.show_osd("倍速：1x")

    def _keep_temp_boost_osd(self) -> None:
        if self._shut or not self._temp_boost_active:
            return
        osd_text = f"{self._active_boost_rate:g}x 倍速快进中"
        self.player.show_osd(osd_text, duration_ms=_BOOST_OSD_DURATION_MS)
        osd = getattr(self.player, "_osd", None)
        hide_tmr = getattr(osd, "_hide_timer", None)
        if hide_tmr is not None:
            try:
                hide_tmr.stop()
            except RuntimeError:
                pass

    def _begin_temp_boost(self) -> None:
        if self._shut or self._closing or self._temp_boost_active:
            return
        mp = getattr(self.player, "_mp", None)
        if mp is None or not self._is_media_playing():
            return
        rates = getattr(self.player, "_RATES", (0.5, 0.75, 1.0, 1.25, 1.5, 2.0, 2.5, 3.0))
        cur_idx = max(0, min(len(rates) - 1, int(getattr(self.player, "_rate_idx", 2))))
        pre_rate = float(rates[cur_idx])
        boost_rate = 2.5 if pre_rate < 2.5 else 3.0
        if hasattr(mp, "setPlaybackRate"):
            try:
                mp.setPlaybackRate(boost_rate)
            except (AttributeError, RuntimeError, TypeError) as exc:
                log_step("player", "temp_boost", False, type(exc).__name__)
                return
        self._temp_boost_active = True
        self._pre_boost_rate = pre_rate
        self._active_boost_rate = boost_rate
        self.player._temp_boost_active = True
        self.player._pre_boost_rate = pre_rate
        self._keep_temp_boost_osd()

    def _end_temp_boost(self, *, announce: bool = True) -> None:
        self._boost_hold_timer.stop()
        player_boost_tmr = getattr(self.player, "_boost_hold_timer", None)
        if player_boost_tmr is not None:
            try:
                player_boost_tmr.stop()
            except RuntimeError:
                pass
        self._right_key_down = False
        self._right_press_ts = 0.0
        self.player._right_key_down = False
        was_active = bool(self._temp_boost_active or getattr(self.player, "_temp_boost_active", False))
        self._temp_boost_active = False
        self.player._temp_boost_active = False
        if not was_active:
            return
        mp = getattr(self.player, "_mp", None)
        if mp is not None and hasattr(mp, "setPlaybackRate"):
            try:
                mp.setPlaybackRate(self._pre_boost_rate)
            except (AttributeError, RuntimeError, TypeError) as exc:
                log_step("player", "temp_boost_restore", False, type(exc).__name__)
                return
        if announce and not self._shut and not self._closing:
            self.player.show_osd(f"恢复 {self._pre_boost_rate:g}x")

    def _handle_shortcut_override(self, event) -> bool:
        if self._shut or self._closing or not self.isVisible():
            return False
        if self._shortcut_input_focused():
            return False
        key = event.key()
        mods = event.modifiers()
        if key == Qt.Key_Escape and mods == Qt.NoModifier:
            event.accept()
            return True
        if self.help_card.isVisible():
            return False
        if mods == Qt.NoModifier and key in (
            Qt.Key_Space,
            Qt.Key_F,
            Qt.Key_Left,
            Qt.Key_Right,
            Qt.Key_Up,
            Qt.Key_Down,
            Qt.Key_M,
            Qt.Key_B,
            Qt.Key_X,
            Qt.Key_C,
            Qt.Key_Z,
            Qt.Key_S,
            Qt.Key_A,
            Qt.Key_I,
            Qt.Key_N,
            Qt.Key_P,
            Qt.Key_BracketLeft,
            Qt.Key_BracketRight,
            Qt.Key_Backslash,
            Qt.Key_BraceLeft,
            Qt.Key_BraceRight,
        ):
            event.accept()
            return True
        if mods == Qt.ShiftModifier and key in (
            Qt.Key_Left,
            Qt.Key_Right,
            Qt.Key_BracketLeft,
            Qt.Key_BracketRight,
            Qt.Key_BraceLeft,
            Qt.Key_BraceRight,
        ):
            event.accept()
            return True
        if mods == Qt.ControlModifier and key in (
            Qt.Key_BracketLeft,
            Qt.Key_BracketRight,
            Qt.Key_Backslash,
        ):
            event.accept()
            return True
        return False

    def _handle_escape_key(self, event) -> bool:
        if self.help_card.isVisible():
            self.help_card.dismiss()
        elif hasattr(self, "sleep_menu") and self.sleep_menu is not None and self.sleep_menu.isVisible():
            self.sleep_menu.hide()
        elif self._fullscreen:
            self.player.exit_fullscreen()
        elif self.is_docked_in_portal:
            self.close()
        event.accept()                      # never closes standalone window, never reaches the portal
        return True

    def _handle_player_shortcut_key(self, event) -> bool:
        if self._shut or self._closing or not self.isVisible():
            return False
        key = event.key()
        mods = event.modifiers()
        if key == Qt.Key_Escape and mods == Qt.NoModifier:
            return self._handle_escape_key(event)
        if self.help_card.isVisible() or self._shortcut_input_focused():
            return False
        if key == Qt.Key_Space and mods == Qt.NoModifier:
            if not event.isAutoRepeat():
                self._media_toggle_play()
            event.accept()
            return True
        if key == Qt.Key_F and mods == Qt.NoModifier:
            if not event.isAutoRepeat():
                self.player.toggle_fullscreen()
            event.accept()
            return True
        if key == Qt.Key_M and mods == Qt.NoModifier:
            if not event.isAutoRepeat():
                self._media_toggle_mute()
            event.accept()
            return True
        if key == Qt.Key_B and mods == Qt.NoModifier:
            if not event.isAutoRepeat():
                self.add_bookmark()
            event.accept()
            return True
        if key == Qt.Key_X and mods == Qt.NoModifier:
            if not event.isAutoRepeat():
                self._step_playback_rate(-1)
            event.accept()
            return True
        if key == Qt.Key_C and mods == Qt.NoModifier:
            if not event.isAutoRepeat():
                self._step_playback_rate(1)
            event.accept()
            return True
        if key == Qt.Key_Z and mods == Qt.NoModifier:
            if not event.isAutoRepeat():
                self._reset_playback_rate()
            event.accept()
            return True
        if key == Qt.Key_S and mods == Qt.NoModifier:
            if not event.isAutoRepeat():
                self.capture_privacy_screenshot()
            event.accept()
            return True
        if key == Qt.Key_A and mods == Qt.NoModifier:
            if not event.isAutoRepeat():
                self.cycle_aspect_mode()
            event.accept()
            return True
        if key == Qt.Key_I and mods == Qt.NoModifier:
            if not event.isAutoRepeat():
                self.toggle_tech_hud()
            event.accept()
            return True
        if key == Qt.Key_N and mods == Qt.NoModifier:
            if not event.isAutoRepeat():
                self._step_queue(1)
            event.accept()
            return True
        if key == Qt.Key_P and mods == Qt.NoModifier:
            if not event.isAutoRepeat():
                self._step_queue(-1)
            event.accept()
            return True
        if key == Qt.Key_BracketLeft and mods == Qt.NoModifier:
            self.adjust_subtitle_sync(-100)
            event.accept()
            return True
        if key == Qt.Key_BracketRight and mods == Qt.NoModifier:
            self.adjust_subtitle_sync(100)
            event.accept()
            return True
        if (key == Qt.Key_BracketLeft and mods == Qt.ShiftModifier) or (
            key == Qt.Key_BraceLeft and mods in (Qt.NoModifier, Qt.ShiftModifier)
        ):
            self.adjust_subtitle_sync(-500)
            event.accept()
            return True
        if (key == Qt.Key_BracketRight and mods == Qt.ShiftModifier) or (
            key == Qt.Key_BraceRight and mods in (Qt.NoModifier, Qt.ShiftModifier)
        ):
            self.adjust_subtitle_sync(500)
            event.accept()
            return True
        if key == Qt.Key_Backslash and mods == Qt.NoModifier:
            if not event.isAutoRepeat():
                self.reset_subtitle_sync()
            event.accept()
            return True
        if key == Qt.Key_BracketLeft and mods == Qt.ControlModifier:
            self.adjust_audio_sync(-100)
            event.accept()
            return True
        if key == Qt.Key_BracketRight and mods == Qt.ControlModifier:
            self.adjust_audio_sync(100)
            event.accept()
            return True
        if key == Qt.Key_Backslash and mods == Qt.ControlModifier:
            if not event.isAutoRepeat():
                self.reset_audio_sync()
            event.accept()
            return True
        if key == Qt.Key_Up and mods == Qt.NoModifier:
            self.player._step_volume(5)
            event.accept()
            return True
        if key == Qt.Key_Down and mods == Qt.NoModifier:
            self.player._step_volume(-5)
            event.accept()
            return True
        if key == Qt.Key_Left and mods == Qt.NoModifier:
            if not event.isAutoRepeat():
                self.player.seek_relative(-_SEEK_STEP_MS)
                self._last_pos_ms = self.current_position_ms()
            event.accept()
            return True
        if key == Qt.Key_Left and mods == Qt.ShiftModifier:
            if not event.isAutoRepeat():
                self.player.seek_relative(-3_000)
                self._last_pos_ms = self.current_position_ms()
            event.accept()
            return True
        if key == Qt.Key_Right and mods == Qt.ShiftModifier:
            if not event.isAutoRepeat():
                self.player.seek_relative(3_000)
                self._last_pos_ms = self.current_position_ms()
            event.accept()
            return True
        if key == Qt.Key_Right and mods == Qt.NoModifier:
            if event.isAutoRepeat():
                if not self._temp_boost_active:
                    if (
                        self._right_key_down
                        and self._right_press_ts > 0.0
                        and (time.monotonic() - self._right_press_ts) >= _BOOST_MIN_HOLD_S
                    ):
                        self._boost_hold_timer.stop()
                        self._begin_temp_boost()
                else:
                    self._keep_temp_boost_osd()
                event.accept()
                return True
            self._right_key_down = True
            self._right_press_ts = time.monotonic()
            self.player._right_key_down = True
            self._boost_hold_timer.start(_BOOST_HOLD_MS)
            event.accept()
            return True
        return False

    def _handle_player_shortcut_release(self, event) -> bool:
        if self._shut or self._closing:
            return False
        if event.key() == Qt.Key_Right and not event.isAutoRepeat():
            self._boost_hold_timer.stop()
            player_boost_tmr = getattr(self.player, "_boost_hold_timer", None)
            if player_boost_tmr is not None:
                try:
                    player_boost_tmr.stop()
                except RuntimeError:
                    pass
            if self._temp_boost_active or getattr(self.player, "_temp_boost_active", False):
                self._end_temp_boost()
                self._last_pos_ms = self.current_position_ms()
                event.accept()
                return True
            if self._right_key_down or getattr(self.player, "_right_key_down", False):
                self._right_key_down = False
                self._right_press_ts = 0.0
                self.player._right_key_down = False
                self.player.seek_relative(_SEEK_STEP_MS)
                self._last_pos_ms = self.current_position_ms()
                event.accept()
                return True
        if (
            event.key() == Qt.Key_Space
            and event.modifiers() == Qt.NoModifier
            and not self._shortcut_input_focused()
            and not self.help_card.isVisible()
        ):
            event.accept()
            return True
        return False

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if self._handle_portal_media_key(event):
            return
        if self._handle_player_shortcut_key(event):
            return
        super().keyPressEvent(event)

    def keyReleaseEvent(self, event) -> None:  # noqa: N802
        if self._handle_player_shortcut_release(event):
            return
        super().keyReleaseEvent(event)

    def _suspend_for_minimize(self) -> None:
        if self._shut or self._closing:
            return
        player = getattr(self, "player", None)
        sub = getattr(player, "_subtitle_overlay", None) if player is not None else None
        osd = getattr(player, "_osd", None) if player is not None else None
        scrub_popup = getattr(player, "_scrub_bubble_popup", None) if player is not None else None
        pip = getattr(self, "_pip", None)
        if not self._minimized_suspended:
            self._minimized_suspended = True
            self._minimized_controls_timer = self._controls_idle_timer.isActive()
            sleep_tmr = getattr(getattr(self, "sleep", None), "_timer", None)
            self._minimized_sleep_active = bool(sleep_tmr is not None and sleep_tmr.isActive())
            if sub is not None:
                try:
                    was_vis = (not sub.isHidden()) or bool(getattr(player, "_sub_was_visible_before_hide", False))
                    if player is not None:
                        player._sub_was_visible_before_hide = False
                    self._minimized_sub_state = (was_vis, sub.text().strip())
                except RuntimeError:
                    self._minimized_sub_state = (False, "")
            else:
                self._minimized_sub_state = (False, "")
            self._minimized_tool_overlays.clear()
            for child in self.findChildren(QWidget):
                if child in (sub, osd, scrub_popup, pip):
                    continue
                try:
                    if bool(child.windowFlags() & Qt.Tool) and not child.isHidden():
                        if not isinstance(child, QMenu):
                            self._minimized_tool_overlays.append(weakref.ref(child))
                        child.hide()
                except RuntimeError:
                    pass
        else:
            for child in self.findChildren(QWidget):
                if child in (sub, osd, scrub_popup, pip):
                    continue
                try:
                    if bool(child.windowFlags() & Qt.Tool) and not child.isHidden():
                        child.hide()
                except RuntimeError:
                    pass
        if sub is not None:
            try:
                sub.hide()
            except RuntimeError:
                pass
        if osd is not None:
            try:
                stop_fn = getattr(osd, "stop_timer", None)
                if callable(stop_fn):
                    stop_fn()
                osd.hide()
            except RuntimeError:
                pass
        if player is not None:
            try:
                hide_scrub = getattr(player, "_hide_scrub_bubble", None)
                if callable(hide_scrub):
                    hide_scrub()
                elif scrub_popup is not None:
                    scrub_popup.hide()
            except RuntimeError:
                pass
        if getattr(self, "sleep_menu", None) is not None and self.sleep_menu.isVisible():
            self.sleep_menu.hide()
        self._clear_toasts()
        self._stop_all_idle_timers()
        self._boost_hold_timer.stop()
        if self._temp_boost_active or self._right_key_down:
            self._end_temp_boost(announce=False)
        if hasattr(self, "host") and self.host is not None:
            self.host.flush_ui_prefs(only_if_pending=True)
        if player is not None:
            for tmr_attr in ("_ui_prefs_sync_timer", "_audio_offset_timer"):
                tmr = getattr(player, tmr_attr, None)
                if tmr is not None and hasattr(tmr, "stop"):
                    try:
                        tmr.stop()
                    except RuntimeError:
                        pass
            suspend_fn = getattr(player, "suspend_idle_timers", None)
            if callable(suspend_fn):
                suspend_fn(flush=True, remember_for_show=True)
        if hasattr(self, "transform") and self.transform is not None:
            self.transform.stop_timers()
        if hasattr(self, "sleep") and self.sleep is not None:
            self.sleep.pause_timer()

    def _restore_after_unminimize(self) -> None:
        if not self._minimized_suspended:
            return
        self._minimized_suspended = False
        had_controls_timer = self._minimized_controls_timer
        had_sleep_active = self._minimized_sleep_active
        had_sub_visible, had_sub_text = self._minimized_sub_state
        self._minimized_controls_timer = False
        self._minimized_sleep_active = False
        self._minimized_sub_state = (False, "")
        saved_overlays = list(self._minimized_tool_overlays)
        self._minimized_tool_overlays.clear()
        if self._shut or self._closing:
            return
        player = getattr(self, "player", None)
        if player is not None:
            resume_fn = getattr(player, "resume_idle_timers", None)
            if callable(resume_fn):
                resume_fn()
        if had_sleep_active and hasattr(self, "sleep") and self.sleep is not None:
            self.sleep.resume_timer()
        if hasattr(self, "transform") and self.transform is not None and self.transform.active:
            self.transform.sync()
        if (had_controls_timer or (self._fullscreen and not self._controls_auto_hidden)) and self._is_media_playing():
            self._controls_idle_timer.start(_CONTROLS_IDLE_MS)
        for ref in saved_overlays:
            ov = ref()
            if ov is not None and self.isVisible():
                try:
                    ov.show()
                    ov.raise_()
                except RuntimeError:
                    pass
        if player is not None:
            self._restore_subtitle_for_unminimize(had_sub_visible, had_sub_text)
            sub = getattr(player, "_subtitle_overlay", None)
            if (
                sub is not None
                and sub.isHidden()
                and (getattr(player, "_sub_track", None) is not None or had_sub_text)
            ):
                QTimer.singleShot(
                    0,
                    self,
                    lambda vis=had_sub_visible, txt=had_sub_text: self._restore_subtitle_for_unminimize(vis, txt),
                )
        if self._fullscreen:
            self._position_fullscreen_tool_row()

    def _restore_subtitle_for_unminimize(self, had_sub_visible: bool, had_sub_text: str) -> None:
        if self._shut or self._closing or self.isMinimized():
            return
        player = getattr(self, "player", None)
        if player is None:
            return
        sub = getattr(player, "_subtitle_overlay", None)
        anchor = getattr(player, "_stage_stack", None) or player
        if sub is None or anchor is None:
            return
        try:
            if getattr(player, "_sub_track", None) is not None:
                player._update_subtitle_overlay(player.current_position_ms())
                if (
                    had_sub_visible
                    and sub.text().strip()
                    and sub.isHidden()
                    and sub._should_display_for_anchor(anchor)
                ):
                    sub.show()
            elif had_sub_text:
                sub.set_cue(anchor, had_sub_text)
                if had_sub_visible and sub.isHidden() and sub._should_display_for_anchor(anchor):
                    sub.show()
        except RuntimeError:
            pass

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        if event.type() == QEvent.WindowStateChange:
            if self.isMinimized():
                self._suspend_for_minimize()
                return
            if self._minimized_suspended:
                self._restore_after_unminimize()
            # the window manager left fullscreen on its own
            if (
                getattr(self, "_fullscreen", False)
                and not self._closing
                and not self.is_docked_in_portal
                and not self.isFullScreen()
                and not self.isMinimized()
            ):
                QTimer.singleShot(0, self, lambda: self.player.exit_fullscreen() if not self.isFullScreen() else None)

    # ---------------------------------------------------------------- closing
    def _clear_toasts(self) -> None:
        toast = getattr(self, "toast", None)
        if toast is None:
            return
        clear_fn = getattr(toast, "clear", None)
        if callable(clear_fn):
            try:
                clear_fn()
            except RuntimeError:
                return
        try:
            bar_clock = getattr(toast, "_bar_clock", None)
            if bar_clock is not None:
                bar_clock.set_active(False)
            for item in list(getattr(toast, "_items", ())):
                timer = getattr(item, "_timer", None)
                if timer is not None:
                    timer.stop()
                item.hide()
                item.setParent(None)
                item.deleteLater()
            items = getattr(toast, "_items", None)
            if isinstance(items, list):
                items.clear()
            toast.hide()
        except RuntimeError:
            pass

    def stop_and_close(self) -> None:
        """Stop, forget everything about the session and hide.  Idempotent; does not emit ``closed``."""
        if self._closing:
            return
        self._closing = True
        try:
            _ACTIVE_PORTAL_PLAYERS.discard(self)
            if not _has_other_active_portal_player(self):
                release_media_focus("portal")
            self._stop_all_idle_timers()
            self._controls_auto_hidden = False
            self._end_temp_boost(announce=False)
            self._pending_switch_seek_ms = 0
            self._pending_switch_seek_attempts = 0
            self._clear_toasts()
            self._save_progress()
            was_fullscreen = self._fullscreen
            if was_fullscreen:
                self.player.exit_fullscreen()
                if self.isWindow() and self.isFullScreen():
                    self.showNormal()
                if (
                    not self._was_maximized
                    and self._pre_fullscreen_geometry is not None
                    and self._pre_fullscreen_geometry.isValid()
                    and not self.is_docked_in_portal
                ):
                    self._clamp_to_available_screen(self._pre_fullscreen_geometry)
            self._save_window_state()
            self._pre_fullscreen_geometry = None
            if self.is_docked_in_portal:
                self.undock_to_window(restore_window=False)
            if self._pip is not None:
                self._pip.detach()
            self.host.stop_playback()
            self.sleep.set(0)
            if hasattr(self, "sleep_menu") and self.sleep_menu is not None:
                self.sleep_menu.hide()
            self.ab.clear()
            self.transform.reset()
            self.help_card.dismiss()
            self._item = None
            self._cache_ctx = None
            self._candidates = ()
            self._cand_index = 0
            self._tried_cand_indices.clear()
            self._last_pos_ms = 0
            self._headers_for = lambda _url: {}
            self._queue.clear()
            self._queue_pos = -1
            self._queue_render_gen += 1
            self._prewarmed_next_pair = None
            self._shot_confirmed = False
            self.player._cur_item = self.player._cur_route = self.player._cur_episode = None
            self.player._cur_headers = None
            self.player._cur_proxy_url = ""
            self._fill_combos()
            self.login_btn.hide()
            if hasattr(self, "_cache_hint_lbl"):
                self._cache_hint_lbl.setText("")
                self._cache_hint_lbl.hide()
            self._sync_cache_button_state(is_local=False)
            self._attach_tool_row_to_layout()
            self.tool_row.show()
            self.setWindowTitle("播放窗口")
            self.hide()
            self.set_context(None)
            self._refresh_queue()
            self._refresh_bookmarks()
        finally:
            self._closing = False

    def closeEvent(self, event) -> None:  # noqa: N802
        self.stop_and_close()
        if not _has_other_active_portal_player(self):
            release_media_focus("portal")
        event.accept()
        self.closed.emit()

    def shutdown(self) -> None:
        if self._shut:
            return
        self.stop_and_close()
        self._clear_toasts()
        _ACTIVE_PORTAL_PLAYERS.discard(self)
        if not _has_other_active_portal_player(self):
            release_media_focus("portal")
        self._shut = True
        self._unhook_media_player()
        gen_sig = getattr(self.player, "playback_generation_changed", None)
        if gen_sig is not None:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", RuntimeWarning)
                try:
                    gen_sig.disconnect(self._on_playback_generation_changed)
                except (RuntimeError, TypeError):
                    pass
        if self._theme_bound:
            self._theme_bound = False
            try:
                studio_theme.theme_changed.disconnect(self._apply_theme)
            except (RuntimeError, TypeError):
                pass
        if self._screen_signals_bound:
            self._screen_signals_bound = False
            app = QGuiApplication.instance()
            if app is not None:
                for sig_name in ("screenRemoved", "primaryScreenChanged"):
                    sig = getattr(app, sig_name, None)
                    if sig is not None:
                        try:
                            sig.disconnect(self._on_window_screen_changed)
                        except (AttributeError, RuntimeError, TypeError):
                            pass
        fs_tmr = getattr(self.player, "_fs_hide_timer", None)
        if fs_tmr is not None:
            try:
                fs_tmr.stop()
                fs_tmr.timeout.disconnect(self._on_controls_idle_timeout)
            except (RuntimeError, TypeError):
                pass
        self._controls_idle_timer.stop()
        self._boost_hold_timer.stop()
        if getattr(self, "sleep_menu", None) is not None:
            try:
                self.sleep_menu.aboutToHide.disconnect(self._on_popup_menu_closed)
            except (RuntimeError, TypeError):
                pass
            try:
                self.sleep_menu.hide()
                self.sleep_menu.close()
                self.sleep_menu.deleteLater()
            except RuntimeError:
                pass
            self.sleep_menu = None
        self.transform.shutdown()
        self.host.shutdown()
        self.ab.shutdown()
        self.sleep.shutdown()
        self.resume.shutdown()
        self.bookmarks.shutdown()
        if self._pip is not None:
            self._pip.close()
            self._pip.deleteLater()
            self._pip = None
        self.deleteLater()


__all__ = [
    "JavdbPlayerWindow",
    "claim_portal_playback",
    "clamp_window_rect_to_screens",
    "movie_number",
    "SHORTCUTS",
    "MIN_SIZE",
    "PANEL_MIN_WIDTH",
]
