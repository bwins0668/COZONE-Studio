"""Offline unit & Qt tests for v1.0.9 sanctioned auth updates (startup params,
UpgradeRequired mapping, RAM-only token login, and JavdbLoginDialog token/web modes).

100% offline: network calls are blocked at the transport layer; zero disk writes.
"""
from __future__ import annotations

import json
import re
import time
import urllib.parse
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests
from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QRect
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QApplication, QDialog, QLabel, QPushButton, QWidget

from cozone.core.javdb_api import (
    API_BASE_URL,
    JavdbApiClient,
    JavdbApiError,
    _LOGIN_DEVICE_FIELDS,
    _map_envelope_error,
)
from cozone.core.javdb_models import JavdbPageState
from cozone.gui.studio import javdb_login_dialog as jld
from cozone.gui.studio.javdb_login_dialog import JavdbLoginDialog
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme

FORBIDDEN_DISCLOSURE_RE = re.compile(r"javdb|五击|五次|连点|隐藏入口|隐藏工作区", re.IGNORECASE)
BARE_JWT_SAMPLE = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJ1c2VyXzAxIn0.SigPayloadSecret99"


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    inst = QApplication.instance() or QApplication([])
    studio_theme.apply("obsidian", app=inst)
    return inst


@pytest.fixture(autouse=True)
def _offline_guard(monkeypatch: pytest.MonkeyPatch):
    import urllib.request

    def _forbid(*_args, **_kwargs):
        raise RuntimeError("offline test: external network call forbidden")

    monkeypatch.setattr(requests.Session, "request", _forbid)
    monkeypatch.setattr(urllib.request, "urlopen", _forbid)


class _FakeResponse:
    def __init__(self, status_code: int = 200, payload: dict | None = None) -> None:
        self.status_code = status_code
        self._content = json.dumps(payload or {}).encode("utf-8")

    @property
    def content(self) -> bytes:
        return self._content

    def close(self) -> None:
        pass


