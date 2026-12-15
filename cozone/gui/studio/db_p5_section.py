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

import logging
import time
from typing import Any, Callable

from PySide6.QtCore import QModelIndex, QObject, SIGNAL, QSize, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ...core.search_history_store import EphemeralSearchHistory
from ...core.vhub_models import VhubStreamResult, VhubVideoItem
from ..qthreads import FnWorker, disconnect_all, release
from .db_section import DbSectionPage
from .motion import motion_enabled
from .search_history_bar import SearchHistoryBar
from .section_kit import Pager, PictureQueue, StateLine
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
_RESOLVE_CANCEL_DEBOUNCE_S = 0.45
_RESOLVE_WATCHDOG_MS = 16_000
_DEFAULT_PAGE_SIZE = 24
_MIN_OAUTH_LEN = 12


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

        def _work(stop: Callable[[], bool]) -> Any:
            from ...core.vhub_p5_farm import farm_coins

            def _progress(i: int, total: int, ok: int, est: int) -> None:
                self.farm_progress.emit(int(i), int(total), int(ok), int(est))

            return farm_coins(client, times, progress=_progress, stop=stop)

        worker = FnWorker(_work, abandon=False)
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
        wk.cancel()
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

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        host: QWidget | None = None,
        client: Any = None,
        player_bridge: VhubPlayerBridge | None = None,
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

        self._stream_resolve_outcome.connect(self._on_stream_resolve_outcome, Qt.QueuedConnection)

        self.player_bridge = (
            player_bridge if player_bridge is not None else VhubPlayerBridge(host=host, parent=self)
        )
        self.player_bridge.resolve_item_requested.connect(self._on_player_resolve_requested)
        if hasattr(self.player_bridge, "player_closed"):
            self.player_bridge.player_closed.connect(self._on_player_closed)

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
        self.card_view = VhubCardView(self.card_model, self.card_delegate, self.body_stack)
        self.card_view.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOn)
        self.card_view.clicked.connect(self._on_card_clicked)
        self.card_view.verticalScrollBar().valueChanged.connect(self._on_cards_scrolled)
        self.card_view.metrics_changed.connect(self._on_card_metrics_changed)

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

        # Bottom Bar: state_line + pager + page_spin + page_jump_btn
        self.state_line = StateLine(self)
        self.state_line.setObjectName("dbP5StateLine")
        self.state_line.retry.connect(self._on_retry)
        root.addWidget(self.state_line)

        pager_row = QHBoxLayout()
        pager_row.setContentsMargins(0, 0, 0, 0)
        pager_row.setSpacing(6)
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
        menu_c = studio_theme.color("menu")
        border_tok = t("border")
        cap_bg_c = card2_c if studio_theme.is_dark else card_c

        text_bg_c = _ensure_wcag_contrast(studio_theme.color("text"), bg_c, 4.5)
        muted_bg_c = _ensure_wcag_contrast(studio_theme.color("muted"), bg_c, 4.5)
        text_card_c = _ensure_wcag_contrast(studio_theme.color("text"), card_c, 4.5)
        text_card2_c = _ensure_wcag_contrast(studio_theme.color("text"), card2_c, 4.5)
        muted_card2_c = _ensure_wcag_contrast(studio_theme.color("muted"), card2_c, 4.5)
        text_inp_c = _ensure_wcag_contrast(studio_theme.color("text"), inp_c, 4.5)
        muted_inp_c = _ensure_wcag_contrast(studio_theme.color("muted"), inp_c, 4.5)
        text_hov_c = _ensure_wcag_contrast(studio_theme.color("text"), hov_c, 4.5)
        text_menu_c = _ensure_wcag_contrast(studio_theme.color("text"), menu_c, 4.5)
        text_cap_c = _ensure_wcag_contrast(studio_theme.color("text"), cap_bg_c, 4.5)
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
        if self.auto_unlock_btn.isChecked():
            self.auto_unlock_btn.setIcon(
                studio_theme.icon("check", "accent_fg", 13, color_override=pri_fg_c.name())
            )
        else:
            self.auto_unlock_btn.setIcon(
                studio_theme.icon("sparkles", "muted", 13, color_override=muted_card2_c.name())
            )

        self._resync_card_grid()
        QTimer.singleShot(0, self._resync_card_grid)
        self.card_view.viewport().update()
        self.skeleton.update()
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
            self._want_covers()

    def on_leave(self) -> None:
        self._entered = False
        was_loading = self._catalog_worker is not None
        if was_loading:
            self._interrupted_query = (self._mode, self._query, self._page)
        self._scroll_cover_timer.stop()
        self._cancel_catalog_load()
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

        self.card_view.sync_animation_state()

    def handle_escape(self) -> bool:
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

        unbind = getattr(self, "_unbind_theme", None)
        self._unbind_theme = None
        if callable(unbind):
            unbind()

        self._cancel_catalog_load()
        self._cancel_account_worker()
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

        close_covers = getattr(self.covers, "close", None) or getattr(self.covers, "shutdown", None)
        if callable(close_covers):
            try:
                close_covers()
            except Exception:  # noqa: BLE001
                pass

        for obj in (self.player_bridge, self.card_view, self.skeleton):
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
        super().hideEvent(event)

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
    def _cancel_catalog_load(self) -> None:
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
        self._cancel_catalog_load()
        client = self._ensure_client()

        seq = self._catalog_seq
        mode = self._mode
        query = self._query
        page = max(1, int(self._page or 1))
        need_auth = bool(ensure_auth or self._account_info is None)

        self.body_stack.setCurrentWidget(self.skeleton)
        self.state_line.set("正在加载片库…", retry=False)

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
            return

        acct_info, catalog_page, total_pages, total_count = res
        if acct_info is not None:
            self._apply_account_info(acct_info)
        self._sync_active_host_combo()

        items = list(getattr(catalog_page, "items", ()) or ())
        actual_page = max(1, int(getattr(catalog_page, "page", page) or page))
        self._page = actual_page
        self._total_pages = max(1, int(total_pages or 1))
        self._total_count = max(len(items), int(total_count or 0))
        self._has_next = bool(getattr(catalog_page, "has_next", self._page < self._total_pages))

        self.page_spin.blockSignals(True)
        self.page_spin.setValue(self._page)
        self.page_spin.blockSignals(False)
        self.pager.set(self._page, self._has_next)
        if self._total_pages > 1:
            self.pager.label.setText(f"第 {self._page} / {self._total_pages} 页")

        if not items:
            self.card_model.set_items(())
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
            return

        self.card_model.set_items(items)
        self.body_stack.setCurrentWidget(self.card_view)
        self.card_view.scrollToTop()
        mode_lbl = _MODE_LABELS.get(mode, "全部片库")
        self.state_line.set(
            f"{mode_lbl} · 第 {self._page}/{self._total_pages} 页 · 当前 {len(items)} 条（共 {self._total_count} 条）",
            retry=False,
        )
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

    def _on_scroll_cover_timeout(self) -> None:
        if not self._db_section_shut and self.isVisible():
            self._want_covers()

    def _on_card_metrics_changed(self, *_args) -> None:
        if not self._db_section_shut and self.isVisible():
            self._scroll_cover_timer.start(0)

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
        self._play_item(item)

    def _on_player_resolve_requested(self, item: Any) -> None:
        if self._db_section_shut or item is None:
            return
        self._play_item(item)

    def _on_player_closed(self) -> None:
        self._cancel_stream_resolve(silent=True)

    def _on_resolve_watchdog_timeout(self) -> None:
        if self._db_section_shut or self._resolving_item is None:
            return
        item = self._resolving_item
        self._cancel_stream_resolve(silent=True)
        self._retry_action = lambda it=item: self._play_item(it)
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

    def _play_item(self, item: VhubVideoItem) -> None:
        if self._db_section_shut or item is None:
            return
        client = self._ensure_client()
        self._stream_seq += 1
        seq = self._stream_seq
        self._resolving_item = item
        self._resolving_started_at = time.monotonic()
        self._retry_action = lambda it=item: self._play_item(it)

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
            self._retry_action = lambda it=item: self._play_item(it)
            self.state_line.set(f"播放解析失败：{error_msg}", retry=True)
            return

        if kind == "unlocked":
            self.state_line.set("已解锁并播放完整版", retry=False)
        elif kind == "preview":
            self.state_line.set("正在播放试看片段（未解锁完整版）", retry=False)
        else:
            self.state_line.set("正在播放完整版", retry=False)


__all__ = [
    "KEY",
    "DbP5AccountDialog",
    "DbP5VodSection",
    "mount_p5vod_section",
]
