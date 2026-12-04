"""Compact Studio auth, session, and per-workspace proxy toolbar for the isolated JavDB workspace."""
from __future__ import annotations

from collections.abc import Callable
import re
import weakref

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLayout,
    QLineEdit,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ...core.javdb_models import JavdbPageState, access_state_ui_spec
from ...core.javdb_session import redact_sensitive_text
from .theme import studio_theme
from .widgets import StatusBadge

_DEFAULT_STATUS = "javdb.com"
_CONTROL_HEIGHT = 32
_MAX_HINT_LEN = 80
_MIN_PANEL_W = 400
_PROXY_MODE_ITEMS: tuple[tuple[str, str], ...] = (
    ("跟随全局", "global"),
    ("直连", "direct"),
    ("工作区代理", "custom"),
)
_VALID_PROXY_MODES = frozenset(mode for _, mode in _PROXY_MODE_ITEMS)
_CTRL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")


def _clean_single_line(text: str) -> str:
    return _CTRL_CHARS_RE.sub(" ", str(text or "")).strip()


def _primary_icon_color() -> str:
    """Match theme.py primary button foreground across all dark/light Studio themes."""
    return "#09090b" if studio_theme.is_dark else "#ffffff"


def _bind_theme_refresh(widget: QWidget, on_refresh: Callable[[], None]) -> Callable[[], None]:
    """Connect ``studio_theme.theme_changed`` using a weakref/shutdown-safe unbind guard."""
    ref = weakref.ref(widget)
    bound = [True]

    def _unbind(*_args) -> None:
        if not bound[0]:
            return
        bound[0] = False
        try:
            studio_theme.theme_changed.disconnect(_on_theme)
        except (RuntimeError, TypeError):
            pass

    def _on_theme(_name: str = "") -> None:
        w = ref()
        if w is None:
            _unbind()
            return
        try:
            _ = w.objectName()
            on_refresh()
        except RuntimeError:
            _unbind()

    studio_theme.theme_changed.connect(_on_theme)
    try:
        widget.destroyed.connect(_unbind)
    except (AttributeError, RuntimeError, TypeError):
        pass
    return _unbind


def _make_button(
    parent: QWidget,
    label: str,
    *,
    object_name: str,
    tooltip: str = "",
    tier: str = "",
    pill: bool = False,
    icon_only: bool = False,
    height: int = _CONTROL_HEIGHT,
    accessible_name: str = "",
) -> QPushButton:
    btn = QPushButton(label, parent)
    btn.setObjectName(object_name)
    btn.setAutoDefault(False)
    btn.setCursor(Qt.PointingHandCursor)
    if tier:
        btn.setProperty("tier", tier)
    if pill:
        btn.setProperty("pill", True)
    if icon_only:
        btn.setFixedSize(height, height)
        btn.setIconSize(QSize(15, 15))
        btn.setStyleSheet("QPushButton { padding: 0px; }")
    else:
        btn.setFixedHeight(height)
        btn.setIconSize(QSize(14, 14))
        px = 11 if pill else 10
        btn.setStyleSheet(f"QPushButton {{ padding: 0px {px}px; }}")
    if tooltip:
        btn.setToolTip(tooltip)
    if accessible_name:
        btn.setAccessibleName(accessible_name)
    return btn


class _ElidedLabel(QLabel):
    """Plain-text QLabel that visually elides overflow while preserving exact .text()."""

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self.setTextFormat(Qt.PlainText)

    def setText(self, text: str) -> None:  # noqa: N802
        self.setTextFormat(Qt.PlainText)
        super().setText(text)
        self._sync_tooltip()
        self.update()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._sync_tooltip()

    def _sync_tooltip(self) -> None:
        full = self.text()
        avail = self.contentsRect().width()
        if full and avail > 0 and self.fontMetrics().horizontalAdvance(full) > avail:
            self.setToolTip(full)
        else:
            self.setToolTip("")

    def paintEvent(self, _event) -> None:  # noqa: N802
        rect = self.contentsRect()
        if rect.width() <= 0 or rect.height() <= 0:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.TextAntialiasing, True)
        painter.setFont(self.font())
        painter.setPen(studio_theme.color("muted" if self.isEnabled() else "disabled"))
        elided = self.fontMetrics().elidedText(self.text(), Qt.ElideRight, rect.width())
        painter.drawText(rect, int(self.alignment() | Qt.TextSingleLine), elided)
        painter.end()


