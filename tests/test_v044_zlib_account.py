"""v0.44 Z-Library 账号会话：策略边界、登录流、认证详情与 cookie 持久化。

离线合成 fixture；不联网。密码只出现在登录交换参数里，断言其不落盘。
"""
from __future__ import annotations

import json
import time

import pytest

from cozone.core import zlib_account as A
from cozone.core import zlib_provider as Z
from cozone.core.aggregation_models import CatalogItem
from cozone.core.media_transport import MetadataResponse


def _resp(body=b"", url=A.ORIGIN + "/", status=200, ct="text/html"):
    return MetadataResponse(url, body, ct, status, {}, False, None)


class _Headers:
    def __init__(self, cookies):
        self._cookies = cookies

    def get_all(self, name, default=None):
        return self._cookies if name == "Set-Cookie" else (default or [])


def _request(endpoint, params, state=None, operation="metadata", url=None):
    spec_url, _method, _body = A._spec(endpoint, params)
    return {"operation": operation, "url": url or spec_url, "referer": "", "max_bytes": 1024,
            "io_timeout": 3.0, "proxy": None, "timeout": 10, "allow_loopback": False,
            "zlib_session": {"policy": "zlibrary", "endpoint": endpoint, "params": params,
                             "state": state or []}}


def test_worker_policy_accepts_fixed_search_and_rejects_drift():
    policy = A.worker_policy(_request("search", {"q": "python", "page": 1}))
    assert policy["policy"] == "zlibrary" and policy["method"] == "GET"
    bad = _request("search", {"q": "python"})
    bad["url"] = "https://evil.example/s?q=python"
    with pytest.raises(A.ZlibAccountError):
        A.worker_policy(bad)
    bad = _request("search", {"q": "python"})
    bad["extra"] = 1
    with pytest.raises(A.ZlibAccountError):
        A.worker_policy(bad)


def test_worker_policy_file_requires_probe_or_download_and_pinned_path():
    params = {"url": "https://z-lib.id/dl/123/abc"}
    with pytest.raises(A.ZlibAccountError):
        A.worker_policy(_request("file", params, operation="metadata"))
    policy = A.worker_policy(_request("file", params, operation="download"))
    assert policy["method"] == "GET" and policy["capture_redirect"] is False
    for url in ("https://evil.example/dl/1", "https://z-lib.id/book/1", "http://z-lib.id/dl/1",
                "https://z-lib.id/dl/../../etc"):
        with pytest.raises(A.ZlibAccountError):
            A._spec("file", {"url": url})


def test_worker_policy_login_form_schema_and_cookie_bounds():
    params = {"email": "user@example.com", "password": "pw", "token": "a" * 40}
    policy = A.worker_policy(_request("login", params))
    assert policy["method"] == "POST" and policy["capture_redirect"] is True
    with pytest.raises(A.ZlibAccountError):
        A._spec("login", {"email": "not-an-email", "password": "pw", "token": "a" * 40})
    with pytest.raises(A.ZlibAccountError):
        A._spec("login", {"email": "user@example.com", "password": "x" * 300, "token": "a" * 40})
    state = [{"name": "zlib_session", "value": "ok", "expires": time.time() + 60}]
    assert A.worker_policy(_request("auth_status", {}, state=state))["state"]
    bad_state = [{"name": "zlib_session", "value": "bad;inject", "expires": time.time() + 60}]
    with pytest.raises(A.ZlibAccountError):
        A.worker_policy(_request("auth_status", {}, state=bad_state))


def test_merge_cookies_scoped_bounded_and_deleting():
    now = time.time()
    response = MetadataResponse(A.ORIGIN + "/login", b"", "text/html", 302,
                                _Headers(["XSRF-TOKEN=abc%3D; Path=/",
                                          "zlib_session=xyz123; Path=/; Max-Age=3600",
                                          "other=1; Domain=evil.example; Path=/",
                                          "gone=; Path=/"]), False, None)
    state = A._merge_cookies([], response, A.ORIGIN + "/login", now=now)
    names = {row["name"] for row in state}
    assert names == {"XSRF-TOKEN", "zlib_session"}
    state = A._merge_cookies(state, response, A.ORIGIN + "/login", now=now)
    assert {row["name"] for row in state} == {"XSRF-TOKEN", "zlib_session"}
    # off-host redirect hop never merges
    assert A._merge_cookies(state, response, "https://cdn.example.net/f", now=now) == state


