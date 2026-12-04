"""Offline unit tests for JavDB models, isolated session store, and hardened transport."""
from __future__ import annotations

from enum import Enum
from http.cookies import SimpleCookie
import os
import socket
import sys
from types import SimpleNamespace
from typing import Any

import pytest
import requests
from requests.cookies import RequestsCookieJar
from requests.structures import CaseInsensitiveDict


_PUBLIC_IPV4_ROW = (
    (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, ("104.21.1.2", 443)),
)


class _FakeRawHeaders:
    """Minimal urllib3-like header container supporting multi-value Set-Cookie lookup."""

    def __init__(self, headers: dict[str, str], set_cookies: list[str] | None = None):
        self._headers = CaseInsensitiveDict(headers)
        self._set_cookies = list(set_cookies or [])

    def getlist(self, name: str) -> list[str]:
        if name.lower() == "set-cookie":
            return list(self._set_cookies)
        val = self._headers.get(name)
        return [val] if val is not None else []

    def get_all(self, name: str, failobj: Any = None) -> list[str]:
        items = self.getlist(name)
        return items if items else ([] if failobj is None else failobj)

    def get(self, name: str, default: Any = None) -> Any:
        return self._headers.get(name, default)


class _FakeResponse:
    """Offline stand-in for requests.Response supporting streaming and cookie headers."""

    def __init__(
        self,
        *,
        status_code: int = 200,
        url: str = "https://javdb.com/",
        body: bytes = b"",
        headers: dict[str, str] | None = None,
        set_cookies: list[str] | None = None,
        encoding: str = "utf-8",
    ):
        self.status_code = status_code
        self.url = url
        self.content = bytes(body)
        self.encoding = encoding
        self.apparent_encoding = encoding
        self.closed = False

        hdrs = CaseInsensitiveDict(headers or {})
        cookie_list = list(set_cookies or [])
        if "Set-Cookie" in hdrs and not cookie_list:
            cookie_list.append(str(hdrs["Set-Cookie"]))
        elif cookie_list and "Set-Cookie" not in hdrs:
            hdrs["Set-Cookie"] = ", ".join(cookie_list)

        self.headers = hdrs
        self.raw = SimpleNamespace(
            headers=_FakeRawHeaders(dict(hdrs), cookie_list),
            _original_response=SimpleNamespace(msg=_FakeRawHeaders(dict(hdrs), cookie_list)),
        )
        self.cookies = RequestsCookieJar()
        for raw_sc in cookie_list:
            parsed = SimpleCookie()
            parsed.load(raw_sc)
            for name, morsel in parsed.items():
                self.cookies.set(
                    name,
                    morsel.value,
                    domain=morsel["domain"] or "javdb.com",
                    path=morsel["path"] or "/",
                )

    @property
    def text(self) -> str:
        return self.content.decode(self.encoding or "utf-8", errors="replace")

    def iter_content(self, chunk_size: int | None = 1, decode_unicode: bool = False):
        data = self.text if decode_unicode else self.content
        if not data:
            return
        if not chunk_size or chunk_size <= 0:
            yield data
            return
        for idx in range(0, len(data), chunk_size):
            yield data[idx : idx + chunk_size]

    def close(self) -> None:
        self.closed = True

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *_exc: object) -> bool:
        self.close()
        return False


@pytest.fixture(autouse=True)
def _forbid_live_network(monkeypatch):
    """Guarantee 100% offline test execution: fail immediately on unmocked DNS or HTTP."""

    def _blocked_dns(*args, **kwargs):
        raise AssertionError(f"Live DNS lookup forbidden in offline tests: {args!r}")

    def _blocked_http(*args, **kwargs):
        raise AssertionError(f"Live HTTP request forbidden in offline tests: {args!r}")

    monkeypatch.setattr(socket, "getaddrinfo", _blocked_dns)
    monkeypatch.setattr(requests.Session, "request", _blocked_http)


def _patch_dns(monkeypatch, resolver) -> None:
    """Patch live_catalog.resolve_public_addresses (and any local binding in javdb_transport)."""
    from cozone.core import javdb_transport, live_catalog

    monkeypatch.setattr(live_catalog, "resolve_public_addresses", resolver)
    if hasattr(javdb_transport, "resolve_public_addresses"):
        monkeypatch.setattr(javdb_transport, "resolve_public_addresses", resolver)


def _header_ci(headers: dict[str, str] | None, name: str) -> str | None:
    if not headers:
        return None
    target = name.lower()
    for key, val in headers.items():
        if str(key).lower() == target:
            return str(val)
    return None


def _get_effective_proxy(transport) -> str | None:
    attr = transport.effective_proxy
    return attr() if callable(attr) else attr


