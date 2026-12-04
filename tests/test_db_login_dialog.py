"""Offline Qt tests for the JavDB software-local login dialog (B4 / A12 §5.3 skeleton).

All six A12 case groups: success / failure / 2FA placeholder / busy state /
remember-password persistence (stubbed) / cancel-releases-worker.

The client is always a stub (no real network, no jdforrepam.com), db_credentials is a
duck-typed stub or a monkeypatched module attribute — the real B2 module never runs.
Passwords in these tests are dummy values only and never asserted into logs.
"""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QApplication, QDialog, QLabel

from cozone.core.javdb_api import JavdbApiError
from cozone.core.javdb_models import JavdbPageState
from cozone.gui.studio import javdb_login_dialog as jld
from cozone.gui.studio.javdb_login_dialog import JavdbLoginDialog


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


_DUMMY_USER = "user1@example.test"
_DUMMY_PW = "pw-dummy-1"  # dummy value only; never a real credential


def _pump(qapp: QApplication, predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return True
        time.sleep(0.02)
    qapp.processEvents()
    return bool(predicate())


class _SignalRecorder:
    def __init__(self, signal) -> None:
        self.calls: list[tuple] = []
        signal.connect(self._append)

    def _append(self, *args) -> None:
        self.calls.append(args)

    @property
    def last(self) -> tuple:
        return self.calls[-1] if self.calls else ()


class _StubClient:
    """Duck-type JavdbApiClient: records calls, never touches the network."""

    def __init__(self, results=None, errors=None) -> None:
        self.login_calls: list[tuple[str, str]] = []
        self.device_uuids: list[str] = []
        self._results = list(results or [])
        self._errors = list(errors or [])
        self._lock = threading.Lock()

    def set_device_uuid(self, device_uuid: str) -> None:
        with self._lock:
            self.device_uuids.append(str(device_uuid))

    def login(self, username: str, password: str):
        with self._lock:
            self.login_calls.append((username, password))
            error = self._errors.pop(0) if self._errors else None
            result = (
                self._results.pop(0) if (self._results and error is None) else ("tok-default", {"id": 7})
            )
        if error is not None:
            raise error
        return result


class _BlockingClient:
    """Blocks inside login() until its gate is set — exercises busy/cancel paths."""

    def __init__(self, error=None) -> None:
        self.gate = threading.Event()
        self.calls = 0
        self.device_uuids: list[str] = []
        self.error = error

    def set_device_uuid(self, device_uuid: str) -> None:
        self.device_uuids.append(str(device_uuid))

    def login(self, username: str, password: str):
        self.calls += 1
        self.gate.wait(15.0)
        if self.error is not None:
            raise self.error
        return ("tok-busy", {"id": 9})


class _A08StyleCreds:
    """A08 duck-type store: load()/save(u, p, *, device_uuid, remember)/forget()."""

    def __init__(self, saved=None, fail_save: bool = False) -> None:
        self.saved = saved
        self.save_calls: list[tuple] = []
        self.forget_calls = 0
        self.fail_save = fail_save

    def load(self):
        return self.saved

    def save(self, username, password, *, device_uuid="", remember=True):
        self.save_calls.append((username, password, device_uuid, remember))
        if self.fail_save:
            raise RuntimeError("dpapi unavailable (stub)")
        return True

    def forget(self) -> bool:
        self.forget_calls += 1
        return True


class _B2StyleCreds:
    """B2's real interface: load_credentials()/save_credentials(u, p, *, device_uuid, remember)/forget()."""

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


class _TaskShapeCreds:
    """Task-spec duck-type store: save_credentials(u, p, device_uuid, remember)/forget()."""

    def __init__(self) -> None:
        self.save_calls: list[tuple] = []
        self.forget_calls = 0

    def load(self):
        return None

    def save_credentials(self, username, password, device_uuid, remember=True):
        self.save_calls.append((username, password, device_uuid, remember))
        return True

    def forget(self) -> bool:
        self.forget_calls += 1
        return True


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


def _make_dialog(qapp, client, creds="stub", device_uuid: str = "") -> JavdbLoginDialog:
    # default "stub" → a fresh empty store: keeps tests deterministic even once B2's
    # real db_credentials module lands and _default_creds() would find it.
    if creds == "stub":
        creds = _A08StyleCreds()
    dlg = JavdbLoginDialog(client=client, creds=creds, device_uuid=device_uuid)
    dlg.show()
    qapp.processEvents()
    return dlg


def _fill_and_login(dlg: JavdbLoginDialog, user: str = _DUMMY_USER, pw: str = _DUMMY_PW) -> None:
    dlg.username_edit.setText(user)
    dlg.password_edit.setText(pw)
    dlg._on_confirm()


# ---------------------------------------------------------------- group 1: success


def test_object_names_and_initial_state(qapp):
    client = _StubClient()
    dlg = _make_dialog(qapp, client)
    try:
        assert dlg.objectName() == "javdbAccountLoginDialog"
        assert dlg.username_edit.objectName() == "javdbAccountField"
        assert dlg.password_edit.objectName() == "javdbPasswordField"
        assert dlg.remember_box.objectName() == "javdbRememberPwd"
        assert dlg.saved_hint.objectName() == "javdbSavedHint"
        assert dlg.busy_label.objectName() == "javdbLoginBusy"
        feedback = dlg.findChild(QLabel, "javdbAccountFeedback")
        assert feedback is not None and not feedback.isVisibleTo(dlg)
        assert dlg.findChild(QLabel, "javdbSavedHint").isVisibleTo(dlg) is False
        assert not dlg.remember_box.isChecked()
        assert dlg._confirm_btn.text() == "登录"
        assert dlg._cancel_btn.text() == "取消"
        assert dlg._worker is None
    finally:
        _cleanup_dialog(dlg, qapp)


def test_success_emits_signal_with_exact_args(qapp):
    client = _StubClient(results=[("tok-123", {"id": 7})])
    dlg = _make_dialog(qapp, client, device_uuid="dev-1")
    rec = _SignalRecorder(dlg.login_succeeded)
    try:
        _fill_and_login(dlg)
        assert _pump(qapp, lambda: bool(rec.calls))
        assert rec.last == ("tok-123", "dev-1", _DUMMY_USER)
        assert client.login_calls == [(_DUMMY_USER, _DUMMY_PW)]
        assert client.device_uuids == ["dev-1"]
        assert dlg._worker is None  # worker released after done
    finally:
        _cleanup_dialog(dlg, qapp)


def test_success_generates_device_uuid_when_missing(qapp):
    client = _StubClient(results=[("tok-uuid", {})])
    dlg = _make_dialog(qapp, client)  # no device_uuid given
    rec = _SignalRecorder(dlg.login_succeeded)
    try:
        _fill_and_login(dlg)
        assert _pump(qapp, lambda: bool(rec.calls))
        token, device_uuid, username = rec.last
        assert token == "tok-uuid" and username == _DUMMY_USER
        assert isinstance(device_uuid, str) and len(device_uuid) == 32  # uuid4().hex
        assert device_uuid in client.device_uuids
    finally:
        _cleanup_dialog(dlg, qapp)


def test_success_accepts_dialog_and_clears_password(qapp):
    client = _StubClient(results=[("tok-ok", {})])
    dlg = _make_dialog(qapp, client)
    rec = _SignalRecorder(dlg.login_succeeded)
    try:
        _fill_and_login(dlg)
        assert _pump(qapp, lambda: bool(rec.calls))
        assert dlg.result() == QDialog.DialogCode.Accepted
        assert dlg.password_edit.text() == ""  # secret wiped immediately after use
        assert dlg.username_edit.text() == ""
    finally:
        _cleanup_dialog(dlg, qapp)


def test_prefill_from_tuple_load(qapp):
    creds = _A08StyleCreds(saved=("saved-user", "saved-pw-dummy", True, "du-9"))
    dlg = _make_dialog(qapp, _StubClient(), creds=creds)
    try:
        assert dlg.username_edit.text() == "saved-user"
        assert dlg.password_edit.text() == "saved-pw-dummy"
        assert dlg.remember_box.isChecked()
        hint = dlg.findChild(QLabel, "javdbSavedHint")
        assert hint.isVisibleTo(dlg) and "saved-user" in hint.text()
    finally:
        _cleanup_dialog(dlg, qapp)


def test_prefill_from_attributes_object(qapp):
    saved = SimpleNamespace(username="attr-user", password="attr-pw-dummy", remember=True, device_uuid="du-attr")
    creds = _A08StyleCreds(saved=saved)
    dlg = _make_dialog(qapp, _StubClient(), creds=creds, device_uuid="")
    try:
        assert dlg.username_edit.text() == "attr-user"
        assert dlg.remember_box.isChecked()
        assert dlg._device_uuid == "du-attr"  # remembered device id reused
    finally:
        _cleanup_dialog(dlg, qapp)


# ---------------------------------------------------------------- group 2: failure


def test_bad_credentials_shows_error_and_stays_open(qapp):
    client = _StubClient(errors=[JavdbApiError("账号或密码不正确", state=JavdbPageState.UNAUTHENTICATED)])
    dlg = _make_dialog(qapp, client)
    try:
        _fill_and_login(dlg)
        feedback = dlg.findChild(QLabel, "javdbAccountFeedback")
        assert _pump(qapp, lambda: feedback.isVisibleTo(dlg))
        assert "账号或密码不正确" in feedback.text()
        assert dlg._worker is None and not dlg._busy
        assert dlg._confirm_btn.isEnabled() and dlg._confirm_btn.text() == "登录"
        assert dlg.password_edit.text() == _DUMMY_PW  # kept for retry
    finally:
        _cleanup_dialog(dlg, qapp)


def test_unauthenticated_without_message_uses_fallback_copy(qapp):
    client = _StubClient(errors=[JavdbApiError("", state=JavdbPageState.UNAUTHENTICATED)])
    dlg = _make_dialog(qapp, client)
    try:
        _fill_and_login(dlg)
        feedback = dlg.findChild(QLabel, "javdbAccountFeedback")
        assert _pump(qapp, lambda: feedback.isVisibleTo(dlg))
        assert feedback.text() == jld._UNAUTH_COPY
    finally:
        _cleanup_dialog(dlg, qapp)


def test_network_error_shows_network_copy(qapp):
    client = _StubClient(errors=[ConnectionError("DNS lookup failed (stub)")])
    dlg = _make_dialog(qapp, client)
    try:
        _fill_and_login(dlg)
        feedback = dlg.findChild(QLabel, "javdbAccountFeedback")
        assert _pump(qapp, lambda: feedback.isVisibleTo(dlg))
        assert "连接官方接口失败" in feedback.text()
        assert jld._UNAUTH_COPY not in feedback.text()
        assert dlg._confirm_btn.isEnabled()
    finally:
        _cleanup_dialog(dlg, qapp)


def test_error_never_echoes_password(qapp):
    leak = f"login failed for {_DUMMY_PW}"
    client = _StubClient(errors=[JavdbApiError(leak, state=JavdbPageState.UNAUTHENTICATED)])
    dlg = _make_dialog(qapp, client)
    try:
        _fill_and_login(dlg)
        feedback = dlg.findChild(QLabel, "javdbAccountFeedback")
        assert _pump(qapp, lambda: feedback.isVisibleTo(dlg))
        assert _DUMMY_PW not in feedback.text()
    finally:
        _cleanup_dialog(dlg, qapp)


def test_typing_after_error_clears_feedback(qapp):
    client = _StubClient(errors=[JavdbApiError("账号或密码不正确", state=JavdbPageState.UNAUTHENTICATED)])
    dlg = _make_dialog(qapp, client)
    try:
        _fill_and_login(dlg)
        feedback = dlg.findChild(QLabel, "javdbAccountFeedback")
        assert _pump(qapp, lambda: feedback.isVisibleTo(dlg))
        dlg.username_edit.setText("another-user")
        assert not feedback.isVisibleTo(dlg) and feedback.text() == ""
    finally:
        _cleanup_dialog(dlg, qapp)


def test_failure_then_retry_succeeds(qapp):
    client = _StubClient(
        results=[("tok-retry", {})],
        errors=[JavdbApiError("账号或密码不正确", state=JavdbPageState.UNAUTHENTICATED)],
    )
    dlg = _make_dialog(qapp, client)
    rec = _SignalRecorder(dlg.login_succeeded)
    try:
        _fill_and_login(dlg)
        feedback = dlg.findChild(QLabel, "javdbAccountFeedback")
        assert _pump(qapp, lambda: feedback.isVisibleTo(dlg))
        dlg._on_confirm()  # retry with the same (still filled) fields
        assert _pump(qapp, lambda: bool(rec.calls))
        assert rec.last[0] == "tok-retry" and rec.last[2] == _DUMMY_USER
        assert len(client.login_calls) == 2
    finally:
        _cleanup_dialog(dlg, qapp)


# ---------------------------------------------------------------- group 3: 2FA placeholder


def test_2fa_error_shows_placeholder_and_stays_open(qapp):
    client = _StubClient(errors=[JavdbApiError("请输入两步验证码", state=JavdbPageState.UNAUTHENTICATED)])
    dlg = _make_dialog(qapp, client)
    try:
        _fill_and_login(dlg)
        feedback = dlg.findChild(QLabel, "javdbAccountFeedback")
        assert _pump(qapp, lambda: feedback.isVisibleTo(dlg))
        assert feedback.text() == jld._2FA_PLACEHOLDER
        assert "两步验证" in feedback.text() and "暂不支持" in feedback.text()
        assert dlg._confirm_btn.isEnabled() and dlg._worker is None
    finally:
        _cleanup_dialog(dlg, qapp)


def test_2fa_hint_detected_from_english_message(qapp):
    client = _StubClient(errors=[JavdbApiError("2FA verification required", state=JavdbPageState.UNAUTHENTICATED)])
    dlg = _make_dialog(qapp, client)
    try:
        _fill_and_login(dlg)
        feedback = dlg.findChild(QLabel, "javdbAccountFeedback")
        assert _pump(qapp, lambda: feedback.isVisibleTo(dlg))
        assert feedback.text() == jld._2FA_PLACEHOLDER
    finally:
        _cleanup_dialog(dlg, qapp)


# ---------------------------------------------------------------- group 4: busy state


def test_busy_state_disables_controls(qapp):
    client = _BlockingClient()
    dlg = _make_dialog(qapp, client)
    try:
        _fill_and_login(dlg)
        busy = dlg.findChild(QLabel, "javdbLoginBusy")
        assert _pump(qapp, lambda: dlg._busy and busy.isVisibleTo(dlg))
        assert not dlg._confirm_btn.isEnabled()
        assert dlg._confirm_btn.text() == "登录中…"
        assert not dlg.username_edit.isEnabled()
        assert not dlg.password_edit.isEnabled()
        assert not dlg.remember_box.isEnabled()
        assert dlg._cancel_btn.isEnabled()  # cancel stays available mid-login
        assert busy.text() == "登录中…"
        client.gate.set()
        assert _pump(qapp, lambda: not dlg._busy and dlg._confirm_btn.isEnabled())
        assert dlg._confirm_btn.text() == "登录"
        assert not busy.isVisibleTo(dlg)
    finally:
        client.gate.set()
        _cleanup_dialog(dlg, qapp)


def test_double_submit_starts_single_worker(qapp):
    client = _BlockingClient()
    dlg = _make_dialog(qapp, client)
    try:
        _fill_and_login(dlg)
        assert _pump(qapp, lambda: dlg._busy)
        dlg._on_confirm()
        dlg._on_confirm()
        client.gate.set()
        assert _pump(qapp, lambda: not dlg._busy)
        assert client.calls == 1  # busy guard swallowed the re-entry
        assert dlg._worker is None
    finally:
        client.gate.set()
        _cleanup_dialog(dlg, qapp)


def test_empty_input_is_local_only_without_worker(qapp):
    client = _StubClient()
    dlg = _make_dialog(qapp, client)
    try:
        dlg._on_confirm()
        feedback = dlg.findChild(QLabel, "javdbAccountFeedback")
        assert feedback.isVisibleTo(dlg) and feedback.text() == "请输入账号和密码"
        assert dlg._worker is None and not dlg._busy
        assert client.login_calls == []
    finally:
        _cleanup_dialog(dlg, qapp)


def test_busy_spinner_static_under_offscreen(qapp):
    dlg = _make_dialog(qapp, _StubClient())
    try:
        dlg._set_busy(True)
        assert dlg._spinner is None  # offscreen platform: no animation, static icon only
        assert not dlg.busy_icon.pixmap().isNull()
        dlg._set_busy(False)
        assert dlg.busy_icon.pixmap().isNull()
    finally:
        _cleanup_dialog(dlg, qapp)


# ------------------------------------------------- group 5: remember-password wiring


def test_remember_checked_calls_save_stub(qapp):
    creds = _A08StyleCreds()
    client = _StubClient(results=[("tok-save", {})])
    dlg = _make_dialog(qapp, client, creds=creds)
    rec = _SignalRecorder(dlg.login_succeeded)
    try:
        dlg.remember_box.setChecked(True)
        _fill_and_login(dlg)
        assert _pump(qapp, lambda: bool(rec.calls))
        assert len(creds.save_calls) == 1
        username, password, device_uuid, remember = creds.save_calls[0]
        assert (username, password) == (_DUMMY_USER, _DUMMY_PW)
        assert remember is True
        assert device_uuid == rec.last[1]  # same device_uuid the signal carried
        assert creds.forget_calls == 0
    finally:
        _cleanup_dialog(dlg, qapp)


def test_remember_unchecked_calls_forget(qapp):
    creds = _A08StyleCreds()
    client = _StubClient(results=[("tok-fo", {})])
    dlg = _make_dialog(qapp, client, creds=creds)
    try:
        dlg.remember_box.setChecked(False)
        _fill_and_login(dlg)
        assert _pump(qapp, lambda: dlg.result() == QDialog.DialogCode.Accepted)
        assert creds.forget_calls == 1
        assert creds.save_calls == []
    finally:
        _cleanup_dialog(dlg, qapp)


def test_save_credentials_duck_type_spelling_supported(qapp):
    creds = _TaskShapeCreds()
    client = _StubClient(results=[("tok-task", {})])
    dlg = _make_dialog(qapp, client, creds=creds)
    rec = _SignalRecorder(dlg.login_succeeded)
    try:
        dlg.remember_box.setChecked(True)
        _fill_and_login(dlg)
        assert _pump(qapp, lambda: bool(rec.calls))
        assert creds.save_calls == [(_DUMMY_USER, _DUMMY_PW, rec.last[1], True)]
    finally:
        _cleanup_dialog(dlg, qapp)


def test_b2_style_creds_prefill_and_save(qapp):
    # B2's real interface: load_credentials() prefill + keyword-only save_credentials()
    saved = SimpleNamespace(username="b2-user", password="b2-pw-dummy", remember=True, device_uuid="du-b2")
    creds = _B2StyleCreds(saved=saved)
    client = _StubClient(results=[("tok-b2", {})])
    dlg = _make_dialog(qapp, client, creds=creds)
    rec = _SignalRecorder(dlg.login_succeeded)
    try:
        assert dlg.username_edit.text() == "b2-user"  # prefilled via load_credentials()
        assert dlg.password_edit.text() == "b2-pw-dummy"
        assert dlg.remember_box.isChecked()
        assert dlg._device_uuid == "du-b2"
        dlg._on_confirm()
        assert _pump(qapp, lambda: bool(rec.calls))
        assert creds.save_calls == [("b2-user", "b2-pw-dummy", "du-b2", True)]
        assert creds.forget_calls == 0
    finally:
        _cleanup_dialog(dlg, qapp)


def test_b2_style_unchecked_calls_forget(qapp):
    creds = _B2StyleCreds()
    client = _StubClient(results=[("tok-b2f", {})])
    dlg = _make_dialog(qapp, client, creds=creds)
    try:
        dlg.remember_box.setChecked(False)
        _fill_and_login(dlg)
        assert _pump(qapp, lambda: dlg.result() == QDialog.DialogCode.Accepted)
        assert creds.forget_calls == 1 and creds.save_calls == []
    finally:
        _cleanup_dialog(dlg, qapp)


def test_save_failure_never_breaks_login(qapp):
    creds = _A08StyleCreds(fail_save=True)
    client = _StubClient(results=[("tok-ok", {})])
    dlg = _make_dialog(qapp, client, creds=creds)
    rec = _SignalRecorder(dlg.login_succeeded)
    try:
        dlg.remember_box.setChecked(True)
        _fill_and_login(dlg)
        assert _pump(qapp, lambda: bool(rec.calls))  # login still succeeds (RAM-only)
        assert dlg.result() == QDialog.DialogCode.Accepted
    finally:
        _cleanup_dialog(dlg, qapp)


def test_missing_credentials_module_is_ram_only(qapp, monkeypatch):
    monkeypatch.setattr(jld, "_db_credentials", None)
    client = _StubClient(results=[("tok-ram", {})])
    dlg = _make_dialog(qapp, client, creds=None)
    rec = _SignalRecorder(dlg.login_succeeded)
    try:
        assert dlg._creds is None
        assert dlg.findChild(QLabel, "javdbSavedHint").isVisibleTo(dlg) is False
        dlg.remember_box.setChecked(True)
        _fill_and_login(dlg)
        assert _pump(qapp, lambda: bool(rec.calls))
        assert dlg.result() == QDialog.DialogCode.Accepted  # soft dependency: no crash
    finally:
        _cleanup_dialog(dlg, qapp)


def test_default_creds_instantiated_from_monkeypatched_module(qapp, monkeypatch):
    store = _A08StyleCreds(saved=("mod-user", "mod-pw-dummy", True, ""))
    stub_module = SimpleNamespace(JavdbCredentialStore=lambda: store)
    monkeypatch.setattr(jld, "_db_credentials", stub_module)
    client = _StubClient(results=[("tok-mod", {})])
    dlg = _make_dialog(qapp, client, creds=None)  # falls back to the module default
    rec = _SignalRecorder(dlg.login_succeeded)
    try:
        assert dlg._creds is store
        assert dlg.username_edit.text() == "mod-user"
        assert dlg.remember_box.isChecked()
        dlg._on_confirm()  # prefilled credentials
        assert _pump(qapp, lambda: bool(rec.calls))
        assert store.save_calls and store.save_calls[0][0] == "mod-user"
    finally:
        _cleanup_dialog(dlg, qapp)


# ------------------------------------------------- group 6: cancel / worker release


def test_cancel_during_busy_releases_worker_and_drops_result(qapp):
    client = _BlockingClient()
    dlg = _make_dialog(qapp, client)
    rec = _SignalRecorder(dlg.login_succeeded)
    try:
        _fill_and_login(dlg)
        assert _pump(qapp, lambda: dlg._busy)
        dlg._cancel_btn.click()
        assert dlg._worker is None and not dlg._busy
        assert dlg.password_edit.text() == ""  # secrets wiped on cancel
        assert not rec.calls
        client.gate.set()
        _pump(qapp, lambda: False, timeout=0.3)  # any late queued done is dropped (closing guard)
        assert not rec.calls
        assert dlg.result() == QDialog.DialogCode.Rejected
    finally:
        client.gate.set()
        _cleanup_dialog(dlg, qapp)


def test_reject_clears_secrets(qapp):
    dlg = _make_dialog(qapp, _StubClient())
    try:
        dlg.username_edit.setText("secret-user")
        dlg.password_edit.setText("secret-pw-dummy")
        dlg.reject()
        assert dlg.username_edit.text() == "" and dlg.password_edit.text() == ""
        assert dlg._worker is None
    finally:
        _cleanup_dialog(dlg, qapp)


def test_escape_reject_path_clears_secrets(qapp):
    dlg = _make_dialog(qapp, _StubClient())
    try:
        dlg.username_edit.setText("esc-user")
        dlg.password_edit.setText("esc-pw-dummy")
        dlg.done(QDialog.DialogCode.Rejected)  # the reject()/Esc funnel
        assert dlg.password_edit.text() == ""
        assert dlg._worker is None
    finally:
        _cleanup_dialog(dlg, qapp)


def test_close_event_releases_worker_and_clears(qapp):
    client = _BlockingClient()
    dlg = _make_dialog(qapp, client)
    try:
        _fill_and_login(dlg)
        assert _pump(qapp, lambda: dlg._busy)
        dlg.close()
        assert dlg._worker is None
        assert dlg.password_edit.text() == "" and dlg.username_edit.text() == ""
    finally:
        client.gate.set()
        _cleanup_dialog(dlg, qapp)


def test_shutdown_is_idempotent(qapp):
    dlg = _make_dialog(qapp, _StubClient())
    try:
        dlg.shutdown()
        dlg.shutdown()
        dlg.reject()  # reject after shutdown: still safe, no double release
        assert dlg._worker is None
    finally:
        _cleanup_dialog(dlg, qapp)


def test_signal_signature_is_token_device_username(qapp):
    # Wave C wiring contract: login_succeeded(str token, str device_uuid, str username)
    dlg = _make_dialog(qapp, _StubClient())
    try:
        probe = _SignalRecorder(dlg.login_succeeded)
        dlg.login_succeeded.emit("t", "d", "u")
        assert probe.calls == [("t", "d", "u")]
    finally:
        _cleanup_dialog(dlg, qapp)
