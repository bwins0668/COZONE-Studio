"""JavDB software-local account login dialog (v0.89 db-module B4 / v1.0.9 3-mode auth).

The dialog runs login/verification asynchronously via ``FnWorker(fn, abandon=True)`` — the
workspace ``_run_account_login`` / CnhifiLoginDialog precedent (a blocking network call is
abandoned on cancel, and the QThread never blocks dialog teardown).

Supported modes:
* Password login → ``login_succeeded(token, device_uuid, username)`` followed by ``accept()``.
* Token login (RAM-only) → ``login_succeeded(token, device_uuid, username)`` + ``accept()``.
* Cookie login (RAM-only, never logged) → ``cookie_login_succeeded(label)`` + ``accept()``.
* Built-in web login CTA → ``web_login_requested()``.

Failure → the server message is shown in the error area (UNAUTHENTICATED vs network-error
copy, always scrubbed through ``redact_portal_text``; passwords, tokens, and cookies are
never echoed back).

Remember-password wiring is a *soft dependency* on ``cozone.core.db_credentials``
(B2, built in parallel; absent → RAM-only login, persistence silently skipped):

* on open, ``creds.load()`` prefills username/password and checks the box
  (``javdbSavedHint`` shows the remembered username);
* on success with the box checked → ``save(username, password, device_uuid, remember=True)``
  (duck-typed; the ``save_credentials(...)`` spelling is accepted too);
* on success with the box unchecked → ``forget()`` (``clear()`` accepted too).

The dialog never injects the token into ``JavdbSessionStore`` / ``api_client`` — that is
the workspace's job (Wave C) once it receives ``login_succeeded``.
"""
from __future__ import annotations

from collections.abc import Callable
import inspect
import logging
import uuid
from typing import Any

from PySide6.QtCore import Qt, QVariantAnimation, Signal
from PySide6.QtGui import QCloseEvent, QColor, QPalette, QPixmap, QTransform
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QVBoxLayout,
    QWidget,
)

from ...core.javdb_api import JavdbApiError
from ...core.javdb_models import JavdbPageState
from ..qthreads import FnWorker, disconnect_all, release
from .db_detail_sections import ensure_wcag_fg
from .javdb_auth_panel import _clean_single_line, _make_button
from .javdb_web_bridge import redact_portal_text
from .motion import motion_enabled
from .theme import studio_theme
from .widgets import _bind_theme_changed, polish_studio_dialog, style_dialog_buttons

_log = logging.getLogger(__name__)

try:  # B2 is built in parallel: when db_credentials is absent, degrade to RAM-only login.
    from ...core import db_credentials as _db_credentials
except Exception:  # pragma: no cover - soft dependency; always taken until B2 lands
    _db_credentials = None

__all__ = ["JavdbLoginDialog", "verify_and_import_cookie_text"]

_UNAUTH_COPY = "账号或密码不正确"
_NETWORK_COPY = "连接官方接口失败，请重试"
_EMPTY_INPUT_COPY = "请输入账号和密码"
_EMPTY_TOKEN_COPY = "请输入访问令牌"
_EMPTY_COOKIE_COPY = "请粘贴 Cookie 内容后再登录"
_COOKIE_FAILED_COPY = "Cookie 验证失败，请确认内容有效后重试"
_COOKIE_ACCOUNT_FALLBACK = "已认证 Cookie 会话"
_NO_CLIENT_COPY = "登录暂不可用，请重试"
_BUSY_COPY = "登录中…"
_TOKEN_ACCOUNT_FALLBACK = "已认证令牌"
_UPGRADE_REQUIRED_COPY = (
    "账号密码直登已被接口限制，建议优先使用「内置网页登录」，也可切换至「Cookie 登录」或「访问令牌」登录。"
)
_PASSWORD_FOOTNOTE = "令牌仅存内存，记住密码时通过系统加密保存于本机。"
_TOKEN_FOOTNOTE = "访问令牌仅存内存，退出或注销后自动清除，不写入磁盘。"
_COOKIE_FOOTNOTE = "Cookie 会话仅存内存，不写入磁盘且不记录日志，退出或注销后自动清除。"
_COOKIE_PLACEHOLDER = (
    "粘贴浏览器 Cookie: 请求头或 Netscape cookies.txt 文本"
    "（仅存内存，不写入磁盘、不记录日志）"
)
_COOKIE_HINT = "支持粘贴 Cookie: 请求头或 cookies.txt，验证后仅存内存，不落盘、不写日志。"
_2FA_HINTS: tuple[str, ...] = (
    "two-factor",
    "two factor",
    "twofactor",
    "2fa",
    "otp",
    "totp",
    "两步验证",
    "二次验证",
    "动态密码",
    "动态验证码",
)
_2FA_PLACEHOLDER = (
    "此应用暂不支持两步验证（2FA）。"
    "可到官网完成验证后重试。"
)


def _default_creds() -> Any:
    """Build the default credential store from the (optional) db_credentials module."""
    module = _db_credentials
    if module is None:
        return None
    factory = getattr(module, "JavdbCredentialStore", None)
    if callable(factory):
        try:
            return factory()
        except Exception:
            return None
    for name in ("load_credentials", "save_credentials", "load", "save"):
        if callable(getattr(module, name, None)):
            return module
    return None


def _invoke_persist(creds: Any, candidates: tuple[tuple[str, tuple, dict[str, Any]], ...]) -> Any:
    """Call the first duck-type compatible method; best-effort and never raises.

    The call shape is probed with ``inspect.signature().bind`` (no execution), so exactly
    one method is invoked. A failing call (DPAPI unavailable, disk error, …) is logged
    qualitatively — persistence failure must never interrupt a successful login, and no
    credential material ever reaches the log.
    """
    if creds is None:
        return None
    for name, args, kwargs in candidates:
        fn = getattr(creds, name, None)
        if not callable(fn):
            continue
        try:
            sig = inspect.signature(fn)
        except (TypeError, ValueError):  # C-level callables: just try calling it
            sig = None
        if sig is not None:
            try:
                sig.bind(*args, **kwargs)
            except TypeError:
                continue  # shape mismatch → next candidate
        try:
            return fn(*args, **kwargs)
        except Exception:
            _log.warning("记住密码持久化调用失败（定性记录，不写入任何敏感值）")
            return None
    return None