def _login_exchange(calls, *, authenticated=True):
    session = {"name": "zlib_session", "value": "sess123", "expires": time.time() + 3600}

    def exchange(endpoint, params, state, cancel, deadline, proxy):
        calls.append((endpoint, params))
        if endpoint == "login_page":
            return _resp(b'<form><input type="hidden" name="_token" value="' + b"a" * 40 + b'"></form>'), []
        if endpoint == "login":
            return _resp(b"", status=302), list(state) + [session]
        assert endpoint == "auth_status"
        body = json.dumps({"authenticated": authenticated,
                           "user": {"email": "user@example.com"} if authenticated else None}).encode()
        return _resp(body, url=A.ORIGIN + "/api/auth-status", ct="application/json"), list(state)

    return exchange


def test_login_persists_cookies_not_password(tmp_path):
    calls = []
    account = A.ZlibAccount(tmp_path, exchange=_login_exchange(calls))
    assert not account.logged_in
    email = account.login("user@example.com", "secret-pw")
    assert email == "user@example.com" and account.logged_in
    assert [endpoint for endpoint, _ in calls] == ["login_page", "login", "auth_status"]
    assert calls[1][1]["password"] == "secret-pw"
    raw = (tmp_path / A.STORE_FILENAME).read_bytes()
    data = json.loads(A._Secrets().unprotect(raw.decode("ascii")))
    assert data["schema"] == A.SCHEMA and data["email"] == "user@example.com"
    assert "secret-pw" not in raw.decode("ascii", errors="replace")
    assert all("password" not in row for row in data["cookies"])
    reload = A.ZlibAccount(tmp_path)
    assert reload.logged_in and reload.email == "user@example.com"
    reload.logout()
    assert not reload.logged_in and not (tmp_path / A.STORE_FILENAME).exists()


def test_login_wrong_password_never_persists(tmp_path):
    account = A.ZlibAccount(tmp_path, exchange=_login_exchange([], authenticated=False))
    with pytest.raises(A.ZlibAccountError):
        account.login("user@example.com", "bad")
    assert not account.logged_in and not (tmp_path / A.STORE_FILENAME).exists()


def test_fetch_detects_login_redirect_as_expired(tmp_path):
    account = A.ZlibAccount(tmp_path, exchange=_login_exchange([]))
    account.login("user@example.com", "pw")

    def expired(endpoint, params, state, cancel, deadline, proxy):
        return _resp(b"<html>login</html>", url=A.ORIGIN + "/login"), state

    account._exchange = expired
    with pytest.raises(A.ZlibAccountError):
        account.fetch("search", {"q": "python"})


def test_file_policy_requires_login_and_valid_url(tmp_path):
    account = A.ZlibAccount(tmp_path, exchange=_login_exchange([]))
    with pytest.raises(A.ZlibAccountError):
        account.file_policy("https://z-lib.id/dl/1/abc")
    account.login("user@example.com", "pw")
    policy = account.file_policy("https://z-lib.id/dl/1/abc")
    assert policy["endpoint"] == "file" and policy["state"]
    with pytest.raises(A.ZlibAccountError):
        account.file_policy("https://evil.example/dl/1")


def test_active_account_missing_file_is_none(tmp_path, monkeypatch):
    monkeypatch.setattr(A, "_store_path", lambda: tmp_path / "missing.bin")
    A.invalidate_active()
    assert A.active_account() is None


class _StubAccount:
    logged_in = True
    email = "user@example.com"

    def __init__(self, body):
        self.body = body
        self.calls = []

    def fetch(self, endpoint, params, *, cancel=None, timeout=25, proxy=None):
        self.calls.append((endpoint, params))
        return _resp(self.body, url=A.ORIGIN + "/book/synthetic-book-123")

    def account_status(self, *, cancel=None, timeout=25, proxy=None):
        return {"authenticated": True, "is_premium": True, "email_verified": True}


def _book():
    return CatalogItem("zlibrary", "synthetic-book-123", "ebooks", "Synthetic Book",
                       source_url=A.ORIGIN + "/book/synthetic-book-123")


def test_authenticated_detail_yields_public_dl_option(monkeypatch):
    html = ('<!doctype html><html><body><h1 itemprop="name">Synthetic Book</h1>'
            '<div class="bookProperty property__file"><div class="property_value">EPUB</div></div>'
            '<a class="dlButton" href="/dl/synthetic-book-123/abc123" '
            'type="application/epub+zip">Download</a></body></html>').encode()
    stub = _StubAccount(html)
    monkeypatch.setattr(A, "active_account", lambda: stub)

    def anonymous(url, **kwargs):
        raise AssertionError("anonymous fetch must not be used while logged in")

    options = Z.ZLibraryProvider(anonymous).detail(_book())
    assert stub.calls and stub.calls[0][0] == "detail"
    usable = [o for o in options if o.downloadable]
    assert len(usable) == 1
    assert usable[0].url == A.ORIGIN + "/dl/synthetic-book-123/abc123"
    assert usable[0].availability == "public" and usable[0].format == "epub"
    assert "authenticated_https_detail_acquisition_anchor" in usable[0].evidence