def _assert_cookie_rejected(store, name: str, value: str, **kwargs) -> None:
    try:
        accepted = store.set_cookie(name, value, **kwargs)
    except ValueError:
        accepted = False
    assert accepted is not True
    assert name not in store.cookies_dict()


# ---------------------------------------------------------------------------
# 1. cozone.core.javdb_models
# ---------------------------------------------------------------------------


def test_page_state_enum_and_messages_cover_all_states():
    from cozone.core.javdb_models import JavdbPageState, STATE_MESSAGES

    assert issubclass(JavdbPageState, str)
    assert issubclass(JavdbPageState, Enum)

    expected_names = {
        "OK",
        "REGION_BLOCKED",
        "HUMAN_CHALLENGE_REQUIRED",
        "AGE_GATE_REQUIRED",
        "UNAUTHENTICATED",
        "SESSION_EXPIRED",
        "PERMISSION_DENIED",
        "NO_ONLINE_SOURCE",
        "UNSUPPORTED_DRM_OR_CODEC",
        "NETWORK_ERROR",
    }
    assert expected_names.issubset({member.name for member in JavdbPageState})

    seen_values = set()
    for state in JavdbPageState:
        assert isinstance(state.value, str) and state.value.strip()
        assert state.value not in seen_values
        seen_values.add(state.value)
        assert state in STATE_MESSAGES
        assert isinstance(STATE_MESSAGES[state], str) and STATE_MESSAGES[state].strip()


def test_state_label_formats_base_and_optional_detail():
    from cozone.core.javdb_models import JavdbPageState, STATE_MESSAGES, state_label

    for state in JavdbPageState:
        base = state_label(state)
        assert base == STATE_MESSAGES[state]
        assert state_label(state, "   ") == base

    detailed = state_label(JavdbPageState.REGION_BLOCKED, "CF-RAY NRT")
    assert STATE_MESSAGES[JavdbPageState.REGION_BLOCKED] in detailed
    assert "CF-RAY NRT" in detailed


def test_javdb_categories_and_category_paths_contract():
    from cozone.core.cinema_models import CinemaCategory
    from cozone.core.javdb_models import CATEGORY_PATHS, JAVDB_CATEGORIES

    expected_paths = {
        "home": "/",
        "censored": "/censored",
        "uncensored": "/uncensored",
        "rankings": "/rankings/movies?p=daily&t=censored",
        "watched": "/users/watched_videos",
        "want": "/users/want_watch_videos",
    }
    for cat_id, path in expected_paths.items():
        assert CATEGORY_PATHS[cat_id] == path

    assert len(JAVDB_CATEGORIES) >= len(expected_paths)
    cat_ids = []
    for cat in JAVDB_CATEGORIES:
        assert isinstance(cat, CinemaCategory)
        assert cat.id in CATEGORY_PATHS
        assert isinstance(cat.name, str) and cat.name.strip()
        cat_ids.append(cat.id)
    assert set(expected_paths).issubset(set(cat_ids))


def test_sanitize_external_javdb_url_allows_video_and_strips_query_fragment():
    from cozone.core.javdb_models import sanitize_external_javdb_url

    assert sanitize_external_javdb_url("https://javdb.com/v/Ab3") == "https://javdb.com/v/Ab3"
    assert (
        sanitize_external_javdb_url("https://javdb.com/v/Ab3?session=fixture&token=sec#part")
        == "https://javdb.com/v/Ab3"
    )
    www_clean = sanitize_external_javdb_url("https://www.javdb.com/v/Xy9Z?ref=1#top")
    assert www_clean in {"https://javdb.com/v/Xy9Z", "https://www.javdb.com/v/Xy9Z"}
    assert "?" not in www_clean and "#" not in www_clean


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "not-a-url",
        "https://evil.example/v/Ab3",
        "https://javdb.com.evil.org/v/Ab3",
        "http://javdb.com/v/Ab3",
        "https://javdb.com:8443/v/Ab3",
        "https://user@javdb.com/v/Ab3",
        "https://user:pass@javdb.com/v/Ab3",
        "https://javdb.com/",
        "https://javdb.com/login?locale=en",
        "https://javdb.com/users/profile",
        "https://javdb.com/v/",
        "https://javdb.com/v/Ab3/extra",
        "https://javdb.com/v/../users/watched_videos",
        "file:///C:/Windows/win.ini",
        "javascript:alert(1)",
        "magnet:?xt=urn:btih:deadbeef",
    ],
)
def test_sanitize_external_javdb_url_falls_back_to_login_on_unsafe_or_non_video(bad_url: str):
    from cozone.core.javdb_models import sanitize_external_javdb_url

    assert sanitize_external_javdb_url(bad_url) == "https://javdb.com/login?locale=en"


