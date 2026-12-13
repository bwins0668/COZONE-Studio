"""Isolated Qt tests for the mirror-aware official-site sign-in bridge. No external navigation."""

from __future__ import annotations

import ast
import json
import logging
from pathlib import Path
import re

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QEventLoop, QTimer, QUrl
from PySide6.QtNetwork import QNetworkCookie
from PySide6.QtWidgets import QApplication, QWidget

from cozone.core.javdb_models import (
    STATE_MESSAGES,
    JavdbPageState,
    clear_official_mirror_hosts,
    register_official_mirror_hosts,
)
from cozone.core.javdb_session import JavdbSessionStore
from cozone.gui.studio import javdb_web_bridge as bridge_mod
from cozone.gui.studio.javdb_web_bridge import JavdbWebBridge, _PROBE_JS, _is_site_url

REPO_ROOT = Path(__file__).resolve().parents[1]
FORBIDDEN_DISCLOSURE_RE = re.compile(r"javdb|五击|五次|连点|隐藏入口|隐藏工作区", re.IGNORECASE)


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def _isolate_mirror_registry():
    clear_official_mirror_hosts()
    try:
        yield
    finally:
        clear_official_mirror_hosts()


def _cleanup_bridge(widget: JavdbWebBridge, qapp: QApplication) -> None:
    widget.shutdown()
    widget.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    qapp.processEvents()


@pytest.fixture
def bridge(qapp, monkeypatch):
    engine = pytest.importorskip("PySide6.QtWebEngineWidgets")
    loaded: list[QUrl] = []
    monkeypatch.setattr(engine.QWebEngineView, "load", lambda _view, url: loaded.append(QUrl(url)))
    widget = JavdbWebBridge(JavdbSessionStore())
    widget._test_loaded = loaded
    try:
        assert widget.is_available
        assert widget._profile.isOffTheRecord()
        monkeypatch.setattr(widget, "current_url", lambda: loaded[-1] if loaded else QUrl())
        widget.open_login()
        assert loaded == [QUrl("https://javdb.com/login")]
        assert widget.login_active
        assert not widget.sync_btn.isEnabled()
        assert not widget.cancel_login_btn.isHidden()
        assert widget.sync_btn.toolTip() == "完成网页登录后检查并返回目录"
        assert len(widget.sync_btn.toolTip()) <= 20
        yield widget
    finally:
        _cleanup_bridge(widget, qapp)


def test_login_probe_only_recognizes_official_controls(bridge):
    # Run the production JS on detached, inert documents across canonical & mirror origins.
    cases = [
        ('<a href="/login?next=/logout">login</a>', False, ""),
        ('<a href="https://other.invalid/logout">logout</a>', False, ""),
        ('<form action="/user_sessions"></form><a href="/users/profile">profile</a>', False, ""),
        ('<form action="/user_sessions"><input name="_method" value="delete"></form>', True, ""),
        ('<a href="/user_sessions" data-method="delete">logout</a>', True, ""),
        ('<a href="/users/sign_out">logout</a>', True, ""),
        ('<a href="/users/profile">profile</a>', True, "profile"),
    ]
    for origin in ("https://javdb.com/", "https://javdb581.com/"):
        docs = json.dumps([f'<base href="{origin}">' + html for html, _, _ in cases])
        js = (
            f"JSON.stringify({docs}.map(html => ((document, location) => {_PROBE_JS}(true))"
            f"(new DOMParser().parseFromString(html, 'text/html'), new URL('{origin}'))))"
        )
        loop = QEventLoop()
        results = []

        def receive(value):
            results.append(value)
            loop.quit()

        QTimer.singleShot(6000, loop, loop.quit)
        bridge._page.runJavaScript(js, bridge._app_world_id, receive)
        loop.exec()
        assert results and isinstance(results[0], str) and results[0]
        parsed = json.loads(results[0])
        assert [row["authenticated"] for row in parsed] == [state for _, state, _ in cases]
        assert [row["account_hint"] for row in parsed] == [hint for _, _, hint in cases]
        for row in parsed:
            for key in ("region_blocked", "human_challenge", "age_gate", "authenticated", "login_form"):
                assert isinstance(row[key], bool)
            assert isinstance(row["account_hint"], str)