def test_anonymous_detail_keeps_needs_auth_with_login_hint(monkeypatch):
    monkeypatch.setattr(A, "active_account", lambda: None)
    html = ('<!doctype html><html><body><h1 itemprop="name">Synthetic Book</h1>'
            '<a class="dlButton" href="/login">Login to download</a></body></html>').encode()

    def fetch(url, **kwargs):
        return _resp(html, url=url)

    options = Z.ZLibraryProvider(fetch).detail(_book())
    assert any(o.availability == "needs_auth" for o in options)
    assert any("Z-Library 账号" in o.note for o in options)
    assert not any(o.downloadable for o in options)


# ---- v0.46: account gating diagnosis (premium / unverified e-mail) ----
def test_spec_verification_endpoints():
    assert A._spec("profile", {})[0] == A.ORIGIN + "/profile"
    assert A._spec("verify_page", {})[0] == A.ORIGIN + "/verify-email"
    url, method, body = A._spec("resend_verification", {"token": "a" * 40})
    assert url == A.ORIGIN + "/email/verification-notification" and method == "POST"
    assert b"_token=" in body
    with pytest.raises(A.ZlibAccountError):
        A._spec("resend_verification", {"token": "short"})


def _gated_exchange(profile_body, is_premium):
    def exchange(endpoint, params, state, cancel, deadline, proxy):
        if endpoint == "auth_status":
            return _resp(json.dumps({"authenticated": True,
                                     "user": {"is_premium": is_premium}}).encode(),
                         url=A.ORIGIN + "/api/auth-status", ct="application/json"), list(state)
        if endpoint == "profile":
            return _resp(profile_body, url=A.ORIGIN + "/profile"), list(state)
        if endpoint == "verify_page":
            return _resp(b'<input name="_token" value="' + b"a" * 40 + b'">'), list(state)
        if endpoint == "resend_verification":
            return _resp(b"", status=302), list(state)
        raise AssertionError(endpoint)
    return exchange


def _logged(tmp_path, exchange):
    account = A.ZlibAccount(tmp_path, exchange=_login_exchange([]))
    account.login("user@example.com", "pw")
    account._exchange = exchange
    return account


def test_account_status_premium_gate(tmp_path):
    account = _logged(tmp_path, _gated_exchange(b"<html>My Profile premium</html>", False))
    status = account.account_status()
    assert status["authenticated"] is True and status["is_premium"] is False
    assert status["email_verified"] is True


def test_account_status_unverified_email(tmp_path):
    body = b"<html>Please confirm your account <a href='/verify-email'>Send the e-mail</a></html>"
    account = _logged(tmp_path, _gated_exchange(body, False))
    assert account.account_status()["email_verified"] is False
    assert account.verification_status() == "unverified"


def test_resend_verification_posts_token(tmp_path):
    calls = []

    def exchange(endpoint, params, state, cancel, deadline, proxy):
        calls.append(endpoint)
        return _gated_exchange(b"", False)(endpoint, params, state, cancel, deadline, proxy)

    account = _logged(tmp_path, exchange)
    assert account.resend_verification() is True
    assert calls == ["verify_page", "resend_verification"]


class _GateStub(_StubAccount):
    def __init__(self, body, status):
        super().__init__(body)
        self._status = status

    def account_status(self, *, cancel=None, timeout=25, proxy=None):
        return self._status


def test_detail_no_anchor_premium_note(monkeypatch):
    html = b'<!doctype html><html><body><h1 itemprop="name">Synthetic Book</h1></body></html>'
    stub = _GateStub(html, {"authenticated": True, "is_premium": False, "email_verified": True})
    monkeypatch.setattr(A, "active_account", lambda: stub)
    options = Z.ZLibraryProvider(lambda *a, **k: _resp(html)).detail(_book())
    assert any("download_requires_premium" in o.evidence for o in options)
    assert any("高级会员" in o.note for o in options)


def test_detail_no_anchor_unverified_note(monkeypatch):
    html = b'<!doctype html><html><body><h1 itemprop="name">Synthetic Book</h1></body></html>'
    stub = _GateStub(html, {"authenticated": True, "is_premium": False, "email_verified": False})
    monkeypatch.setattr(A, "active_account", lambda: stub)
    options = Z.ZLibraryProvider(lambda *a, **k: _resp(html)).detail(_book())
    assert any("account_email_unverified" in o.evidence for o in options)
    assert any("重发验证邮件" in o.note for o in options)