# ---------------------------------------------------------------------------
# 2. cozone.core.javdb_session
# ---------------------------------------------------------------------------


def test_allowed_site_hosts_constant():
    from cozone.core.javdb_session import ALLOWED_SITE_HOSTS

    assert isinstance(ALLOWED_SITE_HOSTS, frozenset)
    assert ALLOWED_SITE_HOSTS == frozenset({"javdb.com", "www.javdb.com"})


def test_redact_sensitive_text_masks_headers_cookies_and_signed_query_params():
    from cozone.core.javdb_session import redact_sensitive_text

    assert redact_sensitive_text("") == ""

    raw = (
        "HTTP failure on https://cdn.example/stream/v.m3u8"
        "?token=SECRET_TOK_111&sig=SECRET_SIG_222&key=SECRET_KEY_333&expires=1999999999&q=hd\n"
        "Cookie: _jdb_session=SECRET_SESS_444; remember_me_token=SECRET_REM_555\n"
        "Set-Cookie: cf_clearance=SECRET_CF_666; Path=/; HttpOnly\n"
        "Authorization: Bearer SECRET_BEARER_777\n"
        "inline _jdb_session=SECRET_INLINE_888 remember_me_token=SECRET_INLINE_999 cf_clearance=SECRET_INLINE_000"
    )
    redacted = redact_sensitive_text(raw)

    for secret in (
        "SECRET_TOK_111",
        "SECRET_SIG_222",
        "SECRET_KEY_333",
        "1999999999",
        "SECRET_SESS_444",
        "SECRET_REM_555",
        "SECRET_CF_666",
        "SECRET_BEARER_777",
        "SECRET_INLINE_888",
        "SECRET_INLINE_999",
        "SECRET_INLINE_000",
    ):
        assert secret not in redacted, f"Secret leaked in redacted output: {secret}"

    # Non-sensitive context remains intact for diagnostics.
    assert "cdn.example" in redacted


def test_session_store_accepts_allowed_domains_and_rejects_evil_and_control_chars():
    from cozone.core.javdb_session import JavdbSessionStore

    store = JavdbSessionStore()

    assert store.set_cookie("_jdb_session", "sess_ok", domain="javdb.com") is not False
    assert store.set_cookie("locale", "en", domain=".javdb.com") is not False
    assert store.set_cookie("over18", "1", domain="www.javdb.com") is not False

    cookies = store.cookies_dict()
    assert cookies["_jdb_session"] == "sess_ok"
    assert cookies["locale"] == "en"
    assert cookies["over18"] == "1"

    for evil_domain in (
        "example.com",
        "javdb.com.evil.org",
        ".evil.com",
        "jdbimgs.com",
        "c0.jdbstatic.com",
        "",
    ):
        _assert_cookie_rejected(store, "evil_tok", "bad_val", domain=evil_domain)

    for bad_name, bad_val in (
        ("bad\r\nname", "val"),
        ("bad\nname", "val"),
        ("bad\x00name", "val"),
        ("good_name", "val\r\nX-Injected: 1"),
        ("good_name", "val\nline2"),
        ("good_name", "val\x00null"),
    ):
        _assert_cookie_rejected(store, bad_name, bad_val, domain="javdb.com")


def test_cookie_header_for_restricts_to_official_https_443_without_userinfo():
    from cozone.core.javdb_session import JavdbSessionStore

    store = JavdbSessionStore()
    store.set_cookie("_jdb_session", "sess_strict_123", domain="javdb.com")
    store.set_cookie("remember_me_token", "rem_strict_456", domain=".javdb.com")
    store.set_cookie("locale", "en", domain="www.javdb.com")

    for allowed_url in (
        "https://javdb.com/",
        "https://javdb.com/v/Ab3",
        "https://javdb.com:443/censored",
        "https://www.javdb.com/",
        "https://www.javdb.com/users/watched_videos",
    ):
        header = store.cookie_header_for(allowed_url)
        assert "_jdb_session=sess_strict_123" in header
        assert "remember_me_token=rem_strict_456" in header

    for forbidden_url in (
        "http://javdb.com/",
        "http://www.javdb.com/v/Ab3",
        "https://javdb.com:8443/",
        "https://www.javdb.com:8443/v/Ab3",
        "https://user@javdb.com/",
        "https://user:pass@javdb.com/",
        "https://jdbimgs.com/covers/a.jpg",
        "https://c0.jdbstatic.com/covers/a.jpg",
        "https://evil.com/",
        "https://javdb.com.evil.org/",
        "",
        "not-a-url",
    ):
        assert store.cookie_header_for(forbidden_url) == "", forbidden_url