@pytest.fixture
def events(bridge, monkeypatch):
    callbacks, auth, states, returned, succeeded = [], [], [], [], []

    def probe(code, world, callback):
        assert code.startswith("JSON.stringify(") and code.endswith("(true))")
        callbacks.append(callback)

    monkeypatch.setattr(bridge._page, "runJavaScript", probe)
    bridge.auth_changed.connect(lambda ok, hint: auth.append((ok, hint)))
    bridge.page_state_changed.connect(lambda state, text: states.append((state, text)))
    bridge.sync_requested.connect(lambda: returned.append("sync"))
    bridge.login_succeeded.connect(lambda label: (returned.append("login_succeeded"), succeeded.append(label)))
    bridge.login_cancelled.connect(lambda: returned.append("cancel"))
    bridge._on_load_started()
    return callbacks, auth, states, returned, succeeded


def test_visitor_cookie_and_login_page_do_not_end_sign_in(bridge, events):
    callbacks, auth, states, returned, succeeded = events
    visitor = QNetworkCookie(b"_jdb_session", b"guest")
    visitor.setDomain("javdb.com")
    visitor.setSecure(True)
    visitor.setPath("/")
    bridge._on_cookie_added(visitor)
    assert not auth
    assert not bridge._session_store.has_web_authenticated_session()
    bridge._on_load_finished(True)
    callbacks.pop()({"login_form": True})
    assert auth == [(False, "")]
    assert bridge.login_active and not returned
    for flag in ("login_form", "age_gate", "human_challenge", "region_blocked"):
        bridge.sync_btn.click()
        assert not bridge.sync_btn.isEnabled()
        callbacks.pop()({flag: True, "authenticated": True})
        assert bridge.sync_btn.isEnabled()
        assert states[-1][0] != "ok"
        assert auth == [(False, "")] and not returned
    bridge.sync_btn.click()
    callbacks.pop()({"authenticated": True})
    assert returned == ["login_succeeded"] and succeeded == [""]
    assert auth[-1] == (True, "")
    assert not bridge.login_active
    assert bridge._session_store.has_web_authenticated_session()
    assert bridge._session_store.is_authenticated
    assert not bridge._session_store.has_api_token()


def test_confirmed_session_keeps_page_open_until_fresh_check(bridge, events):
    callbacks, auth, states, returned, succeeded = events
    bridge._on_load_finished(True)
    callbacks.pop()({"authenticated": True})
    assert auth == [(True, "")] and not returned
    assert not bridge._session_store.has_web_authenticated_session()
    bridge.sync_btn.click()
    callbacks.pop()({"authenticated": False})
    assert not returned and "未能确认" in states[-1][1]
    assert not bridge._session_store.has_web_authenticated_session()
    bridge.sync_btn.click()
    callbacks.pop()(json.dumps({"authenticated": True, "account_hint": "demo_member"}))
    assert returned == ["login_succeeded"] and succeeded == ["demo_member"]
    assert bridge._session_store.has_web_authenticated_session()
    assert bridge._session_store.web_user_label() == "demo_member"
    assert bridge._session_store.preferred_site_base_url() == "https://javdb.com"
    assert not bridge.login_active and bridge.cancel_login_btn.isHidden()
    assert not bridge.handoff_btn.isHidden()
    # end_login() must stay safely idempotent after completion
    bridge.end_login()
    assert not bridge.login_active and not bridge._check_timer.isActive()


def test_retry_cancel_and_navigation_discard_stale_callbacks(bridge, events):
    callbacks, auth, states, returned, _succeeded = events
    bridge._on_load_finished(False)
    assert not callbacks and not bridge.sync_btn.isEnabled()
    assert "刷新" in states[-1][1]
    bridge._on_load_finished(True)
    bridge.sync_btn.click()
    assert bridge._check_timer.isActive()
    bridge._check_timer.stop()
    bridge._on_check_timeout()
    assert "超时" in states[-1][1] and bridge.sync_btn.isEnabled()
    for stale in callbacks:
        stale({"authenticated": True})
    assert not auth and not returned
    bridge.sync_btn.click()
    callbacks.pop()(None)
    assert "刷新" in states[-1][1]
    bridge.sync_btn.click()
    bridge._on_load_started()
    callbacks.pop()({"authenticated": True})
    assert not auth and not returned
    bridge._on_load_finished(True)
    bridge.sync_btn.click()
    assert bridge._check_timer.isActive()
    bridge.cancel_login_btn.click()
    assert not bridge._check_timer.isActive()
    assert not bridge.login_active
    callbacks.pop()({"authenticated": True})
    assert not auth and returned == ["cancel"]
    assert not bridge._session_store.has_web_authenticated_session()
    previous = len(callbacks)
    bridge._on_load_finished(True)
    assert len(callbacks) == previous