class JavdbAuthPanel(QFrame):
    """Compact hairline toolbar for JavDB workspace auth, proxy & navigation."""

    home_requested = Signal()
    login_requested = Signal()
    logout_requested = Signal()
    proxy_changed = Signal(str, str)
    refresh_requested = Signal()
    external_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("javdbAuthPanel")
        self.setFrameShape(QFrame.NoFrame)
        self.setAttribute(Qt.WA_StyledBackground, True)

        self._authenticated = False
        self._account_hint = ""
        self._busy = False
        init_label, init_tone, _init_icon, init_sub = access_state_ui_spec(
            JavdbPageState.UNAUTHENTICATED
        )
        self._last_badge: tuple[str, str] = (init_label, init_tone)

        rows = QVBoxLayout(self)
        # the compact levels depend on the width: the wide layout must never block shrinking
        rows.setSizeConstraint(QLayout.SetNoConstraint)
        rows.setContentsMargins(0, 2, 0, 8)
        rows.setSpacing(6)
        row = QHBoxLayout()
        row.setSpacing(8)
        rows.addLayout(row)
        # Second line: the custom proxy address moves here on narrow walls
        second = QHBoxLayout()
        second.setSpacing(8)
        rows.addLayout(second)
        self._row_main, self._row_second = row, second
        self._compact_level = 0

        # Left cluster: StatusBadge + elided status_label + monochrome SVG auth buttons
        self.status_badge = StatusBadge(init_label, init_tone, self)
        self.status_badge.setObjectName("javdbStatusBadge")
        self.status_badge.setToolTip(init_sub)
        self.status_badge.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)

        self.status_label = _ElidedLabel(_DEFAULT_STATUS, self)
        self.status_label.setObjectName("javdbStatus")
        self.status_label.setProperty("role", "muted")
        self.status_label.setAlignment(Qt.AlignVCenter | Qt.AlignLeft)
        self.status_label.setMinimumWidth(64)
        self.status_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)

        # J6 (Wave C · 模式机制退役)：旧的 javdbLogin（「打开官方登录页」跳浏览器 tab）与
        # javdbImportCookies（「导入 Cookie」）两按钮整体退役；软件内登录入口换绑为
        # javdbLoginAccount（B4 JavdbLoginDialog，由 workspace 侧 _open_login_dialog 接管）。
        self.login_account_btn = _make_button(
            self,
            "登录",
            object_name="javdbLoginAccount",
            tooltip="登录账号，令牌仅存内存",
            tier="primary",
        )

        self.logout_btn = _make_button(
            self,
            "退出",
            object_name="javdbLogout",
            tooltip="退出并清空会话和 Cookie",
            tier="ghost",
            accessible_name="退出登录",
        )
        self.clear_btn = self.logout_btn

        divider = self._divider = QFrame(self)
        divider.setObjectName("studioDialogDivider")
        divider.setFixedSize(1, 18)

        # Right cluster: proxy selector + rounded #cinemaSearchBox custom proxy input + nav actions
        self.proxy_mode_combo = QComboBox(self)
        self.proxy_mode_combo.setObjectName("javdbProxyMode")
        self.proxy_mode_combo.setToolTip("工作区代理模式")
        self.proxy_mode_combo.setFixedHeight(_CONTROL_HEIGHT)
        self.proxy_mode_combo.setMinimumWidth(104)
        self.proxy_mode_combo.setStyleSheet("QComboBox { padding-top: 0px; padding-bottom: 0px; }")
        for label, mode_value in _PROXY_MODE_ITEMS:
            self.proxy_mode_combo.addItem(label, mode_value)
        self.proxy_mode_combo.setCurrentIndex(0)

        self._proxy_custom_box = QFrame(self)
        self._proxy_custom_box.setObjectName("cinemaSearchBox")
        self._proxy_custom_box.setFixedHeight(_CONTROL_HEIGHT)
        self._proxy_custom_box.setMinimumWidth(140)
        self._proxy_custom_box.setMaximumWidth(220)
        proxy_box_lay = QHBoxLayout(self._proxy_custom_box)
        proxy_box_lay.setContentsMargins(4, 2, 4, 2)
        proxy_box_lay.setSpacing(2)

        self.proxy_custom_edit = QLineEdit(self._proxy_custom_box)
        self.proxy_custom_edit.setObjectName("javdbProxyCustom")
        self.proxy_custom_edit.setFixedHeight(_CONTROL_HEIGHT - 4)
        self.proxy_custom_edit.setPlaceholderText("http://主机:端口")
        self.proxy_custom_edit.setAccessibleName("工作区代理地址")
        self.proxy_custom_edit.setToolTip("代理只在此工作区生效")
        self.proxy_custom_edit.setStyleSheet(
            "QLineEdit { background: transparent; border: none; padding: 0px 4px; }"
        )
        self._proxy_icon_action = self.proxy_custom_edit.addAction(
            studio_theme.icon("sliders", "subtle", 14),
            QLineEdit.LeadingPosition,
        )
        self._proxy_clear_action = self.proxy_custom_edit.addAction(
            studio_theme.icon("x", "subtle", 12),
            QLineEdit.TrailingPosition,
        )
        self._proxy_clear_action.setToolTip("清空工作区代理地址")
        self._proxy_clear_action.setVisible(False)
        self._proxy_clear_action.triggered.connect(self._on_clear_proxy_custom)
        self.proxy_custom_edit.textChanged.connect(self._on_proxy_custom_text_changed)
        proxy_box_lay.addWidget(self.proxy_custom_edit, 1)
        self._proxy_custom_box.setVisible(False)

        self.home_btn = _make_button(
            self,
            "",
            object_name="javdbHome",
            tooltip="回到目录首页",
            tier="ghost",
            icon_only=True,
            accessible_name="首页",
        )
        # Keep hidden compatibility button wired; JavdbCinemaStage's "全部" pill already returns home.
        self.home_btn.resize(_CONTROL_HEIGHT, _CONTROL_HEIGHT)
        self.home_btn.hide()
        self.refresh_btn = _make_button(
            self,
            "刷新",
            object_name="javdbRefresh",
            tooltip="刷新当前视图",
            pill=True,
        )
        self.external_btn = _make_button(
            self,
            "",
            object_name="javdbExternal",
            tooltip="在浏览器打开官方页",
            tier="ghost",
            icon_only=True,
            accessible_name="在浏览器打开",
        )

        self.session_hint_lbl = QLabel("仅内存会话", self)
        self.session_hint_lbl.setObjectName("javdbSessionHint")
        self.session_hint_lbl.setTextFormat(Qt.TextFormat.PlainText)
        self.session_hint_lbl.setProperty("role", "subtle")

        row.addWidget(self.status_badge, 0, Qt.AlignVCenter)
        row.addWidget(self.status_label, 1)
        row.addWidget(self.login_account_btn)
        row.addWidget(self.logout_btn)
        row.addWidget(divider, 0, Qt.AlignVCenter)
        row.addWidget(self.proxy_mode_combo)
        row.addWidget(self._proxy_custom_box)
        row.addWidget(self.home_btn)
        row.addWidget(self.refresh_btn)
        row.addWidget(self.external_btn)
        row.addWidget(self.session_hint_lbl, 0, Qt.AlignVCenter)

        self.home_btn.clicked.connect(self.home_requested.emit)
        self.login_account_btn.clicked.connect(self.login_requested.emit)
        self.logout_btn.clicked.connect(self.logout_requested.emit)
        self.refresh_btn.clicked.connect(self.refresh_requested.emit)
        self.external_btn.clicked.connect(self.external_requested.emit)
        self.proxy_mode_combo.currentIndexChanged.connect(self._on_proxy_mode_changed)
        self.proxy_custom_edit.editingFinished.connect(self._on_proxy_custom_edited)

        self._unbind_theme = _bind_theme_refresh(self, self._refresh_icons)
        self._refresh_icons()

    # ------------------------------------------------------------------ narrow widths
    def minimumSizeHint(self) -> QSize:  # noqa: N802
        # Controls collapse by width, so the expanded layout's minimum does not apply.
        return QSize(_MIN_PANEL_W, super().minimumSizeHint().height())

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._sync_compact()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._sync_compact()

    def _sync_compact(self) -> None:
        width = self.width()
        level = next((lv for lv, limit in ((3, 560), (2, 720), (1, 900)) if width < limit), 0)
        if level == self._compact_level:
            return
        self._compact_level = level
        self.session_hint_lbl.setVisible(level < 1)
        self._set_icon_only(self.refresh_btn, "刷新", level >= 2, 11)
        self._set_icon_only(self.logout_btn, "退出", level >= 3, 10)
        for w in (self._divider, self.external_btn):
            w.setVisible(level < 3)
        self.proxy_mode_combo.setMinimumWidth(88 if level >= 3 else 104)
        target = self._row_second if level >= 2 else self._row_main
        other = self._row_main if level >= 2 else self._row_second
        if target.indexOf(self._proxy_custom_box) < 0:
            other.removeWidget(self._proxy_custom_box)
            if target is self._row_main:
                target.insertWidget(target.indexOf(self.proxy_mode_combo) + 1, self._proxy_custom_box)
            else:
                target.addWidget(self._proxy_custom_box, 1)
            self._proxy_custom_box.setMaximumWidth(16777215 if level >= 2 else 220)

    @staticmethod
    def _set_icon_only(btn: QPushButton, label: str, compact: bool, pad: int) -> None:
        btn.setText("" if compact else label)
        btn.setAccessibleName(btn.accessibleName() or label)
        btn.setStyleSheet(f"QPushButton {{ padding: 0px {0 if compact else pad}px; }}")
        btn.setMinimumWidth(_CONTROL_HEIGHT if compact else 0)
        btn.setMaximumWidth(_CONTROL_HEIGHT if compact else 16777215)

    def _refresh_icons(self) -> None:
        div = studio_theme.token("divider")
        self.setStyleSheet(
            f"QFrame#javdbAuthPanel {{ background: transparent; border: none; border-bottom: 1px solid {div}; }}"
        )
        self.login_account_btn.setIcon(
            studio_theme.icon("user", "muted", 14) if self._authenticated
            else studio_theme.icon("user", size=14, color_override=_primary_icon_color())
        )
        self.logout_btn.setIcon(studio_theme.icon("trash", "muted", 14))
        self.home_btn.setIcon(studio_theme.icon("globe", "muted", 15))
        self.refresh_btn.setIcon(studio_theme.icon("sync", "muted", 14))
        self.external_btn.setIcon(studio_theme.icon("external", "muted", 15))
        self._proxy_icon_action.setIcon(studio_theme.icon("sliders", "subtle", 14))
        self._proxy_clear_action.setIcon(studio_theme.icon("x", "subtle", 12))
        self.status_label.update()

    def set_remembered_hint(self, remembered: bool) -> None:
        """J6/A12：会话提示并入 auth 栏后的动态文案（有记住密码 → 加密保存口径）。"""
        if remembered:
            self.session_hint_lbl.setText("本机加密保存密码 · 仅内存会话")
        else:
            self.session_hint_lbl.setText("仅内存会话")

    def _current_proxy_mode(self) -> str:
        mode = self.proxy_mode_combo.currentData()
        if isinstance(mode, str) and mode in _VALID_PROXY_MODES:
            return mode
        return "global"

    def _on_proxy_mode_changed(self, _index: int) -> None:
        mode = self._current_proxy_mode()
        self._proxy_custom_box.setVisible(mode == "custom")
        mode_val, custom_val = self.proxy_config()
        self.proxy_changed.emit(mode_val, custom_val)

    def _on_proxy_custom_text_changed(self, text: str) -> None:
        self._proxy_clear_action.setVisible(bool(text.strip()))

    def _on_clear_proxy_custom(self) -> None:
        if self.proxy_custom_edit.text():
            self.proxy_custom_edit.clear()
            self._on_proxy_custom_edited()

    def _on_proxy_custom_edited(self) -> None:
        mode_val, custom_val = self.proxy_config()
        self.proxy_changed.emit(mode_val, custom_val)

    def _set_status_plain(self, text: str) -> None:
        self.status_label.setTextFormat(Qt.PlainText)
        self.status_label.setText(text)

    def set_status_text(self, text: str) -> None:
        """Update the plain-text status indicator safely without rich-text interpretation."""
        clean = _clean_single_line(redact_sensitive_text(text))
        self._set_status_plain(clean or _DEFAULT_STATUS)

    def set_access_state(self, state: JavdbPageState | str, detail: str = "") -> None:
        """Update StatusBadge and status_label from canonical ``access_state_ui_spec``."""
        badge_label, badge_tone, _icon_name, calm_subtitle = access_state_ui_spec(state)
        self._last_badge = (badge_label, badge_tone)
        self.status_badge.set_badge(badge_label, badge_tone)
        self.status_badge.setToolTip(calm_subtitle)
        clean_detail = _clean_single_line(redact_sensitive_text(detail))
        self._set_status_plain(clean_detail or calm_subtitle or _DEFAULT_STATUS)

    def set_busy(self, busy: bool, message: str = "") -> None:
        """Reflect transient loading/sync activity cleanly without leaking sensitive text."""
        self._busy = bool(busy)
        self.refresh_btn.setEnabled(not self._busy)
        if self._busy:
            self.status_badge.set_badge("同步中", "accent")
        else:
            self.status_badge.set_badge(*self._last_badge)
        if message:
            self.set_status_text(message)

    def set_auth_state(self, authenticated: bool, account_hint: str = "") -> None:
        """Reflect authenticated/signed-out status and optional account hint in plain text."""
        self._authenticated = bool(authenticated)
        if self._authenticated:
            hint = _clean_single_line(redact_sensitive_text(account_hint))[:_MAX_HINT_LEN]
            self._account_hint = hint
            status = f"已登录 · {hint}" if hint else f"已登录 · {_DEFAULT_STATUS}"
            _ok_label, ok_tone, _ok_icon, ok_sub = access_state_ui_spec(JavdbPageState.OK)
            self._last_badge = ("已登录", ok_tone)
            self.status_badge.setToolTip(ok_sub)
        else:
            self._account_hint = ""
            status = f"未登录 · {_DEFAULT_STATUS}"
            unauth_label, unauth_tone, _unauth_icon, unauth_sub = access_state_ui_spec(
                JavdbPageState.UNAUTHENTICATED
            )
            self._last_badge = (unauth_label, unauth_tone)
            self.status_badge.setToolTip(unauth_sub)
        # once signed in, signing in again is a secondary action (switch account)
        self.login_account_btn.setText("换号" if self._authenticated else "登录")
        self.login_account_btn.setProperty("tier", "ghost" if self._authenticated else "primary")
        self.login_account_btn.setAccessibleName("切换账号" if self._authenticated else "登录账号")
        self.login_account_btn.style().unpolish(self.login_account_btn)
        self.login_account_btn.style().polish(self.login_account_btn)
        self._refresh_icons()
        if not self._busy:
            self.status_badge.set_badge(*self._last_badge)
        self._set_status_plain(status)

    def proxy_config(self) -> tuple[str, str]:
        """Return the active (proxy_mode, custom_proxy_url) configuration tuple."""
        mode = self._current_proxy_mode()
        custom = self.proxy_custom_edit.text().strip() if mode == "custom" else ""
        return mode, custom

    def shutdown(self) -> None:
        """Idempotently disconnect theme listeners when tearing down the panel."""
        self._unbind_theme()
