"""Dedicated streaming catalog (p5vod) portal section (v1.1.1).

Key architectural invariants:
* ``has_native_surface()`` returns ``False`` — zero embedded web surface.
* Zero top-level web-engine imports — 100% Lite-safe.
* Zero hardcoded hex color literals — every color derives from ``studio_theme``
  tokens with WCAG >= 4.5:1 contrast across obsidian, midnight, alabaster, and
  paper themes.
* Zero network calls in ``__init__``; first auth + catalog load starts on
  ``on_enter`` or explicit user action.
"""
from __future__ import annotations

import inspect
import logging
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable

from PySide6.QtCore import QEvent, QModelIndex, QObject, QPoint, QRectF, SIGNAL, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QLinearGradient, QPainter, QPen
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ...core.search_history_store import EphemeralSearchHistory
from ...core.vhub_models import VhubStreamCandidate, VhubStreamResult, VhubVideoItem
from ..qthreads import FnWorker, disconnect_all, release
from .db_section import DbSectionPage
from .motion import bind_frame_clock, motion_enabled
from .search_history_bar import SearchHistoryBar
from .section_kit import ElidedLabel, Pager, PictureQueue, StateLine, is_qt_valid as _qt_valid
from .skeleton_views import clear_layout_safely
from .theme import mono_font, studio_theme
from .vhub_browser import _ensure_wcag_contrast, redact_log_text
from .vhub_player_bridge import VhubPlayerBridge
from .vhub_widgets import (
    VhubCardDelegate,
    VhubCardModel,
    VhubCardView,
    VhubGridSkeleton,
)
from .widgets import EmptyState, PillSegment, StudioCard, _bind_theme_changed, apply_studio_chrome

logger = logging.getLogger(__name__)

KEY = "p5vod"

_ROUTE_LABELS: tuple[str, ...] = ("线路一", "线路二", "线路三")
_MODE_ITEMS: list[tuple[str, str]] = [
    ("all", "全部片库"),
    ("free", "免费直看"),
    ("purchased", "已购片库"),
]
_MODE_LABELS: dict[str, str] = {key: label for key, label in _MODE_ITEMS}
_SCROLL_COVER_THROTTLE_MS = 60
_SCROLL_OVERSCAN_COUNT = 8
_INFINITE_SCROLL_THRESHOLD = 0.78
_MAX_EMPTY_APPEND_STREAK = 2
_BACK_TO_TOP_VIEWPORTS = 2.0
SCROLL_STATUS_MORE = "向下滚动自动加载更多"
SCROLL_STATUS_ALL_LOADED = "已加载全部内容"
LOCAL_DIRECT_PLAY_BADGE = "本地直放"
_RESOLVE_CANCEL_DEBOUNCE_S = 0.45
_RESOLVE_WATCHDOG_MS = 16_000
_DEFAULT_PAGE_SIZE = 48
_MIN_OAUTH_LEN = 12
_CACHE_BADGE_DEBOUNCE_MS = 80
_MAX_PURCHASED_PAGES = 50
_AUTH_PROMPT_TOKENS: tuple[str, ...] = (
    "未登录",
    "请登录",
    "登录失效",
    "登录已过期",
    "重新登录",
    "401",
    "403",
    "unauthorized",
    "token",
)


def _shared_cache_manager() -> Any:
    try:
        from ...core.db_cache_manager import shared_portal_cache_manager

        return shared_portal_cache_manager()
    except Exception:  # noqa: BLE001
        return None


def _pick_cache_directory(
    parent: QWidget | None,
    *,
    manager: Any = None,
    title: str = "选择本地缓存目录",
    persist: bool = True,
) -> str:
    from .db_cache_drawer import pick_portal_cache_directory

    return str(
        pick_portal_cache_directory(
            parent,
            manager=manager,
            title=title,
            persist=persist,
        )
        or ""
    ).strip()


def _open_cache_dialog(
    parent: QWidget | None,
    *,
    manager: Any = None,
    section_key: str = KEY,
) -> Any:
    from .db_cache_drawer import open_portal_cache_dialog

    return open_portal_cache_dialog(parent, manager=manager, section_key=section_key)


def _reveal_in_explorer(path: str | Path) -> bool:
    from .db_cache_drawer import open_path_in_explorer

    return bool(open_path_in_explorer(path))


def _short_title(text: Any, limit: int = 24) -> str:
    clean = " ".join(str(text or "").split()).strip()
    if len(clean) <= limit:
        return clean
    return clean[: max(1, limit - 1)] + "…"


def _is_valid_local_media_file(path: Path | str | None) -> Path | None:
    if not path:
        return None
    try:
        p = Path(path)
        if p.is_file() and p.stat().st_size > 0:
            return p
    except OSError:
        return None
    return None


_TRIAL_BADGE_RE = re.compile(
    r"(?:试看|試看|试播|preview|trial|trailer|sample)",
    re.IGNORECASE,
)
_FULL_BADGE_RE = re.compile(
    r"^(?:免费|免費|已购|已購|\d+\s*币|\d+\s*幣|完整|正片)$",
    re.IGNORECASE,
)
_TRIAL_TITLE_MARKER_RE = re.compile(
    r"(?:[\[\(【（]\s*(?:仅|僅)?(?:试看|試看|preview|trial)\s*[\]\)】）]"
    r"|(?:仅试看|僅試看|试看片段|試看片段|试看版|試看版|preview\s*only|trial\s*clip))",
    re.IGNORECASE,
)


def _is_p5_trial_item(item: Any) -> bool:
    """Return True when ``item`` is a trial/preview-only clip that must be filtered out."""
    if item is None:
        return True
    badge = str(getattr(item, "badge", "") or "").strip()
    if badge and _TRIAL_BADGE_RE.search(badge):
        return True
    if (
        bool(getattr(item, "is_trial", False))
        or bool(getattr(item, "is_preview", False))
        or bool(getattr(item, "trial_only", False))
    ):
        return True
    is_full_badge = bool(badge and _FULL_BADGE_RE.match(badge))
    preview_url = str(getattr(item, "preview_url", "") or "").strip()
    direct_play_url = str(getattr(item, "direct_play_url", "") or "").strip()
    if preview_url and not direct_play_url and not is_full_badge:
        return True
    if preview_url and direct_play_url and direct_play_url == preview_url and not is_full_badge:
        return True
    title = str(getattr(item, "title", "") or "").strip()
    if title and not is_full_badge and _TRIAL_TITLE_MARKER_RE.search(title):
        return True
    return False


is_p5_trial_item = _is_p5_trial_item


def _normalize_item_dedup_keys(item: Any) -> tuple[str, str]:
    """Return canonical ``(video_id, url)`` keys used for cross-page deduplication."""
    vid = " ".join(str(getattr(item, "video_id", "") or "").split()).strip()
    url = str(getattr(item, "url", "") or "").strip().rstrip("/")
    return vid, url