def test_official_mirror_urls_accepted_and_lookalikes_rejected(qapp, monkeypatch):
    engine = pytest.importorskip("PySide6.QtWebEngineWidgets")
    loaded: list[str] = []
    monkeypatch.setattr(engine.QWebEngineView, "load", lambda _view, url: loaded.append(url.toString()))

    allowed = (
        "https://javdb.com/",
        "https://www.javdb.com/login",
        "https://javdb581.com/login",
        "https://www.javdb581.com/v/AbC12",
        "https://javdb582.com/users/profile",
        "https://JAVDB9999.COM/censored",
    )
    rejected = (
        "https://javdb.evil.com/login",
        "https://javdb581.evil.com/login",
        "https://eviljavdb.com/login",
        "https://javdb.com.evil.com/",
        "https://javdb12345.com/login",
        "http://javdb581.com/login",
        "https://user:pass@javdb581.com/login",
        "https://javdb581.com:8443/login",
        "javascript:alert(1)",
    )
    for url in allowed:
        assert _is_site_url(QUrl(url)), f"expected official mirror accepted: {url}"
    for url in rejected:
        assert not _is_site_url(QUrl(url)), f"expected non-official/unsafe URL rejected: {url}"

    widget = JavdbWebBridge(JavdbSessionStore())
    try:
        page = widget._page
        nav_type = page.NavigationType.NavigationTypeLinkClicked
        assert page.acceptNavigationRequest(QUrl("https://javdb581.com/login"), nav_type, True) is True
        assert page.acceptNavigationRequest(QUrl("https://javdb582.com/v/AbC12"), nav_type, True) is True
        assert page.acceptNavigationRequest(QUrl("https://javdb.evil.com/login"), nav_type, True) is False

        assert widget.open_url("https://javdb581.com/login") is True
        assert widget.open_url("https://javdb582.com/v/AbC12") is True
        assert widget.open_url("https://javdb.evil.com/login") is False
        assert loaded == ["https://javdb581.com/login", "https://javdb582.com/v/AbC12"]

        # Address bar accepts bare official mirrors & rejects lookalikes
        widget.url_input.setText("javdb581.com/v/XYZ99")
        widget.url_input.returnPressed.emit()
        assert loaded[-1] == "https://javdb581.com/v/XYZ99"

        count_before = len(loaded)
        widget.url_input.setText("javdb.evil.com/login")
        widget.url_input.returnPressed.emit()
        assert len(loaded) == count_before
    finally:
        _cleanup_bridge(widget, qapp)


def test_open_login_prefers_session_preferred_or_registered_mirror(qapp, monkeypatch):
    engine = pytest.importorskip("PySide6.QtWebEngineWidgets")
    loaded: list[str] = []
    monkeypatch.setattr(engine.QWebEngineView, "load", lambda _view, url: loaded.append(url.toString()))

    register_official_mirror_hosts(["javdb581.com", "javdb582.com"])
    session = JavdbSessionStore()
    widget = JavdbWebBridge(session)
    try:
        widget.open_login()
        assert loaded[-1] == "https://javdb581.com/login"

        session.set_preferred_site_base_url("https://javdb582.com")
        widget.open_login()
        assert loaded[-1] == "https://javdb582.com/login"
    finally:
        _cleanup_bridge(widget, qapp)