def _save_remembered(creds: Any, username: str, password: str, device_uuid: str) -> Any:
    """Persist credentials; B2's real ``save_credentials`` shape first, other spellings tolerated."""
    return _invoke_persist(
        creds,
        (
            # B2 实装：save_credentials(u, p, *, device_uuid, remember)（keyword-only）
            ("save_credentials", (username, password), {"device_uuid": device_uuid, "remember": True}),
            # A08 草案形态：save(u, p, *, device_uuid, remember)
            ("save", (username, password), {"device_uuid": device_uuid, "remember": True}),
            # 任务文本形态：save_credentials(u, p, device_uuid, remember=True)（位置）
            ("save_credentials", (username, password, device_uuid), {"remember": True}),
            ("save_credentials", (username, password, device_uuid, True), {}),
        ),
    )


def _forget_saved(creds: Any) -> Any:
    """Drop any remembered credentials (A08 ``forget()``; ``clear()`` tolerated)."""
    return _invoke_persist(creds, (("forget", (), {}), ("clear", (), {})))


def _load_saved(creds: Any) -> tuple[str, str, bool, str] | None:
    """Duck-type ``load_credentials()``/``load()`` → ``(username, password, remember, device_uuid)``."""
    data: Any = None
    for name in ("load_credentials", "load"):  # B2 实装名在前，A08 草案名在后
        fn = getattr(creds, name, None)
        if not callable(fn):
            continue
        try:
            data = fn()
        except Exception:
            return None
        break
    else:
        return None
    if data is None:
        return None
    if isinstance(data, (tuple, list)):
        if not data or not isinstance(data[0], str):
            return None
        user = data[0]
        pwd = data[1] if len(data) > 1 and isinstance(data[1], str) else ""
        remember = bool(data[2]) if len(data) > 2 else bool(pwd)
        device_uuid = data[3] if len(data) > 3 and isinstance(data[3], str) else ""
    else:
        user = str(getattr(data, "username", "") or "")
        pwd = str(getattr(data, "password", "") or "")
        remember = bool(getattr(data, "remember", False))
        device_uuid = str(getattr(data, "device_uuid", "") or "")
    if not user:
        return None
    return user, pwd, remember, device_uuid


def _looks_like_2fa(message: str) -> bool:
    lowered = str(message or "").lower()
    return any(hint in lowered for hint in _2FA_HINTS)


def _failure_copy(message: str, state: str, action: str = "") -> str:
    """Pick the calm error copy: UpgradeRequired > 2FA > UNAUTHENTICATED > network."""
    if str(action or "").strip() == "UpgradeRequired":
        return _UPGRADE_REQUIRED_COPY
    clean = _clean_single_line(redact_portal_text(str(message or "")))
    if _looks_like_2fa(clean):
        return _2FA_PLACEHOLDER
    if state == JavdbPageState.UNAUTHENTICATED.value:
        return clean or _UNAUTH_COPY
    if state == JavdbPageState.SESSION_EXPIRED.value:
        return clean or "会话已过期，请重新登录"
    if clean:
        return f"{_NETWORK_COPY}（{clean[:120]}）"
    return _NETWORK_COPY


def _extract_account_hint(data: Any) -> str:
    """Extract a clean display username from a /api/v1/users payload."""
    if not isinstance(data, dict):
        return ""
    user = data.get("user")
    if isinstance(user, dict):
        for key in ("username", "name", "email"):
            val = _clean_single_line(redact_portal_text(str(user.get(key) or "")))
            if val:
                return val
    for key in ("username", "name", "email"):
        val = _clean_single_line(redact_portal_text(str(data.get(key) or "")))
        if val:
            return val
    return ""


def verify_and_import_cookie_text(
    cookie_text: str,
    session: Any,
    transport: Any = None,
    *,
    verify_remote: bool = True,
) -> tuple[bool, str]:
    """Lazy wrapper delegating to ``cozone.core.javdb_html_client.verify_and_import_cookie_text``."""
    try:
        from ...core import javdb_html_client as html_client
    except Exception:
        return False, _COOKIE_FAILED_COPY
    fn = getattr(html_client, "verify_and_import_cookie_text", None)
    if not callable(fn):
        return False, _COOKIE_FAILED_COPY
    return fn(cookie_text, session, transport, verify_remote=verify_remote)


def _invoke_cookie_verifier(
    verifier: Callable[..., Any],
    cookie_text: str,
    session: Any,
    transport: Any,
) -> Any:
    """Invoke a cookie verifier accepting (text, session, transport), (text, session), or (text,)."""
    try:
        sig = inspect.signature(verifier)
    except (TypeError, ValueError):
        return verifier(cookie_text, session, transport)
    for args in (
        (cookie_text, session, transport),
        (cookie_text, session),
        (cookie_text,),
    ):
        try:
            sig.bind(*args)
        except TypeError:
            continue
        return verifier(*args)
    return verifier(cookie_text, session, transport)


def _session_web_label(session: Any) -> str:
    """Read an authenticated web user label from ``session`` if available."""
    if session is None:
        return ""
    val = getattr(session, "web_user_label", None)
    if callable(val):
        try:
            val = val()
        except Exception:
            val = ""
    return _clean_single_line(redact_portal_text(str(val or "")))


def _normalize_cookie_result(raw_result: Any, session: Any) -> dict[str, Any]:
    """Normalize verifier return payloads into the worker result dict shape."""
    ok = False
    message = ""
    if isinstance(raw_result, tuple) and len(raw_result) >= 2:
        ok = bool(raw_result[0])
        message = str(raw_result[1] or "")
    elif isinstance(raw_result, dict):
        ok = bool(raw_result.get("ok"))
        message = str(
            raw_result.get("user_label")
            or raw_result.get("username")
            or raw_result.get("status")
            or raw_result.get("message")
            or ""
        )
    elif isinstance(raw_result, bool):
        ok = raw_result
    elif isinstance(raw_result, str):
        ok = bool(raw_result.strip())
        message = raw_result

    safe_msg = _clean_single_line(redact_portal_text(message))
    if ok:
        label = _session_web_label(session) or safe_msg or _COOKIE_ACCOUNT_FALLBACK
        return {"ok": True, "mode": "cookie", "label": label}
    return {
        "ok": False,
        "mode": "cookie",
        "message": safe_msg or _COOKIE_FAILED_COPY,
        "state": JavdbPageState.UNAUTHENTICATED.value,
        "action": "",
    }