def test_import_netscape_cookies_parses_7col_httponly_and_filters_offsite():
    from cozone.core.javdb_session import JavdbSessionStore

    netscape_text = "\n".join(
        [
            "# Netscape HTTP Cookie File",
            "# https://curl.se/docs/http-cookies.html",
            "",
            "#HttpOnly_.javdb.com\tTRUE\t/\tTRUE\t1999999999\t_jdb_session\tsess_netscape_1",
            "javdb.com\tFALSE\t/\tTRUE\t1999999999\tremember_me_token\trem_netscape_2",
            "www.javdb.com\tFALSE\t/\tTRUE\t0\tlocale\tzh",
            "example.com\tFALSE\t/\tTRUE\t1999999999\tevil_cookie\tignore_me",
            ".javdb.com.evil.org\tTRUE\t/\tTRUE\t1999999999\tspoof_cookie\tignore_me",
            "jdbimgs.com\tFALSE\t/\tTRUE\t1999999999\tcdn_cookie\tignore_me",
            "malformed_short_line\tONLY_TWO_COLS",
        ]
    )

    store = JavdbSessionStore()
    imported = store.import_netscape_cookies(netscape_text)

    assert imported == 3
    cookies = store.cookies_dict()
    assert cookies == {
        "_jdb_session": "sess_netscape_1",
        "remember_me_token": "rem_netscape_2",
        "locale": "zh",
    }
    assert store.has_session_cookie() is True


def test_import_netscape_cookies_parses_single_line_cookie_header():
    from cozone.core.javdb_session import JavdbSessionStore

    store = JavdbSessionStore()
    imported = store.import_netscape_cookies("Cookie: _jdb_session=abc; remember_me_token=xyz")

    assert imported == 2
    assert store.cookies_dict()["_jdb_session"] == "abc"
    assert store.cookies_dict()["remember_me_token"] == "xyz"
    assert store.has_session_cookie() is True


def test_session_cookie_detection_account_hint_remove_and_clear():
    from cozone.core.javdb_session import JavdbSessionStore

    store = JavdbSessionStore()
    assert store.has_session_cookie() is False
    assert store.account_hint == ""
    assert store.cookies_dict() == {}

    store.set_cookie("locale", "en", domain="javdb.com")
    store.set_cookie("over18", "1", domain="javdb.com")
    assert store.has_session_cookie() is False

    store.set_cookie("_jdb_session", "active_session_tok", domain="javdb.com")
    assert store.has_session_cookie() is True

    store.remove_cookie("_jdb_session")
    assert store.has_session_cookie() is False

    store.set_cookie("remember_me_token", "remember_tok", domain=".javdb.com")
    assert store.has_session_cookie() is True

    store.set_account_hint("member_01")
    assert store.account_hint == "member_01"

    store.clear()
    assert store.cookies_dict() == {}
    assert store.has_session_cookie() is False
    assert store.account_hint == ""
    assert store.cookie_header_for("https://javdb.com/") == ""


@pytest.mark.skipif(sys.platform != "win32", reason="Windows DPAPI roundtrip requires Windows")
def test_dpapi_save_load_roundtrip_hides_plaintext_and_clear_removes_file(tmp_path):
    from cozone.core.javdb_session import JavdbSessionStore

    dpapi_path = tmp_path / "javdb_session.dpapi"
    secret_value = "dpapi_super_secret_cookie_value_987654321"

    store = JavdbSessionStore(dpapi_file=dpapi_path, persist_dpapi=True)
    store.set_cookie("_jdb_session", secret_value, domain="javdb.com")
    store.set_account_hint("dpapi_account_hint_42")
    store.save_dpapi()

    assert dpapi_path.exists()
    raw_disk_bytes = dpapi_path.read_bytes()
    assert len(raw_disk_bytes) > 0
    assert secret_value.encode("utf-8") not in raw_disk_bytes
    assert b"_jdb_session" not in raw_disk_bytes
    assert b"dpapi_account_hint_42" not in raw_disk_bytes

    restored = JavdbSessionStore(dpapi_file=dpapi_path, persist_dpapi=True)
    assert restored.load_dpapi() is not False
    assert restored.cookies_dict().get("_jdb_session") == secret_value
    assert restored.has_session_cookie() is True
    assert restored.account_hint == "dpapi_account_hint_42"

    # Default clear wipes RAM only and preserves the encrypted file.
    restored.clear(remove_dpapi_file=False)
    assert restored.cookies_dict() == {}
    assert dpapi_path.exists()

    # remove_dpapi_file=True wipes RAM and deletes the file from disk.
    store.clear(remove_dpapi_file=True)
    assert store.cookies_dict() == {}
    assert not dpapi_path.exists()