def test_region_blocked_auto_cycles_mirrors_and_terminates(qapp, monkeypatch):
    engine = pytest.importorskip("PySide6.QtWebEngineWidgets")
    loaded: list[QUrl] = []
    callbacks: list = []
    states: list[tuple[str, str]] = []
    succeeded: list[str] = []

    monkeypatch.setattr(engine.QWebEngineView, "load", lambda _view, url: loaded.append(QUrl(url)))
    register_official_mirror_hosts(["javdb581.com", "javdb582.com"])
    session = JavdbSessionStore()
    session.set_preferred_site_base_url("https://javdb.com")

    widget = JavdbWebBridge(session)
    try:
        monkeypatch.setattr(widget, "current_url", lambda: loaded[-1] if loaded else QUrl())
        monkeypatch.setattr(widget._page, "runJavaScript", lambda _code, _world, cb: callbacks.append(cb))
        widget.page_state_changed.connect(lambda code, text: states.append((code, text)))
        widget.login_succeeded.connect(succeeded.append)

        # 1. Start login on javdb.com -> region_blocked -> auto-switch to javdb581.com
        widget.open_login()
        assert [u.toString() for u in loaded] == ["https://javdb.com/login"]
        widget._on_load_started()
        widget._on_load_finished(True)
        callbacks.pop()({"region_blocked": True})

        assert [u.toString() for u in loaded] == [
            "https://javdb.com/login",
            "https://javdb581.com/login",
        ]
        assert states[-1] == ("loading", "当前线路受限，已自动切换官方备用站…")
        assert not widget.sync_btn.isEnabled()

        # _on_load_started keeps the calm switching status visible
        widget._on_load_started()
        assert states[-1] == ("loading", "当前线路受限，已自动切换官方备用站…")

        # 2. javdb581.com also region_blocked -> auto-switch to javdb582.com
        widget._on_load_finished(True)
        callbacks.pop()({"region_blocked": True})
        assert [u.toString() for u in loaded] == [
            "https://javdb.com/login",
            "https://javdb581.com/login",
            "https://javdb582.com/login",
        ]
        assert states[-1] == ("loading", "当前线路受限，已自动切换官方备用站…")

        # 3. javdb582.com also region_blocked -> all mirrors exhausted, terminates with no infinite loop
        widget._on_load_started()
        widget._on_load_finished(True)
        callbacks.pop()({"region_blocked": True})
        assert len(loaded) == 3
        assert states[-1] == (
            JavdbPageState.REGION_BLOCKED.value,
            STATE_MESSAGES[JavdbPageState.REGION_BLOCKED],
        )

        # 4. New login session: javdb.com blocked -> switches to javdb581.com -> login succeeds!
        loaded.clear()
        callbacks.clear()
        session.set_preferred_site_base_url("https://javdb.com")
        widget.open_login()
        widget._on_load_started()
        widget._on_load_finished(True)
        callbacks.pop()({"region_blocked": True})
        assert loaded[-1].toString() == "https://javdb581.com/login"

        # Login form loads cleanly on mirror javdb581.com
        widget._on_load_started()
        widget._on_load_finished(True)
        callbacks.pop()({"login_form": True, "authenticated": False})
        assert session.preferred_site_base_url() == "https://javdb581.com"
        assert not succeeded

        # User completes login in visible WebEngine pane and site redirects to mirror home
        loaded.append(QUrl("https://javdb581.com/"))
        widget._on_load_started()
        widget._on_load_finished(True)
        callbacks.pop()({"authenticated": True, "login_form": False, "account_hint": "mirror_alice"})

        assert succeeded == ["mirror_alice"]
        assert session.has_web_authenticated_session() is True
        assert session.web_user_label() == "mirror_alice"
        assert session.preferred_site_base_url() == "https://javdb581.com"
        assert not widget.login_active
        assert not widget._check_timer.isActive()
    finally:
        _cleanup_bridge(widget, qapp)


