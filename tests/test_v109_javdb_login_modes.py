"""Offline Qt tests for JavdbLoginDialog 3-mode login (Password / Token / Cookie),
UpgradeRequired CTAs, redaction, 4-theme WCAG >= 4.5:1 contrast, and tooltip guard.

100% offline: external network calls are blocked at the transport layer; zero disk writes.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from types import SimpleNamespace

import pytest
import requests
from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QRect
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QWidget,
)

from cozone.core.javdb_api import JavdbApiError
from cozone.core.javdb_models import JavdbPageState
from cozone.gui.studio import javdb_login_dialog as jld
from cozone.gui.studio.javdb_login_dialog import JavdbLoginDialog
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme

FORBIDDEN_DISCLOSURE_RE = re.compile(r"javdb|五击|五次|连点|隐藏入口|隐藏工作区", re.IGNORECASE)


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


class _StubClient:
    def __init__(self, *, login_error: Exception | None = None) -> None:
        self.login_error = login_error
        self.login_calls: list[tuple[str, str]] = []

    def set_device_uuid(self, _device_uuid: str) -> None:
        pass

    def login(self, username: str, password: str):
        self.login_calls.append((username, password))
        if self.login_error is not None:
            raise self.login_error
        return ("tok-ok-1", {"user": {"username": username}})

    def login_with_token(self, token: str):
        return (token.strip(), {"user": {"username": "demo_token_user"}})


class _FakeSession:
    def __init__(self) -> None:
        self._web_auth = False
        self._web_label = ""

    def set_web_authenticated(self, authenticated: bool, *, user_label: str = "", site_base_url: str = "") -> None:
        self._web_auth = bool(authenticated)
        self._web_label = str(user_label or "")

    def web_user_label(self) -> str:
        return self._web_label


# ------------------------------------------------------------------ 1. 3-mode switching


def test_three_mode_switching_and_cookie_widget_contract(qapp: QApplication) -> None:
    dlg = JavdbLoginDialog(client=_StubClient(), creds=_FakeCreds())
    try:
        dlg.show()
        qapp.processEvents()

        # Backward-compatible aliases + Cookie mode controls
        assert dlg.account_input is dlg.username_edit
        assert dlg.password_input is dlg.password_edit
        assert dlg.token_input is dlg.token_edit
        cookie_btn = dlg.findChild(QPushButton, "javdbModeCookieBtn")
        assert cookie_btn is dlg.mode_cookie_btn
        assert cookie_btn.text() == "Cookie 登录"
        assert isinstance(dlg.cookie_input, QPlainTextEdit)
        assert dlg.cookie_input.objectName() == "javdbCookieField"
        placeholder = dlg.cookie_input.placeholderText()
        assert "Cookie:" in placeholder
        assert "cookies.txt" in placeholder
        assert "内存" in placeholder
        assert "日志" in placeholder
        assert not FORBIDDEN_DISCLOSURE_RE.search(placeholder)

        # Initial mode: password
        assert dlg.login_mode == "password"
        assert dlg.mode_password_btn.isChecked()
        assert not dlg.mode_token_btn.isChecked()
        assert not dlg.mode_cookie_btn.isChecked()
        assert dlg.username_edit.isVisibleTo(dlg)
        assert not dlg.token_edit.isVisibleTo(dlg)
        assert not dlg.cookie_input.isVisibleTo(dlg)

        # Switch to Token mode
        dlg.mode_token_btn.click()
        qapp.processEvents()
        assert dlg.login_mode == "token"
        assert dlg.mode_token_btn.isChecked()
        assert not dlg.mode_password_btn.isChecked()
        assert not dlg.mode_cookie_btn.isChecked()
        assert dlg.token_edit.isVisibleTo(dlg)
        assert not dlg.username_edit.isVisibleTo(dlg)
        assert not dlg.cookie_input.isVisibleTo(dlg)

        # Switch to Cookie mode
        dlg.mode_cookie_btn.click()
        qapp.processEvents()
        assert dlg.login_mode == "cookie"
        assert dlg.mode_cookie_btn.isChecked()
        assert not dlg.mode_password_btn.isChecked()
        assert not dlg.mode_token_btn.isChecked()
        assert dlg.cookie_input.isVisibleTo(dlg)
        assert not dlg.username_edit.isVisibleTo(dlg)
        assert not dlg.token_edit.isVisibleTo(dlg)
        assert "内存" in dlg._footer.text()
        assert "日志" in dlg._footer.text()

        # Switch back to Password mode
        dlg.mode_password_btn.click()
        qapp.processEvents()
        assert dlg.login_mode == "password"
        assert dlg.mode_password_btn.isChecked()
        assert dlg.username_edit.isVisibleTo(dlg)
        assert not dlg.cookie_input.isVisibleTo(dlg)
    finally:
        _cleanup_dialog(dlg, qapp)


# ------------------------------------------------------------------ 2. Cookie mode validation & success


def test_cookie_mode_rejects_empty_and_malformed_without_leaking_secrets(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    calls: list[tuple[str, object, object]] = []
    secret_cookie = "SECRET_JDB_SESS_998877"

    def _fake_verify(text: str, session, transport=None, **_kw):
        calls.append((text, session, transport))
        return (False, f"Cookie 格式无效，无法解析 {secret_cookie}")

    monkeypatch.setattr(jld, "verify_and_import_cookie_text", _fake_verify)
    fake_session = _FakeSession()
    fake_transport = object()
    dlg = JavdbLoginDialog(
        client=_StubClient(),
        creds=_FakeCreds(),
        session=fake_session,
        transport=fake_transport,
    )
    succeeded: list[str] = []
    dlg.cookie_login_succeeded.connect(succeeded.append)
    try:
        dlg.show()
        dlg.set_login_mode("cookie")

        # 1. Empty / whitespace input is rejected locally without invoking verifier
        dlg.cookie_input.setPlainText("   \n\t  ")
        dlg._on_confirm()
        assert dlg.error_label.isVisibleTo(dlg)
        assert dlg.error_label.text() == jld._EMPTY_COOKIE_COPY
        assert calls == []
        assert succeeded == []
        assert dlg.result() != QDialog.DialogCode.Accepted

        # 2. Malformed input invokes verifier, shows redacted inline error, stays open
        with caplog.at_level(logging.DEBUG):
            dlg.cookie_input.setPlainText(f"Cookie: _jdb_session={secret_cookie}; broken")
            dlg._on_confirm()
            assert _pump(qapp, lambda: dlg.error_label.isVisibleTo(dlg) and not dlg._busy)

        assert len(calls) == 1
        assert calls[0][1] is fake_session
        assert calls[0][2] is fake_transport
        err_text = dlg.error_label.text()
        assert "Cookie 格式无效" in err_text
        assert secret_cookie not in err_text
        assert "[REDACTED]" in err_text
        assert succeeded == []
        assert dlg.result() != QDialog.DialogCode.Accepted
        log_dump = "\n".join(rec.getMessage() for rec in caplog.records)
        assert secret_cookie not in log_dump

        # Typing clears inline error cleanly
        dlg.cookie_input.setPlainText("Cookie: _jdb_session=next_attempt")
        assert not dlg.error_label.isVisibleTo(dlg)
    finally:
        _cleanup_dialog(dlg, qapp)


def test_cookie_mode_succeeds_with_mocked_verify_and_import_cookie_text(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    creds = _FakeCreds()
    fake_session = _FakeSession()
    fake_transport = object()
    captured: list[tuple[str, object, object]] = []

    def _fake_verify(text: str, session, transport=None, **_kw):
        captured.append((text, session, transport))
        session.set_web_authenticated(True, user_label="cookie_member@example.test")
        return (True, "已通过 Cookie 验证")

    monkeypatch.setattr(jld, "verify_and_import_cookie_text", _fake_verify)
    dlg = JavdbLoginDialog(
        client=_StubClient(),
        creds=creds,
        session=fake_session,
        transport=fake_transport,
    )
    cookie_events: list[str] = []
    api_events: list[tuple] = []
    dlg.cookie_login_succeeded.connect(cookie_events.append)
    dlg.login_succeeded.connect(lambda t, d, u: api_events.append((t, d, u)))
    try:
        dlg.show()
        dlg.set_login_mode("cookie")
        dlg.cookie_input.setPlainText("Cookie: _jdb_session=valid_session_val; over18=1")
        dlg._on_confirm()

        assert _pump(qapp, lambda: bool(cookie_events))
        assert cookie_events == ["cookie_member@example.test"]
        assert api_events == []
        assert len(captured) == 1
        assert captured[0][1] is fake_session
        assert captured[0][2] is fake_transport
        assert dlg.result() == QDialog.DialogCode.Accepted
        assert dlg.cookie_input.toPlainText() == ""
        # Cookie mode is strictly memory-only: never persists or wipes DPAPI store
        assert creds.save_calls == []
        assert creds.forget_calls == 0
    finally:
        _cleanup_dialog(dlg, qapp)


def test_cookie_mode_supports_explicit_cookie_verifier_and_busy_cancel(qapp: QApplication) -> None:
    gate = threading.Event()
    seen: list[str] = []

    def _blocking_verifier(text: str):
        seen.append(text)
        gate.wait(10.0)
        return (True, "custom_verifier_user")

    dlg = JavdbLoginDialog(creds=_FakeCreds(), cookie_verifier=_blocking_verifier)
    cookie_events: list[str] = []
    dlg.cookie_login_succeeded.connect(cookie_events.append)
    try:
        dlg.show()
        dlg.set_login_mode("cookie")
        dlg.cookie_input.setPlainText("_jdb_session=blocking_secret_val")
        dlg._on_confirm()
        assert _pump(qapp, lambda: dlg._busy)
        assert not dlg.cookie_input.isEnabled()
        assert not dlg.mode_cookie_btn.isEnabled()
        assert not dlg.mode_password_btn.isEnabled()
        assert not dlg.login_btn.isEnabled()
        assert dlg.cancel_btn.isEnabled()

        # Cancelling mid-verification clears secrets and drops late results
        dlg.cancel_btn.click()
        assert dlg._worker is None and not dlg._busy
        assert dlg.cookie_input.toPlainText() == ""
        gate.set()
        _pump(qapp, lambda: False, timeout=0.25)
        assert cookie_events == []
        assert dlg.result() == QDialog.DialogCode.Rejected
        assert seen == ["_jdb_session=blocking_secret_val"]
    finally:
        gate.set()
        _cleanup_dialog(dlg, qapp)


def test_cookie_mode_direct_custom_verifier_success_without_client(qapp: QApplication) -> None:
    dlg = JavdbLoginDialog(
        creds=_FakeCreds(),
        cookie_verifier=lambda _text: (True, "已认证网页会话"),
    )
    cookie_events: list[str] = []
    dlg.cookie_login_succeeded.connect(cookie_events.append)
    try:
        dlg.show()
        dlg.set_login_mode("cookie")
        dlg.cookie_input.setPlainText("_jdb_session=demo_cookie_123")
        dlg._on_confirm()
        assert _pump(qapp, lambda: bool(cookie_events))
        assert cookie_events == ["已认证网页会话"]
        assert dlg.result() == QDialog.DialogCode.Accepted
        assert dlg.cookie_input.toPlainText() == ""
    finally:
        _cleanup_dialog(dlg, qapp)


# ------------------------------------------------------------------ 3. UpgradeRequired CTAs


def test_upgrade_required_promotes_web_login_and_cookie_and_token_ctas(qapp: QApplication) -> None:
    client = _StubClient(
        login_error=JavdbApiError(
            "请更新 App",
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

        # Clear non-jargon hint + all 3 CTAs visible side-by-side in upgrade bar
        err = dlg.error_label.text()
        assert err == jld._UPGRADE_REQUIRED_COPY
        assert "内置网页登录" in err
        assert "Cookie" in err
        assert not FORBIDDEN_DISCLOSURE_RE.search(err)
        assert dlg._upgrade_bar.isVisibleTo(dlg)
        assert dlg.upgrade_web_login_btn.isVisibleTo(dlg)
        assert dlg.upgrade_web_login_btn.text() == "内置网页登录"
        assert dlg.switch_cookie_btn.isVisibleTo(dlg)
        assert dlg.switch_cookie_btn.text() == "切换至 Cookie 登录"
        assert dlg.switch_token_btn.isVisibleTo(dlg)
        assert dlg.switch_token_btn.text() == "切换至访问令牌登录"

        # Prominent Built-in Web Login CTA sits right next to Cookie & Token switch buttons
        assert dlg.upgrade_web_login_btn.x() < dlg.switch_cookie_btn.x() < dlg.switch_token_btn.x()

        # Clicking prominent Built-in Web Login CTA emits web_login_requested
        dlg.upgrade_web_login_btn.click()
        assert web_hits == [1]

        # Bottom web_login_btn still emits web_login_requested too
        dlg.web_login_btn.click()
        assert web_hits == [1, 1]

        # Clicking "切换至 Cookie 登录" switches cleanly to Cookie mode and hides error/upgrade bar
        dlg.switch_cookie_btn.click()
        qapp.processEvents()
        assert dlg.login_mode == "cookie"
        assert dlg.cookie_input.isVisibleTo(dlg)
        assert not dlg._upgrade_bar.isVisibleTo(dlg)
        assert not dlg.error_label.isVisibleTo(dlg)
    finally:
        _cleanup_dialog(dlg, qapp)


# ------------------------------------------------------------------ 4. 4-theme WCAG >= 4.5:1 & Tooltips <= 20 chars


def test_four_themes_wcag_contrast_all_three_modes_and_tooltips(qapp: QApplication) -> None:
    orig_pref = studio_theme._pref
    saved = SimpleNamespace(username="demo_member", password="pw-dummy", remember=True, device_uuid="du-1")
    dlg = JavdbLoginDialog(client=_StubClient(), creds=_FakeCreds(saved=saved))
    try:
        dlg.resize(480, 430)
        dlg.show()
        dlg._show_error("请更新 App", JavdbPageState.UNAUTHENTICATED.value, action="UpgradeRequired")
        qapp.processEvents()

        # Disclosure gate & tooltip length <= 20 chars across every widget
        assert not FORBIDDEN_DISCLOSURE_RE.search(dlg.windowTitle())
        for w in dlg.findChildren(QWidget):
            for attr in ("text", "toolTip", "accessibleName", "windowTitle", "placeholderText"):
                fn = getattr(w, attr, None)
                if callable(fn):
                    val = str(fn() or "")
                    assert not FORBIDDEN_DISCLOSURE_RE.search(val), (
                        f"disclosure leak in {w.objectName()}.{attr}: {val!r}"
                    )
            tip = w.toolTip()
            if tip:
                visible_len = len(re.sub(r"\s+", "", tip))
                assert visible_len <= 20, f"tooltip > 20 chars on {w.objectName()}: {tip!r} ({visible_len})"

        # Check all 4 themes in Password + UpgradeRequired state
        for theme_name in STUDIO_THEMES:
            studio_theme.apply(theme_name, app=qapp)
            qapp.processEvents()
            assert studio_theme.token("bg") in dlg.styleSheet()
            for name in (
                "javdbModePasswordBtn",
                "javdbModeTokenBtn",
                "javdbModeCookieBtn",
                "javdbAccountFeedback",
                "javdbUpgradeWebLoginBtn",
                "javdbSwitchToCookieBtn",
                "javdbSwitchToTokenBtn",
                "javdbWebLoginBtn",
                "javdbConfirmAccountLogin",
                "javdbCancelAccountLogin",
                "javdbLoginFootnote",
            ):
                child = dlg.findChild(QWidget, name)
                assert child is not None and child.isVisible(), f"{name} missing/hidden in password mode"
                bg, fg, ratio = _sample_widget_contrast(dlg, child)
                assert ratio >= 4.5, (
                    f"[{theme_name}] password-mode {name} contrast {ratio:.2f} < 4.5 "
                    f"(bg={bg.name()}, fg={fg.name()})"
                )

        # Check all 4 themes in Cookie mode (with text + inline error)
        dlg.set_login_mode("cookie")
        dlg.cookie_input.setPlainText("Cookie: _jdb_session=sample_visual_check")
        dlg._show_error("Cookie 验证失败，请重试", JavdbPageState.UNAUTHENTICATED.value, mode="cookie")
        qapp.processEvents()
        for theme_name in STUDIO_THEMES:
            studio_theme.apply(theme_name, app=qapp)
            qapp.processEvents()
            for name in (
                "javdbModePasswordBtn",
                "javdbModeTokenBtn",
                "javdbModeCookieBtn",
                "javdbCookieLabel",
                "javdbCookieField",
                "javdbCookieHint",
                "javdbAccountFeedback",
                "javdbWebLoginBtn",
                "javdbConfirmAccountLogin",
                "javdbCancelAccountLogin",
                "javdbLoginFootnote",
            ):
                child = dlg.findChild(QWidget, name)
                assert child is not None and child.isVisible(), f"{name} missing/hidden in cookie mode"
                bg, fg, ratio = _sample_widget_contrast(dlg, child)
                assert ratio >= 4.5, (
                    f"[{theme_name}] cookie-mode {name} contrast {ratio:.2f} < 4.5 "
                    f"(bg={bg.name()}, fg={fg.name()})"
                )

        # Check all 4 themes in Token mode
        dlg.set_login_mode("token")
        qapp.processEvents()
        for theme_name in STUDIO_THEMES:
            studio_theme.apply(theme_name, app=qapp)
            qapp.processEvents()
            for name in (
                "javdbModePasswordBtn",
                "javdbModeTokenBtn",
                "javdbModeCookieBtn",
                "javdbTokenHint",
                "javdbLoginFootnote",
            ):
                child = dlg.findChild(QWidget, name)
                assert child is not None and child.isVisible(), f"{name} missing/hidden in token mode"
                bg, fg, ratio = _sample_widget_contrast(dlg, child)
                assert ratio >= 4.5, (
                    f"[{theme_name}] token-mode {name} contrast {ratio:.2f} < 4.5 "
                    f"(bg={bg.name()}, fg={fg.name()})"
                )
    finally:
        _cleanup_dialog(dlg, qapp)
        studio_theme.apply(orig_pref, app=qapp)


# ------------------------------------------------------------------ 5. Real verify_and_import_cookie_text integration


def test_cookie_mode_real_html_client_verifier_rejects_malformed_and_imports_valid(
    qapp: QApplication,
) -> None:
    """Exercise JavdbLoginDialog against the real JavdbSessionStore + verify_and_import_cookie_text."""
    from cozone.core.javdb_models import SITE_BASE_URL
    from cozone.core.javdb_session import JavdbSessionStore

    class _FakeOfflineTransport:
        def __init__(self, html: str, url: str) -> None:
            self.html = html
            self.url = url
            self.calls: list[str] = []

        def get_site_html(self, path_or_url: str, *, session=None, **_kw):
            self.calls.append(path_or_url)
            return self.html, self.url

    session = JavdbSessionStore()
    profile_html = (
        "<html><head><title>个人中心</title></head>"
        "<body><a href='/users/profile'>member_real@example.test</a>"
        "<a href='/logout'>退出</a></body></html>"
    )
    transport = _FakeOfflineTransport(profile_html, f"{SITE_BASE_URL}/users/profile")
    dlg = JavdbLoginDialog(
        client=_StubClient(),
        creds=_FakeCreds(),
        session=session,
        transport=transport,
    )
    cookie_events: list[str] = []
    dlg.cookie_login_succeeded.connect(cookie_events.append)
    try:
        dlg.show()
        dlg.set_login_mode("cookie")

        # 1. Malformed text rejected cleanly by real parser without remote fetch
        dlg.cookie_input.setPlainText("not-a-valid-cookie-at-all")
        dlg._on_confirm()
        assert _pump(qapp, lambda: dlg.error_label.isVisibleTo(dlg) and not dlg._busy)
        assert not session.has_web_authenticated_session()
        assert transport.calls == []
        assert cookie_events == []
        assert dlg.result() != QDialog.DialogCode.Accepted

        # 2. Valid Cookie header imported into real session and verified via offline fake transport
        dlg.cookie_input.setPlainText("Cookie: _jdb_session=real_sess_tok_42; over18=1")
        dlg._on_confirm()
        assert _pump(qapp, lambda: bool(cookie_events))
        assert session.has_web_authenticated_session() is True
        assert session.site_cookies_dict().get("_jdb_session") == "real_sess_tok_42"
        assert "member_real@example.test" in cookie_events[0]
        assert dlg.result() == QDialog.DialogCode.Accepted
        assert dlg.cookie_input.toPlainText() == ""
        assert transport.calls == ["/users/profile"]
    finally:
        _cleanup_dialog(dlg, qapp)