# ---------------------------------------------------------------------------
# 3. cozone.core.javdb_transport
# ---------------------------------------------------------------------------


def test_is_allowed_site_url_enforces_exact_official_hosts_and_https_443():
    from cozone.core.javdb_transport import is_allowed_site_url

    for valid in (
        "https://javdb.com/",
        "https://javdb.com/v/Ab3?locale=en",
        "https://javdb.com:443/censored",
        "https://www.javdb.com/login?locale=en",
    ):
        assert is_allowed_site_url(valid) is True, valid

    for invalid in (
        "http://javdb.com/",
        "https://javdb.com:8443/",
        "https://user@javdb.com/",
        "https://user:pass@javdb.com/",
        "https://javdb.com.evil.org/",
        "https://c0.jdbstatic.com/covers/a.jpg",
        "https://127.0.0.1/",
        "https://localhost/",
        "file:///C:/Windows/win.ini",
        "",
    ):
        assert is_allowed_site_url(invalid) is False, invalid


@pytest.mark.parametrize(
    "unsafe_url",
    [
        "http://javdb.com/",
        "http://c0.jdbstatic.com/covers/a.jpg",
        "https://127.0.0.1/a.jpg",
        "https://10.0.0.1/a.jpg",
        "https://192.168.1.1/a.jpg",
        "https://169.254.169.254/latest/meta-data",
        "https://[::1]/a.jpg",
        "https://localhost/a.jpg",
        "https://foo.local/a.jpg",
        "https://user@javdb.com/",
        "https://javdb.com:8443/",
        "https://c0.jdbstatic.com:8443/covers/a.jpg",
        "",
    ],
)
def test_is_safe_public_https_url_rejects_non_https_private_local_userinfo_and_ports(
    monkeypatch, unsafe_url: str
):
    from cozone.core.javdb_transport import is_safe_public_https_url

    _patch_dns(monkeypatch, lambda host, port, **_kw: _PUBLIC_IPV4_ROW)
    assert is_safe_public_https_url(unsafe_url, resolve_dns=False) is False
    assert is_safe_public_https_url(unsafe_url, resolve_dns=True) is False


def test_is_safe_public_https_url_and_direct_transport_reject_dns_rebinding(monkeypatch):
    from cozone.core import live_catalog
    from cozone.core.javdb_session import JavdbSessionStore
    from cozone.core.javdb_transport import (
        JavdbTransport,
        JavdbTransportError,
        is_safe_public_https_url,
    )

    def _dns_resolver(host: str, port: int, **_kw):
        if host in {"rebind.example", "javdb.com"}:
            raise live_catalog.PublicHTTPURLError("URL 不是公开地址")
        return _PUBLIC_IPV4_ROW

    _patch_dns(monkeypatch, _dns_resolver)

    assert is_safe_public_https_url("https://c0.jdbstatic.com/covers/a.jpg", resolve_dns=True) is True
    assert is_safe_public_https_url("https://rebind.example/covers/a.jpg", resolve_dns=True) is False

    http_calls: list[str] = []
    monkeypatch.setattr(
        requests.Session,
        "request",
        lambda self, method, url, **kw: http_calls.append(url) or _FakeResponse(),
    )

    transport = JavdbTransport(JavdbSessionStore(), proxy_mode="direct")
    try:
        with pytest.raises(JavdbTransportError):
            transport.get_html("https://javdb.com/")
        with pytest.raises(JavdbTransportError):
            transport.fetch_poster_bytes("https://rebind.example/covers/a.jpg")
        assert http_calls == []
    finally:
        transport.close()