def test_cookie_sync_across_official_mirrors_and_log_redaction(qapp, caplog, monkeypatch):
    engine = pytest.importorskip("PySide6.QtWebEngineWidgets")
    monkeypatch.setattr(engine.QWebEngineView, "load", lambda *_args, **_kwargs: None)

    register_official_mirror_hosts(["javdb581.com", "javdb582.com"])
    session = JavdbSessionStore()
    widget = JavdbWebBridge(session)
    secret_sess = "RAW_COOKIE_SESS_998877"
    secret_rem = "RAW_COOKIE_REM_665544"
    secret_tok = "RAW_HINT_TOK_332211"
    try:
        with caplog.at_level(logging.DEBUG):
            # Official mirror cookies are accepted and shared across all official mirrors
            c1 = QNetworkCookie(b"_jdb_session", secret_sess.encode("utf-8"))
            c1.setDomain(".javdb581.com")
            c1.setPath("/")
            c1.setSecure(True)
            c1.setHttpOnly(True)
            widget._on_cookie_added(c1)

            c2 = QNetworkCookie(b"remember_me_token", secret_rem.encode("utf-8"))
            c2.setDomain("javdb582.com")
            c2.setPath("/")
            c2.setSecure(True)
            widget._on_cookie_added(c2)

            # Non-official lookalike cookie is strictly rejected
            evil = QNetworkCookie(b"_jdb_session", b"EVIL_COOKIE_VALUE")
            evil.setDomain("javdb.evil.com")
            evil.setPath("/")
            evil.setSecure(True)
            widget._on_cookie_added(evil)

            hdr_581 = session.cookie_header_for("https://javdb581.com/")
            hdr_582 = session.cookie_header_for("https://javdb582.com/")
            hdr_root = session.cookie_header_for("https://javdb.com/")
            assert f"_jdb_session={secret_sess}" in hdr_581
            assert f"remember_me_token={secret_rem}" in hdr_581
            assert f"_jdb_session={secret_sess}" in hdr_582
            assert f"_jdb_session={secret_sess}" in hdr_root
            assert "EVIL_COOKIE_VALUE" not in hdr_root

            # Syncing cookies back into QWebEngineCookieStore covers official mirrors
            set_calls: list[tuple[str, str]] = []
            monkeypatch.setattr(
                widget._cookie_store,
                "setCookie",
                lambda ck, url: set_calls.append((ck.domain(), url.toString())),
            )
            synced = widget.sync_cookies_to_webengine()
            assert synced == 2
            synced_domains = {dom for dom, _u in set_calls}
            assert {"javdb581.com", "javdb582.com", "javdb.com", "www.javdb.com"}.issubset(synced_domains)

            # Even if setCookie or _on_cookie_added throws with secret in message, logs never leak it
            def _boom(*_args, **_kwargs):
                raise RuntimeError(f"boom {secret_sess} {secret_rem}")

            monkeypatch.setattr(widget._cookie_store, "setCookie", _boom)
            assert widget.sync_cookies_to_webengine() == 0

            # Login completion also redacts any accidental secret in user_label
            widget.open_login()
            labels: list[str] = []
            widget.login_succeeded.connect(labels.append)
            widget._complete_web_login(f"alice token={secret_tok}", "https://javdb581.com")
            assert labels and secret_tok not in labels[0] and "[REDACTED]" in labels[0]

        combined_logs = "\n".join(rec.getMessage() for rec in caplog.records)
        for secret in (secret_sess, secret_rem, secret_tok):
            assert secret not in combined_logs
    finally:
        _cleanup_bridge(widget, qapp)


def test_end_login_stops_timers_and_all_bridge_tooltips_within_20_chars(qapp, monkeypatch):
    engine = pytest.importorskip("PySide6.QtWebEngineWidgets")
    monkeypatch.setattr(engine.QWebEngineView, "load", lambda *_args, **_kwargs: None)

    # 1. Static AST audit across every setToolTip call (including ternary branches) in javdb_web_bridge.py
    src_path = REPO_ROOT / "cozone" / "gui" / "studio" / "javdb_web_bridge.py"
    tree = ast.parse(src_path.read_text(encoding="utf-8"))

    def _collect_strings(node: ast.AST) -> list[str]:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return [node.value]
        if isinstance(node, ast.IfExp):
            return _collect_strings(node.body) + _collect_strings(node.orelse)
        return []

    found_tips: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "setToolTip":
            if node.args:
                found_tips.extend(_collect_strings(node.args[-1]))
        elif isinstance(node, ast.Call):
            for kw in node.keywords:
                if kw.arg == "tooltip":
                    found_tips.extend(_collect_strings(kw.value))
    assert found_tips
    for tip in found_tips:
        assert len(re.sub(r"\s+", "", tip)) <= 20, f"tooltip exceeds 20 chars: {tip!r}"
        assert not FORBIDDEN_DISCLOSURE_RE.search(tip), f"forbidden disclosure in tooltip: {tip!r}"

    # 2. Live widget tooltip audit + end_login() timer teardown
    widget = JavdbWebBridge(JavdbSessionStore())
    try:
        monkeypatch.setattr(widget, "current_url", lambda: QUrl("https://javdb.com/login"))
        monkeypatch.setattr(widget._page, "runJavaScript", lambda _code, _world, _cb: None)

        def _check_live_tooltips() -> None:
            for child in widget.findChildren(QWidget):
                tip = child.toolTip()
                if tip:
                    assert len(re.sub(r"\s+", "", tip)) <= 20, f"{child.objectName()} tooltip too long: {tip!r}"
                    assert not FORBIDDEN_DISCLOSURE_RE.search(tip), f"disclosure leak: {tip!r}"

        _check_live_tooltips()
        widget.open_login()
        _check_live_tooltips()
        assert widget.sync_btn.toolTip() == "完成网页登录后检查并返回目录"

        widget._on_load_finished(True)
        widget.sync_btn.click()
        assert widget._check_timer.isActive()

        widget.end_login()
        assert not widget._check_timer.isActive()
        assert not widget.login_active
        assert widget.cancel_login_btn.isHidden()
        assert not widget.handoff_btn.isHidden()
        _check_live_tooltips()
    finally:
        _cleanup_bridge(widget, qapp)