class _RecordingSession:
    def __init__(self, responses: list[_FakeResponse] | None = None, error: Exception | None = None) -> None:
        self.responses = list(responses or [])
        self.error = error
        self.calls: list[dict] = []
        self.trust_env = False

    def request(self, method: str, url: str, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        if self.error is not None:
            raise self.error
        if not self.responses:
            raise AssertionError("no canned response left")
        return self.responses.pop(0)

    def close(self) -> None:
        pass


def _make_client(
    responses: list[_FakeResponse] | None = None,
    *,
    error: Exception | None = None,
) -> tuple[JavdbApiClient, _RecordingSession]:
    client = JavdbApiClient()
    fake = _RecordingSession(responses, error=error)
    client._session = fake
    return client, fake


def _pump(qapp: QApplication, predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    qapp.processEvents()
    return bool(predicate())


def _cleanup_dialog(dlg: JavdbLoginDialog, qapp: QApplication) -> None:
    try:
        dlg.shutdown()
    except Exception:
        pass
    try:
        dlg.close()
        dlg.deleteLater()
    except Exception:
        pass
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    qapp.processEvents()


def _rel_luminance(color: QColor) -> float:
    def _ch(v: int) -> float:
        s = v / 255.0
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

    return 0.2126 * _ch(color.red()) + 0.7152 * _ch(color.green()) + 0.0722 * _ch(color.blue())


def _contrast_ratio(a: QColor, b: QColor) -> float:
    l1, l2 = _rel_luminance(a), _rel_luminance(b)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def _sample_widget_contrast(root: QWidget, widget: QWidget) -> tuple[QColor, QColor, float]:
    img = root.grab().toImage()
    pos = widget.mapTo(root, QPoint(0, 0))
    rect = QRect(pos.x(), pos.y(), widget.width(), widget.height()).intersected(img.rect())
    assert rect.width() > 2 and rect.height() > 2, f"widget {widget.objectName()!r} has empty visible rect {rect}"
    counts: dict[int, int] = {}
    for yy in range(rect.top(), rect.bottom() + 1):
        for xx in range(rect.left(), rect.right() + 1):
            rgb = img.pixel(xx, yy) & 0x00FFFFFF
            counts[rgb] = counts.get(rgb, 0) + 1
    assert counts
    dom_rgb = max(counts.items(), key=lambda kv: kv[1])[0]
    bg = QColor((dom_rgb >> 16) & 0xFF, (dom_rgb >> 8) & 0xFF, dom_rgb & 0xFF)
    best_fg = bg
    best_ratio = 1.0
    for rgb in counts:
        cand = QColor((rgb >> 16) & 0xFF, (rgb >> 8) & 0xFF, rgb & 0xFF)
        ratio = _contrast_ratio(cand, bg)
        if ratio > best_ratio:
            best_ratio = ratio
            best_fg = cand
    return bg, best_fg, best_ratio


class _FakeCreds:
    def __init__(self, saved=None) -> None:
        self.saved = saved
        self.save_calls: list[tuple] = []
        self.forget_calls = 0

    def load_credentials(self):
        return self.saved

    def save_credentials(self, username, password, *, device_uuid="", remember=True):
        self.save_calls.append((username, password, device_uuid, remember))
        return True

    def forget(self) -> bool:
        self.forget_calls += 1
        return True


class _StubAuthClient:
    def __init__(
        self,
        *,
        login_error: Exception | None = None,
        token_result: tuple[str, dict] | None = None,
        token_error: Exception | None = None,
    ) -> None:
        self.login_calls: list[tuple[str, str]] = []
        self.token_calls: list[str] = []
        self.device_uuids: list[str] = []
        self.login_error = login_error
        self.token_result = token_result
        self.token_error = token_error

    def set_device_uuid(self, device_uuid: str) -> None:
        self.device_uuids.append(str(device_uuid))

    def login(self, username: str, password: str):
        self.login_calls.append((username, password))
        if self.login_error is not None:
            raise self.login_error
        return ("tok-password-1", {"user": {"username": username}})

    def login_with_token(self, token: str):
        self.token_calls.append(token)
        if self.token_error is not None:
            raise self.token_error
        if self.token_result is not None:
            return self.token_result
        clean = token.strip()
        if clean.lower().startswith("bearer "):
            clean = clean[7:].strip()
        return (clean, {"user": {"username": "demo_member"}})


# ------------------------------------------------------------------ 1. startup() params


def test_startup_sends_standard_device_query_params_and_1944_version() -> None:
    assert _LOGIN_DEVICE_FIELDS["app_version_number"] == "1.9.44"
    payload = {"success": 1, "data": {"settings": {"VERSION": "1.9.44|1"}}}
    client, fake = _make_client([_FakeResponse(payload=payload)])
    data = client.startup()
    assert data == {"settings": {"VERSION": "1.9.44|1"}}
    assert len(fake.calls) == 1
    call = fake.calls[0]
    assert call["method"] == "GET"
    assert call["verify"] is True
    assert call["allow_redirects"] is False
    parsed = urllib.parse.urlsplit(call["url"])
    assert f"{parsed.scheme}://{parsed.netloc}" == API_BASE_URL
    assert parsed.path == "/api/v1/startup"
    qs = dict(urllib.parse.parse_qsl(parsed.query))
    assert qs == {
        "platform": "android",
        "app_channel": "official",
        "app_version": "official",
        "app_version_number": "1.9.44",
        "system_version": "14",
    }
    assert call["headers"].get("jdsignature")


def test_startup_respects_cancel_check() -> None:
    client, fake = _make_client([])
    with pytest.raises(JavdbApiError):
        client.startup(cancel_check=lambda: True)
    assert fake.calls == []


# ------------------------------------------------------------------ 2. UpgradeRequired mapping & redaction


def test_upgrade_required_http_200_envelope_maps_cleanly() -> None:
    payload = {
        "success": 0,
        "action": "UpgradeRequired",
        "message": "请更新 App 到最新版本后再试",
        "data": None,
    }
    client, _ = _make_client([_FakeResponse(status_code=200, payload=payload)])
    with pytest.raises(JavdbApiError) as excinfo:
        client.login("demo_user", "dummy_pw")
    err = excinfo.value
    assert err.action == "UpgradeRequired"
    assert err.state == JavdbPageState.UNAUTHENTICATED
    assert err.status_code == 200
    assert "访问令牌" in err.message
    assert "网页登录" in err.message
    assert not FORBIDDEN_DISCLOSURE_RE.search(err.message)


def test_upgrade_required_non_200_envelope_preserves_action() -> None:
    payload = {"success": 0, "action": "UpgradeRequired", "message": "Upgrade required"}
    client, _ = _make_client([_FakeResponse(status_code=426, payload=payload)])
    with pytest.raises(JavdbApiError) as excinfo:
        client.login("demo_user", "dummy_pw")
    assert excinfo.value.action == "UpgradeRequired"
    assert excinfo.value.state == JavdbPageState.UNAUTHENTICATED
    assert excinfo.value.status_code == 426


def test_upgrade_required_redacts_sensitive_tokens_and_jwt() -> None:
    raw_msg = (
        f"请更新 App Authorization: Bearer SECRET_HDR_1 "
        f"token=SECRET_KV_2 {BARE_JWT_SAMPLE}"
    )
    err = _map_envelope_error("UpgradeRequired", raw_msg, had_token=False, status_code=200)
    assert err.action == "UpgradeRequired"
    for leaked in ("SECRET_HDR_1", "SECRET_KV_2", BARE_JWT_SAMPLE):
        assert leaked not in err.message
    assert "[REDACTED]" in err.message


# ------------------------------------------------------------------ 3. login_with_token (RAM-only)


@pytest.mark.parametrize(
    ("raw_input", "expected"),
    [
        ("tok-plain-001", "tok-plain-001"),
        ("  tok-trimmed-002  ", "tok-trimmed-002"),
        ("Bearer tok-bearer-003", "tok-bearer-003"),
        ("bearer   tok-lower-004", "tok-lower-004"),
        ("Authorization: Bearer tok-hdr-005", "tok-hdr-005"),
    ],
)
def test_login_with_token_normalizes_verifies_and_keeps_ram_only(
    raw_input: str, expected: str, tmp_path: Path
) -> None:
    before = list(tmp_path.rglob("*"))
    user_payload = {"success": 1, "data": {"user": {"username": "alice_member", "is_vip": True}}}
    client, fake = _make_client([_FakeResponse(payload=user_payload)])
    token, data = client.login_with_token(raw_input)
    assert token == expected
    assert data == {"user": {"username": "alice_member", "is_vip": True}}
    assert client.has_token is True
    assert len(fake.calls) == 1
    call = fake.calls[0]
    assert call["method"] == "GET"
    assert call["url"] == f"{API_BASE_URL}/api/v1/users"
    assert call["headers"]["authorization"] == expected
    assert call["allow_redirects"] is False
    assert call["verify"] is True

    # Closing clears token from RAM
    client.close()
    assert client.has_token is False
    assert client._token == ""
    assert client._device_uuid == ""
    assert list(tmp_path.rglob("*")) == before


@pytest.mark.parametrize(
    "bad_token",
    ["", "   ", "Bearer", "Bearer   ", "Authorization: Bearer   ", "tok\r\nEvil: 1", "tok with space"],
)
def test_login_with_token_rejects_malformed_inputs_without_network(bad_token: str) -> None:
    client, fake = _make_client([])
    with pytest.raises(JavdbApiError) as excinfo:
        client.login_with_token(bad_token)
    assert excinfo.value.state == JavdbPageState.UNAUTHENTICATED
    assert client.has_token is False
    assert fake.calls == []


def test_login_with_token_failure_clears_ram_token_and_redacts_secret() -> None:
    secret_tok = "TOK_INVALID_SECRET_987"
    err_payload = {
        "success": 0,
        "action": "JWTVerificationError",
        "message": f"Invalid {secret_tok}",
    }
    client, _ = _make_client([_FakeResponse(status_code=200, payload=err_payload)])
    with pytest.raises(JavdbApiError) as excinfo:
        client.login_with_token(f"Bearer {secret_tok}")
    assert excinfo.value.state == JavdbPageState.UNAUTHENTICATED
    assert secret_tok not in excinfo.value.message
    assert client.has_token is False
    assert client._token == ""


def test_login_with_token_network_failure_clears_ram_token() -> None:
    secret_tok = "TOK_NET_ERR_456"
    client, _ = _make_client(error=requests.ConnectionError(f"boom {secret_tok}"))
    with pytest.raises(JavdbApiError) as excinfo:
        client.login_with_token(secret_tok)
    assert excinfo.value.state == JavdbPageState.UNAUTHENTICATED
    assert secret_tok not in excinfo.value.message
    assert client.has_token is False


# ------------------------------------------------------------------ 4. JavdbLoginDialog token/web/UpgradeRequired


def test_dialog_backward_compatible_aliases_and_mode_toggle(qapp: QApplication) -> None:
    dlg = JavdbLoginDialog(client=_StubAuthClient(), creds=_FakeCreds())
    try:
        dlg.show()
        qapp.processEvents()
        assert dlg.remember_check is dlg.remember_box
        assert dlg.login_btn is dlg._confirm_btn
        assert dlg.cancel_btn is dlg._cancel_btn
        assert dlg.error_label is dlg._feedback
        assert dlg.login_mode == "password"
        assert dlg.mode_password_btn.isChecked()
        assert not dlg.mode_token_btn.isChecked()
        assert dlg.username_edit.isVisibleTo(dlg)
        assert not dlg.token_edit.isVisibleTo(dlg)

        dlg.mode_token_btn.click()
        qapp.processEvents()
        assert dlg.login_mode == "token"
        assert dlg.mode_token_btn.isChecked()
        assert not dlg.mode_password_btn.isChecked()
        assert dlg.token_edit.isVisibleTo(dlg)
        assert not dlg.username_edit.isVisibleTo(dlg)

        dlg.mode_password_btn.click()
        qapp.processEvents()
        assert dlg.login_mode == "password"
        assert dlg.username_edit.isVisibleTo(dlg)
        assert not dlg.token_edit.isVisibleTo(dlg)
    finally:
        _cleanup_dialog(dlg, qapp)


def test_dialog_token_login_succeeds_ram_only_and_emits_signal(qapp: QApplication) -> None:
    creds = _FakeCreds()
    client = _StubAuthClient(token_result=("tok-clean-88", {"user": {"username": "member_88"}}))
    dlg = JavdbLoginDialog(client=client, creds=creds, device_uuid="du-tok-1")
    received: list[tuple[str, str, str]] = []
    dlg.login_succeeded.connect(lambda t, d, u: received.append((t, d, u)))
    try:
        dlg.show()
        dlg.set_login_mode("token")
        dlg.token_edit.setText("Bearer tok-clean-88")
        dlg._on_confirm()
        assert _pump(qapp, lambda: bool(received))
        assert received == [("tok-clean-88", "du-tok-1", "member_88")]
        assert client.token_calls == ["Bearer tok-clean-88"]
        assert dlg.result() == QDialog.DialogCode.Accepted
        assert dlg.token_edit.text() == ""
        # Token login must NEVER write to or clear disk credential store
        assert creds.save_calls == []
        assert creds.forget_calls == 0
    finally:
        _cleanup_dialog(dlg, qapp)


def test_dialog_token_login_fallback_account_hint(qapp: QApplication) -> None:
    client = _StubAuthClient(token_result=("tok-anon-99", {"user": {}}))
    dlg = JavdbLoginDialog(client=client, creds=_FakeCreds(), device_uuid="du-tok-2")
    received: list[tuple[str, str, str]] = []
    dlg.login_succeeded.connect(lambda t, d, u: received.append((t, d, u)))
    try:
        dlg.show()
        dlg.set_login_mode("token")
        dlg.token_edit.setText("tok-anon-99")
        dlg._on_confirm()
        assert _pump(qapp, lambda: bool(received))
        assert received == [("tok-anon-99", "du-tok-2", "已认证令牌")]
    finally:
        _cleanup_dialog(dlg, qapp)


def test_dialog_token_login_empty_and_failure_redaction(qapp: QApplication) -> None:
    secret = "SECRET_PASTE_TOKEN_555"
    client = _StubAuthClient(
        token_error=JavdbApiError(
            f"bad token {secret} {BARE_JWT_SAMPLE}",
            state=JavdbPageState.UNAUTHENTICATED,
        )
    )
    dlg = JavdbLoginDialog(client=client, creds=_FakeCreds())
    try:
        dlg.show()
        dlg.set_login_mode("token")
        dlg._on_confirm()
        assert dlg.error_label.isVisibleTo(dlg)
        assert dlg.error_label.text() == jld._EMPTY_TOKEN_COPY
        assert client.token_calls == []

        dlg.token_edit.setText(f"Bearer {secret}")
        dlg._on_confirm()
        assert _pump(qapp, lambda: dlg.error_label.isVisibleTo(dlg) and not dlg._busy)
        text = dlg.error_label.text()
        assert secret not in text
        assert BARE_JWT_SAMPLE not in text
        assert "[REDACTED]" in text
        assert dlg.result() != QDialog.DialogCode.Accepted
    finally:
        _cleanup_dialog(dlg, qapp)


def test_dialog_upgrade_required_shows_guidance_and_switches_to_token_mode(qapp: QApplication) -> None:
    client = _StubAuthClient(
        login_error=JavdbApiError(
            "请更新 App 到最新版本后再试",
            state=JavdbPageState.UNAUTHENTICATED,
            action="UpgradeRequired",
        )
    )
    dlg = JavdbLoginDialog(client=client, creds=_FakeCreds())
    web_hits: list[int] = []
    dlg.web_login_requested.connect(lambda: web_hits.append(1))
    try:
        dlg.show()
        dlg.username_edit.setText("demo_user")
        dlg.password_edit.setText("dummy_pw_1")
        dlg._on_confirm()
        assert _pump(qapp, lambda: dlg.error_label.isVisibleTo(dlg) and not dlg._busy)
        assert dlg.error_label.text() == jld._UPGRADE_REQUIRED_COPY
        assert dlg._upgrade_bar.isVisibleTo(dlg)
        assert dlg.switch_token_btn.isVisibleTo(dlg)

        # Clicking built-in web login emits signal
        dlg.web_login_btn.click()
        assert web_hits == [1]

        # Clicking the revealed switch button enters token mode cleanly
        dlg.switch_token_btn.click()
        qapp.processEvents()
        assert dlg.login_mode == "token"
        assert dlg.token_edit.isVisibleTo(dlg)
        assert not dlg._upgrade_bar.isVisibleTo(dlg)
        assert not dlg.error_label.isVisibleTo(dlg)
    finally:
        _cleanup_dialog(dlg, qapp)


def test_dialog_tooltips_disclosure_and_four_theme_wcag_both_modes(qapp: QApplication) -> None:
    orig_pref = studio_theme._pref
    saved = SimpleNamespace(username="demo_member", password="pw-dummy", remember=True, device_uuid="du-1")
    dlg = JavdbLoginDialog(client=_StubAuthClient(), creds=_FakeCreds(saved=saved))
    try:
        dlg.resize(460, 420)
        dlg.show()
        dlg._show_error("请更新 App", JavdbPageState.UNAUTHENTICATED.value, action="UpgradeRequired")
        qapp.processEvents()

        # Copy / disclosure / tooltip <= 20 chars checks across all child widgets
        assert not FORBIDDEN_DISCLOSURE_RE.search(dlg.windowTitle())
        for w in dlg.findChildren(QWidget):
            for attr in ("text", "toolTip", "accessibleName", "windowTitle"):
                fn = getattr(w, attr, None)
                if callable(fn):
                    val = str(fn() or "")
                    assert not FORBIDDEN_DISCLOSURE_RE.search(val), f"disclosure leak in {w.objectName()}.{attr}: {val!r}"
            tip = w.toolTip()
            if tip:
                assert len(re.sub(r"\s+", "", tip)) <= 20, f"tooltip > 20 chars on {w.objectName()}: {tip!r}"

        for theme_name in STUDIO_THEMES:
            studio_theme.apply(theme_name, app=qapp)
            qapp.processEvents()
            for name in (
                "javdbModePasswordBtn",
                "javdbModeTokenBtn",
                "javdbSwitchToTokenBtn",
                "javdbWebLoginBtn",
                "javdbConfirmAccountLogin",
                "javdbCancelAccountLogin",
                "javdbAccountFeedback",
            ):
                child = dlg.findChild(QWidget, name)
                assert child is not None and child.isVisible(), f"{name} missing/hidden"
                bg, fg, ratio = _sample_widget_contrast(dlg, child)
                assert ratio >= 4.5, f"[{theme_name}] {name} contrast {ratio:.2f} < 4.5 (bg={bg.name()}, fg={fg.name()})"

        # Switch to token mode and verify 4-theme contrast of token controls
        dlg.set_login_mode("token")
        for theme_name in STUDIO_THEMES:
            studio_theme.apply(theme_name, app=qapp)
            qapp.processEvents()
            for name in (
                "javdbModePasswordBtn",
                "javdbModeTokenBtn",
                "javdbTokenHint",
                "javdbWebLoginBtn",
                "javdbLoginFootnote",
            ):
                child = dlg.findChild(QWidget, name)
                assert child is not None and child.isVisible(), f"{name} missing/hidden in token mode"
                bg, fg, ratio = _sample_widget_contrast(dlg, child)
                assert ratio >= 4.5, f"[{theme_name}] token-mode {name} contrast {ratio:.2f} < 4.5"
    finally:
        _cleanup_dialog(dlg, qapp)
        studio_theme.apply(orig_pref, app=qapp)


def test_workspace_open_login_dialog_wires_web_login_available_and_lite(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from PySide6.QtCore import Signal
    from cozone.gui.studio import javdb_workspace as jws_mod

    created_dialogs: list[object] = []

    class _FakeLoginDialog(QWidget):
        login_succeeded = Signal(str, str, str)
        web_login_requested = Signal()

        def __init__(self, parent=None, **_kw) -> None:
            super().__init__(parent)
            self.rejected = False
            created_dialogs.append(self)

        def reject(self) -> None:
            self.rejected = True

        def exec(self) -> int:
            self.web_login_requested.emit()
            return 0

    class _FakeBridge(QWidget):
        page_state_changed = Signal(str, str)
        auth_changed = Signal(bool, str)
        html_snapshot_ready = Signal(str, str, int)
        open_external_requested = Signal()
        sync_requested = Signal()

        def __init__(self, _store, parent=None, *, available: bool = True) -> None:
            super().__init__(parent)
            self._avail = available
            self.open_login_calls = 0
            self.toolbar_visible: bool | None = None

        @property
        def is_available(self) -> bool:
            return self._avail

        def open_login(self) -> None:
            self.open_login_calls += 1

        def set_toolbar_visible(self, visible: bool) -> None:
            self.toolbar_visible = bool(visible)

        def shutdown(self) -> None:
            pass

    monkeypatch.setattr(jws_mod, "JavdbLoginDialog", _FakeLoginDialog)

    # 1. WebEngine available: closes dialog, reveals web_bridge, calls open_login()
    monkeypatch.setattr(
        jws_mod,
        "JavdbWebBridge",
        lambda store, parent=None: _FakeBridge(store, parent, available=True),
    )
    page_full = jws_mod.JavdbSectionPage()
    try:
        page_full.show()
        ctrl = page_full._controller
        assert not ctrl.web_bridge.isVisible()
        ctrl._open_login_dialog()
        qapp.processEvents()
        assert created_dialogs[-1].rejected is True
        assert ctrl.web_bridge.open_login_calls == 1
        assert ctrl.web_bridge.isVisibleTo(page_full)
        assert not ctrl.cinema_splitter.isVisibleTo(page_full)
        # Esc or Home returns to cinema stage cleanly
        assert page_full.handle_escape() is True
        assert not ctrl.web_bridge.isVisibleTo(page_full)
        assert ctrl.cinema_splitter.isVisibleTo(page_full)
    finally:
        page_full.shutdown()
        page_full.close()
        page_full.deleteLater()
        qapp.processEvents()

    # 2. Lite environment (web_bridge unavailable): closes dialog and shows clear guidance
    monkeypatch.setattr(
        jws_mod,
        "JavdbWebBridge",
        lambda store, parent=None: _FakeBridge(store, parent, available=False),
    )
    page_lite = jws_mod.JavdbSectionPage()
    try:
        page_lite.show()
        ctrl_lite = page_lite._controller
        ctrl_lite._open_login_dialog()
        qapp.processEvents()
        assert created_dialogs[-1].rejected is True
        assert ctrl_lite.web_bridge.open_login_calls == 0
        assert not ctrl_lite.web_bridge.isVisibleTo(page_lite)
        assert "当前精简环境不支持内置网页，请使用访问令牌登录" in ctrl_lite.auth_panel.status_label.text()
    finally:
        page_lite.shutdown()
        page_lite.close()
        page_lite.deleteLater()
        qapp.processEvents()