def test_proxy_modes_direct_global_custom_do_not_mutate_os_environ(monkeypatch):
    from cozone.core.javdb_session import JavdbSessionStore
    from cozone.core.javdb_transport import PROXY_MODES, JavdbTransport

    assert PROXY_MODES == ("global", "direct", "custom")

    _patch_dns(monkeypatch, lambda host, port, **_kw: _PUBLIC_IPV4_ROW)
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9999")
    env_snapshot = dict(os.environ)

    captured: list[tuple[bool, Any]] = []

    def _fake_request(self, method, url, **kwargs):
        captured.append((self.trust_env, kwargs.get("proxies")))
        return _FakeResponse(status_code=200, url=url, body=b"<html>ok</html>")

    monkeypatch.setattr(requests.Session, "request", _fake_request)

    store = JavdbSessionStore()

    # 1) direct mode: ignores env & global proxy
    t_direct = JavdbTransport(
        store,
        proxy_mode="direct",
        global_proxy_getter=lambda: "http://127.0.0.1:7890",
    )
    try:
        assert not _get_effective_proxy(t_direct)
        t_direct.get_html("https://javdb.com/")
        trust_env, proxies = captured[-1]
        assert trust_env is False
        assert not ((proxies or {}).get("https"))
    finally:
        t_direct.close()

    # 2) global mode: uses normalized global_proxy_getter
    t_global = JavdbTransport(
        store,
        proxy_mode="global",
        global_proxy_getter=lambda: "  http://127.0.0.1:7890  ",
    )
    try:
        assert _get_effective_proxy(t_global) == "http://127.0.0.1:7890"
        t_global.get_html("https://javdb.com/")
        trust_env, proxies = captured[-1]
        assert trust_env is False
        assert proxies and proxies.get("https") == "http://127.0.0.1:7890"
    finally:
        t_global.close()

    # 3) custom mode: validates via normalize_proxy_url and supports runtime switching
    t_custom = JavdbTransport(
        store,
        proxy_mode="custom",
        custom_proxy="  socks5h://127.0.0.1:1080  ",
        global_proxy_getter=lambda: "http://127.0.0.1:7890",
    )
    try:
        assert _get_effective_proxy(t_custom) == "socks5h://127.0.0.1:1080"
        t_custom.get_html("https://javdb.com/")
        trust_env, proxies = captured[-1]
        assert trust_env is False
        assert proxies and proxies.get("https") == "socks5h://127.0.0.1:1080"

        # Invalid custom proxy must normalize to None/empty, never crash or leak raw junk.
        t_custom.set_proxy_config("custom", "http://bad-port:0")
        assert not _get_effective_proxy(t_custom)

        t_custom.set_proxy_config("custom", "http://127.0.0.1:8080")
        assert _get_effective_proxy(t_custom) == "http://127.0.0.1:8080"

        t_custom.set_proxy_config("direct", "")
        assert not _get_effective_proxy(t_custom)
    finally:
        t_custom.close()

    assert dict(os.environ) == env_snapshot


def test_get_html_hop_by_hop_same_site_redirect_updates_cookies_and_strips_set_cookie(monkeypatch):
    from cozone.core.javdb_session import JavdbSessionStore
    from cozone.core.javdb_transport import JavdbTransport

    _patch_dns(monkeypatch, lambda host, port, **_kw: _PUBLIC_IPV4_ROW)

    store = JavdbSessionStore()
    store.set_cookie("_jdb_session", "initial_sess_111", domain="javdb.com")

    calls: list[dict[str, Any]] = []
    responses = [
        _FakeResponse(
            status_code=302,
            url="https://javdb.com/v/Ab3",
            headers={"Location": "https://www.javdb.com/v/Ab3?locale=en"},
            set_cookies=["_jdb_session=rotated_sess_222; Path=/; HttpOnly; Domain=javdb.com"],
        ),
        _FakeResponse(
            status_code=200,
            url="https://www.javdb.com/v/Ab3?locale=en",
            body=b"<html><body><h1>Ab3</h1></body></html>",
            headers={"Content-Type": "text/html; charset=utf-8", "X-Frame-Options": "DENY"},
            set_cookies=["locale=en; Path=/; Domain=.javdb.com"],
        ),
    ]

    def _fake_request(self, method, url, **kwargs):
        calls.append({"method": method, "url": url, "kwargs": kwargs})
        return responses.pop(0)

    monkeypatch.setattr(requests.Session, "request", _fake_request)

    transport = JavdbTransport(store, proxy_mode="direct")
    try:
        resp = transport.get_html("https://javdb.com/v/Ab3")
    finally:
        transport.close()

    assert len(calls) == 2
    assert all(c["kwargs"].get("allow_redirects") is False for c in calls)
    assert calls[0]["url"] == "https://javdb.com/v/Ab3"
    assert calls[1]["url"] == "https://www.javdb.com/v/Ab3?locale=en"

    # Hop 1 sent initial cookie; hop 2 sent rotated cookie from hop 1 Set-Cookie.
    assert "_jdb_session=initial_sess_111" in (_header_ci(calls[0]["kwargs"].get("headers"), "Cookie") or "")
    assert "_jdb_session=rotated_sess_222" in (_header_ci(calls[1]["kwargs"].get("headers"), "Cookie") or "")

    assert resp.status_code == 200
    assert resp.final_url == "https://www.javdb.com/v/Ab3?locale=en"
    assert "<h1>Ab3</h1>" in resp.text

    # Set-Cookie MUST be stripped from returned headers while persisted in session_store.
    assert not any(str(k).lower() == "set-cookie" for k in resp.headers)
    assert store.cookies_dict().get("_jdb_session") == "rotated_sess_222"
    assert store.cookies_dict().get("locale") == "en"