class DbP5BottomLoadingSkeleton(QWidget):
    """Crisp compact bottom shimmer skeleton indicator shown during infinite-scroll append."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("dbP5BottomLoadingSkeleton")
        self.setAccessibleName("正在加载下一页")
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setFocusPolicy(Qt.NoFocus)
        self.setFixedHeight(42)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._page: int = 2
        self._phase: float = -0.35
        self._clock = bind_frame_clock(self, self._on_frame_tick)
        self.hide()

    @property
    def loading_page(self) -> int:
        return self._page

    def set_loading_page(self, page: int) -> None:
        self._page = max(2, int(page or 2))
        self.setAccessibleName(f"正在加载第 {self._page} 页")
        self.update()

    def is_animating(self) -> bool:
        return bool(self._clock._active)

    def _on_frame_tick(self, now: float) -> None:
        if not self.isVisible() or not motion_enabled(self):
            self._clock.set_active(False)
            return
        self._phase = -0.35 + ((now / 1.25) % 1.0) * 1.70
        self.update()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._clock.set_active(bool(motion_enabled(self)))

    def hideEvent(self, event) -> None:  # noqa: N802
        self._clock.set_active(False)
        super().hideEvent(event)

    def shutdown(self) -> None:
        self._clock.close()

    def paintEvent(self, _event) -> None:  # noqa: N802
        w = self.width()
        h = self.height()
        if w < 120 or h < 20:
            return
        p = QPainter(self)
        p.setRenderHints(QPainter.Antialiasing | QPainter.TextAntialiasing, True)
        card_c = studio_theme.color("card")
        tile_c = studio_theme.color("card2")
        border_c = studio_theme.color("border")
        text_c = _ensure_wcag_contrast(studio_theme.color("text"), card_c, 4.5)
        hi_c = QColor(studio_theme.color("text" if studio_theme.is_dark else "surface"))
        hi_c.setAlpha(28 if studio_theme.is_dark else 120)

        outer = QRectF(0.5, 1.5, float(w) - 1.0, float(h) - 3.0)
        p.setBrush(card_c)
        p.setPen(QPen(border_c, 1.0))
        p.drawRoundedRect(outer, 9.0, 9.0)

        animate_shimmer = motion_enabled(self)
        label_text = f"正在加载第 {self._page} 页…"
        label_w = max(116.0, float(p.fontMetrics().horizontalAdvance(label_text)) + 16.0)
        avail_tiles_w = max(0.0, outer.width() - label_w - 28.0)
        tile_slot_w = 132.0
        tile_count = max(1, min(4, int(avail_tiles_w // tile_slot_w))) if avail_tiles_w >= 96.0 else 0
        x = outer.left() + 12.0
        cy = outer.center().y()

        for idx in range(tile_count):
            thumb = QRectF(x, cy - 11.0, 38.0, 22.0)
            bar1 = QRectF(thumb.right() + 8.0, cy - 8.0, 72.0 - (idx % 2) * 10.0, 6.5)
            bar2 = QRectF(thumb.right() + 8.0, cy + 2.5, 48.0 + (idx % 2) * 8.0, 5.5)

            p.setPen(QPen(border_c, 0.8))
            p.setBrush(tile_c)
            p.drawRoundedRect(thumb, 4.5, 4.5)
            p.setPen(Qt.NoPen)
            p.drawRoundedRect(bar1, 3.0, 3.0)
            p.drawRoundedRect(bar2, 3.0, 3.0)

            if animate_shimmer:
                cx = thumb.left() + self._phase * (bar1.right() - thumb.left())
                span = 36.0
                grad = QLinearGradient(cx - span, 0.0, cx + span, 0.0)
                trans = QColor(hi_c)
                trans.setAlpha(0)
                grad.setColorAt(0.0, trans)
                grad.setColorAt(0.5, hi_c)
                grad.setColorAt(1.0, trans)
                p.setBrush(grad)
                p.drawRoundedRect(thumb, 4.5, 4.5)
                p.drawRoundedRect(bar1, 3.0, 3.0)
                p.drawRoundedRect(bar2, 3.0, 3.0)

            x += tile_slot_w

        text_rect = QRectF(outer.right() - label_w - 10.0, outer.top(), label_w, outer.height())
        p.setPen(text_c)
        p.drawText(text_rect, Qt.AlignVCenter | Qt.AlignRight | Qt.TextSingleLine, label_text)
        p.end()


def _mask_ident(ident: str) -> str:
    raw = str(ident or "").strip()
    if not raw:
        return ""
    try:
        from ...core.vhub_p5_client import mask_oauth_id

        return str(mask_oauth_id(raw))
    except Exception:  # noqa: BLE001
        if len(raw) <= 8:
            return "****"
        return f"{raw[:4]}...{raw[-4:]}"


def _format_account_summary(info: Any) -> str:
    if info is None:
        return "账号：未连接"
    oauth_id = str(getattr(info, "oauth_id", "") or "").strip()
    nickname = str(getattr(info, "nickname", "") or "").strip()
    coin = int(getattr(info, "coin", 0) or 0)
    if not oauth_id and not nickname:
        return "账号：未连接"
    if nickname:
        display_name = nickname
    elif len(oauth_id) >= 4:
        display_name = f"游客_{oauth_id[:4]}"
    else:
        display_name = "游客"
    return f"账号：{display_name} · 余额 {coin} 币"


def _default_hosts_fallback() -> tuple[str, ...]:
    try:
        from ...core.vhub_p5_client import DEFAULT_P5_HOSTS

        return tuple(DEFAULT_P5_HOSTS)
    except Exception:  # noqa: BLE001
        return ("", "", "")


def _route_label_for_index(idx: int) -> str:
    if 0 <= idx < len(_ROUTE_LABELS):
        return _ROUTE_LABELS[idx]
    return f"线路{idx + 1}"


def _safe_host_list(client: Any) -> tuple[str, ...]:
    hosts = getattr(client, "hosts", None) if client is not None else None
    if hosts:
        cleaned = tuple(str(h or "").strip() for h in hosts if str(h or "").strip())
        if cleaned:
            return cleaned
    return _default_hosts_fallback()


def mount_p5vod_section(portal) -> "DbP5VodSection":
    """DbSectionProvider factory: portal overlay -> dedicated streaming section page."""
    return DbP5VodSection(host=getattr(portal, "_studio", None))


# --------------------------------------------------------------------------- DbP5AccountDialog


class DbP5AccountDialog(QDialog):
    """Account switcher & saved-profile manager for the p5vod section."""

    account_switched = Signal(object)
    accounts_changed = Signal()
    # Coin-farming progress marshalled from the worker thread:
    # (attempt index, total requested, successful draws so far, estimated coins).
    farm_progress = Signal(int, int, int, int)

    def __init__(self, client: Any, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("dbP5AccountDialog")
        self.setWindowTitle("账号管理")
        self.setMinimumSize(500, 420)
        self.resize(540, 460)
        apply_studio_chrome(self, animate=True)

        self._client = client
        self._current_info: Any = None
        self._worker: FnWorker | None = None
        self._req_seq: int = 0
        self._farm_worker: FnWorker | None = None
        self._farm_stop_ev: threading.Event | None = None
        self._farm_seq: int = 0
        self._farm_running: bool = False
        self._shut: bool = False
        self._unbind_theme: Callable[[], None] | None = None

        self._build_ui()
        self.farm_progress.connect(self._on_farm_progress)
        _bind_theme_changed(self, "apply_theme")
        self.apply_theme()
        self.reload()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(12)

        # Header
        hdr = QHBoxLayout()
        hdr.setContentsMargins(0, 0, 0, 0)
        hdr.setSpacing(8)
        title_box = QVBoxLayout()
        title_box.setContentsMargins(0, 0, 0, 0)
        title_box.setSpacing(2)

        self.title_lbl = QLabel("账号管理", self)
        self.title_lbl.setTextFormat(Qt.PlainText)
        self.title_lbl.setProperty("role", "title")
        self.summary_lbl = QLabel("当前账号：未连接", self)
        self.summary_lbl.setTextFormat(Qt.PlainText)
        self.summary_lbl.setProperty("role", "muted")
        title_box.addWidget(self.title_lbl)
        title_box.addWidget(self.summary_lbl)
        hdr.addLayout(title_box, 1)

        self.new_guest_btn = QPushButton("新建游客", self)
        self.new_guest_btn.setObjectName("dbP5DlgGuestBtn")
        self.new_guest_btn.setProperty("tier", "subtle")
        self.new_guest_btn.setAutoDefault(False)
        self.new_guest_btn.setFixedHeight(30)
        self.new_guest_btn.setCursor(Qt.PointingHandCursor)
        self.new_guest_btn.setToolTip("新建随机游客账号")
        self.new_guest_btn.setAccessibleName("新建游客")
        self.new_guest_btn.clicked.connect(self._on_new_guest)
        hdr.addWidget(self.new_guest_btn, 0, Qt.AlignVCenter)

        self.refresh_balance_btn = QPushButton("刷新余额", self)
        self.refresh_balance_btn.setObjectName("dbP5DlgBalanceBtn")
        self.refresh_balance_btn.setProperty("tier", "subtle")
        self.refresh_balance_btn.setAutoDefault(False)
        self.refresh_balance_btn.setFixedHeight(30)
        self.refresh_balance_btn.setCursor(Qt.PointingHandCursor)
        self.refresh_balance_btn.setToolTip("刷新账号余额")
        self.refresh_balance_btn.setAccessibleName("刷新余额")
        self.refresh_balance_btn.clicked.connect(self._on_refresh_balance)
        hdr.addWidget(self.refresh_balance_btn, 0, Qt.AlignVCenter)

        root.addLayout(hdr)

        # Switch / bind by identifier card
        switch_card = StudioCard(self, padding=(12, 10, 12, 10), spacing=6)
        switch_card.setObjectName("dbP5SwitchCard")
        slay = switch_card.body_layout()
        self.input_title_lbl = QLabel("切换或导入账号标识（至少 12 位）", switch_card)
        self.input_title_lbl.setTextFormat(Qt.PlainText)
        self.input_title_lbl.setProperty("role", "section")
        slay.addWidget(self.input_title_lbl)

        input_row = QHBoxLayout()
        input_row.setContentsMargins(0, 0, 0, 0)
        input_row.setSpacing(8)

        self.oauth_edit = QLineEdit(switch_card)
        self.oauth_edit.setObjectName("dbP5OauthEdit")
        self.oauth_edit.setPlaceholderText("")
        self.oauth_edit.setAccessibleName("输入账号标识")
        self.oauth_edit.setFixedHeight(32)
        self.oauth_edit.returnPressed.connect(self._on_switch_input)
        input_row.addWidget(self.oauth_edit, 1)

        self.switch_btn = QPushButton("切换账号", switch_card)
        self.switch_btn.setObjectName("dbP5DlgSwitchBtn")
        self.switch_btn.setProperty("tier", "primary")
        self.switch_btn.setAutoDefault(False)
        self.switch_btn.setFixedHeight(32)
        self.switch_btn.setCursor(Qt.PointingHandCursor)
        self.switch_btn.setToolTip("切换到输入的账号")
        self.switch_btn.setAccessibleName("切换账号")
        self.switch_btn.clicked.connect(self._on_switch_input)
        input_row.addWidget(self.switch_btn)
        slay.addLayout(input_row)

        self.status_lbl = QLabel("", switch_card)
        self.status_lbl.setObjectName("dbP5DlgStatusLabel")
        self.status_lbl.setTextFormat(Qt.PlainText)
        self.status_lbl.setWordWrap(True)
        self.status_lbl.setProperty("role", "muted")
        self.status_lbl.hide()
        slay.addWidget(self.status_lbl)
        root.addWidget(switch_card)

        # Coin-farming card (lottery draws against the signed-in account)
        farm_card = StudioCard(self, padding=(12, 10, 12, 10), spacing=6)
        farm_card.setObjectName("dbP5FarmCard")
        flay = farm_card.body_layout()
        self.farm_title_lbl = QLabel("刷币", farm_card)
        self.farm_title_lbl.setTextFormat(Qt.PlainText)
        self.farm_title_lbl.setProperty("role", "section")
        flay.addWidget(self.farm_title_lbl)

        farm_row = QHBoxLayout()
        farm_row.setContentsMargins(0, 0, 0, 0)
        farm_row.setSpacing(8)

        self.farm_count_lbl = QLabel("次数", farm_card)
        self.farm_count_lbl.setTextFormat(Qt.PlainText)
        self.farm_count_lbl.setProperty("role", "muted")
        farm_row.addWidget(self.farm_count_lbl)

        self.farm_spin = QSpinBox(farm_card)
        self.farm_spin.setObjectName("dbP5FarmSpin")
        self.farm_spin.setRange(1, 100000)
        self.farm_spin.setValue(100)
        self.farm_spin.setFixedHeight(32)
        self.farm_spin.setMinimumWidth(88)
        self.farm_spin.setFont(mono_font(9.0))
        self.farm_spin.setToolTip("连续抽奖的次数")
        self.farm_spin.setAccessibleName("刷币次数")
        farm_row.addWidget(self.farm_spin, 1)

        self.farm_start_btn = QPushButton("开始刷币", farm_card)
        self.farm_start_btn.setObjectName("dbP5FarmStartBtn")
        self.farm_start_btn.setProperty("tier", "primary")
        self.farm_start_btn.setAutoDefault(False)
        self.farm_start_btn.setFixedHeight(32)
        self.farm_start_btn.setCursor(Qt.PointingHandCursor)
        self.farm_start_btn.setToolTip("开始连续刷币")
        self.farm_start_btn.setAccessibleName("开始刷币")
        self.farm_start_btn.clicked.connect(self._on_start_farm)
        farm_row.addWidget(self.farm_start_btn)

        self.farm_stop_btn = QPushButton("停止", farm_card)
        self.farm_stop_btn.setObjectName("dbP5FarmStopBtn")
        self.farm_stop_btn.setProperty("tier", "subtle")
        self.farm_stop_btn.setAutoDefault(False)
        self.farm_stop_btn.setFixedHeight(32)
        self.farm_stop_btn.setEnabled(False)
        self.farm_stop_btn.setCursor(Qt.PointingHandCursor)
        self.farm_stop_btn.setToolTip("停止当前刷币")
        self.farm_stop_btn.setAccessibleName("停止")
        self.farm_stop_btn.clicked.connect(self._on_stop_farm)
        farm_row.addWidget(self.farm_stop_btn)
        flay.addLayout(farm_row)

        self.farm_hint_lbl = QLabel("每抽成功约 +200 币，结束后核对实际余额变化。", farm_card)
        self.farm_hint_lbl.setTextFormat(Qt.PlainText)
        self.farm_hint_lbl.setWordWrap(True)
        self.farm_hint_lbl.setProperty("role", "muted")
        flay.addWidget(self.farm_hint_lbl)

        self.farm_status_lbl = QLabel("", farm_card)
        self.farm_status_lbl.setObjectName("dbP5FarmStatusLabel")
        self.farm_status_lbl.setTextFormat(Qt.PlainText)
        self.farm_status_lbl.setWordWrap(True)
        self.farm_status_lbl.setProperty("role", "muted")
        self.farm_status_lbl.hide()
        flay.addWidget(self.farm_status_lbl)
        root.addWidget(farm_card)

        # Saved accounts list
        self.saved_title_lbl = QLabel("已保存账号", self)
        self.saved_title_lbl.setTextFormat(Qt.PlainText)
        self.saved_title_lbl.setProperty("role", "section")
        root.addWidget(self.saved_title_lbl)

        self._scroll = QScrollArea(self)
        self._scroll.setObjectName("dbP5AccountScroll")
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._list_host = QWidget(self._scroll)
        self._list_host.setObjectName("dbP5AccountListHost")
        self._list_lay = QVBoxLayout(self._list_host)
        self._list_lay.setContentsMargins(0, 0, 4, 4)
        self._list_lay.setSpacing(6)
        self._scroll.setWidget(self._list_host)
        root.addWidget(self._scroll, 1)

        # Footer
        foot = QHBoxLayout()
        foot.setContentsMargins(0, 0, 0, 0)
        foot.addStretch(1)
        self.close_btn = QPushButton("完成", self)
        self.close_btn.setObjectName("dbP5DlgCloseBtn")
        self.close_btn.setAutoDefault(False)
        self.close_btn.setFixedHeight(32)
        self.close_btn.setCursor(Qt.PointingHandCursor)
        self.close_btn.setToolTip("关闭账号管理")
        self.close_btn.clicked.connect(self.accept)
        foot.addWidget(self.close_btn)
        root.addLayout(foot)

    def apply_theme(self) -> None:
        if self._shut:
            return
        t = studio_theme.token
        bg_c = studio_theme.color("bg")
        card_c = studio_theme.color("card")
        card2_c = studio_theme.color("card2")
        inp_c = studio_theme.color("input")
        hov_c = studio_theme.color("hover")
        acc_c = studio_theme.color("accent")
        acc_hov_c = studio_theme.color("accent_hover")
        border_tok = t("border")
        divider_tok = t("divider")

        text_bg_c = _ensure_wcag_contrast(studio_theme.color("text"), bg_c, 4.5)
        muted_bg_c = _ensure_wcag_contrast(studio_theme.color("muted"), bg_c, 4.5)
        text_card_c = _ensure_wcag_contrast(studio_theme.color("text"), card_c, 4.5)
        muted_card_c = _ensure_wcag_contrast(studio_theme.color("muted"), card_c, 4.5)
        text_card2_c = _ensure_wcag_contrast(studio_theme.color("text"), card2_c, 4.5)
        text_inp_c = _ensure_wcag_contrast(studio_theme.color("text"), inp_c, 4.5)
        text_hov_c = _ensure_wcag_contrast(studio_theme.color("text"), hov_c, 4.5)
        err_card_c = _ensure_wcag_contrast(studio_theme.color("err"), card_c, 4.5)
        ok_card_c = _ensure_wcag_contrast(studio_theme.color("ok"), card_c, 4.5)
        pri_fg_c = _ensure_wcag_contrast(studio_theme.color("accent_fg"), acc_c, 4.5)
        pri_hov_fg_c = _ensure_wcag_contrast(studio_theme.color("accent_fg"), acc_hov_c, 4.5)

        self.setStyleSheet(
            f"QDialog#dbP5AccountDialog {{ background: {bg_c.name()}; color: {text_bg_c.name()}; }}"
            f"QWidget#dbP5AccountListHost {{ background: transparent; }}"
            f"QScrollArea#dbP5AccountScroll {{ background: transparent; border: none; }}"
            f"QFrame#dbP5SwitchCard, QFrame#dbP5FarmCard, QFrame#dbP5AccountGroup {{"
            f" background: {card_c.name()}; border: 1px solid {border_tok}; border-radius: 10px; }}"
            f"QFrame[dbP5AccountRow=\"true\"] {{"
            f" background: transparent; border: none; border-bottom: 1px solid {divider_tok}; }}"
            f"QFrame[dbP5AccountRow=\"true\"][lastRow=\"true\"] {{ border-bottom: none; }}"
            f"QLineEdit#dbP5OauthEdit {{"
            f" background: {inp_c.name()}; color: {text_inp_c.name()};"
            f" border: 1px solid {border_tok}; border-radius: 7px; padding: 0px 10px; }}"
            f"QLineEdit#dbP5OauthEdit:focus {{ border-color: {acc_c.name()}; }}"
            f"QSpinBox#dbP5FarmSpin {{"
            f" background: {inp_c.name()}; color: {text_inp_c.name()};"
            f" border: 1px solid {border_tok}; border-radius: 7px; padding: 0px 6px; }}"
            f"QSpinBox#dbP5FarmSpin:focus {{ border-color: {acc_c.name()}; }}"
            f"QPushButton {{"
            f" background: {card2_c.name()}; color: {text_card2_c.name()};"
            f" border: 1px solid {border_tok}; border-radius: 7px; padding: 4px 12px; font-weight: 500; }}"
            f"QPushButton:hover {{ background: {hov_c.name()}; color: {text_hov_c.name()}; }}"
            f"QPushButton[tier=\"primary\"] {{"
            f" background: {acc_c.name()}; color: {pri_fg_c.name()}; border: 1px solid {acc_c.name()}; font-weight: 600; }}"
            f"QPushButton[tier=\"primary\"]:hover {{"
            f" background: {acc_hov_c.name()}; color: {pri_hov_fg_c.name()}; border-color: {acc_hov_c.name()}; }}"
            f"QPushButton[tier=\"subtle\"] {{"
            f" background: {card2_c.name()}; color: {text_card2_c.name()}; border: 1px solid {border_tok}; }}"
            f"QPushButton[tier=\"subtle\"]:hover {{ background: {hov_c.name()}; color: {text_hov_c.name()}; }}"
            f"QLabel {{ color: {text_bg_c.name()}; background: transparent; }}"
            f"QFrame#dbP5SwitchCard QLabel, QFrame#dbP5FarmCard QLabel, QFrame#dbP5AccountGroup QLabel {{ color: {text_card_c.name()}; }}"
            f"QLabel[role=\"muted\"] {{ color: {muted_bg_c.name()}; }}"
            f"QFrame#dbP5SwitchCard QLabel[role=\"muted\"], QFrame#dbP5FarmCard QLabel[role=\"muted\"], QFrame#dbP5AccountGroup QLabel[role=\"muted\"] {{"
            f" color: {muted_card_c.name()}; }}"
            f"QLabel[role=\"err\"] {{ color: {err_card_c.name()}; font-weight: 600; }}"
            f"QLabel[role=\"ok\"] {{ color: {ok_card_c.name()}; font-weight: 600; }}"
        )

    def set_current_account(self, info: Any) -> None:
        self._current_info = info
        self.summary_lbl.setText(_format_account_summary(info))

    def _set_status(self, text: str, *, role: str = "muted") -> None:
        clean = str(text or "").strip()
        self.status_lbl.setText(clean)
        self.status_lbl.setProperty("role", role)
        st = self.status_lbl.style()
        if st is not None:
            st.unpolish(self.status_lbl)
            st.polish(self.status_lbl)
        self.status_lbl.setVisible(bool(clean))

    def _set_busy(self, busy: bool) -> None:
        for btn in (self.switch_btn, self.new_guest_btn, self.refresh_balance_btn):
            btn.setEnabled(not busy)
        self.oauth_edit.setEnabled(not busy)

    def reload(self) -> None:
        if self._shut:
            return
        clear_layout_safely(self._list_lay)
        accounts: list[Any] = []
        list_fn = getattr(self._client, "list_saved_accounts", None)
        if callable(list_fn):
            try:
                accounts = list(list_fn() or ())
            except Exception as exc:  # noqa: BLE001
                self._set_status(redact_log_text(str(exc)), role="err")
                accounts = []

        cur_acct = getattr(self._client, "current_account", None)
        active_oauth = str(
            getattr(self._current_info, "oauth_id", "")
            or getattr(cur_acct, "oauth_id", "")
            or getattr(self._client, "current_oauth", "")
            or ""
        ).strip()
        if self._current_info is None and cur_acct is not None:
            self._current_info = cur_acct
        elif self._current_info is None and active_oauth:
            match = next((a for a in accounts if str(getattr(a, "oauth_id", "") or "").strip() == active_oauth), None)
            if match is not None:
                self._current_info = match
        self.summary_lbl.setText(_format_account_summary(self._current_info))

        if not accounts:
            empty_lbl = QLabel("暂无已保存账号，点击上方「新建游客」或输入标识切换。", self._list_host)
            empty_lbl.setTextFormat(Qt.PlainText)
            empty_lbl.setWordWrap(True)
            empty_lbl.setProperty("role", "muted")
            self._list_lay.addWidget(empty_lbl)
            self._list_lay.addStretch(1)
            return

        group = QFrame(self._list_host)
        group.setObjectName("dbP5AccountGroup")
        glay = QVBoxLayout(group)
        glay.setContentsMargins(0, 0, 0, 0)
        glay.setSpacing(0)
        last_idx = len(accounts) - 1
        for idx, acct in enumerate(accounts):
            glay.addWidget(self._build_account_row(acct, group, active_oauth=active_oauth, is_last=(idx == last_idx)))
        self._list_lay.addWidget(group)
        self._list_lay.addStretch(1)

    def _build_account_row(
        self,
        acct: Any,
        parent: QWidget,
        *,
        active_oauth: str,
        is_last: bool,
    ) -> QFrame:
        oauth_id = str(getattr(acct, "oauth_id", "") or "").strip()
        nickname = str(getattr(acct, "nickname", "") or "").strip() or (
            f"游客_{oauth_id[:4]}" if len(oauth_id) >= 4 else "游客"
        )
        coin = int(getattr(acct, "coin", 0) or 0)
        is_active = bool(oauth_id and oauth_id == active_oauth)

        row = QFrame(parent)
        row.setProperty("dbP5AccountRow", True)
        row.setProperty("lastRow", bool(is_last))
        row.setMinimumHeight(46)
        lay = QHBoxLayout(row)
        lay.setContentsMargins(12, 6, 10, 6)
        lay.setSpacing(8)

        info_box = QVBoxLayout()
        info_box.setContentsMargins(0, 0, 0, 0)
        info_box.setSpacing(1)
        name_text = f"{nickname}（当前）" if is_active else nickname
        name_lbl = QLabel(name_text, row)
        name_lbl.setTextFormat(Qt.PlainText)
        meta_lbl = QLabel(f"标识：{_mask_ident(oauth_id)} · 余额 {coin} 币", row)
        meta_lbl.setTextFormat(Qt.PlainText)
        meta_lbl.setProperty("role", "muted")
        meta_lbl.setFont(mono_font(8.4))
        info_box.addWidget(name_lbl)
        info_box.addWidget(meta_lbl)
        lay.addLayout(info_box, 1)

        use_btn = QPushButton("当前" if is_active else "切换", row)
        use_btn.setAutoDefault(False)
        use_btn.setFixedHeight(28)
        use_btn.setEnabled(not is_active)
        use_btn.setCursor(Qt.PointingHandCursor)
        use_btn.setToolTip("当前使用中" if is_active else "切换到此账号")
        use_btn.clicked.connect(lambda _c=False, oid=oauth_id: self._switch_to(oid))
        lay.addWidget(use_btn)

        del_btn = QPushButton("删除", row)
        del_btn.setAutoDefault(False)
        del_btn.setFixedHeight(28)
        del_btn.setCursor(Qt.PointingHandCursor)
        del_btn.setToolTip("移除本地保存记录")
        del_btn.clicked.connect(lambda _c=False, oid=oauth_id: self._remove_saved(oid))
        lay.addWidget(del_btn)

        return row

    def _cancel_worker(self) -> None:
        wk = self._worker
        self._worker = None
        if wk is not None:
            disconnect_all(wk.done)
            wk.cancel()
            release(wk)

    def _run_async(self, busy_text: str, fn: Callable[[], Any], *, emit_switch: bool) -> None:
        if self._shut or self._farm_running:
            return
        self._cancel_worker()
        self._req_seq += 1
        seq = self._req_seq
        self._set_busy(True)
        self._set_status(busy_text, role="muted")

        def _work(stop: Callable[[], bool]) -> Any:
            if stop():
                return None
            return fn()

        worker = FnWorker(_work, abandon=True)
        self._worker = worker
        QObject.connect(
            worker,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, wk=worker, s=seq, sw=emit_switch: self._on_async_done(wk, s, sw, res, err),
            Qt.QueuedConnection,
        )
        worker.start()

    def _on_async_done(self, worker: FnWorker, seq: int, emit_switch: bool, res: Any, err: Any) -> None:
        if self._worker is worker:
            self._worker = None
        disconnect_all(worker.done)
        release(worker)
        if self._shut or seq != self._req_seq:
            return
        self._set_busy(False)
        if err is not None:
            self._set_status(f"操作失败：{redact_log_text(str(err))}", role="err")
            return
        if res is not None:
            self._current_info = res
            self.summary_lbl.setText(_format_account_summary(res))
        self._set_status("账号状态已更新", role="ok")
        self.reload()
        self.accounts_changed.emit()
        if emit_switch and res is not None:
            self.account_switched.emit(res)

    def _on_switch_input(self) -> None:
        ident = self.oauth_edit.text().strip()
        if len(ident) < _MIN_OAUTH_LEN:
            self._set_status(f"账号标识长度至少 {_MIN_OAUTH_LEN} 位", role="err")
            return
        self._switch_to(ident)

    def _switch_to(self, oauth_id: str) -> None:
        ident = str(oauth_id or "").strip()
        if len(ident) < _MIN_OAUTH_LEN:
            self._set_status(f"账号标识长度至少 {_MIN_OAUTH_LEN} 位", role="err")
            return
        client = self._client
        self._run_async(
            "正在切换账号…",
            lambda: client.switch_account(ident),
            emit_switch=True,
        )

    def _on_new_guest(self) -> None:
        client = self._client
        self._run_async(
            "正在新建游客账号…",
            lambda: client.create_random_guest(),
            emit_switch=True,
        )

    def _on_refresh_balance(self) -> None:
        client = self._client
        self._run_async(
            "正在刷新账号余额…",
            lambda: client.refresh_account(),
            emit_switch=False,
        )

    def _remove_saved(self, oauth_id: str) -> None:
        rem_fn = getattr(self._client, "remove_saved_account", None)
        if not callable(rem_fn):
            return
        try:
            removed = bool(rem_fn(oauth_id))
        except Exception as exc:  # noqa: BLE001
            self._set_status(redact_log_text(str(exc)), role="err")
            return
        if removed:
            if getattr(self._current_info, "oauth_id", "") == oauth_id:
                self._current_info = getattr(self._client, "current_account", None)
            self._set_status("已移除本地保存记录", role="muted")
            self.reload()
            self.accounts_changed.emit()

    # ---- coin farming (lottery draws on the signed-in account) ------------

    def _set_farm_status(self, text: str, *, role: str = "muted") -> None:
        clean = str(text or "").strip()
        self.farm_status_lbl.setText(clean)
        self.farm_status_lbl.setProperty("role", role)
        st = self.farm_status_lbl.style()
        if st is not None:
            st.unpolish(self.farm_status_lbl)
            st.polish(self.farm_status_lbl)
        self.farm_status_lbl.setVisible(bool(clean))

    def _set_farm_running_ui(self, running: bool) -> None:
        self._farm_running = bool(running)
        self.farm_start_btn.setEnabled(not running)
        self.farm_stop_btn.setEnabled(running)
        self.farm_spin.setEnabled(not running)
        for btn in (self.switch_btn, self.new_guest_btn, self.refresh_balance_btn):
            btn.setEnabled(not running)
        self.oauth_edit.setEnabled(not running)

    def _cancel_farm_worker(self) -> None:
        ev = self._farm_stop_ev
        self._farm_stop_ev = None
        if ev is not None:
            ev.set()
        wk = self._farm_worker
        self._farm_worker = None
        self._farm_running = False
        if wk is not None:
            disconnect_all(wk.done)
            wk.cancel()
            release(wk)

    def _on_start_farm(self) -> None:
        if self._shut or self._farm_worker is not None or self._worker is not None:
            return
        times = max(1, int(self.farm_spin.value()))
        client = self._client
        self._farm_seq += 1
        seq = self._farm_seq
        cancel_ev = threading.Event()
        self._farm_stop_ev = cancel_ev

        def _work(stop: Callable[[], bool]) -> Any:
            from ...core.vhub_p5_farm import farm_coins

            def _progress(i: int, total: int, ok: int, est: int) -> None:
                if not self._shut and _qt_valid(self):
                    self.farm_progress.emit(int(i), int(total), int(ok), int(est))

            return farm_coins(client, times, progress=_progress, stop=lambda: stop() or cancel_ev.is_set())

        worker = FnWorker(_work, abandon=True)
        self._farm_worker = worker
        QObject.connect(
            worker,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, wk=worker, s=seq: self._on_farm_done(wk, s, res, err),
            Qt.QueuedConnection,
        )
        self._set_farm_running_ui(True)
        self._set_farm_status(f"正在刷币：共 {times} 次…")
        worker.start()

    def _on_stop_farm(self) -> None:
        wk = self._farm_worker
        if wk is None:
            return
        ev = self._farm_stop_ev
        if ev is not None:
            ev.set()
        self.farm_stop_btn.setEnabled(False)
        self._set_farm_status("正在停止，等待当前请求返回…")

    def _on_farm_progress(self, i: int, total: int, ok: int, est: int) -> None:
        if self._shut:
            return
        lbl = getattr(self, "farm_status_lbl", None)
        if lbl is None:
            return
        lbl.setText(f"刷币中 {i}/{total} · 成功 {ok} · 约 +{est} 币")

    @staticmethod
    def _format_farm_summary(res: Any) -> str:
        parts = [f"成功 {int(getattr(res, 'ok', 0))}/{int(getattr(res, 'times', 0))} 次"]
        failed = int(getattr(res, "failed", 0) or 0)
        if failed:
            parts.append(f"跳过失败 {failed} 次")
        est = int(getattr(res, "estimated_gain", 0) or 0)
        parts.append(f"预计 +{est} 币")
        delta = int(getattr(res, "actual_delta", 0) or 0)
        if delta:
            sign = "+" if delta > 0 else ""
            parts.append(f"余额实际 {sign}{delta}")
        return " · ".join(parts)

    def _on_farm_done(self, worker: FnWorker, seq: int, res: Any, err: Any) -> None:
        if self._farm_worker is worker:
            self._farm_worker = None
            self._farm_stop_ev = None
        disconnect_all(worker.done)
        release(worker)
        was_running = self._farm_running
        self._set_farm_running_ui(False)
        if self._shut or seq != self._farm_seq or not was_running:
            return
        if err is not None:
            self._set_farm_status(f"刷币中断：{redact_log_text(str(err))}", role="err")
            return
        if res is None:
            self._set_farm_status("已停止", role="muted")
            return
        summary = self._format_farm_summary(res)
        error = str(getattr(res, "error", "") or "").strip()
        stopped_early = bool(getattr(res, "stopped_early", False))
        if error:
            self._set_farm_status(f"{summary} · {error}", role="err")
        elif stopped_early:
            self._set_farm_status(f"已提前停止 · {summary}", role="muted")
        else:
            self._set_farm_status(summary, role="ok")
        self.reload()
        self.accounts_changed.emit()

    def shutdown(self) -> None:
        if self._shut:
            return
        self._shut = True
        self._cancel_worker()
        self._cancel_farm_worker()
        unbind = getattr(self, "_unbind_theme", None)
        self._unbind_theme = None
        if callable(unbind):
            unbind()

    def reject(self) -> None:  # noqa: N802
        self._cancel_worker()
        self._cancel_farm_worker()
        super().reject()

    def accept(self) -> None:  # noqa: N802
        self._cancel_worker()
        self._cancel_farm_worker()
        super().accept()

    def closeEvent(self, event) -> None:  # noqa: N802
        self._cancel_worker()
        self._cancel_farm_worker()
        super().closeEvent(event)


# --------------------------------------------------------------------------- DbP5VodSection


class DbP5VodSection(DbSectionPage):
    """Portal section page for dedicated streaming catalog playback (p5vod)."""

    section_key = KEY

    _stream_resolve_outcome = Signal(int, object, str, str, object)
    _cache_event = Signal(str, object)

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        host: QWidget | None = None,
        client: Any = None,
        player_bridge: VhubPlayerBridge | None = None,
        cache_manager: Any = None,
    ):
        super().__init__(parent)
        self.setObjectName("dbP5Section")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self._host = host
        self._client: Any = client
        self._owns_client: bool = False
        self._account_info: Any = None
        self._account_dialog: DbP5AccountDialog | None = None
        self._unbind_theme: Callable[[], None] | None = None
        self._cache_manager_override: Any = cache_manager
        self._unbind_cache_listener: Callable[[], None] | None = None
        self._ctx_menu: QMenu | None = None
        self._cache_dialog: Any = None
        self._cache_dialog_connected: bool = False
        self._purchased_cache_worker: FnWorker | None = None
        self._purchased_cache_seq: int = 0
        self._last_online_stream: tuple[Any, Any, bool] | None = None

        self._mode: str = "all"
        self._query: str = ""
        self._page: int = 1
        self._total_pages: int = 1
        self._total_count: int = 0
        self._has_next: bool = False
        self._first_enter: bool = True
        self._entered: bool = False
        self._interrupted_query: tuple[str, str, int] | None = None

        self._catalog_worker: FnWorker | None = None
        self._catalog_seq: int = 0
        self._append_worker: FnWorker | None = None
        self._append_seq: int = 0
        self._append_target_page: int = 0
        self._append_query_sig: tuple[str, str] | None = None
        self._in_flight_append_page: int | None = None
        self._loaded_pages: set[int] = set()
        self._seen_item_ids: set[str] = set()
        self._seen_item_urls: set[str] = set()
        self._list_commit_guard: bool = False
        self._empty_append_streak: int = 0
        self._cached_card_keys: set[str] = set()
        self._account_worker: FnWorker | None = None
        self._account_seq: int = 0
        self._stream_seq: int = 0
        self._resolving_item: VhubVideoItem | None = None
        self._resolving_started_at: float = 0.0
        self._search_history = EphemeralSearchHistory(max_items=8)
        self._retry_action: Callable[[], None] = self._load_catalog
        self._empty_action: Callable[[], None] = self._load_catalog

        self._scroll_cover_timer = QTimer(self)
        self._scroll_cover_timer.setSingleShot(True)
        self._scroll_cover_timer.setInterval(_SCROLL_COVER_THROTTLE_MS)
        self._scroll_cover_timer.timeout.connect(self._on_scroll_cover_timeout)

        self._resolve_watchdog = QTimer(self)
        self._resolve_watchdog.setSingleShot(True)
        self._resolve_watchdog.setInterval(_RESOLVE_WATCHDOG_MS)
        self._resolve_watchdog.timeout.connect(self._on_resolve_watchdog_timeout)

        self._cache_badge_timer = QTimer(self)
        self._cache_badge_timer.setSingleShot(True)
        self._cache_badge_timer.setInterval(_CACHE_BADGE_DEBOUNCE_MS)
        self._cache_badge_timer.timeout.connect(self._on_cache_badge_timer)

        self._stream_resolve_outcome.connect(self._on_stream_resolve_outcome, Qt.QueuedConnection)
        self._cache_event.connect(self._on_cache_event, Qt.QueuedConnection)

        self.player_bridge = (
            player_bridge if player_bridge is not None else VhubPlayerBridge(host=host, parent=self)
        )
        self.player_bridge.resolve_item_requested.connect(self._on_player_resolve_requested)
        if hasattr(self.player_bridge, "player_closed"):
            self.player_bridge.player_closed.connect(self._on_player_closed)
        if hasattr(self.player_bridge, "playback_started"):
            self.player_bridge.playback_started.connect(self._on_bridge_playback_started)
        set_cache_opts = getattr(self.player_bridge, "set_cache_options", None)
        if callable(set_cache_opts):
            try:
                set_cache_opts(section_key=KEY, cover_fetcher_factory=self._make_cover_fetcher)
            except Exception:  # noqa: BLE001
                pass

        self.covers = PictureQueue(
            self._fetch_cover,
            limit=12,
            budget=48 << 20,
            size=(640, 360),
            parent=self,
        )
        self.covers.ready.connect(self._on_cover_ready)

        self._build_ui()
        self._sync_controls_from_client(initial=True)
        self._bind_cache_listener()
        self.refresh_cache_dir_hint()
        self._refresh_cache_queue_badge()
        _bind_theme_changed(self, "apply_theme")
        self.apply_theme()

    # ------------------------------------------------------------------ UI construction
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(14, 10, 14, 10)
        root.setSpacing(8)

        # Row 1: Account & Route strip
        self._account_strip = QFrame(self)
        self._account_strip.setObjectName("dbP5AccountStrip")
        self._account_strip.setFixedHeight(40)
        row1 = QHBoxLayout(self._account_strip)
        row1.setContentsMargins(10, 4, 8, 4)
        row1.setSpacing(6)

        self.account_label = QLabel("账号：未连接", self._account_strip)
        self.account_label.setObjectName("dbP5AccountLabel")
        self.account_label.setTextFormat(Qt.PlainText)
        self.account_label.setMinimumWidth(110)
        self.account_label.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        row1.addWidget(self.account_label, 1, Qt.AlignVCenter)

        self.account_btn = QPushButton("账号管理", self._account_strip)
        self.account_btn.setObjectName("dbP5AccountBtn")
        self.account_btn.setProperty("tier", "subtle")
        self.account_btn.setAutoDefault(False)
        self.account_btn.setFixedHeight(30)
        self.account_btn.setIconSize(QSize(13, 13))
        self.account_btn.setCursor(Qt.PointingHandCursor)
        self.account_btn.setToolTip("切换或管理账号")
        self.account_btn.setAccessibleName("账号管理")
        self.account_btn.clicked.connect(self.open_account_dialog)
        row1.addWidget(self.account_btn, 0, Qt.AlignVCenter)

        self.guest_btn = QPushButton("新建游客", self._account_strip)
        self.guest_btn.setObjectName("dbP5GuestBtn")
        self.guest_btn.setProperty("tier", "subtle")
        self.guest_btn.setAutoDefault(False)
        self.guest_btn.setFixedHeight(30)
        self.guest_btn.setIconSize(QSize(13, 13))
        self.guest_btn.setCursor(Qt.PointingHandCursor)
        self.guest_btn.setToolTip("新建随机游客账号")
        self.guest_btn.setAccessibleName("新建游客")
        self.guest_btn.clicked.connect(self._on_create_guest)
        row1.addWidget(self.guest_btn, 0, Qt.AlignVCenter)

        self.balance_btn = QPushButton("刷新余额", self._account_strip)
        self.balance_btn.setObjectName("dbP5BalanceBtn")
        self.balance_btn.setProperty("tier", "subtle")
        self.balance_btn.setAutoDefault(False)
        self.balance_btn.setFixedHeight(30)
        self.balance_btn.setIconSize(QSize(13, 13))
        self.balance_btn.setCursor(Qt.PointingHandCursor)
        self.balance_btn.setToolTip("刷新账号余额")
        self.balance_btn.setAccessibleName("刷新余额")
        self.balance_btn.clicked.connect(self._on_refresh_balance)
        row1.addWidget(self.balance_btn, 0, Qt.AlignVCenter)

        self.host_combo = QComboBox(self._account_strip)
        self.host_combo.setObjectName("dbP5HostCombo")
        self.host_combo.setFixedHeight(30)
        self.host_combo.setMinimumWidth(84)
        self.host_combo.setMaximumWidth(108)
        self.host_combo.setCursor(Qt.PointingHandCursor)
        self.host_combo.setToolTip("切换接口线路")
        self.host_combo.setAccessibleName("接口线路")
        self.host_combo.currentIndexChanged.connect(self._on_host_changed)
        row1.addWidget(self.host_combo, 0, Qt.AlignVCenter)

        self.auto_unlock_btn = QPushButton("余额自动买", self._account_strip)
        self.auto_unlock_btn.setObjectName("dbP5AutoUnlockBtn")
        self.auto_unlock_btn.setCheckable(True)
        self.auto_unlock_btn.setChecked(False)
        self.auto_unlock_btn.setAutoDefault(False)
        self.auto_unlock_btn.setFixedHeight(30)
        self.auto_unlock_btn.setIconSize(QSize(13, 13))
        self.auto_unlock_btn.setCursor(Qt.PointingHandCursor)
        self.auto_unlock_btn.setToolTip("余额充足时自动解锁")
        self.auto_unlock_btn.setAccessibleName("余额自动买")
        self.auto_unlock_btn.toggled.connect(self._on_auto_unlock_toggled)
        row1.addWidget(self.auto_unlock_btn, 0, Qt.AlignVCenter)

        root.addWidget(self._account_strip)

        # Row 2: Mode pills + Search + Refresh
        row2 = QHBoxLayout()
        row2.setContentsMargins(0, 0, 0, 0)
        row2.setSpacing(8)

        self.mode_seg = PillSegment(list(_MODE_ITEMS), self)
        self.mode_seg.setFixedHeight(32)
        for seg_btn in self.mode_seg._buttons.values():
            seg_btn.setMinimumHeight(24)
            seg_btn.setFixedHeight(26)
        self.mode_seg.changed.connect(self._on_mode_changed)
        row2.addWidget(self.mode_seg, 0, Qt.AlignVCenter)

        row2.addStretch(1)

        self._search_box = QFrame(self)
        self._search_box.setObjectName("cinemaSearchBox")
        self._search_box.setFixedHeight(32)
        self._search_box.setMinimumWidth(240)
        self._search_box.setMaximumWidth(420)
        s_lay = QHBoxLayout(self._search_box)
        s_lay.setContentsMargins(2, 1, 2, 1)
        s_lay.setSpacing(2)

        self.search_edit = QLineEdit(self._search_box)
        self.search_edit.setObjectName("dbP5SearchInput")
        self.search_edit.setPlaceholderText("")
        self.search_edit.setAccessibleName("搜索专线视频")
        self.search_edit.setFixedHeight(28)
        self._search_icon_action = self.search_edit.addAction(
            studio_theme.icon("search", "subtle", 14),
            QLineEdit.LeadingPosition,
        )
        self.search_edit.returnPressed.connect(self._on_search)
        self.search_edit.textChanged.connect(self._on_search_text_changed)
        s_lay.addWidget(self.search_edit, 1)

        self.clear_search_btn = QPushButton("", self._search_box)
        self.clear_search_btn.setObjectName("dbP5ClearSearchBtn")
        self.clear_search_btn.setProperty("tier", "ghost")
        self.clear_search_btn.setAutoDefault(False)
        self.clear_search_btn.setFixedSize(24, 24)
        self.clear_search_btn.setIconSize(QSize(12, 12))
        self.clear_search_btn.setCursor(Qt.PointingHandCursor)
        self.clear_search_btn.setToolTip("清空搜索词")
        self.clear_search_btn.setAccessibleName("清空搜索词")
        self.clear_search_btn.clicked.connect(self._on_clear_search)
        self.clear_search_btn.hide()
        s_lay.addWidget(self.clear_search_btn)

        self.search_btn = QPushButton("搜索", self._search_box)
        self.search_btn.setObjectName("dbP5SearchBtn")
        self.search_btn.setProperty("tier", "primary")
        self.search_btn.setAutoDefault(False)
        self.search_btn.setFixedSize(56, 26)
        self.search_btn.setCursor(Qt.PointingHandCursor)
        self.search_btn.setToolTip("搜索当前片库")
        self.search_btn.setAccessibleName("搜索")
        self.search_btn.clicked.connect(self._on_search)
        s_lay.addWidget(self.search_btn)

        row2.addWidget(self._search_box, 0, Qt.AlignVCenter)

        self.refresh_btn = QPushButton(self)
        self.refresh_btn.setObjectName("dbP5RefreshBtn")
        self.refresh_btn.setProperty("tier", "ghost")
        self.refresh_btn.setAutoDefault(False)
        self.refresh_btn.setFixedSize(32, 32)
        self.refresh_btn.setIconSize(QSize(15, 15))
        self.refresh_btn.setCursor(Qt.PointingHandCursor)
        self.refresh_btn.setToolTip("刷新当前列表")
        self.refresh_btn.setAccessibleName("刷新当前列表")
        self.refresh_btn.clicked.connect(self._on_refresh)
        row2.addWidget(self.refresh_btn, 0, Qt.AlignVCenter)

        root.addLayout(row2)

        # Row 2b: Local cache & offline download toolbar (fits 940px cleanly)
        self._cache_strip = QFrame(self)
        self._cache_strip.setObjectName("dbP5CacheStrip")
        self._cache_strip.setFixedHeight(36)
        row_cache = QHBoxLayout(self._cache_strip)
        row_cache.setContentsMargins(10, 3, 8, 3)
        row_cache.setSpacing(6)

        self._cache_dir_label = ElidedLabel(self._cache_strip)
        self._cache_dir_label.setObjectName("dbP5CacheDirLabel")
        self._cache_dir_label.setMinimumWidth(110)
        self._cache_dir_label.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._cache_dir_label.set_full("缓存目录：默认")
        row_cache.addWidget(self._cache_dir_label, 1, Qt.AlignVCenter)

        self._cache_dir_btn = QPushButton("输出目录", self._cache_strip)
        self._cache_dir_btn.setObjectName("dbP5CacheDirBtn")
        self._cache_dir_btn.setProperty("tier", "subtle")
        self._cache_dir_btn.setAutoDefault(False)
        self._cache_dir_btn.setFixedHeight(28)
        self._cache_dir_btn.setIconSize(QSize(13, 13))
        self._cache_dir_btn.setCursor(Qt.PointingHandCursor)
        self._cache_dir_btn.setToolTip("选择本地缓存目录")
        self._cache_dir_btn.setAccessibleName("输出目录")
        self._cache_dir_btn.clicked.connect(self._on_pick_cache_dir)
        row_cache.addWidget(self._cache_dir_btn, 0, Qt.AlignVCenter)

        self._cache_page_btn = QPushButton("缓存本页", self._cache_strip)
        self._cache_page_btn.setObjectName("dbP5CachePageBtn")
        self._cache_page_btn.setProperty("tier", "subtle")
        self._cache_page_btn.setAutoDefault(False)
        self._cache_page_btn.setFixedHeight(28)
        self._cache_page_btn.setIconSize(QSize(13, 13))
        self._cache_page_btn.setCursor(Qt.PointingHandCursor)
        self._cache_page_btn.setToolTip("缓存当前页全部视频")
        self._cache_page_btn.setAccessibleName("缓存本页")
        self._cache_page_btn.clicked.connect(self._on_cache_current_page)
        row_cache.addWidget(self._cache_page_btn, 0, Qt.AlignVCenter)

        self._cache_purchased_btn = QPushButton("补缓存已购", self._cache_strip)
        self._cache_purchased_btn.setObjectName("dbP5CachePurchasedBtn")
        self._cache_purchased_btn.setProperty("tier", "subtle")
        self._cache_purchased_btn.setAutoDefault(False)
        self._cache_purchased_btn.setFixedHeight(28)
        self._cache_purchased_btn.setIconSize(QSize(13, 13))
        self._cache_purchased_btn.setCursor(Qt.PointingHandCursor)
        self._cache_purchased_btn.setToolTip("补缓存未缓存已购视频")
        self._cache_purchased_btn.setAccessibleName("补缓存已购")
        self._cache_purchased_btn.clicked.connect(self._on_cache_purchased)
        row_cache.addWidget(self._cache_purchased_btn, 0, Qt.AlignVCenter)

        self._cache_queue_btn = QPushButton("缓存队列", self._cache_strip)
        self._cache_queue_btn.setObjectName("dbP5CacheQueueBtn")
        self._cache_queue_btn.setProperty("tier", "subtle")
        self._cache_queue_btn.setAutoDefault(False)
        self._cache_queue_btn.setFixedHeight(28)
        self._cache_queue_btn.setIconSize(QSize(13, 13))
        self._cache_queue_btn.setCursor(Qt.PointingHandCursor)
        self._cache_queue_btn.setToolTip("打开本地缓存队列")
        self._cache_queue_btn.setAccessibleName("缓存队列")
        self._cache_queue_btn.clicked.connect(self._on_open_cache_queue)
        row_cache.addWidget(self._cache_queue_btn, 0, Qt.AlignVCenter)

        root.addWidget(self._cache_strip)

        # Ephemeral search history bar (RAM-only, zero disk persistence)
        self.history_bar = SearchHistoryBar(
            self,
            label_text="本次搜索：",
            max_visible=8,
            compact=True,
        )
        self.history_bar.bind_callbacks(
            load_fn=lambda: self._search_history.list_recent(limit=8),
            on_select=self._on_history_selected,
            remove_fn=self._remove_history,
            clear_fn=self._clear_history,
        )
        root.addWidget(self.history_bar)

        # Center Body: Page 0 skeleton, Page 1 card wall, Page 2 empty/error state
        self.body_stack = QStackedWidget(self)
        self.body_stack.setObjectName("dbP5BodyStack")

        self.skeleton = VhubGridSkeleton(self.body_stack, rows=3)

        self.card_model = VhubCardModel(self)
        self.card_delegate = VhubCardDelegate(self.body_stack)
        self.card_delegate.set_providers(site_label_provider=self.cached_badge_for_item)
        self.card_view = VhubCardView(self.card_model, self.card_delegate, self.body_stack)
        self.card_view.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOn)
        self.card_view.clicked.connect(self._on_card_clicked)
        self.card_view.verticalScrollBar().valueChanged.connect(self._on_cards_scrolled)
        self.card_view.metrics_changed.connect(self._on_card_metrics_changed)
        if hasattr(self.card_view, "download_requested"):
            self.card_view.download_requested.connect(self._on_card_download_requested)
        if hasattr(self.card_view, "card_context_menu_requested"):
            self.card_view.card_context_menu_requested.connect(self._on_card_context_menu)
        self.card_view.installEventFilter(self)
        self.card_view.viewport().installEventFilter(self)

        self.empty_state = EmptyState(
            "暂无视频",
            "点击下方按钮重新加载片库，或切换接口线路。",
            icon_name="tv",
            action_text="重试",
            on_action=self._on_empty_action,
            parent=self.body_stack,
        )
        self.empty_state.title_lbl.setTextFormat(Qt.PlainText)
        self.empty_state.sub_lbl.setTextFormat(Qt.PlainText)

        self.body_stack.addWidget(self.skeleton)      # Page 0
        self.body_stack.addWidget(self.card_view)     # Page 1
        self.body_stack.addWidget(self.empty_state)   # Page 2
        self.body_stack.setCurrentWidget(self.skeleton)
        root.addWidget(self.body_stack, 1)

        # Crisp bottom loading skeleton shown only while infinite-scroll appends next page
        self.bottom_loading_skeleton = DbP5BottomLoadingSkeleton(self)
        root.addWidget(self.bottom_loading_skeleton)

        # Bottom Bar: state_line + pager + page_spin + page_jump_btn
        self.state_line = StateLine(self)
        self.state_line.setObjectName("dbP5StateLine")
        self.state_line.retry.connect(self._on_retry)
        root.addWidget(self.state_line)

        pager_row = QHBoxLayout()
        pager_row.setContentsMargins(0, 0, 0, 0)
        pager_row.setSpacing(6)

        self.scroll_status_pill = QLabel("", self)
        self.scroll_status_pill.setObjectName("dbP5ScrollStatusPill")
        self.scroll_status_pill.setTextFormat(Qt.PlainText)
        self.scroll_status_pill.setProperty("scrollState", "more")
        self.scroll_status_pill.setFixedHeight(26)
        self.scroll_status_pill.setAlignment(Qt.AlignCenter)
        self.scroll_status_pill.setAccessibleName("加载状态")
        self.scroll_status_pill.hide()
        pager_row.addWidget(self.scroll_status_pill, 0, Qt.AlignVCenter)

        pager_row.addStretch(1)

        self.pager = Pager(self)
        self.pager.setObjectName("dbP5Pager")
        self.pager.changed.connect(self._on_page_changed)
        pager_row.addWidget(self.pager, 0, Qt.AlignVCenter)

        self.page_spin = QSpinBox(self)
        self.page_spin.setObjectName("dbP5PageSpin")
        self.page_spin.setRange(1, 9999)
        self.page_spin.setValue(1)
        self.page_spin.setFixedHeight(30)
        self.page_spin.setMinimumWidth(68)
        self.page_spin.setMaximumWidth(86)
        self.page_spin.setFont(mono_font(9.0))
        self.page_spin.setToolTip("输入目标页码")
        self.page_spin.setAccessibleName("页码输入")
        pager_row.addWidget(self.page_spin, 0, Qt.AlignVCenter)

        self.page_jump_btn = QPushButton("跳页", self)
        self.page_jump_btn.setObjectName("dbP5PageJumpBtn")
        self.page_jump_btn.setProperty("tier", "ghost")
        self.page_jump_btn.setAutoDefault(False)
        self.page_jump_btn.setFixedHeight(30)
        self.page_jump_btn.setCursor(Qt.PointingHandCursor)
        self.page_jump_btn.setToolTip("跳转到指定页码")
        self.page_jump_btn.setAccessibleName("跳页")
        self.page_jump_btn.clicked.connect(self._on_page_jump)
        pager_row.addWidget(self.page_jump_btn, 0, Qt.AlignVCenter)

        pager_row.addStretch(1)

        self.back_to_top_btn = QPushButton("回到顶部", self)
        self.back_to_top_btn.setObjectName("dbP5BackToTopBtn")
        self.back_to_top_btn.setProperty("tier", "subtle")
        self.back_to_top_btn.setAutoDefault(False)
        self.back_to_top_btn.setFixedHeight(28)
        self.back_to_top_btn.setIconSize(QSize(13, 13))
        self.back_to_top_btn.setCursor(Qt.PointingHandCursor)
        self.back_to_top_btn.setToolTip("返回列表顶部")
        self.back_to_top_btn.setAccessibleName("回到顶部")
        self.back_to_top_btn.clicked.connect(self._on_back_to_top)
        self.back_to_top_btn.hide()
        pager_row.addWidget(self.back_to_top_btn, 0, Qt.AlignVCenter)

        root.addLayout(pager_row)

    # ------------------------------------------------------------------ theme
    def apply_theme(self) -> None:
        if self._db_section_shut:
            return
        t = studio_theme.token
        bg_c = studio_theme.color("bg")
        card_c = studio_theme.color("card")
        card2_c = studio_theme.color("card2")
        inp_c = studio_theme.color("input")
        hov_c = studio_theme.color("hover")
        acc_c = studio_theme.color("accent")
        acc_hov_c = studio_theme.color("accent_hover")
        acc_bg_c = studio_theme.color("accent_bg")
        menu_c = studio_theme.color("menu")
        border_tok = t("border")
        cap_bg_c = card2_c if studio_theme.is_dark else card_c

        text_bg_c = _ensure_wcag_contrast(studio_theme.color("text"), bg_c, 4.5)
        muted_bg_c = _ensure_wcag_contrast(studio_theme.color("muted"), bg_c, 4.5)
        text_card_c = _ensure_wcag_contrast(studio_theme.color("text"), card_c, 4.5)
        muted_card_c = _ensure_wcag_contrast(studio_theme.color("muted"), card_c, 4.5)
        text_card2_c = _ensure_wcag_contrast(studio_theme.color("text"), card2_c, 4.5)
        muted_card2_c = _ensure_wcag_contrast(studio_theme.color("muted"), card2_c, 4.5)
        text_inp_c = _ensure_wcag_contrast(studio_theme.color("text"), inp_c, 4.5)
        muted_inp_c = _ensure_wcag_contrast(studio_theme.color("muted"), inp_c, 4.5)
        text_hov_c = _ensure_wcag_contrast(studio_theme.color("text"), hov_c, 4.5)
        text_menu_c = _ensure_wcag_contrast(studio_theme.color("text"), menu_c, 4.5)
        text_cap_c = _ensure_wcag_contrast(studio_theme.color("text"), cap_bg_c, 4.5)
        text_acc_bg_c = _ensure_wcag_contrast(studio_theme.color("text"), acc_bg_c, 4.5)
        pri_fg_c = _ensure_wcag_contrast(studio_theme.color("accent_fg"), acc_c, 4.5)
        pri_hov_fg_c = _ensure_wcag_contrast(studio_theme.color("accent_fg"), acc_hov_c, 4.5)

        self.setStyleSheet(
            f"QWidget#dbP5Section {{ background: {bg_c.name()}; color: {text_bg_c.name()}; }}"
            f"QListView#vhubCardView {{ background: transparent; border: none; padding: 0px; }}"
            f"QListView#vhubCardView::item {{ padding: 0px; margin: 0px; border: none; background: transparent; }}"
            f"QFrame#dbP5AccountStrip {{"
            f" background: {card_c.name()}; border: 1px solid {border_tok}; border-radius: 10px; }}"
            f"QLabel#dbP5AccountLabel {{ color: {text_card_c.name()}; font-weight: 500; background: transparent; }}"
            f"QFrame#dbP5AccountStrip QPushButton[tier=\"subtle\"] {{"
            f" background: {card2_c.name()}; color: {text_card2_c.name()};"
            f" border: 1px solid {border_tok}; border-radius: 7px; padding: 0px 9px; font-weight: 500; }}"
            f"QFrame#dbP5AccountStrip QPushButton[tier=\"subtle\"]:hover {{"
            f" background: {hov_c.name()}; color: {text_hov_c.name()}; }}"
            f"QFrame#dbP5CacheStrip {{"
            f" background: {card_c.name()}; border: 1px solid {border_tok}; border-radius: 9px; }}"
            f"QLabel#dbP5CacheDirLabel {{ color: {muted_card_c.name()}; background: transparent; }}"
            f"QFrame#dbP5CacheStrip QPushButton[tier=\"subtle\"] {{"
            f" background: {card2_c.name()}; color: {text_card2_c.name()};"
            f" border: 1px solid {border_tok}; border-radius: 7px; padding: 0px 9px; font-weight: 500; }}"
            f"QFrame#dbP5CacheStrip QPushButton[tier=\"subtle\"]:hover {{"
            f" background: {hov_c.name()}; color: {text_hov_c.name()}; }}"
            f"QFrame#dbP5CacheStrip QPushButton[tier=\"subtle\"]:disabled {{"
            f" color: {muted_card2_c.name()}; }}"
            f"QPushButton#dbP5AutoUnlockBtn {{"
            f" background: {card2_c.name()}; color: {muted_card2_c.name()};"
            f" border: 1px solid {border_tok}; border-radius: 7px; padding: 0px 9px; font-weight: 500; }}"
            f"QPushButton#dbP5AutoUnlockBtn:hover {{"
            f" background: {hov_c.name()}; color: {text_hov_c.name()}; }}"
            f"QPushButton#dbP5AutoUnlockBtn:checked {{"
            f" background: {acc_c.name()}; color: {pri_fg_c.name()};"
            f" border: 1px solid {acc_c.name()}; font-weight: 600; }}"
            f"QComboBox#dbP5HostCombo {{"
            f" background: {inp_c.name()}; color: {text_inp_c.name()};"
            f" border: 1px solid {border_tok}; border-radius: 7px; padding: 0px 8px; }}"
            f"QComboBox#dbP5HostCombo QAbstractItemView {{"
            f" background: {menu_c.name()}; color: {text_menu_c.name()};"
            f" selection-background-color: {hov_c.name()}; selection-color: {text_hov_c.name()};"
            f" border: 1px solid {border_tok}; }}"
            f"QFrame#studioSegmentBox {{"
            f" background: {inp_c.name()}; border: 1px solid {border_tok}; border-radius: 8px; }}"
            f"QFrame#studioSegmentBox QPushButton {{"
            f" background: transparent; color: {muted_inp_c.name()};"
            f" border: none; border-radius: 6px; padding: 0px 11px; font-weight: 500; }}"
            f"QFrame#studioSegmentBox QPushButton:hover {{ color: {text_inp_c.name()}; }}"
            f"QFrame#studioSegmentBox QPushButton:checked {{"
            f" background: transparent; color: {text_cap_c.name()}; font-weight: 600; }}"
            f"QFrame#cinemaSearchBox {{"
            f" background: {inp_c.name()}; border: 1px solid {border_tok}; border-radius: 8px; }}"
            f"QLineEdit#dbP5SearchInput {{"
            f" background: transparent; color: {text_inp_c.name()}; border: none; padding: 0px 4px 0px 6px; }}"
            f"QPushButton#dbP5ClearSearchBtn {{"
            f" background: transparent; color: {muted_inp_c.name()}; border: none; border-radius: 6px; padding: 0px; }}"
            f"QPushButton#dbP5ClearSearchBtn:hover {{ background: {hov_c.name()}; color: {text_hov_c.name()}; }}"
            f"QPushButton#dbP5SearchBtn {{"
            f" background: {acc_c.name()}; color: {pri_fg_c.name()};"
            f" border: 1px solid {acc_c.name()}; border-radius: 7px; padding: 0px 10px; font-weight: 600; }}"
            f"QPushButton#dbP5SearchBtn:hover {{"
            f" background: {acc_hov_c.name()}; color: {pri_hov_fg_c.name()}; border-color: {acc_hov_c.name()}; }}"
            f"QPushButton#dbP5RefreshBtn, QPushButton#dbP5PageJumpBtn {{"
            f" background: {card2_c.name()}; color: {text_card2_c.name()};"
            f" border: 1px solid {border_tok}; border-radius: 7px; padding: 0px 10px; }}"
            f"QPushButton#dbP5RefreshBtn:hover, QPushButton#dbP5PageJumpBtn:hover {{"
            f" background: {hov_c.name()}; color: {text_hov_c.name()}; }}"
            f"QSpinBox#dbP5PageSpin {{"
            f" background: {inp_c.name()}; color: {text_inp_c.name()};"
            f" border: 1px solid {border_tok}; border-radius: 7px; padding: 0px 6px; }}"
            f"QWidget#dbP5StateLine QLabel {{ color: {muted_bg_c.name()}; background: transparent; }}"
            f"QWidget#dbP5StateLine QPushButton {{"
            f" background: {card2_c.name()}; color: {text_card2_c.name()};"
            f" border: 1px solid {border_tok}; border-radius: 7px; padding: 2px 10px; }}"
            f"QWidget#dbP5Pager QLabel {{ color: {muted_bg_c.name()}; background: transparent; }}"
            f"QWidget#dbP5Pager QPushButton {{"
            f" background: transparent; color: {text_bg_c.name()}; border: none; padding: 0px 8px; }}"
            f"QWidget#dbP5Pager QPushButton:hover {{ background: {hov_c.name()}; color: {text_hov_c.name()}; border-radius: 6px; }}"
            f"QLabel#dbP5ScrollStatusPill {{"
            f" background: {card_c.name()}; color: {muted_card_c.name()};"
            f" border: 1px solid {border_tok}; border-radius: 13px; padding: 0px 11px; font-weight: 500; }}"
            f"QLabel#dbP5ScrollStatusPill[scrollState=\"loading\"] {{"
            f" background: {acc_bg_c.name()}; color: {text_acc_bg_c.name()};"
            f" border: 1px solid {acc_c.name()}; font-weight: 600; }}"
            f"QLabel#dbP5ScrollStatusPill[scrollState=\"end\"] {{"
            f" background: {card2_c.name()}; color: {muted_card2_c.name()};"
            f" border: 1px solid {border_tok}; }}"
            f"QPushButton#dbP5BackToTopBtn {{"
            f" background: {card2_c.name()}; color: {text_card2_c.name()};"
            f" border: 1px solid {border_tok}; border-radius: 14px; padding: 0px 11px; font-weight: 500; }}"
            f"QPushButton#dbP5BackToTopBtn:hover {{"
            f" background: {hov_c.name()}; color: {text_hov_c.name()}; }}"
            f"QFrame#studioEmptyState QLabel {{ color: {text_bg_c.name()}; background: transparent; }}"
            f"QFrame#studioEmptyState QLabel[role=\"muted\"] {{ color: {muted_bg_c.name()}; }}"
            f"QFrame#studioEmptyState QPushButton {{"
            f" background: {acc_c.name()}; color: {pri_fg_c.name()};"
            f" border: 1px solid {acc_c.name()}; border-radius: 8px; padding: 5px 14px; font-weight: 600; }}"
        )

        self._search_icon_action.setIcon(
            studio_theme.icon("search", "muted", 14, color_override=muted_inp_c.name())
        )
        self.clear_search_btn.setIcon(
            studio_theme.icon("x", "muted", 12, color_override=muted_inp_c.name())
        )
        self.refresh_btn.setIcon(
            studio_theme.icon("sync", "text", 15, color_override=text_card2_c.name())
        )
        self.account_btn.setIcon(
            studio_theme.icon("user", "text", 13, color_override=text_card2_c.name())
        )
        self.guest_btn.setIcon(
            studio_theme.icon("plus", "text", 13, color_override=text_card2_c.name())
        )
        self.balance_btn.setIcon(
            studio_theme.icon("sync", "text", 13, color_override=text_card2_c.name())
        )
        self._cache_dir_btn.setIcon(
            studio_theme.icon("folder", "text", 13, color_override=text_card2_c.name())
        )
        self._cache_page_btn.setIcon(
            studio_theme.icon("download", "text", 13, color_override=text_card2_c.name())
        )
        self._cache_purchased_btn.setIcon(
            studio_theme.icon("layers", "text", 13, color_override=text_card2_c.name())
        )
        self._cache_queue_btn.setIcon(
            studio_theme.icon("list", "text", 13, color_override=text_card2_c.name())
        )
        self.back_to_top_btn.setIcon(
            studio_theme.icon("chevron_up", "text", 13, color_override=text_card2_c.name())
        )
        if self._ctx_menu is not None:
            try:
                self._ctx_menu.setStyleSheet(self._context_menu_qss())
            except RuntimeError:
                self._ctx_menu = None
        if self.auto_unlock_btn.isChecked():
            self.auto_unlock_btn.setIcon(
                studio_theme.icon("check", "accent_fg", 13, color_override=pri_fg_c.name())
            )
        else:
            self.auto_unlock_btn.setIcon(
                studio_theme.icon("sparkles", "muted", 13, color_override=muted_card2_c.name())
            )

        self._resync_card_grid()
        QTimer.singleShot(0, self, self._resync_card_grid)
        self.card_view.viewport().update()
        self.skeleton.update()
        if hasattr(self, "bottom_loading_skeleton"):
            self.bottom_loading_skeleton.update()
        if self._account_dialog is not None:
            try:
                self._account_dialog.apply_theme()
            except RuntimeError:
                self._account_dialog = None

    def _resync_card_grid(self) -> None:
        if self._db_section_shut:
            return
        sync_metrics = getattr(self.card_view, "_sync_grid_metrics", None)
        if callable(sync_metrics):
            try:
                sync_metrics()
                self.card_view.doItemsLayout()
            except RuntimeError:
                pass

    # ------------------------------------------------------------------ client lazy init & sync
    def _ensure_client(self) -> Any:
        if self._client is None:
            from ...core.vhub_p5_client import P5VodClient

            self._client = P5VodClient()
            self._owns_client = True
            self._sync_controls_from_client(initial=False)
        return self._client

    def _sync_controls_from_client(self, *, initial: bool = False) -> None:
        hosts = _safe_host_list(self._client)
        active_host = str(getattr(self._client, "active_host", "") or "").strip() if self._client is not None else ""
        self.host_combo.blockSignals(True)
        try:
            self.host_combo.clear()
            selected_idx = 0
            for idx, host_url in enumerate(hosts):
                self.host_combo.addItem(_route_label_for_index(idx), host_url)
                if active_host and host_url == active_host:
                    selected_idx = idx
            if self.host_combo.count() > 0:
                self.host_combo.setCurrentIndex(selected_idx)
        finally:
            self.host_combo.blockSignals(False)

        auto_fn = getattr(self._client, "auto_unlock_enabled", None) if self._client is not None else None
        if callable(auto_fn):
            try:
                want_auto = bool(auto_fn())
            except Exception:  # noqa: BLE001
                want_auto = False
            self.auto_unlock_btn.blockSignals(True)
            try:
                self.auto_unlock_btn.setChecked(want_auto)
            finally:
                self.auto_unlock_btn.blockSignals(False)
            if not initial:
                self.apply_theme()

    def _apply_account_info(self, info: Any) -> None:
        self._account_info = info
        self.account_label.setText(_format_account_summary(info))
        if self._account_dialog is not None:
            try:
                self._account_dialog.set_current_account(info)
            except RuntimeError:
                self._account_dialog = None

    # ------------------------------------------------------------------ DbSectionPage lifecycle
    def has_native_surface(self) -> bool:
        """Strictly False: zero embedded WebEngine surface."""
        return False

    def on_enter(self, params: dict | None = None) -> None:
        if self._db_section_shut:
            return
        self._entered = True
        params = dict(params or {})
        self._ensure_client()
        self._bind_cache_listener()
        self.refresh_cache_dir_hint()

        want_mode = str(params.get("mode") or "").strip().lower()
        if want_mode in _MODE_LABELS:
            self._mode = want_mode
            self.mode_seg.set_current(want_mode, emit=False)

        param_query = str(params.get("query") or "").strip()
        if param_query:
            self._first_enter = False
            self._interrupted_query = None
            self._query = param_query
            self.search_edit.blockSignals(True)
            self.search_edit.setText(param_query)
            self.search_edit.blockSignals(False)
            self.clear_search_btn.setVisible(True)
            self._search_history.record(param_query)
            self._refresh_history_bar()
            self._page = 1
            self._load_catalog(ensure_auth=(self._account_info is None))
            return

        if self._first_enter:
            self._first_enter = False
            self._interrupted_query = None
            self._load_catalog(ensure_auth=True)
            return

        if self._catalog_worker is not None:
            return

        if self._interrupted_query is not None:
            mode, query, page = self._interrupted_query
            self._interrupted_query = None
            self._mode = mode if mode in _MODE_LABELS else "all"
            self._query = query
            self._page = max(1, int(page or 1))
            self.mode_seg.set_current(self._mode, emit=False)
            self.search_edit.blockSignals(True)
            self.search_edit.setText(self._query)
            self.search_edit.blockSignals(False)
            self.clear_search_btn.setVisible(bool(self._query))
            self.page_spin.blockSignals(True)
            self.page_spin.setValue(self._page)
            self.page_spin.blockSignals(False)
            self._load_catalog(ensure_auth=(self._account_info is None))
            return

        if self.card_model.rowCount() > 0:
            self.refresh_cache_badges()
            self._want_covers()

    def on_leave(self) -> None:
        self._entered = False
        was_loading = self._catalog_worker is not None
        if was_loading:
            self._interrupted_query = (self._mode, self._query, self._page)
        self._scroll_cover_timer.stop()
        self._cache_badge_timer.stop()
        self._close_context_menu()
        self._cancel_catalog_load()
        self._cancel_purchased_cache_worker()
        self._cancel_stream_resolve(silent=True)

        bridge = self.player_bridge
        if bridge is not None:
            stop_close = getattr(bridge, "stop_and_close", None)
            if callable(stop_close):
                stop_close()
            else:
                stop_fn = getattr(bridge, "stop", None)
                if callable(stop_fn):
                    stop_fn()

        if self._account_dialog is not None:
            try:
                if self._account_dialog.isVisible():
                    self._account_dialog.close()
            except RuntimeError:
                self._account_dialog = None

        if self._cache_dialog is not None:
            try:
                if self._cache_dialog.isVisible() and self._cache_dialog.parentWidget() is self:
                    self._cache_dialog.close()
            except RuntimeError:
                self._cache_dialog = None
                self._cache_dialog_connected = False

        if was_loading and self.card_model.rowCount() == 0:
            self._empty_action = lambda: self._load_catalog(ensure_auth=(self._account_info is None))
            self.empty_state.set_content(
                "加载已暂停",
                "切换页面时已取消未完成的查询，返回后将自动继续或点击下方重试。",
                icon_name="tv",
                action_text="重试",
                secondary_text="",
            )
            self.body_stack.setCurrentWidget(self.empty_state)
            self.state_line.set("", retry=False)
            self._sync_scroll_status_pill()
            self._sync_back_to_top_visibility()

        self.card_view.sync_animation_state()

    def handle_escape(self) -> bool:
        if self._ctx_menu is not None:
            try:
                if self._ctx_menu.isVisible():
                    self._close_context_menu()
                    return True
            except RuntimeError:
                self._ctx_menu = None
        if self._resolving_item is not None or self.card_model.resolving_url():
            self._cancel_stream_resolve()
            return True
        if self._account_dialog is not None:
            try:
                if self._account_dialog.isVisible():
                    self._account_dialog.reject()
                    return True
            except RuntimeError:
                self._account_dialog = None
        return False

    def shutdown(self) -> None:
        if self._db_section_shut:
            return
        super().shutdown()
        self._entered = False
        self._scroll_cover_timer.stop()
        self._resolve_watchdog.stop()
        self._cache_badge_timer.stop()
        self._close_context_menu()

        unbind = getattr(self, "_unbind_theme", None)
        self._unbind_theme = None
        if callable(unbind):
            unbind()

        unbind_cache = getattr(self, "_unbind_cache_listener", None)
        self._unbind_cache_listener = None
        if callable(unbind_cache):
            try:
                unbind_cache()
            except Exception:  # noqa: BLE001
                pass

        self._cancel_catalog_load()
        self._cancel_account_worker()
        self._cancel_purchased_cache_worker()
        self._cancel_stream_resolve(silent=True)
        self._search_history.clear()
        self._refresh_history_bar()

        dlg = self._account_dialog
        self._account_dialog = None
        if dlg is not None:
            try:
                dlg.shutdown()
                dlg.close()
                dlg.deleteLater()
            except Exception:  # noqa: BLE001
                pass

        cdlg = self._cache_dialog
        self._cache_dialog = None
        self._cache_dialog_connected = False
        if cdlg is None:
            cdlg = getattr(self, "_portal_cache_dialog", None)
        if hasattr(self, "_portal_cache_dialog"):
            try:
                setattr(self, "_portal_cache_dialog", None)
            except Exception:  # noqa: BLE001
                pass
        if cdlg is not None:
            try:
                if cdlg.parentWidget() is self:
                    if hasattr(cdlg, "shutdown"):
                        cdlg.shutdown()
                    cdlg.close()
                    cdlg.deleteLater()
            except Exception:  # noqa: BLE001
                pass

        if self.player_bridge is not None and hasattr(self.player_bridge, "playback_started"):
            try:
                self.player_bridge.playback_started.disconnect(self._on_bridge_playback_started)
            except (RuntimeError, TypeError):
                pass

        close_covers = getattr(self.covers, "close", None) or getattr(self.covers, "shutdown", None)
        if callable(close_covers):
            try:
                close_covers()
            except Exception:  # noqa: BLE001
                pass

        for obj in (self.player_bridge, self.card_view, self.skeleton, self.bottom_loading_skeleton):
            fn = getattr(obj, "shutdown", None)
            if callable(fn):
                try:
                    fn()
                except Exception:  # noqa: BLE001
                    pass

        if self._owns_client and self._client is not None:
            close_client = getattr(self._client, "close", None)
            if callable(close_client):
                try:
                    close_client()
                except Exception:  # noqa: BLE001
                    pass

    def hideEvent(self, event) -> None:  # noqa: N802
        self._scroll_cover_timer.stop()
        self._cache_badge_timer.stop()
        self._close_context_menu()
        super().hideEvent(event)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._sync_back_to_top_visibility()

    def closeEvent(self, event) -> None:  # noqa: N802
        self.shutdown()
        super().closeEvent(event)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        event.accept()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        event.accept()

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        event.accept()

    def wheelEvent(self, event) -> None:  # noqa: N802
        event.accept()

    def contextMenuEvent(self, event) -> None:  # noqa: N802
        event.accept()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802
        if not self._db_section_shut:
            cv = getattr(self, "card_view", None)
            vp = cv.viewport() if cv is not None else None
            if cv is not None and watched in (cv, vp):
                etype = event.type()
                if etype == QEvent.Wheel:
                    ad = event.angleDelta().y() if hasattr(event, "angleDelta") else 0
                    pd = event.pixelDelta().y() if hasattr(event, "pixelDelta") else 0
                    if ad < 0 or pd < 0:
                        sb = cv.verticalScrollBar()
                        maximum = int(sb.maximum())
                        val = int(sb.value())
                        if (
                            maximum <= 0
                            or val >= max(0, maximum - 2)
                            or float(val) >= float(maximum) * _INFINITE_SCROLL_THRESHOLD
                        ):
                            self._maybe_trigger_infinite_scroll(force_at_boundary=True)
                elif etype == QEvent.KeyPress:
                    key = event.key() if hasattr(event, "key") else 0
                    if key in (Qt.Key_PageDown, Qt.Key_Down, Qt.Key_End):
                        sb = cv.verticalScrollBar()
                        maximum = int(sb.maximum())
                        val = int(sb.value())
                        if maximum <= 0 or val >= max(0, maximum - 2):
                            self._maybe_trigger_infinite_scroll(force_at_boundary=True)
        return super().eventFilter(watched, event)

    # ------------------------------------------------------------------ toolbar & account handlers
    def open_account_dialog(self) -> DbP5AccountDialog:
        client = self._ensure_client()
        if self._account_dialog is None:
            dlg = DbP5AccountDialog(client, parent=self)
            dlg.account_switched.connect(self._on_dialog_account_switched)
            dlg.accounts_changed.connect(self._on_dialog_accounts_changed)
            self._account_dialog = dlg
        if self._account_info is not None:
            self._account_dialog.set_current_account(self._account_info)
        self._account_dialog.reload()
        self._account_dialog.show()
        self._account_dialog.raise_()
        self._account_dialog.activateWindow()
        return self._account_dialog

    def _on_dialog_account_switched(self, info: Any) -> None:
        if self._db_section_shut:
            return
        self._apply_account_info(info)
        self._page = 1
        self.page_spin.blockSignals(True)
        self.page_spin.setValue(1)
        self.page_spin.blockSignals(False)
        self.state_line.set("账号已切换，正在刷新列表…", retry=False)
        self._load_catalog(ensure_auth=False, force_refresh=True)

    def _on_dialog_accounts_changed(self) -> None:
        if self._db_section_shut or self._account_dialog is None:
            return
        info = getattr(self._account_dialog, "_current_info", None)
        self._apply_account_info(info)

    def _cancel_account_worker(self) -> None:
        wk = self._account_worker
        self._account_worker = None
        if wk is not None:
            disconnect_all(wk.done)
            wk.cancel()
            release(wk)

    def _run_account_action(
        self,
        busy_text: str,
        action_fn: Callable[[Any], Any],
        *,
        done_fmt: Callable[[Any], str],
        reload_catalog: bool = False,
    ) -> None:
        if self._db_section_shut:
            return
        client = self._ensure_client()
        self._cancel_account_worker()
        self._account_seq += 1
        seq = self._account_seq
        self.state_line.set(busy_text, retry=False)

        def _work(stop: Callable[[], bool]) -> Any:
            if stop():
                return None
            return action_fn(client)

        worker = FnWorker(_work, abandon=True)
        self._account_worker = worker
        QObject.connect(
            worker,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, wk=worker, s=seq, df=done_fmt, rc=reload_catalog: self._on_account_action_done(
                wk, s, df, rc, res, err
            ),
            Qt.QueuedConnection,
        )
        worker.start()

    def _on_account_action_done(
        self,
        worker: FnWorker,
        seq: int,
        done_fmt: Callable[[Any], str],
        reload_catalog: bool,
        res: Any,
        err: Any,
    ) -> None:
        if self._account_worker is worker:
            self._account_worker = None
        disconnect_all(worker.done)
        release(worker)
        if self._db_section_shut or seq != self._account_seq:
            return
        if err is not None:
            self.state_line.set(f"账号操作失败：{redact_log_text(str(err))}", retry=False)
            return
        if res is not None:
            self._apply_account_info(res)
            if self._account_dialog is not None:
                try:
                    self._account_dialog.reload()
                except RuntimeError:
                    self._account_dialog = None
        self.state_line.set(done_fmt(res), retry=False)
        if reload_catalog:
            self._page = 1
            self.page_spin.blockSignals(True)
            self.page_spin.setValue(1)
            self.page_spin.blockSignals(False)
            self._load_catalog(ensure_auth=False, force_refresh=True)

    def _on_create_guest(self) -> None:
        self._run_account_action(
            "正在新建游客账号…",
            lambda c: c.create_random_guest(),
            done_fmt=lambda _info: "已切换至新游客账号",
            reload_catalog=True,
        )

    def _on_refresh_balance(self) -> None:
        self._run_account_action(
            "正在刷新账号余额…",
            lambda c: c.refresh_account(),
            done_fmt=lambda info: f"余额已更新：{int(getattr(info, 'coin', 0) or 0)} 币",
            reload_catalog=False,
        )

    def _on_host_changed(self, idx: int) -> None:
        if self._db_section_shut or idx < 0:
            return
        host = str(self.host_combo.itemData(idx) or "").strip()
        client = self._client
        if client is not None and host:
            set_host = getattr(client, "set_preferred_host", None)
            if callable(set_host):
                try:
                    set_host(host)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("p5vod set_preferred_host ignored error: %s", redact_log_text(str(exc)))
        if self._entered or not self._first_enter:
            self._page = 1
            self.page_spin.blockSignals(True)
            self.page_spin.setValue(1)
            self.page_spin.blockSignals(False)
            self._load_catalog(ensure_auth=(self._account_info is None), force_refresh=True)

    def _on_auto_unlock_toggled(self, checked: bool) -> None:
        enabled = bool(checked)
        self.apply_theme()
        if self._client is not None:
            setter = getattr(self._client, "set_auto_unlock", None)
            if callable(setter):
                try:
                    setter(enabled)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("p5vod set_auto_unlock ignored error: %s", redact_log_text(str(exc)))

    # ------------------------------------------------------------------ mode / search / pagination
    def _on_mode_changed(self, mode: str) -> None:
        clean = str(mode or "all").strip().lower()
        if clean not in _MODE_LABELS:
            clean = "all"
        self._mode = clean
        self._page = 1
        self.page_spin.blockSignals(True)
        self.page_spin.setValue(1)
        self.page_spin.blockSignals(False)
        self._load_catalog(ensure_auth=(self._account_info is None))

    def _on_search_text_changed(self, text: str) -> None:
        self.clear_search_btn.setVisible(bool(str(text or "")))

    def _on_search(self) -> None:
        kw = self.search_edit.text().strip()
        self._query = kw
        if kw:
            self._search_history.record(kw)
            self._refresh_history_bar()
        self._page = 1
        self.page_spin.blockSignals(True)
        self.page_spin.setValue(1)
        self.page_spin.blockSignals(False)
        self._load_catalog(ensure_auth=(self._account_info is None))

    def _on_clear_search(self) -> None:
        self.search_edit.blockSignals(True)
        self.search_edit.clear()
        self.search_edit.blockSignals(False)
        self.clear_search_btn.hide()
        if self._query:
            self._query = ""
            self._page = 1
            self.page_spin.blockSignals(True)
            self.page_spin.setValue(1)
            self.page_spin.blockSignals(False)
            self._load_catalog(ensure_auth=(self._account_info is None))

    def _clear_filters(self) -> None:
        self._mode = "all"
        self.mode_seg.set_current("all", emit=False)
        self._query = ""
        self.search_edit.blockSignals(True)
        self.search_edit.clear()
        self.search_edit.blockSignals(False)
        self.clear_search_btn.hide()
        self._page = 1
        self.page_spin.blockSignals(True)
        self.page_spin.setValue(1)
        self.page_spin.blockSignals(False)
        self._load_catalog(ensure_auth=(self._account_info is None))

    def _on_refresh(self) -> None:
        self._load_catalog(ensure_auth=(self._account_info is None), force_refresh=True)

    def _on_page_changed(self, page: int) -> None:
        target = max(1, min(9999, int(page or 1)))
        self._page = target
        self.page_spin.blockSignals(True)
        self.page_spin.setValue(target)
        self.page_spin.blockSignals(False)
        self._load_catalog(ensure_auth=(self._account_info is None))

    def _on_page_jump(self) -> None:
        target = max(1, min(9999, int(self.page_spin.value() or 1)))
        self._page = target
        self._load_catalog(ensure_auth=(self._account_info is None))

    def _refresh_history_bar(self) -> None:
        bar = getattr(self, "history_bar", None)
        if bar is not None:
            try:
                bar.refresh()
            except RuntimeError:
                pass

    def _on_history_selected(self, query: str) -> None:
        q = str(query or "").strip()
        if not q:
            return
        self.search_edit.setText(q)
        self._on_search()

    def _remove_history(self, query: str) -> None:
        self._search_history.remove(query)
        self._refresh_history_bar()

    def _clear_history(self) -> None:
        self._search_history.clear()
        self._refresh_history_bar()

    def _on_retry(self) -> None:
        if callable(self._retry_action):
            self._retry_action()

    def _on_empty_action(self) -> None:
        if callable(self._empty_action):
            self._empty_action()

    # ------------------------------------------------------------------ catalog loading
    def _filter_and_dedup_items(self, raw_items: Any, *, reset: bool = False) -> list[Any]:
        """Filter trial-only clips and deduplicate items strictly by ``video_id`` and ``url``."""
        if reset:
            self._seen_item_ids.clear()
            self._seen_item_urls.clear()
        else:
            for existing in self.card_model.items():
                evid, eurl = _normalize_item_dedup_keys(existing)
                if evid:
                    self._seen_item_ids.add(evid)
                if eurl:
                    self._seen_item_urls.add(eurl)

        kept: list[Any] = []
        for it in raw_items or ():
            if _is_p5_trial_item(it):
                continue
            vid, url = _normalize_item_dedup_keys(it)
            if (vid and vid in self._seen_item_ids) or (url and url in self._seen_item_urls):
                continue
            if vid:
                self._seen_item_ids.add(vid)
            if url:
                self._seen_item_urls.add(url)
            kept.append(it)
        return kept

    def _cancel_append_load(self) -> None:
        self._append_seq += 1
        self._append_target_page = 0
        self._append_query_sig = None
        self._in_flight_append_page = None
        wk = self._append_worker
        self._append_worker = None
        if wk is not None:
            disconnect_all(wk.done)
            wk.cancel()
            release(wk)
        self._sync_scroll_status_pill()

    def _cancel_catalog_load(self) -> None:
        self._cancel_append_load()
        self._catalog_seq += 1
        wk = self._catalog_worker
        self._catalog_worker = None
        if wk is not None:
            disconnect_all(wk.done)
            wk.cancel()
            release(wk)

    def _load_catalog(self, *, ensure_auth: bool = False, force_refresh: bool = False) -> None:
        if self._db_section_shut:
            return
        del force_refresh  # always fetches fresh catalog page
        self._interrupted_query = None
        self._empty_append_streak = 0
        self._loaded_pages.clear()
        self._seen_item_ids.clear()
        self._seen_item_urls.clear()
        self._cancel_catalog_load()
        client = self._ensure_client()

        seq = self._catalog_seq
        mode = self._mode
        query = self._query
        page = max(1, int(self._page or 1))
        need_auth = bool(ensure_auth or self._account_info is None)

        self.body_stack.setCurrentWidget(self.skeleton)
        self.state_line.set("正在加载片库…", retry=False)
        self._sync_scroll_status_pill()
        self._sync_back_to_top_visibility()

        def _work(stop: Callable[[], bool]) -> Any:
            if stop():
                return None
            acct_info = None
            if need_auth:
                auth_fn = getattr(client, "ensure_authenticated", None)
                if callable(auth_fn):
                    acct_info = auth_fn()
                if stop():
                    return None
            raw = client.fetch_catalog(
                mode=mode,
                keyword=query,
                page=page,
                page_size=_DEFAULT_PAGE_SIZE,
                stop=stop,
            )
            if stop():
                return None
            if isinstance(raw, tuple) and len(raw) == 3:
                catalog_page, total_pages, total_count = raw
            elif isinstance(raw, tuple) and len(raw) == 2:
                catalog_page, total_pages = raw
                total_count = len(getattr(catalog_page, "items", ()) or ())
            else:
                catalog_page = raw
                total_pages = max(1, page + (1 if getattr(catalog_page, "has_next", False) else 0))
                total_count = len(getattr(catalog_page, "items", ()) or ())
            if acct_info is None:
                acct_info = getattr(client, "current_account", None)
            return (acct_info, catalog_page, int(total_pages or 1), int(total_count or 0))

        worker = FnWorker(_work, abandon=True)
        self._catalog_worker = worker
        QObject.connect(
            worker,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, wk=worker, s=seq, m=mode, q=query, p=page: self._on_catalog_done(
                wk, s, m, q, p, res, err
            ),
            Qt.QueuedConnection,
        )
        worker.start()

    def _on_catalog_done(
        self,
        worker: FnWorker,
        seq: int,
        mode: str,
        query: str,
        page: int,
        res: Any,
        err: Any,
    ) -> None:
        if self._catalog_worker is worker:
            self._catalog_worker = None
        disconnect_all(worker.done)
        release(worker)
        if self._db_section_shut or seq != self._catalog_seq:
            return
        if err is not None or res is None:
            msg = redact_log_text(str(err or "片库加载失败"))
            self._retry_action = lambda: self._load_catalog(ensure_auth=(self._account_info is None), force_refresh=True)
            self._empty_action = self._retry_action
            self.empty_state.set_content(
                "片库加载失败",
                msg,
                icon_name="alert",
                action_text="重试",
                secondary_text="",
            )
            self.body_stack.setCurrentWidget(self.empty_state)
            self.state_line.set(f"加载失败：{msg}", retry=True)
            self._sync_scroll_status_pill()
            self._sync_back_to_top_visibility()
            return

        acct_info, catalog_page, total_pages, total_count = res
        if acct_info is not None:
            self._apply_account_info(acct_info)
        self._sync_active_host_combo()

        raw_items = list(getattr(catalog_page, "items", ()) or ())
        items = self._filter_and_dedup_items(raw_items, reset=True)
        if raw_items and int(total_count or 0) == len(raw_items):
            total_count = len(items)
        actual_page = max(1, int(getattr(catalog_page, "page", page) or page))
        self._page = actual_page
        self._loaded_pages = {actual_page}
        if page >= 1:
            self._loaded_pages.add(int(page))
        self._total_pages = max(1, int(total_pages or 1))
        self._total_count = max(len(items), int(total_count or 0)) if items else 0
        self._has_next = bool(getattr(catalog_page, "has_next", self._page < self._total_pages))

        self.page_spin.blockSignals(True)
        self.page_spin.setValue(self._page)
        self.page_spin.blockSignals(False)
        self.pager.set(self._page, self._has_next)
        if self._total_pages > 1:
            self.pager.label.setText(f"第 {self._page} / {self._total_pages} 页")

        if not items:
            self._list_commit_guard = True
            try:
                self.card_model.set_items(())
            finally:
                self._list_commit_guard = False
            self.refresh_cache_badges()
            if query or mode != "all":
                self._empty_action = self._clear_filters
                self.empty_state.set_content(
                    "暂无匹配视频",
                    "当前筛选或关键词下未找到内容，可清除筛选后查看全部片库。",
                    icon_name="search",
                    action_text="清除筛选",
                    secondary_text="",
                )
            else:
                self._empty_action = lambda: self._load_catalog(force_refresh=True)
                self.empty_state.set_content(
                    "暂无视频",
                    "当前列表暂无条目，可点击重试或切换接口线路。",
                    icon_name="tv",
                    action_text="重试",
                    secondary_text="",
                )
            self.body_stack.setCurrentWidget(self.empty_state)
            self.state_line.set(f"{_MODE_LABELS.get(mode, '全部片库')} · 第 {self._page} 页 · 共 0 条", retry=False)
            self._sync_scroll_status_pill()
            self._sync_back_to_top_visibility()
            return

        self._list_commit_guard = True
        try:
            self.card_model.set_items(items)
            self.body_stack.setCurrentWidget(self.card_view)
            self.card_view.scrollToTop()
        finally:
            self._list_commit_guard = False
        self.refresh_cache_badges()
        mode_lbl = _MODE_LABELS.get(mode, "全部片库")
        self.state_line.set(
            f"{mode_lbl} · 第 {self._page}/{self._total_pages} 页 · 当前 {len(items)} 条（共 {self._total_count} 条）",
            retry=False,
        )
        self._sync_scroll_status_pill()
        self._sync_back_to_top_visibility()
        self._want_covers()

    # ------------------------------------------------------------------ automatic infinite scroll
    def _sync_scroll_status_pill(self) -> None:
        if self._db_section_shut:
            return
        pill = getattr(self, "scroll_status_pill", None)
        bottom_skel = getattr(self, "bottom_loading_skeleton", None)
        if pill is None:
            return
        if self.body_stack.currentWidget() is not self.card_view or self.card_model.rowCount() <= 0:
            pill.setText("")
            pill.hide()
            if bottom_skel is not None:
                bottom_skel.hide()
            return
        if self._append_worker is not None:
            next_page = max(2, int(self._append_target_page or (max(1, int(self._page or 1)) + 1)))
            text = f"正在加载第 {next_page} 页…"
            state = "loading"
            if bottom_skel is not None:
                bottom_skel.set_loading_page(next_page)
                bottom_skel.show()
        elif self._has_next:
            text = SCROLL_STATUS_MORE
            state = "more"
            if bottom_skel is not None:
                bottom_skel.hide()
        else:
            text = SCROLL_STATUS_ALL_LOADED
            state = "end"
            if bottom_skel is not None:
                bottom_skel.hide()
        pill.setText(text)
        if pill.property("scrollState") != state:
            pill.setProperty("scrollState", state)
            st = pill.style()
            if st is not None:
                st.unpolish(pill)
                st.polish(pill)
        pill.show()

    def _back_to_top_threshold_px(self) -> int:
        vp_h = int(self.card_view.viewport().height())
        if vp_h <= 0:
            vp_h = max(200, int(self.card_view.height()))
        return max(1, int(round(vp_h * _BACK_TO_TOP_VIEWPORTS)))

    def _sync_back_to_top_visibility(self) -> bool:
        if self._db_section_shut:
            return False
        btn = getattr(self, "back_to_top_btn", None)
        if btn is None:
            return False
        show = False
        if (
            self.body_stack.currentWidget() is self.card_view
            and self.card_model.rowCount() > 0
        ):
            sb = self.card_view.verticalScrollBar()
            if int(sb.maximum()) > 0 and int(sb.value()) >= self._back_to_top_threshold_px():
                show = True
        btn.setVisible(show)
        return show

    def _on_back_to_top(self) -> None:
        if self._db_section_shut:
            return
        self.card_view.scrollToTop()
        self.card_view.verticalScrollBar().setValue(0)
        self._sync_back_to_top_visibility()
        self._want_covers()
        self.card_view.setFocus()

    def _maybe_trigger_infinite_scroll(self, *, force_at_boundary: bool = False) -> bool:
        if (
            self._db_section_shut
            or self._list_commit_guard
            or not self._has_next
            or self._catalog_worker is not None
            or self._append_worker is not None
            or self._in_flight_append_page is not None
            or self.body_stack.currentWidget() is not self.card_view
            or self.card_model.rowCount() <= 0
        ):
            return False
        if not force_at_boundary:
            sb = self.card_view.verticalScrollBar()
            maximum = int(sb.maximum())
            if maximum <= 0:
                return False
            if float(sb.value()) < float(maximum) * _INFINITE_SCROLL_THRESHOLD:
                return False
        return self._start_append_next_page()

    def _start_append_next_page(self) -> bool:
        if (
            self._db_section_shut
            or self._list_commit_guard
            or not self._has_next
            or self._catalog_worker is not None
            or self._append_worker is not None
            or self._in_flight_append_page is not None
            or self.body_stack.currentWidget() is not self.card_view
            or self.card_model.rowCount() <= 0
        ):
            return False
        next_page = max(1, int(self._page or 1)) + 1
        if next_page in self._loaded_pages:
            return False
        client = self._ensure_client()
        mode = self._mode
        query = self._query
        self._append_seq += 1
        seq = self._append_seq
        self._append_target_page = next_page
        self._in_flight_append_page = next_page
        self._append_query_sig = (mode, query)

        mode_lbl = _MODE_LABELS.get(mode, "全部片库")
        self.state_line.set(f"{mode_lbl} · 正在加载第 {next_page} 页…", retry=False)

        def _work(stop: Callable[[], bool]) -> Any:
            if stop():
                return None
            raw = client.fetch_catalog(
                mode=mode,
                keyword=query,
                page=next_page,
                page_size=_DEFAULT_PAGE_SIZE,
                stop=stop,
            )
            if stop():
                return None
            if isinstance(raw, tuple) and len(raw) == 3:
                catalog_page, total_pages, total_count = raw
            elif isinstance(raw, tuple) and len(raw) == 2:
                catalog_page, total_pages = raw
                total_count = len(getattr(catalog_page, "items", ()) or ())
            else:
                catalog_page = raw
                total_pages = max(1, next_page + (1 if getattr(catalog_page, "has_next", False) else 0))
                total_count = len(getattr(catalog_page, "items", ()) or ())
            return (catalog_page, int(total_pages or 1), int(total_count or 0))

        worker = FnWorker(_work, abandon=True)
        self._append_worker = worker
        self._sync_scroll_status_pill()
        QObject.connect(
            worker,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, wk=worker, s=seq, m=mode, q=query, p=next_page: self._on_append_done(
                wk, s, m, q, p, res, err
            ),
            Qt.QueuedConnection,
        )
        worker.start()
        return True

    def _on_append_done(
        self,
        worker: FnWorker,
        seq: int,
        mode: str,
        query: str,
        req_page: int,
        res: Any,
        err: Any,
    ) -> None:
        disconnect_all(worker.done)
        release(worker)
        if (
            self._db_section_shut
            or seq != self._append_seq
            or (self._mode, self._query) != (mode, query)
            or self.body_stack.currentWidget() is not self.card_view
        ):
            if self._append_worker is worker:
                self._append_worker = None
                self._in_flight_append_page = None
                self._append_target_page = 0
                self._append_query_sig = None
            return

        if err is not None or res is None:
            if self._append_worker is worker:
                self._append_worker = None
            self._in_flight_append_page = None
            self._append_target_page = 0
            self._append_query_sig = None
            msg = redact_log_text(str(err or "加载下一页失败"))
            self._retry_action = self._start_append_next_page
            self.state_line.set(f"加载下一页失败：{msg}", retry=True)
            self._sync_scroll_status_pill()
            return

        self._list_commit_guard = True
        try:
            catalog_page, total_pages, total_count = res
            raw_items = list(getattr(catalog_page, "items", ()) or ())
            added = self._filter_and_dedup_items(raw_items, reset=False)

            actual_page = max(self._page + 1, int(getattr(catalog_page, "page", req_page) or req_page))
            self._page = actual_page
            self._loaded_pages.add(int(req_page))
            self._loaded_pages.add(actual_page)
            if added:
                self._empty_append_streak = 0
            else:
                self._empty_append_streak += 1

            raw_has_next = bool(getattr(catalog_page, "has_next", False))
            if not raw_items or self._empty_append_streak >= _MAX_EMPTY_APPEND_STREAK:
                self._has_next = False
            else:
                self._has_next = raw_has_next

            sb = self.card_view.verticalScrollBar()
            prev_scroll = int(sb.value())
            if added:
                self.card_model.append_items(added)
                if int(sb.value()) != prev_scroll:
                    sb.setValue(prev_scroll)

            self._total_pages = max(self._total_pages, self._page + (1 if self._has_next else 0), int(total_pages or 1))
            total_loaded = self.card_model.rowCount()
            self._total_count = max(total_loaded, self._total_count, int(total_count or 0))

            if self._append_worker is worker:
                self._append_worker = None
            self._in_flight_append_page = None
            self._append_target_page = 0
            self._append_query_sig = None

            self.page_spin.blockSignals(True)
            self.page_spin.setValue(self._page)
            self.page_spin.blockSignals(False)
            self.pager.set(self._page, self._has_next)
            if self._total_pages > 1:
                self.pager.label.setText(f"第 {self._page} / {self._total_pages} 页")
        finally:
            self._list_commit_guard = False

        if added:
            self.refresh_cache_badges()

        mode_lbl = _MODE_LABELS.get(mode, "全部片库")
        if self._has_next:
            self.state_line.set(
                f"{mode_lbl} · 已加载至第 {self._page}/{self._total_pages} 页 · 当前 {total_loaded} 条（共 {self._total_count} 条）",
                retry=False,
            )
        else:
            self.state_line.set(f"{mode_lbl} · 已加载全部 {total_loaded} 条", retry=False)
        self._sync_scroll_status_pill()
        self._sync_back_to_top_visibility()
        self._want_covers()

    # ------------------------------------------------------------------ DPR-aware cover queue
    def _fetch_cover(self, key: Any, stop: Callable[[], bool]) -> bytes:
        client = self._client
        if client is None:
            raise RuntimeError("客户端未就绪")
        return client.fetch_cover(str(key or ""), stop=stop)

    def _want_covers(self) -> None:
        row_count = self.card_model.rowCount()
        if self._db_section_shut or row_count <= 0:
            return
        vis_rows = self.card_view.visible_rows()
        if not vis_rows:
            vis_rows = list(range(min(12, row_count)))
        vis_set = set(vis_rows)

        overscan_rows: list[int] = []
        if vis_rows:
            tail = max(vis_rows)
            for r in range(tail + 1, min(row_count, tail + 1 + _SCROLL_OVERSCAN_COUNT)):
                if r not in vis_set:
                    overscan_rows.append(r)
            if len(overscan_rows) < _SCROLL_OVERSCAN_COUNT:
                head = min(vis_rows)
                need = _SCROLL_OVERSCAN_COUNT - len(overscan_rows)
                for r in range(head - 1, max(-1, head - 1 - need), -1):
                    if r not in vis_set:
                        overscan_rows.append(r)

        prioritized = vis_set | set(overscan_rows)
        keys: list[str] = []
        keep: set[str] = set()
        for r in vis_rows:
            it = self.card_model.item_at(r)
            curl = str(getattr(it, "cover_url", "") or "").strip() if it is not None else ""
            if curl:
                keys.append(curl)
                keep.add(curl)
        for r in overscan_rows:
            it = self.card_model.item_at(r)
            curl = str(getattr(it, "cover_url", "") or "").strip() if it is not None else ""
            if curl:
                keys.append(curl)
        for r in range(row_count):
            if r in prioritized:
                continue
            it = self.card_model.item_at(r)
            curl = str(getattr(it, "cover_url", "") or "").strip() if it is not None else ""
            if curl:
                keys.append(curl)

        if not keys:
            return
        self.covers.want(keys, keep=keep)
        for curl in keys:
            img = self.covers.image(curl)
            if img is not None:
                self.card_model.set_cover_image(curl, img, animate=False)

    def _on_cover_ready(self, key: Any) -> None:
        if self._db_section_shut:
            return
        img = self.covers.image(key)
        if img is None:
            return
        self.card_model.set_cover_image(str(key), img, animate=motion_enabled(self.card_view))
        self.card_view.notify_cover_arrived()

    def _on_cards_scrolled(self, *_args) -> None:
        if not self._db_section_shut:
            self._scroll_cover_timer.start(_SCROLL_COVER_THROTTLE_MS)
            self._sync_back_to_top_visibility()
            self._maybe_trigger_infinite_scroll()

    def _on_scroll_cover_timeout(self) -> None:
        if not self._db_section_shut and self.isVisible():
            self._want_covers()

    def _on_card_metrics_changed(self, *_args) -> None:
        if not self._db_section_shut and self.isVisible():
            self._scroll_cover_timer.start(0)
            self._sync_back_to_top_visibility()

    # ------------------------------------------------------------------ local cache & offline download
    def _cache_manager(self) -> Any:
        if self._cache_manager_override is not None:
            return self._cache_manager_override
        return _shared_cache_manager()

    def _bind_cache_listener(self) -> None:
        if self._db_section_shut or self._unbind_cache_listener is not None:
            return
        mgr = self._cache_manager()
        add_fn = getattr(mgr, "add_listener", None) if mgr is not None else None
        if not callable(add_fn):
            return

        def _on_mgr_event(event: str, payload: Any) -> None:
            if self._db_section_shut:
                return
            try:
                self._cache_event.emit(str(event or ""), payload)
            except RuntimeError:
                pass

        try:
            self._unbind_cache_listener = add_fn(_on_mgr_event)
        except Exception:  # noqa: BLE001
            self._unbind_cache_listener = None

    def _on_cache_event(self, event: str, _payload: Any) -> None:
        if self._db_section_shut:
            return
        if event == "settings_changed":
            self.refresh_cache_dir_hint()
        if not self._cache_badge_timer.isActive():
            self._cache_badge_timer.start(_CACHE_BADGE_DEBOUNCE_MS)

    def _on_cache_badge_timer(self) -> None:
        if self._db_section_shut:
            return
        self.refresh_cache_badges()

    def refresh_cache_dir_hint(self) -> str:
        """Refresh the compact output directory display and tooltip from PortalCacheManager."""
        if self._db_section_shut:
            return ""
        mgr = self._cache_manager()
        dir_str = ""
        eff_fn = getattr(mgr, "effective_output_dir", None) if mgr is not None else None
        if callable(eff_fn):
            try:
                dir_str = str(eff_fn() or "").strip()
            except Exception:  # noqa: BLE001
                dir_str = ""
        if dir_str:
            self._cache_dir_label.set_full(f"缓存目录：{dir_str}")
            tip = f"目录：{dir_str}"
            self._cache_dir_btn.setToolTip(tip)
        else:
            self._cache_dir_label.set_full("缓存目录：默认")
            self._cache_dir_btn.setToolTip("选择本地缓存目录")
        return dir_str

    def _refresh_cache_queue_badge(self, mgr: Any = None) -> None:
        if self._db_section_shut:
            return
        manager = mgr if mgr is not None else self._cache_manager()
        count = 0
        if manager is not None:
            list_fn = getattr(manager, "list_tasks", None)
            if callable(list_fn):
                try:
                    tasks = list_fn(section_key=KEY, status_filter="active") or ()
                    count = sum(1 for t in tasks if getattr(t, "status", "") in ("queued", "running"))
                except Exception:  # noqa: BLE001
                    count = 0
            else:
                active_fn = getattr(manager, "active_count", None)
                if callable(active_fn):
                    try:
                        count = int(active_fn() or 0)
                    except Exception:  # noqa: BLE001
                        count = 0
        self._cache_queue_btn.setText(f"缓存队列 ({count})" if count > 0 else "缓存队列")

    def _find_cached_path_for_item(self, item: Any) -> Path | None:
        if item is None:
            return None
        vid = str(getattr(item, "video_id", "") or "").strip()
        if not vid:
            return None
        mgr = self._cache_manager()
        find_fn = getattr(mgr, "find_cached_path", None) if mgr is not None else None
        if not callable(find_fn):
            return None
        try:
            found = find_fn(KEY, KEY, vid)
        except Exception:  # noqa: BLE001
            return None
        return _is_valid_local_media_file(found)

    def cached_badge_for_item(self, item: Any) -> str:
        """Return ``'本地直放'`` badge label when ``item`` is cached locally."""
        if item is None or not self._cached_card_keys:
            return ""
        vid = str(getattr(item, "video_id", "") or "").strip()
        url = str(getattr(item, "url", "") or "").strip()
        if (
            (vid and (vid in self._cached_card_keys or f"{KEY}:{vid}" in self._cached_card_keys))
            or (url and url in self._cached_card_keys)
        ):
            return LOCAL_DIRECT_PLAY_BADGE
        return ""

    def refresh_cache_badges(self) -> set[str]:
        """Synchronize '已缓存' and '本地直放' badges onto the card grid and update active queue count."""
        if self._db_section_shut:
            return set()
        mgr = self._cache_manager()
        cached_keys: set[str] = set()
        if mgr is not None:
            find_fn = getattr(mgr, "find_cached_path", None)
            is_cached_fn = getattr(mgr, "is_cached", None)
            for item in self.card_model.items():
                vid = str(getattr(item, "video_id", "") or "").strip()
                if not vid:
                    continue
                is_hit = False
                if callable(find_fn):
                    try:
                        is_hit = _is_valid_local_media_file(find_fn(KEY, KEY, vid)) is not None
                    except Exception:  # noqa: BLE001
                        is_hit = False
                elif callable(is_cached_fn):
                    try:
                        is_hit = bool(is_cached_fn(KEY, KEY, vid))
                    except Exception:  # noqa: BLE001
                        is_hit = False
                if is_hit:
                    cached_keys.add(vid)
                    cached_keys.add(f"{KEY}:{vid}")
                    url = str(getattr(item, "url", "") or "").strip()
                    if url:
                        cached_keys.add(url)
        keys_changed = cached_keys != self._cached_card_keys
        self._cached_card_keys = set(cached_keys)
        applied = False
        for target in (self.card_view, self.card_model):
            setter = getattr(target, "set_cached_keys", None)
            if callable(setter):
                try:
                    setter(set(cached_keys))
                    applied = True
                except Exception:  # noqa: BLE001
                    pass
        if applied or keys_changed:
            try:
                self.card_view.viewport().update()
            except RuntimeError:
                pass
        self._refresh_cache_queue_badge(mgr)
        return cached_keys

    def _make_cover_fetcher(self, item_or_url: Any) -> Callable[[], bytes | None] | None:
        cover_url = (
            str(getattr(item_or_url, "cover_url", "") or "").strip()
            if not isinstance(item_or_url, str)
            else item_or_url.strip()
        )
        if not cover_url:
            return None
        client = self._ensure_client()

        def _fetch_unmasked_cover() -> bytes | None:
            raw = client.fetch_cover(cover_url)
            if not raw:
                return None
            data = bytes(raw)
            from ...core.vhub_p5_mask import is_valid_image_bytes, unmask_p5_cover_bytes

            if not is_valid_image_bytes(data):
                data = unmask_p5_cover_bytes(data)
            return data if is_valid_image_bytes(data) else None

        return _fetch_unmasked_cover

    def _make_stream_resolver(
        self,
        item: Any,
        *,
        allow_auto_unlock: bool,
    ) -> Callable[[], tuple[str, dict[str, str], bool]]:
        client = self._ensure_client()
        video_id = str(getattr(item, "video_id", "") or "").strip()
        fallback_url = str(getattr(item, "direct_play_url", "") or "").strip()

        def _resolve_stream() -> tuple[str, dict[str, str], bool]:
            from ...core.vhub_p5_client import P5_UA

            resolved = client.resolve_stream(
                video_id,
                allow_auto_unlock=allow_auto_unlock,
            )
            if isinstance(resolved, tuple) and len(resolved) == 2:
                stream_result, kind = resolved
            else:
                stream_result, kind = resolved, "full"

            stream_url = str(getattr(stream_result, "url", "") or "").strip() or fallback_url
            if not stream_url:
                raise RuntimeError("当前条目暂无可用在线流地址")
            raw_hdrs = getattr(stream_result, "headers", None)
            headers = dict(raw_hdrs) if isinstance(raw_hdrs, dict) else {}
            if not any(k.lower() == "user-agent" for k in headers):
                headers["User-Agent"] = P5_UA

            is_preview = str(kind or "full").strip().lower() == "preview"
            return stream_url, headers, is_preview

        return _resolve_stream

    def _enqueue_p5_item(
        self,
        item: Any,
        *,
        manager: Any = None,
        custom_output_dir: str = "",
        force: bool = False,
    ) -> tuple[Any, str]:
        mgr = manager if manager is not None else self._cache_manager()
        if mgr is None:
            raise RuntimeError("本地缓存管理器未就绪")
        video_id = str(getattr(item, "video_id", "") or "").strip()
        if not video_id:
            raise ValueError("视频编号为空")
        title = str(getattr(item, "title", "") or getattr(item, "code", "") or video_id).strip()
        cover_url = str(getattr(item, "cover_url", "") or "").strip()
        allow_auto_unlock = bool(self.auto_unlock_btn.isChecked())
        badge = str(getattr(item, "badge", "") or "").strip()
        is_preview_hint = bool(badge == "试看" and not str(getattr(item, "direct_play_url", "") or "").strip())

        stream_resolver = self._make_stream_resolver(
            item,
            allow_auto_unlock=allow_auto_unlock,
        )
        cover_fetcher = self._make_cover_fetcher(item)
        return mgr.enqueue_video(
            section_key=KEY,
            source_key=KEY,
            item_id=video_id,
            title=title,
            stream_url="",
            headers=None,
            cover_url=cover_url,
            cover_fetcher=cover_fetcher,
            stream_resolver=stream_resolver,
            custom_output_dir=str(custom_output_dir or "").strip(),
            is_preview=is_preview_hint,
            force=force,
        )

    def _enqueue_single_item(self, item: Any, *, custom_output_dir: str = "") -> None:
        if self._db_section_shut or item is None:
            return
        label = _short_title(getattr(item, "title", "") or getattr(item, "video_id", ""))
        try:
            _task, status = self._enqueue_p5_item(item, custom_output_dir=custom_output_dir)
        except Exception as exc:  # noqa: BLE001
            self.state_line.set(f"加入缓存失败：{redact_log_text(str(exc))}", retry=False)
            return
        if status == "already_cached":
            self.state_line.set(f"已缓存到本地：{label}", retry=False)
        elif status == "already_queued":
            self.state_line.set(f"已在缓存队列中：{label}", retry=False)
        else:
            self.state_line.set(f"已加入本地缓存：{label}", retry=False)
        self.refresh_cache_badges()

    def _enqueue_single_item_with_dir(self, item: Any) -> None:
        if self._db_section_shut or item is None:
            return
        chosen = _pick_cache_directory(
            self,
            manager=self._cache_manager_override,
            title="选择本次缓存目录",
            persist=False,
        )
        if not chosen:
            return
        self._enqueue_single_item(item, custom_output_dir=chosen)

    def _on_pick_cache_dir(self) -> None:
        if self._db_section_shut:
            return
        chosen = _pick_cache_directory(
            self,
            manager=self._cache_manager_override,
            title="选择本地缓存目录",
            persist=True,
        )
        if not chosen:
            return
        self._cache_dir_label.set_full(f"缓存目录：{chosen}")
        tip = f"目录：{chosen}"
        self._cache_dir_btn.setToolTip(tip)
        self.state_line.set(f"输出目录已设为：{chosen}", retry=False)
        self.refresh_cache_badges()

    def _on_cache_current_page(self) -> None:
        if self._db_section_shut:
            return
        items = [it for it in self.card_model.items() if not _is_p5_trial_item(it)]
        if not items:
            self.state_line.set("当前页暂无可缓存视频", retry=False)
            return
        mgr = self._cache_manager()
        if mgr is None:
            self.state_line.set("本地缓存服务未就绪", retry=False)
            return
        added = 0
        already_queued = 0
        already_cached = 0
        for item in items:
            try:
                _task, status = self._enqueue_p5_item(item, manager=mgr)
            except Exception:  # noqa: BLE001
                continue
            if status == "already_cached":
                already_cached += 1
            elif status == "already_queued":
                already_queued += 1
            else:
                added += 1
        if added > 0:
            extras: list[str] = []
            if already_cached > 0:
                extras.append(f"跳过已缓存 {already_cached} 部")
            if already_queued > 0:
                extras.append(f"已在队列 {already_queued} 部")
            suffix = f"（{'，'.join(extras)}）" if extras else ""
            self.state_line.set(f"已加入 {added} 部本页视频缓存{suffix}", retry=False)
        elif already_cached == len(items):
            self.state_line.set("当前页视频均已缓存", retry=False)
        elif already_queued > 0:
            self.state_line.set("当前页未缓存视频均已在队列中", retry=False)
        else:
            self.state_line.set("当前页暂无可缓存视频", retry=False)
        self.refresh_cache_badges()

    def _is_signed_in_for_purchased(self, client: Any) -> bool:
        info = self._account_info or (getattr(client, "current_account", None) if client is not None else None)
        if info is not None:
            oid = str(getattr(info, "oauth_id", "") or "").strip()
            tok = str(getattr(info, "token", "") or "").strip()
            if oid or tok:
                return True
        if client is not None:
            cur_oauth = str(getattr(client, "current_oauth", "") or "").strip()
            if cur_oauth:
                return True
        return False

    def _cancel_purchased_cache_worker(self) -> None:
        self._purchased_cache_seq += 1
        wk = self._purchased_cache_worker
        self._purchased_cache_worker = None
        if wk is not None:
            disconnect_all(wk.done)
            wk.cancel()
            release(wk)
        if hasattr(self, "_cache_purchased_btn") and not self._db_section_shut:
            try:
                self._cache_purchased_btn.setEnabled(True)
            except RuntimeError:
                pass

    @staticmethod
    def _collect_purchased_items(client: Any, stop: Callable[[], bool]) -> list[Any]:
        seen_ids: set[str] = set()
        collected: list[Any] = []

        def _append_items(seq_items: Any) -> None:
            for it in seq_items or ():
                if _is_p5_trial_item(it):
                    continue
                vid = " ".join(str(getattr(it, "video_id", "") or "").split()).strip()
                if not vid or vid in seen_ids:
                    continue
                seen_ids.add(vid)
                collected.append(it)

        fetch_purchased = getattr(client, "fetch_purchased_videos", None)
        if callable(fetch_purchased):
            try:
                params = inspect.signature(fetch_purchased).parameters
            except (TypeError, ValueError):
                params = {}
            kwargs: dict[str, Any] = {}
            if "stop" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
                kwargs["stop"] = stop
            raw = fetch_purchased(**kwargs)
            if isinstance(raw, tuple) and raw:
                first = raw[0]
                _append_items(getattr(first, "items", first))
            else:
                _append_items(getattr(raw, "items", raw))
            return collected

        for pg in range(1, _MAX_PURCHASED_PAGES + 1):
            if stop():
                return []
            raw = client.fetch_catalog(
                mode="purchased",
                keyword="",
                page=pg,
                page_size=50,
                stop=stop,
            )
            if stop():
                return []
            if isinstance(raw, tuple) and len(raw) >= 2:
                catalog_page = raw[0]
                total_pages = int(raw[1] or 1)
            else:
                catalog_page = raw
                total_pages = pg + (1 if getattr(catalog_page, "has_next", False) else 0)
            page_items = list(getattr(catalog_page, "items", ()) or ())
            if not page_items:
                break
            before = len(collected)
            _append_items(page_items)
            has_next = bool(getattr(catalog_page, "has_next", pg < total_pages))
            if not has_next or pg >= total_pages or len(collected) == before:
                break
        return collected

    def _on_cache_purchased(self) -> None:
        if self._db_section_shut:
            return
        client = self._ensure_client()
        if not self._is_signed_in_for_purchased(client):
            self.state_line.set("请先登录账号后再补缓存已购视频", retry=False)
            return
        self._cancel_purchased_cache_worker()
        seq = self._purchased_cache_seq
        self._cache_purchased_btn.setEnabled(False)
        self.state_line.set("正在获取已购视频列表…", retry=False)

        def _work(stop: Callable[[], bool]) -> list[Any]:
            if stop():
                return []
            return self._collect_purchased_items(client, stop)

        worker = FnWorker(_work, abandon=True)
        self._purchased_cache_worker = worker
        QObject.connect(
            worker,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, wk=worker, s=seq: self._on_purchased_cache_loaded(wk, s, res, err),
            Qt.QueuedConnection,
        )
        worker.start()

    def _on_purchased_cache_loaded(
        self,
        worker: FnWorker,
        seq: int,
        res: Any,
        err: Any,
    ) -> None:
        if self._purchased_cache_worker is worker:
            self._purchased_cache_worker = None
        disconnect_all(worker.done)
        release(worker)
        if self._db_section_shut:
            return
        self._cache_purchased_btn.setEnabled(True)
        if seq != self._purchased_cache_seq:
            return
        if err is not None:
            raw_err = str(err or "")
            low = raw_err.lower()
            if any(tok in low for tok in _AUTH_PROMPT_TOKENS):
                self.state_line.set("请先登录账号后再补缓存已购视频", retry=False)
            else:
                self.state_line.set(f"获取已购视频失败：{redact_log_text(raw_err)}", retry=False)
            return

        purchased_items = list(res or ())
        if not purchased_items:
            self.state_line.set("当前账号暂无已购视频", retry=False)
            return

        mgr = self._cache_manager()
        if mgr is None:
            self.state_line.set("本地缓存服务未就绪", retry=False)
            return

        is_cached_fn = getattr(mgr, "is_cached", None)
        uncached: list[Any] = []
        for item in purchased_items:
            vid = str(getattr(item, "video_id", "") or "").strip()
            if not vid:
                continue
            already = False
            if callable(is_cached_fn):
                try:
                    already = bool(is_cached_fn(KEY, KEY, vid))
                except Exception:  # noqa: BLE001
                    already = False
            if not already:
                uncached.append(item)

        if not uncached:
            self.state_line.set("全部已购视频均已缓存", retry=False)
            self.refresh_cache_badges()
            return

        added = 0
        already_queued = 0
        for item in uncached:
            try:
                _task, status = self._enqueue_p5_item(item, manager=mgr)
            except Exception:  # noqa: BLE001
                continue
            if status in ("queued", "requeued"):
                added += 1
            elif status == "already_queued":
                already_queued += 1

        if added > 0:
            self.state_line.set(f"已加入 {added} 部已购视频缓存", retry=False)
        elif already_queued > 0:
            self.state_line.set("未缓存已购视频均已在队列中", retry=False)
        else:
            self.state_line.set("全部已购视频均已缓存", retry=False)
        self.refresh_cache_badges()

    def _on_open_cache_queue(self) -> Any:
        if self._db_section_shut:
            return None
        dlg = _open_cache_dialog(self, manager=self._cache_manager_override, section_key=KEY)
        if dlg is not None:
            if dlg is not self._cache_dialog:
                self._cache_dialog = dlg
                self._cache_dialog_connected = False
            if not self._cache_dialog_connected and hasattr(dlg, "open_item_requested"):
                try:
                    dlg.open_item_requested.connect(self._on_cache_dialog_open_item)
                    self._cache_dialog_connected = True
                except (RuntimeError, TypeError):
                    pass
        return dlg

    def _on_cache_dialog_open_item(
        self,
        section_key: str,
        source_key: str,
        item_id: str,
        output_path: str,
    ) -> None:
        if self._db_section_shut:
            return
        if str(section_key or "").strip().lower() != KEY:
            return
        self.open_cached_item(source_key, item_id, output_path)

    def _context_menu_qss(self) -> str:
        t = studio_theme.token
        menu_c = studio_theme.color("menu")
        hov_c = studio_theme.color("hover")
        border_tok = t("border")
        divider_tok = t("divider")
        text_menu_c = _ensure_wcag_contrast(studio_theme.color("text"), menu_c, 4.5)
        muted_menu_c = _ensure_wcag_contrast(studio_theme.color("muted"), menu_c, 4.5)
        text_hov_c = _ensure_wcag_contrast(studio_theme.color("text"), hov_c, 4.5)
        return (
            f"QMenu {{ background: {menu_c.name()}; color: {text_menu_c.name()};"
            f" border: 1px solid {border_tok}; border-radius: 8px; padding: 4px; }}"
            f"QMenu::item {{ padding: 6px 14px; border-radius: 5px; }}"
            f"QMenu::item:selected {{ background: {hov_c.name()}; color: {text_hov_c.name()}; }}"
            f"QMenu::item:disabled {{ color: {muted_menu_c.name()}; }}"
            f"QMenu::separator {{ height: 1px; background: {divider_tok}; margin: 4px 8px; }}"
        )

    def _close_context_menu(self) -> None:
        menu = self._ctx_menu
        self._ctx_menu = None
        if menu is not None:
            try:
                menu.hide()
                menu.close()
                menu.deleteLater()
            except RuntimeError:
                pass

    def _on_card_download_requested(self, index: QModelIndex) -> None:
        if self._db_section_shut or not index.isValid():
            return
        item = self.card_model.item_at(index.row())
        if item is None:
            return
        self._enqueue_single_item(item)

    def _on_card_context_menu(self, index: QModelIndex, global_pos: QPoint) -> None:
        if self._db_section_shut or not index.isValid():
            return
        item = self.card_model.item_at(index.row())
        if item is None:
            return
        self._close_context_menu()
        cached_path = self._find_cached_path_for_item(item)

        menu = QMenu(self)
        menu.setObjectName("dbP5CardContextMenu")
        menu.setStyleSheet(self._context_menu_qss())

        act_online = menu.addAction("在线播放")
        act_online.triggered.connect(lambda _c=False, it=item: self._play_item(it, force_online=True))

        act_local = menu.addAction("播放本地缓存")
        act_local.setEnabled(cached_path is not None)
        if cached_path is not None:
            act_local.triggered.connect(
                lambda _c=False, it=item, p=cached_path: self._play_local_item(it, p)
            )

        menu.addSeparator()

        act_cache = menu.addAction("缓存到本地")
        act_cache.triggered.connect(lambda _c=False, it=item: self._enqueue_single_item(it))

        act_cache_dir = menu.addAction("选择目录并缓存…")
        act_cache_dir.triggered.connect(
            lambda _c=False, it=item: self._enqueue_single_item_with_dir(it)
        )

        menu.addSeparator()

        act_reveal = menu.addAction("打开所在目录")
        act_reveal.setEnabled(cached_path is not None)
        if cached_path is not None:
            act_reveal.triggered.connect(lambda _c=False, p=cached_path: _reveal_in_explorer(p))

        act_manage = menu.addAction("打开缓存管理")
        act_manage.triggered.connect(lambda _c=False: self._on_open_cache_queue())

        def _cleanup_on_hide(m: QMenu = menu) -> None:
            if self._ctx_menu is m:
                self._ctx_menu = None
            try:
                m.deleteLater()
            except RuntimeError:
                pass

        menu.aboutToHide.connect(_cleanup_on_hide)
        self._ctx_menu = menu
        menu.popup(global_pos)

    def open_cached_item(self, source_key: str, item_id: str, output_path: str) -> bool:
        """Play a locally cached P5 video directly without network requests."""
        if self._db_section_shut:
            return False
        vid = str(item_id or "").strip()
        src = str(source_key or KEY).strip() or KEY
        mgr = self._cache_manager()

        resolved_path = _is_valid_local_media_file(output_path)
        if resolved_path is None and mgr is not None and vid:
            find_fn = getattr(mgr, "find_cached_path", None)
            if callable(find_fn):
                try:
                    resolved_path = _is_valid_local_media_file(find_fn(KEY, src, vid))
                except Exception:  # noqa: BLE001
                    resolved_path = None
        if resolved_path is None:
            self.state_line.set("本地缓存文件不存在或已被移除", retry=False)
            self.refresh_cache_badges()
            return False

        matched: Any = None
        if vid:
            for cand in self.card_model.items():
                if str(getattr(cand, "video_id", "") or "").strip() == vid:
                    matched = cand
                    break
        if matched is None:
            title = resolved_path.stem
            cover_url = ""
            if mgr is not None and vid:
                get_task = getattr(mgr, "get_task", None)
                if callable(get_task):
                    try:
                        task = get_task(f"{KEY}:{src}:{vid}")
                        if task is not None:
                            title = str(getattr(task, "title", "") or title).strip()
                            cover_url = str(getattr(task, "cover_url", "") or "").strip()
                    except Exception:  # noqa: BLE001
                        pass
            matched = VhubVideoItem(
                site_key=KEY,
                video_id=vid or resolved_path.stem,
                title=title,
                url=QUrl.fromLocalFile(str(resolved_path.resolve())).toString(),
                cover_url=cover_url,
            )
        return self._play_local_item(matched, resolved_path)

    def _play_local_item(self, item: Any, local_path: Path | str) -> bool:
        if self._db_section_shut or item is None:
            return False
        resolved_path = _is_valid_local_media_file(local_path)
        if resolved_path is None:
            self.state_line.set("本地缓存文件不存在或已被移除", retry=False)
            self.refresh_cache_badges()
            return False

        self._cancel_stream_resolve(silent=True)
        self._last_online_stream = None
        visible_items = self.card_model.items()

        play_local = getattr(self.player_bridge, "play_local_file", None)
        started = False
        if callable(play_local):
            try:
                started = bool(
                    play_local(
                        item,
                        str(resolved_path),
                        queue=visible_items,
                        section_key=KEY,
                    )
                )
            except TypeError:
                started = bool(play_local(item, str(resolved_path), queue=visible_items))
        else:
            file_url = QUrl.fromLocalFile(str(resolved_path.resolve())).toString()
            local_stream = VhubStreamResult(
                url=file_url,
                headers={},
                is_hls=False,
                candidates=(
                    VhubStreamCandidate(
                        url=file_url,
                        label="本地缓存",
                        quality="本地",
                        is_hls=False,
                    ),
                ),
                title=str(getattr(item, "title", "") or ""),
                code=str(getattr(item, "code", "") or ""),
            )
            started = bool(self.player_bridge.play_stream(item, local_stream, queue=visible_items))

        if started:
            self.state_line.set("正在播放本地缓存", retry=False)
        else:
            self.state_line.set("无法打开本地缓存文件", retry=False)
        return started

    def _sync_player_cache_context(self, item: Any, stream: Any, *, is_preview: bool = False) -> None:
        if self._db_section_shut or item is None or stream is None:
            return
        stream_url = str(getattr(stream, "url", "") or "").strip()
        if not stream_url or stream_url.lower().startswith("file:"):
            return
        vid = str(getattr(item, "video_id", "") or "").strip()
        title = str(getattr(item, "title", "") or getattr(stream, "title", "") or vid).strip()
        cover_url = str(getattr(item, "cover_url", "") or "").strip()
        raw_hdrs = getattr(stream, "headers", None)
        headers = dict(raw_hdrs) if isinstance(raw_hdrs, dict) else {}
        cover_fetcher = self._make_cover_fetcher(item)

        payload: dict[str, Any] = {
            "section_key": KEY,
            "source_key": KEY,
            "item_id": vid,
            "title": title,
            "stream_url": stream_url,
            "headers": headers,
            "cover_url": cover_url,
            "is_preview": bool(is_preview),
            "cover_fetcher": cover_fetcher,
        }

        targets: list[Any] = [self.player_bridge]
        pwin = getattr(self.player_bridge, "player_window", None)
        if pwin is not None:
            targets.append(pwin)
        for target in targets:
            setter = getattr(target, "set_cache_context", None)
            if not callable(setter):
                continue
            try:
                sig = inspect.signature(setter).parameters
                has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.values())
                call_kw = payload if has_varkw else {k: v for k, v in payload.items() if k in sig}
                setter(**call_kw)
            except Exception:  # noqa: BLE001
                pass

    def _on_bridge_playback_started(self, item: Any) -> None:
        if self._db_section_shut or item is None or self._last_online_stream is None:
            return
        rec_item, rec_stream, rec_preview = self._last_online_stream
        if str(getattr(rec_item, "video_id", "") or "") == str(getattr(item, "video_id", "") or ""):
            self._sync_player_cache_context(rec_item, rec_stream, is_preview=rec_preview)

    # ------------------------------------------------------------------ online streaming playback
    def _on_card_clicked(self, index: QModelIndex) -> None:
        if self._db_section_shut or self.body_stack.currentWidget() is not self.card_view:
            return
        if not index.isValid():
            return
        item = self.card_model.item_at(index.row())
        if item is None:
            return
        item_url = str(getattr(item, "url", "") or "")
        if item_url and self.card_model.resolving_url() == item_url:
            if (
                self._resolving_started_at > 0.0
                and (time.monotonic() - self._resolving_started_at) < _RESOLVE_CANCEL_DEBOUNCE_S
            ):
                return
            self._cancel_stream_resolve()
            return
        cached_path = self._find_cached_path_for_item(item)
        if cached_path is not None:
            self._play_local_item(item, cached_path)
            return
        self._play_item(item)

    def _on_player_resolve_requested(self, item: Any) -> None:
        if self._db_section_shut or item is None:
            return
        cached_path = self._find_cached_path_for_item(item)
        if cached_path is not None:
            self._play_local_item(item, cached_path)
            return
        self._play_item(item)

    def _on_player_closed(self) -> None:
        self._last_online_stream = None
        self._cancel_stream_resolve(silent=True)

    def _on_resolve_watchdog_timeout(self) -> None:
        if self._db_section_shut or self._resolving_item is None:
            return
        item = self._resolving_item
        self._cancel_stream_resolve(silent=True)
        self._retry_action = lambda it=item: self._play_item(it, force_online=True)
        self.state_line.set("播放地址解析超时，请点击重试", retry=True)

    def _cancel_stream_resolve(self, *, silent: bool = False) -> None:
        had_active = bool(self._resolving_item is not None or self.card_model.resolving_url())
        self._stream_seq += 1
        self._resolve_watchdog.stop()
        self._resolving_item = None
        self._resolving_started_at = 0.0
        self.card_model.set_resolving_url("")
        self.card_view.sync_animation_state()
        cancel_fn = getattr(self.player_bridge, "cancel_pending", None)
        if callable(cancel_fn):
            try:
                cancel_fn(bump_generation=True)
            except Exception:  # noqa: BLE001
                pass
        if had_active and not silent:
            self.state_line.set("已取消播放地址解析", retry=False)

    def _sync_active_host_combo(self) -> None:
        if self._client is None:
            return
        active = str(getattr(self._client, "active_host", "") or "").strip()
        if not active:
            return
        for i in range(self.host_combo.count()):
            if str(self.host_combo.itemData(i) or "").strip() == active:
                if self.host_combo.currentIndex() != i:
                    self.host_combo.blockSignals(True)
                    try:
                        self.host_combo.setCurrentIndex(i)
                    finally:
                        self.host_combo.blockSignals(False)
                break

    @staticmethod
    def _snapshot_client_account(client: Any) -> Any:
        cur = getattr(client, "current_account", None)
        if cur is not None:
            return cur
        refresh_fn = getattr(client, "refresh_account", None)
        if callable(refresh_fn):
            try:
                info = refresh_fn()
                if info is not None:
                    return info
            except Exception:  # noqa: BLE001
                pass
        return None

    def _play_item(self, item: VhubVideoItem, *, force_online: bool = False) -> None:
        if self._db_section_shut or item is None:
            return
        if not force_online:
            cached_path = self._find_cached_path_for_item(item)
            if cached_path is not None:
                self._play_local_item(item, cached_path)
                return
        client = self._ensure_client()
        self._stream_seq += 1
        seq = self._stream_seq
        self._resolving_item = item
        self._resolving_started_at = time.monotonic()
        self._retry_action = lambda it=item, fo=force_online: self._play_item(it, force_online=fo)

        item_url = str(getattr(item, "url", "") or "")
        self.card_model.set_resolving_url(item_url)
        self.card_view.sync_animation_state()
        self.state_line.set("正在解析播放地址…", retry=False)
        self._resolve_watchdog.start(_RESOLVE_WATCHDOG_MS)

        allow_auto_unlock = bool(self.auto_unlock_btn.isChecked())
        video_id = str(getattr(item, "video_id", "") or "").strip()
        visible_items = self.card_model.items()

        def _resolve(is_cancelled: Callable[[], bool]) -> VhubStreamResult | None:
            if is_cancelled() or self._db_section_shut:
                return None
            try:
                resolved = client.resolve_stream(
                    video_id,
                    allow_auto_unlock=allow_auto_unlock,
                    stop=is_cancelled,
                )
            except Exception as exc:  # noqa: BLE001
                if not is_cancelled() and not self._db_section_shut:
                    self._stream_resolve_outcome.emit(
                        seq,
                        item,
                        "",
                        redact_log_text(str(exc) or "解析播放地址失败"),
                        None,
                    )
                return None

            if is_cancelled() or self._db_section_shut:
                return None

            if isinstance(resolved, tuple) and len(resolved) == 2:
                stream_result, kind = resolved
            else:
                stream_result, kind = resolved, "full"

            kind_str = str(kind or "full").strip().lower()
            acct_snapshot = None
            if kind_str == "unlocked" and not is_cancelled():
                acct_snapshot = self._snapshot_client_account(client)

            if stream_result is None or not str(getattr(stream_result, "url", "") or "").strip():
                self._stream_resolve_outcome.emit(seq, item, "", "当前条目暂无可用在线流地址", acct_snapshot)
                return None

            self._last_online_stream = (item, stream_result, kind_str == "preview")
            self._stream_resolve_outcome.emit(seq, item, kind_str, "", acct_snapshot)
            return stream_result

        self.player_bridge.resolve_and_play_async(item, _resolve, queue=visible_items)

    def _on_stream_resolve_outcome(
        self,
        seq: int,
        item: Any,
        kind: str,
        error_msg: str,
        acct_snapshot: Any,
    ) -> None:
        if self._db_section_shut or seq != self._stream_seq:
            return
        self._resolve_watchdog.stop()
        self._resolving_item = None
        self._resolving_started_at = 0.0
        self.card_model.set_resolving_url("")
        self.card_view.sync_animation_state()

        if acct_snapshot is not None:
            self._apply_account_info(acct_snapshot)
            if self._account_dialog is not None:
                try:
                    self._account_dialog.reload()
                except RuntimeError:
                    self._account_dialog = None

        if error_msg:
            self._retry_action = lambda it=item: self._play_item(it, force_online=True)
            self.state_line.set(f"播放解析失败：{error_msg}", retry=True)
            return

        if self._last_online_stream is not None:
            rec_item, rec_stream, rec_preview = self._last_online_stream
            if str(getattr(rec_item, "video_id", "") or "") == str(getattr(item, "video_id", "") or ""):
                self._sync_player_cache_context(rec_item, rec_stream, is_preview=rec_preview)

        if kind == "unlocked":
            self.state_line.set("已解锁并播放完整版", retry=False)
        elif kind == "preview":
            self.state_line.set("正在播放试看片段（未解锁完整版）", retry=False)
        else:
            self.state_line.set("正在播放完整版", retry=False)


__all__ = [
    "KEY",
    "LOCAL_DIRECT_PLAY_BADGE",
    "SCROLL_STATUS_ALL_LOADED",
    "SCROLL_STATUS_MORE",
    "DbP5AccountDialog",
    "DbP5BottomLoadingSkeleton",
    "DbP5VodSection",
    "is_p5_trial_item",
    "mount_p5vod_section",
]
