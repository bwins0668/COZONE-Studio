"""JavDB software-local account login dialog (v0.89 db-module B4 / research-v089 A12 blueprint).

The dialog runs the login itself: ``FnWorker(fn, abandon=True)`` — the workspace
``_run_account_login`` / CnhifiLoginDialog precedent (a blocking network call is abandoned
on cancel, and the QThread never blocks dialog teardown).

Success → ``login_succeeded(token, device_uuid, username)`` followed by ``accept()``.
Failure → the server message is shown in the error area (UNAUTHENTICATED vs network-error
copy, always scrubbed through ``redact_sensitive_text``; the password is never echoed back).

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

import inspect
import logging
import uuid
from typing import Any

from PySide6.QtCore import Qt, QVariantAnimation, Signal
from PySide6.QtGui import QCloseEvent, QPixmap, QTransform
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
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

__all__ = ["JavdbLoginDialog"]

_UNAUTH_COPY = "账号或密码不正确"
_NETWORK_COPY = "连接官方接口失败，请重试"
_EMPTY_INPUT_COPY = "请输入账号和密码"
_NO_CLIENT_COPY = "登录暂不可用，请重试"
_BUSY_COPY = "登录中…"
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


def _failure_copy(message: str, state: str) -> str:
    """Pick the calm error copy: 2FA placeholder > UNAUTHENTICATED > network."""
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


class JavdbLoginDialog(QDialog):
    """Studio login dialog: credential entry + remember-password + async FnWorker login.

    Signals:
        ``login_succeeded(token: str, device_uuid: str, username: str)``
            Emitted right before ``accept()``. The token is already active on ``client``
            (``JavdbApiClient.login`` sets it internally); the workspace (Wave C) uses
            the arguments for ``session_store.set_api_auth`` bookkeeping.
    """

    login_succeeded = Signal(str, str, str)

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        client: Any,
        creds: Any = None,
        device_uuid: str = "",
    ) -> None:
        super().__init__(parent)
        self.setObjectName("javdbAccountLoginDialog")
        self.setWindowTitle("登录官方账号")
        self.setModal(True)
        self.resize(460, 330)

        self._client = client
        self._creds = creds if creds is not None else _default_creds()
        self._device_uuid = str(device_uuid or "")
        self._worker: FnWorker | None = None
        self._spinner: QVariantAnimation | None = None
        self._busy = False
        self._closing = False
        self._pending_username = ""
        self._pending_device_uuid = ""
        self._unbind_theme: Any = None

        root = QVBoxLayout(self)
        polish_studio_dialog(
            self,
            root,
            "登录官方账号",
            "登录官方接口后可搜索、收藏和播放。",
            margins=(18, 16, 18, 16),
            spacing=10,
        )

        card = QFrame(self)
        card.setObjectName("studioSurfaceCard")
        card_form = QFormLayout(card)
        card_form.setContentsMargins(14, 12, 14, 12)
        card_form.setSpacing(8)
        root.addWidget(card)

        self.username_edit = QLineEdit(card)
        self.username_edit.setObjectName("javdbAccountField")
        self.username_edit.setAccessibleName("账号")
        self.username_edit.setMinimumHeight(34)
        self.username_edit.textChanged.connect(self._on_text_changed)
        self._user_action = self.username_edit.addAction(
            studio_theme.icon("user", "subtle", 14),
            QLineEdit.ActionPosition.LeadingPosition,
        )
        card_form.addRow("账号", self.username_edit)

        self.password_edit = QLineEdit(card)
        self.password_edit.setObjectName("javdbPasswordField")
        self.password_edit.setAccessibleName("密码")
        self.password_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.password_edit.setMinimumHeight(34)
        self.password_edit.returnPressed.connect(self._on_confirm)
        self.password_edit.textChanged.connect(self._on_text_changed)
        self._pwd_action = self.password_edit.addAction(
            studio_theme.icon("shield", "subtle", 14),
            QLineEdit.ActionPosition.LeadingPosition,
        )
        card_form.addRow("密码", self.password_edit)

        self.remember_box = QCheckBox("记住密码", card)
        self.remember_box.setObjectName("javdbRememberPwd")
        self.remember_box.setToolTip(
            "取消勾选后登录，清除已存凭据"
        )
        card_form.addRow(self.remember_box)

        self.saved_hint = QLabel("", card)
        self.saved_hint.setObjectName("javdbSavedHint")
        self.saved_hint.setTextFormat(Qt.TextFormat.PlainText)
        self.saved_hint.setProperty("role", "ok")
        self.saved_hint.setWordWrap(True)
        self.saved_hint.hide()
        card_form.addRow(self.saved_hint)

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

        divider = QFrame(self)
        divider.setObjectName("studioDialogDivider")
        divider.setFixedHeight(1)
        root.addWidget(divider)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        self._cancel_btn = _make_button(self, "取消", object_name="javdbCancelAccountLogin", pill=True)
        self._cancel_btn.clicked.connect(self.reject)
        self._confirm_btn = _make_button(self, "登录", object_name="javdbConfirmAccountLogin", tier="primary")
        self._confirm_btn.clicked.connect(self._on_confirm)
        style_dialog_buttons(primary=(self._confirm_btn,), pill=(self._cancel_btn,))
        btn_row.addStretch(1)
        btn_row.addWidget(self._cancel_btn)
        btn_row.addWidget(self._confirm_btn)
        root.addLayout(btn_row)

        self._footer = QLabel(
            "令牌仅存内存，记住密码时通过系统加密保存于本机。",
            self,
        )
        self._footer.setObjectName("javdbLoginFootnote")
        self._footer.setTextFormat(Qt.TextFormat.PlainText)
        self._footer.setProperty("role", "muted")
        self._footer.setWordWrap(True)
        root.addWidget(self._footer)

        _bind_theme_changed(self, "apply_theme")
        self.apply_theme()
        self._prefill_from_creds()
        self.username_edit.setFocus()

    # ------------------------------------------------------------------ ui helpers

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
        text_bg = ensure_wcag_fg(t("text"), bg)
        text_card = ensure_wcag_fg(t("text"), card)
        text_inp = ensure_wcag_fg(t("text"), inp)
        text_card2 = ensure_wcag_fg(t("text"), card2)
        muted_bg = ensure_wcag_fg(t("muted"), bg)
        ok_card = ensure_wcag_fg(t("ok"), card, min_ratio=5.2)
        err_bg_fg = ensure_wcag_fg(t("err"), bg, min_ratio=5.2)
        pri_bg = "#ffffff" if studio_theme.is_dark else "#09090b"
        pri_fg = "#09090b" if studio_theme.is_dark else "#ffffff"
        pri_hover = "#e4e4e7" if studio_theme.is_dark else "#27272a"

        self.setStyleSheet(
            f"QDialog#javdbAccountLoginDialog {{ background: {bg}; color: {text_bg}; }}"
            f"QFrame#studioSurfaceCard {{ background: {card}; border: 1px solid {border}; border-radius: 12px; }}"
            f"QFrame#studioSurfaceCard QLabel {{ color: {text_card}; background: transparent; }}"
            f"QLineEdit#javdbAccountField, QLineEdit#javdbPasswordField {{"
            f" background: {inp}; color: {text_inp}; border: 1px solid {border_strong};"
            f" border-radius: 8px; padding: 4px 10px; }}"
            f"QLineEdit#javdbAccountField:focus, QLineEdit#javdbPasswordField:focus {{"
            f" border: 1px solid {t('accent')}; }}"
            f"QCheckBox#javdbRememberPwd {{ color: {text_card}; spacing: 8px; background: transparent; }}"
            f"QLabel#javdbSavedHint {{ color: {ok_card}; background: transparent; }}"
            f"QLabel#javdbLoginBusy {{ color: {muted_bg}; background: transparent; }}"
            f"QLabel#javdbAccountFeedback {{ color: {err_bg_fg}; font-weight: 600; background: transparent; }}"
            f"QLabel#javdbLoginFootnote {{ color: {muted_bg}; background: transparent; }}"
            f"QFrame#studioDialogDivider {{ background: {divider}; border: none; }}"
            f"QPushButton#javdbConfirmAccountLogin {{"
            f" background: {pri_bg}; color: {pri_fg}; border: none; border-radius: 8px;"
            f" font-weight: 600; padding: 0px 14px; }}"
            f"QPushButton#javdbConfirmAccountLogin:hover {{ background: {pri_hover}; }}"
            f"QPushButton#javdbCancelAccountLogin {{"
            f" background: {card2}; color: {text_card2}; border: 1px solid {border_strong};"
            f" border-radius: 8px; padding: 0px 12px; }}"
            f"QPushButton#javdbCancelAccountLogin:hover {{ background: {hover}; }}"
        )
        self._refresh_icons()

    def _refresh_icons(self) -> None:
        self._user_action.setIcon(studio_theme.icon("user", "muted", 14))
        self._pwd_action.setIcon(studio_theme.icon("shield", "muted", 14))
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

    def _show_error(self, message: str, state: str = "") -> None:
        text = str(message or "")
        password = self.password_edit.text()  # defense in depth: never echo the live password
        if password:
            text = text.replace(password, "[REDACTED]")
        self._show_feedback(_failure_copy(text, state))

    def _on_text_changed(self) -> None:
        if self._feedback.isVisibleTo(self):
            self._feedback.clear()
            self._feedback.hide()

    def _set_busy(self, busy: bool) -> None:
        self._busy = bool(busy)
        self.username_edit.setEnabled(not busy)
        self.password_edit.setEnabled(not busy)
        self.remember_box.setEnabled(not busy)
        self._confirm_btn.setEnabled(not busy)
        self._confirm_btn.setText(_BUSY_COPY if busy else "登录")
        if busy:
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

    def _on_confirm(self) -> None:
        if self._busy or self._worker is not None:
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
                }
            except Exception as exc:  # transport/network layer
                return {
                    "ok": False,
                    "message": redact_portal_text(f"{type(exc).__name__}: {exc}"),
                    "state": JavdbPageState.NETWORK_ERROR.value,
                }
            if not isinstance(token, str) or not token:
                return {
                    "ok": False,
                    "message": "未收到登录令牌，请重试",
                    "state": JavdbPageState.NETWORK_ERROR.value,
                }
            return {"ok": True, "token": token}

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
        if error is not None:  # FnWorker stringifies internal errors
            self._show_error(str(error), JavdbPageState.NETWORK_ERROR.value)
            return
        payload = result if isinstance(result, dict) else None
        if not payload or not payload.get("ok"):
            data = payload or {}
            self._show_error(str(data.get("message", "")), str(data.get("state", "")))
            return
        token = str(payload.get("token") or "")
        username = self._pending_username
        device_uuid = self._pending_device_uuid
        password = self.password_edit.text()  # fields are disabled while busy → unchanged
        if self.remember_box.isChecked():
            _save_remembered(self._creds, username, password, device_uuid)
        else:
            _forget_saved(self._creds)
        self._pending_username = ""
        self._pending_device_uuid = ""
        self._clear_secrets()
        self.login_succeeded.emit(token, device_uuid, username)
        self.accept()

    def _clear_secrets(self) -> None:
        self.password_edit.clear()
        self.username_edit.clear()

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