@pytest.mark.parametrize(
    "redirect_target",
    [
        "http://javdb.com/v/Ab3",
        "https://evil.example/phish",
        "https://127.0.0.1/admin",
        "https://javdb.com:8443/v/Ab3",
    ],
)
def test_get_html_rejects_unsafe_redirect_targets_without_following(monkeypatch, redirect_target: str):
    from cozone.core.javdb_session import JavdbSessionStore
    from cozone.core.javdb_transport import JavdbTransport, JavdbTransportError

    _patch_dns(monkeypatch, lambda host, port, **_kw: _PUBLIC_IPV4_ROW)

    seen_urls: list[str] = []

    def _fake_request(self, method, url, **kwargs):
        assert kwargs.get("allow_redirects") is False
        seen_urls.append(url)
        return _FakeResponse(
            status_code=302,
            url=url,
            headers={"Location": redirect_target},
        )

    monkeypatch.setattr(requests.Session, "request", _fake_request)

    transport = JavdbTransport(JavdbSessionStore(), proxy_mode="direct")
    try:
        with pytest.raises(JavdbTransportError):
            transport.get_html("https://javdb.com/")
        assert seen_urls == ["https://javdb.com/"]
    finally:
        transport.close()


def test_get_html_enforces_max_redirects_max_bytes_and_redacts_transport_errors(monkeypatch):
    from cozone.core.javdb_models import JavdbPageState
    from cozone.core.javdb_session import JavdbSessionStore
    from cozone.core.javdb_transport import JavdbTransport, JavdbTransportError

    _patch_dns(monkeypatch, lambda host, port, **_kw: _PUBLIC_IPV4_ROW)
    store = JavdbSessionStore()

    # 1) Rejects disallowed entry URL before touching requests.Session.request.
    monkeypatch.setattr(
        requests.Session,
        "request",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not request disallowed host")),
    )
    t_guard = JavdbTransport(store, proxy_mode="direct")
    try:
        with pytest.raises(JavdbTransportError):
            t_guard.get_html("https://evil.example/")
        with pytest.raises(JavdbTransportError):
            t_guard.get_html("http://javdb.com/")
    finally:
        t_guard.close()

    # 2) Enforces max_redirects cap.
    hops = 0

    def _loop_redirect(self, method, url, **kwargs):
        nonlocal hops
        hops += 1
        return _FakeResponse(status_code=302, url=url, headers={"Location": "https://javdb.com/loop"})

    monkeypatch.setattr(requests.Session, "request", _loop_redirect)
    t_loop = JavdbTransport(store, proxy_mode="direct", max_redirects=2)
    try:
        with pytest.raises(JavdbTransportError):
            t_loop.get_html("https://javdb.com/start")
        assert hops <= 3
    finally:
        t_loop.close()

    # 3) Enforces max_bytes body cap.
    monkeypatch.setattr(
        requests.Session,
        "request",
        lambda self, method, url, **kw: _FakeResponse(status_code=200, url=url, body=b"x" * 512),
    )
    t_small = JavdbTransport(store, proxy_mode="direct", max_bytes=128)
    try:
        with pytest.raises(JavdbTransportError):
            t_small.get_html("https://javdb.com/")
    finally:
        t_small.close()

    # 4) Redacts sensitive tokens in JavdbTransportError messages.
    def _leaky_error(self, method, url, **kwargs):
        raise requests.ConnectionError(
            "connect failed Cookie: _jdb_session=LEAK_SESS_999; "
            "Authorization: Bearer LEAK_BEARER_888 "
            "https://javdb.com/v/Ab3?token=LEAK_TOK_777&sig=LEAK_SIG_666"
        )

    monkeypatch.setattr(requests.Session, "request", _leaky_error)
    t_err = JavdbTransport(store, proxy_mode="direct")
    try:
        with pytest.raises(JavdbTransportError) as exc_info:
            t_err.get_html("https://javdb.com/v/Ab3")
        err = exc_info.value
        assert isinstance(err, RuntimeError)
        assert err.state == JavdbPageState.NETWORK_ERROR
        msg = str(err)
        for leaked in ("LEAK_SESS_999", "LEAK_BEARER_888", "LEAK_TOK_777", "LEAK_SIG_666"):
            assert leaked not in msg
    finally:
        t_err.close()