class JavdbLoginDialog(QDialog):
    """Account login dialog: password, RAM-only token, or RAM-only Cookie login + async FnWorker.

    Signals:
        ``login_succeeded(token: str, device_uuid: str, username: str)``
            Emitted right before ``accept()``. The token is already active on ``client``
            (``JavdbApiClient.login`` or ``login_with_token`` sets it internally);
            the workspace uses the arguments for ``session_store.set_api_auth``.
        ``cookie_login_succeeded(label: str)``
            Emitted right before ``accept()`` when Cookie mode verifies and imports a
            memory-only web session.
        ``web_login_requested()``
            Emitted when the user requests built-in web login.
    """

    login_succeeded = Signal(str, str, str)
    web_login_requested = Signal()
    cookie_login_succeeded = Signal(str)

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        client: Any = None,
        creds: Any = None,
        device_uuid: str = "",
        session: Any = None,
        transport: Any = None,
        cookie_verifier: Callable[..., Any] | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("javdbAccountLoginDialog")
        self.setWindowTitle("登录官方账号")
        self.setModal(True)
        self.resize(480, 410)

        self._client = client
        self._creds = creds if creds is not None else _default_creds()
        self._device_uuid = str(device_uuid or "")
        self._session = session
        self._transport = transport
        self._cookie_verifier = cookie_verifier
        self._mode = "password"
        self._worker: FnWorker | None = None
        self._spinner: QVariantAnimation | None = None
        self._busy = False
        self._closing = False
        self._pending_mode = "password"
        self._pending_username = ""
        self._pending_device_uuid = ""
        self._unbind_theme: Any = None

        root = QVBoxLayout(self)
        polish_studio_dialog(
            self,
            root,
            "登录官方账号",
            "登录官方接口后可搜索、收藏和播放。",
            margins=(18, 12, 18, 12),
            spacing=8,
        )

        mode_row = QHBoxLayout()
        mode_row.setContentsMargins(0, 0, 0, 0)
        mode_row.setSpacing(6)
        self.mode_password_btn = _make_button(
            self, "账号密码", object_name="javdbModePasswordBtn", pill=True
        )
        self.mode_password_btn.setCheckable(True)
        self.mode_password_btn.setChecked(True)
        self.mode_password_btn.setFixedHeight(28)
        self.mode_password_btn.setToolTip("使用账号和密码登录")
        self.mode_password_btn.clicked.connect(lambda: self.set_login_mode("password"))

        self.mode_token_btn = _make_button(
            self, "访问令牌", object_name="javdbModeTokenBtn", pill=True
        )
        self.mode_token_btn.setCheckable(True)
        self.mode_token_btn.setChecked(False)
        self.mode_token_btn.setFixedHeight(28)
        self.mode_token_btn.setToolTip("使用官方访问令牌登录")
        self.mode_token_btn.clicked.connect(lambda: self.set_login_mode("token"))

        self.mode_cookie_btn = _make_button(
            self, "Cookie 登录", object_name="javdbModeCookieBtn", pill=True
        )
        self.mode_cookie_btn.setCheckable(True)
        self.mode_cookie_btn.setChecked(False)
        self.mode_cookie_btn.setFixedHeight(28)
        self.mode_cookie_btn.setToolTip("粘贴浏览器 Cookie 登录")
        self.mode_cookie_btn.clicked.connect(lambda: self.set_login_mode("cookie"))

        mode_row.addWidget(self.mode_password_btn)
        mode_row.addWidget(self.mode_token_btn)
        mode_row.addWidget(self.mode_cookie_btn)
        mode_row.addStretch(1)
        root.addLayout(mode_row)

        card = QFrame(self)
        card.setObjectName("studioSurfaceCard")
        card_outer = QVBoxLayout(card)
        card_outer.setContentsMargins(14, 10, 14, 10)
        card_outer.setSpacing(0)
        root.addWidget(card)

        self._password_panel = QWidget(card)
        self._password_panel.setObjectName("javdbPasswordPanel")
        card_form = QFormLayout(self._password_panel)
        card_form.setContentsMargins(0, 0, 0, 0)
        card_form.setSpacing(6)

        self.username_edit = QLineEdit(self._password_panel)
        self.username_edit.setObjectName("javdbAccountField")
        self.username_edit.setAccessibleName("账号")
        self.username_edit.setMinimumHeight(32)
        self.username_edit.textChanged.connect(self._on_text_changed)
        self._user_action = self.username_edit.addAction(
            studio_theme.icon("user", "subtle", 14),
            QLineEdit.ActionPosition.LeadingPosition,
        )
        card_form.addRow("账号", self.username_edit)

        self.password_edit = QLineEdit(self._password_panel)
        self.password_edit.setObjectName("javdbPasswordField")
        self.password_edit.setAccessibleName("密码")
        self.password_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.password_edit.setMinimumHeight(32)
        self.password_edit.returnPressed.connect(self._on_confirm)
        self.password_edit.textChanged.connect(self._on_text_changed)
        self._pwd_action = self.password_edit.addAction(
            studio_theme.icon("shield", "subtle", 14),
            QLineEdit.ActionPosition.LeadingPosition,
        )
        card_form.addRow("密码", self.password_edit)

        self.remember_box = QCheckBox("记住密码", self._password_panel)
        self.remember_box.setObjectName("javdbRememberPwd")
        self.remember_box.setToolTip(
            "取消勾选后登录，清除已存凭据"
        )
        card_form.addRow(self.remember_box)

        self.saved_hint = QLabel("", self._password_panel)
        self.saved_hint.setObjectName("javdbSavedHint")
        self.saved_hint.setTextFormat(Qt.TextFormat.PlainText)
        self.saved_hint.setProperty("role", "ok")
        self.saved_hint.setWordWrap(True)
        self.saved_hint.hide()
        card_form.addRow(self.saved_hint)
        card_outer.addWidget(self._password_panel)

        self._token_panel = QWidget(card)
        self._token_panel.setObjectName("javdbTokenPanel")
        token_form = QFormLayout(self._token_panel)
        token_form.setContentsMargins(0, 0, 0, 0)
        token_form.setSpacing(6)

        self.token_edit = QLineEdit(self._token_panel)
        self.token_edit.setObjectName("javdbTokenField")
        self.token_edit.setAccessibleName("访问令牌")
        self.token_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.token_edit.setMinimumHeight(32)
        self.token_edit.returnPressed.connect(self._on_confirm)
        self.token_edit.textChanged.connect(self._on_text_changed)
        self._token_action = self.token_edit.addAction(
            studio_theme.icon("shield", "subtle", 14),
            QLineEdit.ActionPosition.LeadingPosition,
        )
        token_form.addRow("访问令牌", self.token_edit)

        self.token_hint = QLabel(
            "请粘贴官方账号的访问令牌（可带 Bearer 前缀），仅保存在内存。",
            self._token_panel,
        )
        self.token_hint.setObjectName("javdbTokenHint")
        self.token_hint.setTextFormat(Qt.TextFormat.PlainText)
        self.token_hint.setProperty("role", "muted")
        self.token_hint.setWordWrap(True)
        token_form.addRow(self.token_hint)
        self._token_panel.hide()
        card_outer.addWidget(self._token_panel)

        self._cookie_panel = QWidget(card)
        self._cookie_panel.setObjectName("javdbCookiePanel")
        cookie_layout = QVBoxLayout(self._cookie_panel)
        cookie_layout.setContentsMargins(0, 0, 0, 0)
        cookie_layout.setSpacing(6)

        self._cookie_label = QLabel("Cookie 文本", self._cookie_panel)
        self._cookie_label.setObjectName("javdbCookieLabel")
        self._cookie_label.setTextFormat(Qt.TextFormat.PlainText)
        cookie_layout.addWidget(self._cookie_label)

        self.cookie_input = QPlainTextEdit(self._cookie_panel)
        self.cookie_input.setObjectName("javdbCookieField")
        self.cookie_input.setAccessibleName("Cookie 登录内容")
        self.cookie_input.setPlaceholderText(_COOKIE_PLACEHOLDER)
        self.cookie_input.setMinimumHeight(76)
        self.cookie_input.setMaximumHeight(110)
        self.cookie_input.setTabChangesFocus(True)
        self.cookie_input.textChanged.connect(self._on_text_changed)
        cookie_layout.addWidget(self.cookie_input)

        self.cookie_hint = QLabel(_COOKIE_HINT, self._cookie_panel)
        self.cookie_hint.setObjectName("javdbCookieHint")
        self.cookie_hint.setTextFormat(Qt.TextFormat.PlainText)
        self.cookie_hint.setProperty("role", "muted")
        self.cookie_hint.setWordWrap(True)
        cookie_layout.addWidget(self.cookie_hint)
        self._cookie_panel.hide()
        card_outer.addWidget(self._cookie_panel)

        self._busy_row = QWidget(self)
        self._busy_row.setObjectName("javdbLoginBusyRow")
        busy_layout = QHBoxLayout(self._busy_row)
        busy_layout.setContentsMargins(0, 0, 0, 0)
        busy_layout.setSpacing(6)
        self.busy_icon = QLabel(self._busy_row)
        self.busy_icon.setFixedSize(18, 18)
        self.busy_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.busy_label = QLabel(_BUSY_COPY, self._busy_row)
        self.busy_label.setObjectName("javdbLoginBusy")
        self.busy_label.setTextFormat(Qt.TextFormat.PlainText)
        self.busy_label.setProperty("role", "muted")
        busy_layout.addWidget(self.busy_icon)
        busy_layout.addWidget(self.busy_label)
        busy_layout.addStretch(1)
        self._busy_row.hide()
        root.addWidget(self._busy_row)

        self._feedback = QLabel("", self)
        self._feedback.setObjectName("javdbAccountFeedback")
        self._feedback.setTextFormat(Qt.TextFormat.PlainText)
        self._feedback.setProperty("role", "err_strong")
        self._feedback.setWordWrap(True)
        self._feedback.hide()
        root.addWidget(self._feedback)

        self._upgrade_bar = QWidget(self)
        self._upgrade_bar.setObjectName("javdbUpgradeActions")
        upgrade_layout = QHBoxLayout(self._upgrade_bar)
        upgrade_layout.setContentsMargins(0, 0, 0, 0)
        upgrade_layout.setSpacing(6)

        self.upgrade_web_login_btn = _make_button(
            self._upgrade_bar,
            "内置网页登录",
            object_name="javdbUpgradeWebLoginBtn",
            tier="primary",
            height=28,
        )
        self.upgrade_web_login_btn.setToolTip("打开内置网页完成登录")
        self.upgrade_web_login_btn.clicked.connect(self._on_web_login_requested)

        self.switch_cookie_btn = _make_button(
            self._upgrade_bar,
            "切换至 Cookie 登录",
            object_name="javdbSwitchToCookieBtn",
            pill=True,
            height=28,
        )
        self.switch_cookie_btn.setToolTip("切换到 Cookie 登录")
        self.switch_cookie_btn.clicked.connect(lambda: self.set_login_mode("cookie"))

        self.switch_token_btn = _make_button(
            self._upgrade_bar,
            "切换至访问令牌登录",
            object_name="javdbSwitchToTokenBtn",
            pill=True,
            height=28,
        )
        self.switch_token_btn.setToolTip("切换到访问令牌登录")
        self.switch_token_btn.clicked.connect(lambda: self.set_login_mode("token"))

        upgrade_layout.addWidget(self.upgrade_web_login_btn)
        upgrade_layout.addWidget(self.switch_cookie_btn)
        upgrade_layout.addWidget(self.switch_token_btn)
        upgrade_layout.addStretch(1)
        self._upgrade_bar.hide()
        root.addWidget(self._upgrade_bar)

        divider = QFrame(self)
        divider.setObjectName("studioDialogDivider")
        divider.setFixedHeight(1)
        root.addWidget(divider)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        self.web_login_btn = _make_button(
            self, "内置网页登录", object_name="javdbWebLoginBtn", pill=True
        )
        self.web_login_btn.setToolTip("在内置网页中登录官方账号")
        self.web_login_btn.clicked.connect(self._on_web_login_requested)
        self._cancel_btn = _make_button(self, "取消", object_name="javdbCancelAccountLogin", pill=True)
        self._cancel_btn.clicked.connect(self.reject)
        self._confirm_btn = _make_button(self, "登录", object_name="javdbConfirmAccountLogin", tier="primary")
        self._confirm_btn.clicked.connect(self._on_confirm)
        style_dialog_buttons(
            primary=(self._confirm_btn,),
            pill=(self._cancel_btn, self.web_login_btn),
        )
        btn_row.addWidget(self.web_login_btn)
        btn_row.addStretch(1)
        btn_row.addWidget(self._cancel_btn)
        btn_row.addWidget(self._confirm_btn)
        root.addLayout(btn_row)

        self._footer = QLabel(_PASSWORD_FOOTNOTE, self)
        self._footer.setObjectName("javdbLoginFootnote")
        self._footer.setTextFormat(Qt.TextFormat.PlainText)
        self._footer.setProperty("role", "muted")
        self._footer.setWordWrap(True)
        root.addWidget(self._footer)

        _bind_theme_changed(self, "apply_theme")
        self.apply_theme()
        self._prefill_from_creds()
        self.username_edit.setFocus()

    # ------------------------------------------------------------------ compatibility aliases

    @property
    def remember_check(self) -> QCheckBox:
        return self.remember_box

    @property
    def login_btn(self):
        return self._confirm_btn

    @property
    def cancel_btn(self):
        return self._cancel_btn

    @property
    def error_label(self) -> QLabel:
        return self._feedback

    @property
    def login_mode(self) -> str:
        return self._mode

    @property
    def account_input(self) -> QLineEdit:
        return self.username_edit

    @property
    def password_input(self) -> QLineEdit:
        return self.password_edit

    @property
    def token_input(self) -> QLineEdit:
        return self.token_edit

    # ------------------------------------------------------------------ ui helpers

    def set_login_mode(self, mode: str) -> None:
        """Switch between ``password`` (账号密码), ``token`` (访问令牌), and ``cookie`` (Cookie 登录)."""
        if self._busy:
            return
        raw = str(mode or "").strip().lower()
        normalized = raw if raw in ("password", "token", "cookie") else "password"
        self._mode = normalized
        is_password = normalized == "password"
        is_token = normalized == "token"
        is_cookie = normalized == "cookie"
        self.mode_password_btn.setChecked(is_password)
        self.mode_token_btn.setChecked(is_token)
        self.mode_cookie_btn.setChecked(is_cookie)
        self._password_panel.setVisible(is_password)
        self._token_panel.setVisible(is_token)
        self._cookie_panel.setVisible(is_cookie)
        if is_cookie:
            self._footer.setText(_COOKIE_FOOTNOTE)
        elif is_token:
            self._footer.setText(_TOKEN_FOOTNOTE)
        else:
            self._footer.setText(_PASSWORD_FOOTNOTE)
        self._upgrade_bar.hide()
        self._show_feedback("")
        if is_cookie:
            self.cookie_input.setFocus()
        elif is_token:
            self.token_edit.setFocus()
        else:
            self.username_edit.setFocus()

    def _on_web_login_requested(self) -> None:
        if self._busy or self._closing:
            return
        self.web_login_requested.emit()

    def apply_theme(self) -> None:
        """Apply 4-theme WCAG AA (>= 4.5:1) styling across all dialog surfaces and controls."""
        if self._closing:
            return
        t = studio_theme.token
        bg = t("bg")
        card = t("card")
        card2 = t("card2")
        inp = t("input")
        hover = t("hover")
        border = t("border")
        border_strong = t("border_strong")
        divider = t("divider")
        text_bg = ensure_wcag_fg(t("text"), bg, min_ratio=5.0)
        text_card = ensure_wcag_fg(t("text"), card, min_ratio=5.0)
        text_inp = ensure_wcag_fg(t("text"), inp, min_ratio=5.0)
        muted_inp = ensure_wcag_fg(t("muted"), inp, min_ratio=5.0)
        text_card2 = ensure_wcag_fg(t("text"), card2, min_ratio=5.0)
        muted_bg = ensure_wcag_fg(t("muted"), bg, min_ratio=5.0)
        muted_card = ensure_wcag_fg(t("muted"), card, min_ratio=5.0)
        ok_card = ensure_wcag_fg(t("ok"), card, min_ratio=5.2)
        err_bg_fg = ensure_wcag_fg(t("err"), bg, min_ratio=5.2)
        pri_bg = "#ffffff" if studio_theme.is_dark else "#09090b"
        pri_fg = "#09090b" if studio_theme.is_dark else "#ffffff"
        pri_hover = "#e4e4e7" if studio_theme.is_dark else "#27272a"

        self.setStyleSheet(
            f"QDialog#javdbAccountLoginDialog {{ background: {bg}; color: {text_bg}; }}"
            f"QFrame#studioSurfaceCard {{ background: {card}; border: 1px solid {border}; border-radius: 12px; }}"
            f"QFrame#studioSurfaceCard QLabel {{ color: {text_card}; background: transparent; }}"
            f"QWidget#javdbPasswordPanel, QWidget#javdbTokenPanel, QWidget#javdbCookiePanel {{ background: transparent; }}"
            f"QLineEdit#javdbAccountField, QLineEdit#javdbPasswordField, QLineEdit#javdbTokenField {{"
            f" background: {inp}; color: {text_inp}; border: 1px solid {border_strong};"
            f" border-radius: 8px; padding: 4px 10px; }}"
            f"QLineEdit#javdbAccountField:focus, QLineEdit#javdbPasswordField:focus, QLineEdit#javdbTokenField:focus {{"
            f" border: 1px solid {t('accent')}; }}"
            f"QPlainTextEdit#javdbCookieField {{"
            f" background: {inp}; color: {text_inp}; border: 1px solid {border_strong};"
            f" border-radius: 8px; padding: 6px 8px; }}"
            f"QPlainTextEdit#javdbCookieField:focus {{ border: 1px solid {t('accent')}; }}"
            f"QCheckBox#javdbRememberPwd {{ color: {text_card}; spacing: 8px; background: transparent; }}"
            f"QLabel#javdbSavedHint {{ color: {ok_card}; background: transparent; }}"
            f"QLabel#javdbTokenHint, QLabel#javdbCookieHint {{ color: {muted_card}; background: transparent; }}"
            f"QLabel#javdbCookieLabel {{ color: {text_card}; background: transparent; }}"
            f"QLabel#javdbLoginBusy {{ color: {muted_bg}; background: transparent; }}"
            f"QLabel#javdbAccountFeedback {{ color: {err_bg_fg}; font-weight: 600; background: transparent; }}"
            f"QLabel#javdbLoginFootnote {{ color: {muted_bg}; background: transparent; }}"
            f"QFrame#studioDialogDivider {{ background: {divider}; border: none; }}"
            f"QPushButton#javdbModePasswordBtn, QPushButton#javdbModeTokenBtn, QPushButton#javdbModeCookieBtn {{"
            f" background: {card2}; color: {text_card2}; border: 1px solid {border_strong};"
            f" border-radius: 8px; padding: 0px 12px; font-weight: 500; }}"
            f"QPushButton#javdbModePasswordBtn:hover, QPushButton#javdbModeTokenBtn:hover,"
            f" QPushButton#javdbModeCookieBtn:hover {{ background: {hover}; }}"
            f"QPushButton#javdbModePasswordBtn:checked, QPushButton#javdbModeTokenBtn:checked,"
            f" QPushButton#javdbModeCookieBtn:checked {{"
            f" background: {pri_bg}; color: {pri_fg}; border: 1px solid {pri_bg}; font-weight: 600; }}"
            f"QPushButton#javdbConfirmAccountLogin, QPushButton#javdbUpgradeWebLoginBtn {{"
            f" background: {pri_bg}; color: {pri_fg}; border: none; border-radius: 8px;"
            f" font-weight: 600; padding: 0px 12px; }}"
            f"QPushButton#javdbConfirmAccountLogin:hover, QPushButton#javdbUpgradeWebLoginBtn:hover {{"
            f" background: {pri_hover}; }}"
            f"QPushButton#javdbCancelAccountLogin, QPushButton#javdbWebLoginBtn,"
            f" QPushButton#javdbSwitchToCookieBtn, QPushButton#javdbSwitchToTokenBtn {{"
            f" background: {card2}; color: {text_card2}; border: 1px solid {border_strong};"
            f" border-radius: 8px; padding: 0px 10px; }}"
            f"QPushButton#javdbCancelAccountLogin:hover, QPushButton#javdbWebLoginBtn:hover,"
            f" QPushButton#javdbSwitchToCookieBtn:hover, QPushButton#javdbSwitchToTokenBtn:hover {{"
            f" background: {hover}; }}"
        )
        pal = self.cookie_input.palette()
        pal.setColor(QPalette.ColorRole.Base, QColor(inp))
        pal.setColor(QPalette.ColorRole.Text, QColor(text_inp))
        pal.setColor(QPalette.ColorRole.PlaceholderText, QColor(muted_inp))
        self.cookie_input.setPalette(pal)
        self._refresh_icons()

    def _refresh_icons(self) -> None:
        self._user_action.setIcon(studio_theme.icon("user", "muted", 14))
        self._pwd_action.setIcon(studio_theme.icon("shield", "muted", 14))
        self._token_action.setIcon(studio_theme.icon("shield", "muted", 14))
        self.saved_hint.setStyleSheet(
            f"QLabel#javdbSavedHint {{ color: {ensure_wcag_fg(studio_theme.token('ok'), studio_theme.token('card'), min_ratio=5.2)}; }}"
        )
        if self._busy and self._spinner is None:
            self.busy_icon.setPixmap(studio_theme.pixmap("sync", "accent", 14))

    def _prefill_from_creds(self) -> None:
        saved = _load_saved(self._creds)
        if saved is None:
            return
        username, password, remember, device_uuid = saved
        if username:
            self.username_edit.setText(_clean_single_line(username))
        if password:
            self.password_edit.setText(password)
        self.remember_box.setChecked(bool(remember))
        if not self._device_uuid and device_uuid:
            self._device_uuid = device_uuid
        if username and password:
            hint = _clean_single_line(redact_portal_text(username))
            self.saved_hint.setText(f"已填入本机记住的账号：{hint}")
            self.saved_hint.show()

    def _show_feedback(self, text: str) -> None:
        clean = _clean_single_line(redact_portal_text(text))
        if not clean:
            self._feedback.clear()
            self._feedback.hide()
            return
        self._feedback.setText(clean)
        self._feedback.show()

    def _scrub_live_secrets(self, message: str) -> str:
        """Defense in depth: never echo live password, token, or raw cookie values."""
        text = str(message or "")
        password = self.password_edit.text()
        if password:
            text = text.replace(password, "[REDACTED]")
        token_text = self.token_edit.text().strip()
        if token_text:
            text = text.replace(token_text, "[REDACTED]")
            if token_text.lower().startswith("bearer "):
                bare_tok = token_text[7:].strip()
                if bare_tok:
                    text = text.replace(bare_tok, "[REDACTED]")
        cookie_raw = self.cookie_input.toPlainText().strip()
        if cookie_raw:
            text = text.replace(cookie_raw, "[REDACTED]")
            for line in cookie_raw.splitlines():
                line_clean = line.strip()
                if not line_clean or line_clean.startswith("#"):
                    continue
                if len(line_clean) >= 4:
                    text = text.replace(line_clean, "[REDACTED]")
                if "\t" in line_clean:
                    parts = line_clean.split("\t")
                    if len(parts) >= 7 and len(parts[6].strip()) >= 4:
                        text = text.replace(parts[6].strip(), "[REDACTED]")
                else:
                    body = line_clean[7:].strip() if line_clean.lower().startswith("cookie:") else line_clean
                    for seg in body.split(";"):
                        if "=" in seg:
                            val = seg.split("=", 1)[1].strip()
                            if len(val) >= 4:
                                text = text.replace(val, "[REDACTED]")
        return text

    def _show_error(self, message: str, state: str = "", *, action: str = "", mode: str = "") -> None:
        text = self._scrub_live_secrets(message)
        if str(action or "").strip() == "UpgradeRequired":
            self._show_feedback(_UPGRADE_REQUIRED_COPY)
            self._upgrade_bar.show()
            return
        self._upgrade_bar.hide()
        if mode == "cookie":
            clean = _clean_single_line(redact_portal_text(text))
            self._show_feedback(clean or _COOKIE_FAILED_COPY)
            return
        self._show_feedback(_failure_copy(text, state, action=action))

    def _on_text_changed(self) -> None:
        if self._feedback.isVisibleTo(self):
            self._feedback.clear()
            self._feedback.hide()
        if self._upgrade_bar.isVisibleTo(self):
            self._upgrade_bar.hide()

    def _set_busy(self, busy: bool) -> None:
        self._busy = bool(busy)
        self.username_edit.setEnabled(not busy)
        self.password_edit.setEnabled(not busy)
        self.remember_box.setEnabled(not busy)
        self.token_edit.setEnabled(not busy)
        self.cookie_input.setEnabled(not busy)
        self.mode_password_btn.setEnabled(not busy)
        self.mode_token_btn.setEnabled(not busy)
        self.mode_cookie_btn.setEnabled(not busy)
        self.web_login_btn.setEnabled(not busy)
        self.upgrade_web_login_btn.setEnabled(not busy)
        self.switch_cookie_btn.setEnabled(not busy)
        self.switch_token_btn.setEnabled(not busy)
        self._confirm_btn.setEnabled(not busy)
        self._confirm_btn.setText(_BUSY_COPY if busy else "登录")
        if busy:
            self._upgrade_bar.hide()
            self._show_feedback("")
            self._busy_row.show()
            self._start_spinner()
        else:
            self._busy_row.hide()
            self._stop_spinner()

    def _start_spinner(self) -> None:
        if self._spinner is not None:
            return
        base = studio_theme.pixmap("sync", "accent", 14)
        if base.isNull():
            return
        if not motion_enabled(self):
            self.busy_icon.setPixmap(base)
            return
        anim = QVariantAnimation(self)
        anim.setStartValue(0)
        anim.setEndValue(359)
        anim.setDuration(900)
        anim.setLoopCount(-1)

        def _tick(value: int) -> None:
            try:
                self.busy_icon.setPixmap(
                    base.transformed(
                        QTransform().rotate(float(value)),
                        Qt.TransformationMode.SmoothTransformation,
                    )
                )
            except RuntimeError:  # C++ side gone mid-animation
                pass

        anim.valueChanged.connect(_tick)
        anim.start()
        self._spinner = anim

    def _stop_spinner(self) -> None:
        anim, self._spinner = self._spinner, None
        if anim is not None:
            for call in ("stop", "deleteLater"):
                try:
                    getattr(anim, call)()
                except RuntimeError:
                    pass
        self.busy_icon.setPixmap(QPixmap())

    # ------------------------------------------------------------------ login flow

    def _resolve_session(self) -> Any:
        if self._session is not None:
            return self._session
        for owner in (self._client, self._transport):
            if owner is None:
                continue
            for attr in ("session", "session_store", "_session"):
                cand = getattr(owner, attr, None)
                if cand is not None:
                    return cand
        return None

    def _resolve_transport(self) -> Any:
        if self._transport is not None:
            return self._transport
        if self._client is not None:
            for attr in ("transport", "_transport"):
                cand = getattr(self._client, attr, None)
                if cand is not None:
                    return cand
        return None

    def _on_confirm(self) -> None:
        if self._busy or self._worker is not None:
            return
        if self._mode == "token":
            self._on_confirm_token()
            return
        if self._mode == "cookie":
            self._on_confirm_cookie()
            return
        username = _clean_single_line(self.username_edit.text())
        password = self.password_edit.text()
        if not username or not password:
            self._show_feedback(_EMPTY_INPUT_COPY)
            return
        client = self._client
        login = getattr(client, "login", None)
        if not callable(login):
            self._show_feedback(_NO_CLIENT_COPY)
            return
        device_uuid = self._device_uuid or uuid.uuid4().hex
        set_uuid = getattr(client, "set_device_uuid", None)
        if callable(set_uuid):
            try:
                set_uuid(device_uuid)
            except Exception:
                pass
        self._pending_mode = "password"
        self._pending_username = username
        self._pending_device_uuid = device_uuid
        self._set_busy(True)

        def _work(_stop) -> dict[str, Any]:
            try:
                token, _user_info = client.login(username, password)
            except JavdbApiError as exc:
                state = getattr(exc, "state", None)
                return {
                    "ok": False,
                    "message": redact_portal_text(str(getattr(exc, "message", "") or exc)),
                    "state": str(getattr(state, "value", state) or ""),
                    "action": str(getattr(exc, "action", "") or ""),
                }
            except Exception as exc:  # transport/network layer
                return {
                    "ok": False,
                    "message": redact_portal_text(f"{type(exc).__name__}: {exc}"),
                    "state": JavdbPageState.NETWORK_ERROR.value,
                    "action": "",
                }
            if not isinstance(token, str) or not token:
                return {
                    "ok": False,
                    "message": "未收到登录令牌，请重试",
                    "state": JavdbPageState.NETWORK_ERROR.value,
                    "action": "",
                }
            return {"ok": True, "token": token, "mode": "password"}

        worker = FnWorker(_work, parent=None, abandon=True)
        worker.done.connect(self._on_worker_done, Qt.ConnectionType.QueuedConnection)
        self._worker = worker
        worker.start()

    def _on_confirm_token(self) -> None:
        raw_token = self.token_edit.text().strip()
        if not raw_token:
            self._show_feedback(_EMPTY_TOKEN_COPY)
            return
        client = self._client
        login_with_token = getattr(client, "login_with_token", None)
        if not callable(login_with_token):
            self._show_feedback(_NO_CLIENT_COPY)
            return
        device_uuid = self._device_uuid or uuid.uuid4().hex
        set_uuid = getattr(client, "set_device_uuid", None)
        if callable(set_uuid):
            try:
                set_uuid(device_uuid)
            except Exception:
                pass
        self._pending_mode = "token"
        self._pending_username = ""
        self._pending_device_uuid = device_uuid
        self._set_busy(True)

        def _work(_stop) -> dict[str, Any]:
            try:
                verified_token, user_data = login_with_token(raw_token)
            except JavdbApiError as exc:
                state = getattr(exc, "state", None)
                return {
                    "ok": False,
                    "message": redact_portal_text(str(getattr(exc, "message", "") or exc)),
                    "state": str(getattr(state, "value", state) or JavdbPageState.UNAUTHENTICATED.value),
                    "action": str(getattr(exc, "action", "") or ""),
                }
            except Exception as exc:
                return {
                    "ok": False,
                    "message": redact_portal_text(f"{type(exc).__name__}: {exc}"),
                    "state": JavdbPageState.NETWORK_ERROR.value,
                    "action": "",
                }
            if not isinstance(verified_token, str) or not verified_token.strip():
                return {
                    "ok": False,
                    "message": "访问令牌验证失败，请核对后重试",
                    "state": JavdbPageState.UNAUTHENTICATED.value,
                    "action": "",
                }
            hint = _extract_account_hint(user_data) or _TOKEN_ACCOUNT_FALLBACK
            return {
                "ok": True,
                "token": verified_token.strip(),
                "username": hint,
                "mode": "token",
            }

        worker = FnWorker(_work, parent=None, abandon=True)
        worker.done.connect(self._on_worker_done, Qt.ConnectionType.QueuedConnection)
        self._worker = worker
        worker.start()

    def _on_confirm_cookie(self) -> None:
        raw_cookie = self.cookie_input.toPlainText().strip()
        if not raw_cookie:
            self._show_feedback(_EMPTY_COOKIE_COPY)
            return
        verifier = self._cookie_verifier if callable(self._cookie_verifier) else verify_and_import_cookie_text
        if not callable(verifier):
            self._show_feedback(_NO_CLIENT_COPY)
            return
        session = self._resolve_session()
        transport = self._resolve_transport()
        self._pending_mode = "cookie"
        self._pending_username = ""
        self._pending_device_uuid = ""
        self._set_busy(True)

        def _work(_stop) -> dict[str, Any]:
            try:
                raw_result = _invoke_cookie_verifier(verifier, raw_cookie, session, transport)
            except Exception as exc:
                return {
                    "ok": False,
                    "mode": "cookie",
                    "message": redact_portal_text(f"{type(exc).__name__}: {exc}"),
                    "state": JavdbPageState.NETWORK_ERROR.value,
                    "action": "",
                }
            return _normalize_cookie_result(raw_result, session)

        worker = FnWorker(_work, parent=None, abandon=True)
        worker.done.connect(self._on_worker_done, Qt.ConnectionType.QueuedConnection)
        self._worker = worker
        worker.start()

    def _on_worker_done(self, result: Any, error: Any) -> None:
        worker, self._worker = self._worker, None
        if worker is not None:
            disconnect_all(worker.done)
            release(worker)
        if self._closing:  # dialog already cancelled/closed: drop the result
            return
        if self._busy:
            self._set_busy(False)
        pending_mode = self._pending_mode or "password"
        if error is not None:  # FnWorker stringifies internal errors
            self._show_error(str(error), JavdbPageState.NETWORK_ERROR.value, mode=pending_mode)
            return
        payload = result if isinstance(result, dict) else None
        if not payload or not payload.get("ok"):
            data = payload or {}
            err_mode = str(data.get("mode") or pending_mode)
            self._show_error(
                str(data.get("message", "")),
                str(data.get("state", "")),
                action=str(data.get("action", "")),
                mode=err_mode,
            )
            return
        mode = str(payload.get("mode") or pending_mode)
        if mode == "cookie":
            # Cookie session is strictly RAM-only: never written to disk or credential store.
            label = _clean_single_line(
                redact_portal_text(self._scrub_live_secrets(str(payload.get("label") or "")))
            ) or _COOKIE_ACCOUNT_FALLBACK
            self._pending_mode = "password"
            self._pending_username = ""
            self._pending_device_uuid = ""
            self._clear_secrets()
            self.cookie_login_succeeded.emit(label)
            self.accept()
            return
        token = str(payload.get("token") or "")
        device_uuid = self._pending_device_uuid
        if mode == "token":
            # Token login is strictly RAM-only: never written to disk or credential store.
            username = str(payload.get("username") or _TOKEN_ACCOUNT_FALLBACK)
        else:
            username = self._pending_username
            password = self.password_edit.text()  # fields are disabled while busy → unchanged
            if self.remember_box.isChecked():
                _save_remembered(self._creds, username, password, device_uuid)
            else:
                _forget_saved(self._creds)
        self._pending_mode = "password"
        self._pending_username = ""
        self._pending_device_uuid = ""
        self._clear_secrets()
        self.login_succeeded.emit(token, device_uuid, username)
        self.accept()

    def _clear_secrets(self) -> None:
        self.password_edit.clear()
        self.username_edit.clear()
        self.token_edit.clear()
        self.cookie_input.clear()

    # ------------------------------------------------------------------ teardown

    def shutdown(self) -> None:
        """Cancel and release the login worker; idempotent, safe from every close path."""
        self._closing = True
        worker, self._worker = self._worker, None
        if worker is not None:
            disconnect_all(worker.done)
            worker.cancel()
            release(worker)
        if self._busy:  # return the dialog to idle controls even on the cancel path
            self._set_busy(False)
        self._stop_spinner()
        unbind = self._unbind_theme
        if callable(unbind):
            try:
                unbind()
            except Exception:
                pass
        self._unbind_theme = None

    def reject(self) -> None:  # noqa: N802 - Qt override
        self.shutdown()
        self._clear_secrets()
        super().reject()

    def accept(self) -> None:  # noqa: N802 - Qt override
        self.shutdown()
        super().accept()

    def done(self, result: int) -> None:  # noqa: N802 - Qt override
        if result != QDialog.DialogCode.Accepted:
            self._clear_secrets()
        self.shutdown()
        super().done(result)

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802 - Qt override
        self.shutdown()
        self._clear_secrets()
        super().closeEvent(event)
