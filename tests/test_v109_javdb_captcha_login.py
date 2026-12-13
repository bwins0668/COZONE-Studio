"""Offline tests for JavDB v1.0.9 official two-stage manual captcha login (API + Dialog + Workspace)."""
from __future__ import annotations

import base64
import json
from types import SimpleNamespace
from typing import Any

import pytest
import requests
from PySide6.QtCore import QCoreApplication, QEvent, Qt, Signal
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QWidget

from cozone.core.javdb_api import (
    API_BASE_URL,
    JavdbApiClient,
    JavdbApiError,
    JavdbLoginCaptcha,
)
from cozone.core.javdb_html_client import JavdbHybridClient
from cozone.core.javdb_models import JavdbPageState
from cozone.core.javdb_session import JavdbSessionStore
from cozone.core.javdb_transport import JavdbTransport
from cozone.gui.studio.javdb_login_dialog import JavdbLoginDialog
from cozone.gui.studio.theme import studio_theme

# Minimal valid 1x1 GIF89a image (43 bytes) — purely synthetic fixture, zero OCR/solving.
_MINIMAL_GIF89A: bytes = base64.b64decode(
    "R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7"
)


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _pump_until(qapp, pred, timeout_ms: int = 2500) -> bool:
    steps = max(1, timeout_ms // 15)
    for _ in range(steps):
        qapp.processEvents()
        if pred():
            return True
        QTest.qWait(15)
    qapp.processEvents()
    return bool(pred())


class _FakeHttpResponse:
    def __init__(self, status_code: int = 200, payload: dict[str, Any] | None = None) -> None:
        self.status_code = status_code
        self._content = json.dumps(payload or {}).encode("utf-8")

    @property
    def content(self) -> bytes:
        return self._content

    def close(self) -> None:
        pass


class _RecordingHttpSession:
    def __init__(self, responses: list[_FakeHttpResponse]) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []
        self.cookies = requests.cookies.RequestsCookieJar()
        self.trust_env = False

    def request(self, method: str, url: str, **kwargs: Any) -> _FakeHttpResponse:
        self.calls.append({"method": method, "url": url, **kwargs})
        if not self.responses:
            raise AssertionError("no canned response left")
        return self.responses.pop(0)

    def close(self) -> None:
        pass


class _StubCaptchaClient:
    """Offline double implementing ``fetch_login_captcha`` + ``login_with_captcha``."""

    def __init__(self) -> None:
        self.device_uuid = ""
        self.captcha_calls = 0
        self.login_calls: list[tuple[str, str, str, str, str]] = []
        self.next_login_error: JavdbApiError | None = None
        self.token_to_issue = "jwt-manual-captcha-tok"

    def set_device_uuid(self, value: str) -> None:
        self.device_uuid = value

    def fetch_login_captcha(self, *, cancel_check=None) -> JavdbLoginCaptcha:
        self.captcha_calls += 1
        return JavdbLoginCaptcha(
            captcha_type="image",
            captcha_key=f"ckey-{self.captcha_calls}",
            image_bytes=_MINIMAL_GIF89A,
            expires_in=300,
        )

    def login_with_captcha(
        self,
        username: str,
        password: str,
        captcha_key: str,
        captcha_code: str,
        *,
        cancel_check=None,
    ) -> tuple[str, dict[str, Any]]:
        self.login_calls.append((username, password, captcha_key, captcha_code, self.device_uuid))
        if self.next_login_error is not None:
            err, self.next_login_error = self.next_login_error, None
            raise err
        return self.token_to_issue, {"token": self.token_to_issue, "user": {"username": username}}

    def login(self, username: str, password: str) -> tuple[str, dict[str, Any]]:
        raise AssertionError("legacy password-only login() must not be called when captcha API is supported")


class _MemCreds:
    def __init__(self, username: str = "", password: str = "", remember: bool = False, device_uuid: str = "") -> None:
        self.saved: tuple[str, str, str, bool] | None = (
            (username, password, device_uuid, remember) if username else None
        )

    def load_credentials(self):
        if not self.saved:
            return None
        u, p, d, r = self.saved
        return (u, p, r, d)

    def save_credentials(self, username: str, password: str, *, device_uuid: str = "", remember: bool = True) -> bool:
        self.saved = (username, password, device_uuid, remember)
        return True

    def forget(self) -> bool:
        self.saved = None
        return True


def test_api_fetch_login_captcha_and_multipart_login_with_captcha() -> None:
    b64_gif = base64.b64encode(_MINIMAL_GIF89A).decode("ascii")
    captcha_resp = _FakeHttpResponse(
        payload={
            "success": 1,
            "data": {
                "captcha_type": "image",
                "captcha_key": "challenge-key-1",
                "image": b64_gif,
                "expires_in": 300,
            },
        }
    )
    login_resp = _FakeHttpResponse(
        payload={
            "success": 1,
            "data": {
                "token": "issued-jwt-token",
                "user": {"id": 42, "username": "tester"},
            },
        }
    )
    client = JavdbApiClient()
    fake = _RecordingHttpSession([captcha_resp, login_resp])
    client._session = fake
    client.set_device_uuid("fixed-dev-uuid")

    challenge = client.fetch_login_captcha()
    assert challenge.captcha_type == "image"
    assert challenge.captcha_key == "challenge-key-1"
    assert challenge.image_bytes == _MINIMAL_GIF89A
    assert challenge.expires_in == 300

    c_call = fake.calls[0]
    assert c_call["method"] == "POST"
    assert c_call["url"] == f"{API_BASE_URL}/api/v1/auth/captcha"
    assert c_call["data"]["device_uuid"] == "fixed-dev-uuid"
    assert "content-type" not in c_call["headers"]

    tok, data = client.login_with_captcha("user@example.com", "pw123", challenge.captcha_key, "abcde")
    assert tok == "issued-jwt-token"
    assert client.has_token
    assert data["user"]["username"] == "tester"

    l_call = fake.calls[1]
    assert l_call["method"] == "POST"
    assert l_call["url"] == f"{API_BASE_URL}/api/v1/sessions"
    assert l_call["json"] is None
    assert "content-type" not in l_call["headers"]
    files = l_call["files"]
    assert files["username"] == (None, "user@example.com")
    assert files["password"] == (None, "pw123")
    assert files["captcha_key"] == (None, "challenge-key-1")
    assert files["captcha"] == (None, "abcde")
    assert files["device_uuid"] == (None, "fixed-dev-uuid")
    assert files["app_version"] == (None, "official")


def test_api_captcha_and_credential_errors_map_to_unauthenticated() -> None:
    bad_captcha = _FakeHttpResponse(
        payload={"success": 0, "action": "InvalidCaptcha", "message": "验证码错误，请重新输入", "data": None}
    )
    bad_creds = _FakeHttpResponse(
        payload={"success": 0, "action": "InvalidCredentials", "message": "账号或密码错误", "data": None}
    )
    bad_img = _FakeHttpResponse(
        payload={
            "success": 1,
            "data": {"captcha_type": "image", "captcha_key": "k", "image": base64.b64encode(b"not-an-image").decode()},
        }
    )
    client = JavdbApiClient()
    client._session = _RecordingHttpSession([bad_captcha, bad_creds, bad_img])

    with pytest.raises(JavdbApiError) as exc1:
        client.login_with_captcha("u@example.com", "pw", "ckey", "zzzzz")
    assert exc1.value.state == JavdbPageState.UNAUTHENTICATED
    assert exc1.value.action == "InvalidCaptcha"
    assert "验证码错误" in exc1.value.message

    with pytest.raises(JavdbApiError) as exc2:
        client.login_with_captcha("u@example.com", "wrong", "ckey", "abcde")
    assert exc2.value.state == JavdbPageState.UNAUTHENTICATED
    assert "账号或密码" in exc2.value.message

    with pytest.raises(JavdbApiError) as exc3:
        client.fetch_login_captcha()
    assert exc3.value.state == JavdbPageState.NETWORK_ERROR

    session = JavdbSessionStore()
    hybrid = JavdbHybridClient(client, JavdbTransport(session), session)
    with pytest.raises(JavdbApiError) as exc4:
        hybrid.login_with_captcha("u@example.com", "pw", "", "")
    assert exc4.value.action == "CaptchaRequired"


def test_dialog_renders_gif_captcha_auto_refreshes_on_error_and_logs_in(qapp) -> None:
    stub = _StubCaptchaClient()
    creds = _MemCreds("saved@example.com", "secret-pass", True, "saved-dev-99")
    dlg = JavdbLoginDialog(client=stub, creds=creds)
    received: list[tuple[str, str, str]] = []
    dlg.login_succeeded.connect(lambda tok, dev, user: received.append((tok, dev, user)))

    dlg.show()
    assert _pump_until(qapp, lambda: dlg._captcha_key == "ckey-1")
    assert not dlg._captcha_row.isHidden()
    assert dlg.captcha_image_label.movie() is not None or dlg.captcha_image_label.pixmap() is not None

    # Empty verification code is rejected cleanly before network submit
    dlg._confirm_btn.click()
    qapp.processEvents()
    assert stub.login_calls == []
    assert "请输入图形验证码" in dlg.error_label.text()

    # Clicking image refreshes challenge to ckey-2
    QTest.mouseClick(dlg.captcha_image_label, Qt.MouseButton.LeftButton)
    assert _pump_until(qapp, lambda: dlg._captcha_key == "ckey-2")

    # Wrong verification code shows error, clears field, and automatically fetches ckey-3!
    stub.next_login_error = JavdbApiError(
        "验证码错误，请重新输入",
        state=JavdbPageState.UNAUTHENTICATED,
        action="InvalidCaptcha",
    )
    dlg.captcha_edit.setText("wrong")
    dlg._confirm_btn.click()
    assert _pump_until(qapp, lambda: dlg._captcha_key == "ckey-3" and not dlg._busy)
    assert dlg.captcha_edit.text() == ""
    assert "验证码错误" in dlg.error_label.text()

    # Correct human-entered code completes login with exact same device_uuid
    dlg.captcha_edit.setText("right")
    dlg._confirm_btn.click()
    assert _pump_until(qapp, lambda: dlg.result() == QDialog.DialogCode.Accepted)
    assert received == [("jwt-manual-captcha-tok", "saved-dev-99", "saved@example.com")]
    assert stub.login_calls[-1] == ("saved@example.com", "secret-pass", "ckey-3", "right", "saved-dev-99")
    assert creds.saved == ("saved@example.com", "secret-pass", "saved-dev-99", True)
    dlg.close()


def test_dialog_themes_and_tooltips_within_20_chars(qapp) -> None:
    stub = _StubCaptchaClient()
    dlg = JavdbLoginDialog(client=stub, creds=_MemCreds())
    orig_pref = getattr(studio_theme, "_pref", "obsidian")
    try:
        for theme in ("obsidian", "midnight", "alabaster", "paper"):
            studio_theme.apply(theme, app=qapp)
            dlg.apply_theme()
        dlg.show()
        assert _pump_until(qapp, lambda: dlg._captcha_key == "ckey-1")

        for widget in dlg.findChildren(QWidget):
            tip = widget.toolTip().strip()
            if tip:
                assert len(tip) <= 20, f"{widget.objectName()} tooltip > 20 chars: {tip!r}"

        dlg._show_error("upgrade", action="UpgradeRequired")
        assert not dlg._upgrade_bar.isHidden()
        assert not dlg.web_login_btn.isHidden()

        dlg.username_edit.setText("a@b.com")
        assert dlg._upgrade_bar.isHidden()
    finally:
        dlg.close()
        studio_theme.apply(orig_pref, app=qapp)


def test_workspace_skips_captchaless_auto_relogin_on_real_api_client(qapp, monkeypatch) -> None:
    import cozone.gui.studio.javdb_workspace as jws_mod

    real_client = JavdbApiClient()
    session_calls: list[dict[str, Any]] = []
    real_client._session = _RecordingHttpSession([])
    orig_login = real_client.login

    def _boom_login(*args, **kwargs):
        session_calls.append({"args": args})
        return orig_login(*args, **kwargs)

    monkeypatch.setattr(real_client, "login", _boom_login)
    monkeypatch.setattr(jws_mod, "JavdbApiClient", lambda proxy_getter=None: real_client)

    class _SavedStore:
        def load_credentials(self):
            return SimpleNamespace(
                username="member@example.com",
                password="secret-password",
                device_uuid="dev-uuid-real",
                remember=True,
            )

    class _DummyBridge(QWidget):
        page_state_changed = Signal(str, str)
        auth_changed = Signal(bool, str)
        html_snapshot_ready = Signal(str, str, int)
        open_external_requested = Signal()
        sync_requested = Signal()
        login_succeeded = Signal(str)
        login_cancelled = Signal()
        is_available = False

        def __init__(self, store, parent=None) -> None:
            super().__init__(parent)

        def apply_theme(self) -> None:
            pass

        def end_login(self) -> None:
            pass

        def set_toolbar_visible(self, visible: bool) -> None:
            pass

        def view_widget(self):
            return None

        def shutdown(self) -> None:
            pass

    monkeypatch.setattr(jws_mod, "JavdbCredentialStore", _SavedStore)
    monkeypatch.setattr(jws_mod, "JavdbWebBridge", _DummyBridge)

    page = jws_mod.JavdbSectionPage()
    try:
        page._controller._try_auto_relogin()
        qapp.processEvents()
        assert session_calls == []
        assert page._controller._login_worker is None
        status_text = page.auth_panel.status_label.text()
        assert "图形验证码" in status_text
        assert "自动登录失败" not in status_text
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        qapp.processEvents()