def test_fetch_poster_bytes_sends_zero_cookies_to_third_party_cdn_and_enforces_limits(monkeypatch):
    from cozone.core.javdb_session import JavdbSessionStore
    from cozone.core.javdb_transport import JavdbTransport, JavdbTransportError

    _patch_dns(monkeypatch, lambda host, port, **_kw: _PUBLIC_IPV4_ROW)

    store = JavdbSessionStore()
    store.set_cookie("_jdb_session", "NEVER_SEND_TO_CDN_111", domain="javdb.com")
    store.set_cookie("remember_me_token", "NEVER_SEND_TO_CDN_222", domain=".javdb.com")

    jpeg_payload = b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"\x00" * 32
    captured: list[dict[str, Any]] = []

    def _fake_poster_request(self, method, url, **kwargs):
        captured.append(
            {
                "url": url,
                "headers": dict(kwargs.get("headers") or {}),
                "allow_redirects": kwargs.get("allow_redirects"),
                "session_cookies": dict(self.cookies),
            }
        )
        return _FakeResponse(
            status_code=200,
            url=url,
            body=jpeg_payload,
            headers={"Content-Type": "image/jpeg"},
        )

    monkeypatch.setattr(requests.Session, "request", _fake_poster_request)

    transport = JavdbTransport(store, proxy_mode="direct")
    try:
        data = transport.fetch_poster_bytes("https://c0.jdbstatic.com/covers/a.jpg")
        assert data == jpeg_payload
        assert len(captured) == 1
        call = captured[0]
        assert call["allow_redirects"] is False
        assert _header_ci(call["headers"], "Cookie") is None
        assert call["session_cookies"] == {}
        header_dump = repr(call["headers"])
        assert "NEVER_SEND_TO_CDN_111" not in header_dump
        assert "NEVER_SEND_TO_CDN_222" not in header_dump

        # Rejects non-HTTPS / private poster URLs before network I/O.
        with pytest.raises(JavdbTransportError):
            transport.fetch_poster_bytes("http://c0.jdbstatic.com/covers/a.jpg")
        with pytest.raises(JavdbTransportError):
            transport.fetch_poster_bytes("https://127.0.0.1/covers/a.jpg")

        # Enforces max_bytes cap for poster downloads.
        with pytest.raises(JavdbTransportError):
            transport.fetch_poster_bytes("https://c0.jdbstatic.com/covers/a.jpg", max_bytes=16)
    finally:
        transport.close()


def _obfuscate_image(image: bytes, key: int) -> bytes:
    return bytes([key]) + bytes(b ^ key for b in image)


def test_decode_javdb_image_body_unwraps_cdn_xor_container():
    from cozone.core.javdb_transport import decode_javdb_image_body

    jpeg = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01" + b"\x7f" * 64 + b"\xff\xd9"
    for key in (0x0E, 0x2C, 0xA9, 0xFE):
        blob = _obfuscate_image(jpeg, key)
        assert blob != jpeg
        assert decode_javdb_image_body(blob) == jpeg

    png = b"\x89PNG\r\n\x1a\n" + b"\x11\x22\x33" * 20
    assert decode_javdb_image_body(_obfuscate_image(png, 0x5A)) == png


def test_decode_javdb_image_body_passes_plain_and_unknown_bodies_through():
    from cozone.core.javdb_transport import decode_javdb_image_body

    jpeg = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00" + b"\x00" * 32
    assert decode_javdb_image_body(jpeg) == jpeg  # plain image: untouched
    assert decode_javdb_image_body(b"") == b""  # empty: untouched

    garbage = b"Q\x00\x01plain-text-not-an-image-body" + b"\x99" * 32
    assert decode_javdb_image_body(garbage) == garbage  # no false decode

    # Zero key with non-image tail must not be mangled.
    blob = b"\x00" + b"whatever" * 8
    assert decode_javdb_image_body(blob) == blob


def test_fetch_poster_bytes_decodes_obfuscated_cdn_response(monkeypatch):
    from cozone.core.javdb_session import JavdbSessionStore
    from cozone.core.javdb_transport import JavdbTransport

    _patch_dns(monkeypatch, lambda host, port, **_kw: _PUBLIC_IPV4_ROW)

    jpeg = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x01" + b"\x5a" * 128 + b"\xff\xd9"
    key = 0x2C
    blob = _obfuscate_image(jpeg, key)

    def _fake_poster_request(self, method, url, **kwargs):
        return _FakeResponse(
            status_code=200,
            url=url,
            body=blob,
            headers={"Content-Type": "application/octet-stream"},
        )

    monkeypatch.setattr(requests.Session, "request", _fake_poster_request)

    transport = JavdbTransport(JavdbSessionStore(), proxy_mode="direct")
    try:
        data = transport.fetch_poster_bytes("https://tp.spfcas.com/rhe951l4q/covers/a.jpg")
        assert data == jpeg
    finally:
        transport.close()
