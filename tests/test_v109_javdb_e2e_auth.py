"""Offline E2E tests for v1.0.9 JavDB mirror discovery, hybrid client, Built-in Web Login,
Cookie Login, calm UpgradeRequired handling, and deterministic logout teardown.

100% offline: blocks requests, urllib, and raw sockets; uses fake transport/HTML fixtures
with zero live network egress and zero disk writes to real user data.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
import re
import socket
import time
from types import SimpleNamespace
from typing import Any

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QUrl, Signal
from PySide6.QtWidgets import QApplication, QFrame, QWidget

from cozone.core import settings
from cozone.core.javdb_api import JavdbApiError
from cozone.core.javdb_models import (
    JavdbPageState,
    allowed_site_hosts,
    clear_official_mirror_hosts,
    register_official_mirror_hosts,
)
from cozone.gui.studio import javdb_login_dialog as jld_mod
from cozone.gui.studio import javdb_web_bridge as jwb_mod
from cozone.gui.studio import javdb_workspace as jws_mod
from cozone.gui.studio.theme import studio_theme

FORBIDDEN_DISCLOSURE_RE = re.compile(r"javdb|五击|五次|连点|隐藏入口|隐藏工作区", re.IGNORECASE)


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    inst = QApplication.instance() or QApplication([])
    studio_theme.apply("obsidian", app=inst)
    return inst


@pytest.fixture(autouse=True)
def _strict_offline_sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import urllib.request
    import requests

    app_root = tmp_path / "app"
    app_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "app_dir", lambda: app_root)

    def _forbid_network(*args: Any, **kwargs: Any):
        raise AssertionError(f"Offline test attempted real network call: {args!r}")

    monkeypatch.setattr(requests.Session, "request", _forbid_network)
    monkeypatch.setattr(urllib.request, "urlopen", _forbid_network)
    monkeypatch.setattr(socket, "create_connection", _forbid_network)

    clear_official_mirror_hosts()
    try:
        yield app_root
    finally:
        clear_official_mirror_hosts()


def _flush_qt(qapp: QApplication) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    qapp.processEvents()


def _wait(qapp: QApplication, predicate, timeout: float = 6.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    qapp.processEvents()
    return bool(predicate())


def _cleanup_page(page: jws_mod.JavdbSectionPage, qapp: QApplication) -> None:
    try:
        page.shutdown()
    except Exception:
        pass
    try:
        page.close()
        page.deleteLater()
    except Exception:
        pass
    _flush_qt(qapp)


# ------------------------------------------------------------------ Fake HTML fixtures (desensitized)

_PROFILE_HTML = """<!doctype html>
<html>
<head><title>个人主页</title></head>
<body>
  <nav class="navbar">
    <a class="navbar-link" href="/users/profile">cookie_member</a>
    <a href="/logout">登出</a>
  </nav>
  <div class="user-profile">
    <span class="username">cookie_member</span>
  </div>
</body>
</html>
"""

_HOME_HTML = """<!doctype html>
<html>
<head><title>影库目录</title></head>
<body>
  <div class="movie-list h cols-4 vcols-8">
    <div class="item">
      <a class="box" href="https://javdb581.com/v/ab123" title="DEMO-101 星海航线">
        <div class="cover"><img src="https://cdn.example.invalid/covers/ab123.jpg" /></div>
        <div class="video-title"><strong>DEMO-101</strong> 星海航线</div>
        <div class="score"><span class="value">4.7分, 由120人评价</span></div>
        <div class="meta">2026-07-01</div>
      </a>
    </div>
  </div>
</body>
</html>
"""

_SEARCH_HTML = """<!doctype html>
<html>
<head><title>搜索结果</title></head>
<body>
  <div class="movie-list h cols-4 vcols-8">
    <div class="item">
      <a class="box" href="/v/srch01" title="DEMO-201 深空搜索样本">
        <div class="cover"><img src="https://cdn.example.invalid/covers/srch01.jpg" /></div>
        <div class="video-title"><strong>DEMO-201</strong> 深空搜索样本</div>
        <div class="score"><span class="value">4.8分, 由88人评价</span></div>
        <div class="meta">2026-07-10</div>
      </a>
    </div>
    <div class="item">
      <a class="box" href="/v/srch02" title="DEMO-202 轨道观测日志">
        <div class="cover"><img src="https://cdn.example.invalid/covers/srch02.jpg" /></div>
        <div class="video-title"><strong>DEMO-202</strong> 轨道观测日志</div>
        <div class="score"><span class="value">4.5分, 由45人评价</span></div>
        <div class="meta">2026-07-11</div>
      </a>
    </div>
  </div>
</body>
</html>
"""

_WATCHED_HTML = """<!doctype html>
<html>
<head><title>我看过的影片</title></head>
<body>
  <nav class="navbar"><a href="/users/profile">demo_web_user</a><a href="/logout">登出</a></nav>
  <div class="movie-list user-videos">
    <div class="item">
      <a class="box" href="/v/wat01" title="DEMO-301 已看收藏一号">
        <div class="cover"><img src="https://cdn.example.invalid/covers/wat01.jpg" /></div>
        <div class="video-title"><strong>DEMO-301</strong> 已看收藏一号</div>
        <div class="meta">2026-06-20</div>
      </a>
    </div>
  </div>
</body>
</html>
"""

_WANT_HTML = """<!doctype html>
<html>
<head><title>我想看的影片</title></head>
<body>
  <nav class="navbar"><a href="/users/profile">demo_web_user</a><a href="/logout">登出</a></nav>
  <div class="movie-list user-videos">
    <div class="item">
      <a class="box" href="/v/wnt01" title="DEMO-401 想看清单样本">
        <div class="cover"><img src="https://cdn.example.invalid/covers/wnt01.jpg" /></div>
        <div class="video-title"><strong>DEMO-401</strong> 想看清单样本</div>
        <div class="meta">2026-06-25</div>
      </a>
    </div>
  </div>
</body>
</html>
"""

_DETAIL_HTML = """<!doctype html>
<html>
<head>
  <title>DEMO-101 星海航线</title>
  <meta property="og:image" content="https://cdn.example.invalid/covers/ab123.jpg" />
</head>
<body>
  <h2 class="title is-4"><strong>DEMO-101</strong> <span class="current-title">星海航线</span></h2>
  <div class="panel movie-panel-info">
    <div class="panel-block"><strong>番號:</strong><span class="value">DEMO-101</span></div>
    <div class="panel-block"><strong>日期:</strong><span class="value">2026-07-01</span></div>
    <div class="panel-block"><strong>時長:</strong><span class="value">118 分鐘</span></div>
    <div class="panel-block"><strong>導演:</strong><span class="value"><a href="/directors/1">林远航</a></span></div>
    <div class="panel-block"><strong>片商:</strong><span class="value"><a href="/makers/1">星图影业</a></span></div>
    <div class="panel-block"><strong>評分:</strong><span class="value">4.7分, 由120人評價</span></div>
    <div class="panel-block"><strong>類別:</strong><span class="value"><a href="/tags?c=1">科幻</a><a href="/tags?c=2">高清</a></span></div>
    <div class="panel-block"><strong>演員:</strong><span class="value"><a href="/actors/a1">沈清风</a></span></div>
  </div>
  <video id="preview-video" controls>
    <source src="https://cdn.example.invalid/preview/ab123.mp4" type="video/mp4" />
  </video>
  <video id="main-player" controls>
    <source src="https://cdn.example.invalid/full/ab123.m3u8" type="application/vnd.apple.mpegurl" />
  </video>
  <div id="magnets-content">
    <div class="item columns is-desktop">
      <div class="magnet-name column is-four-fifths">
        <a href="magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=DEMO-101-1080P">
          <span class="name">DEMO-101-1080P-SUB.mp4</span>
          <span class="tag is-warning">字幕</span>
          <span class="tag is-primary">高清</span>
          <span class="meta">2.45GB, 2個文件</span>
        </a>
      </div>
      <div class="date column"><span class="time">2026-07-02</span></div>
    </div>
  </div>
  <div class="review-items">
    <article class="message review-item" data-id="rev1" data-score="5">
      <span class="username">影迷甲</span>
      <div class="content">镜像网页会话解析测试评论。</div>
      <time>2026-07-03</time>
    </article>
  </div>
</body>
</html>
"""

_LOGIN_REDIRECT_HTML = """<!doctype html>
<html>
<head><title>登入</title></head>
<body>
  <form action="/user_sessions" method="post">
    <input name="email" type="text" />
    <input name="password" type="password" />
  </form>
</body>
</html>
"""


# ------------------------------------------------------------------ Offline test doubles


class _FakeCredStore:
    def __init__(self, saved=None) -> None:
        self.saved = saved
        self.save_calls: list[tuple] = []
        self.forget_calls = 0

    def load_credentials(self):
        return self.saved

    def save_credentials(self, username, password, *, device_uuid="", remember=False):
        self.save_calls.append((username, password, device_uuid, remember))
        self.saved = SimpleNamespace(
            username=username, password=password, device_uuid=device_uuid, remember=remember
        )

    def forget(self) -> None:
        self.forget_calls += 1
        self.saved = None


class _FakeBridge(QWidget):
    page_state_changed = Signal(str, str)
    auth_changed = Signal(bool, str)
    html_snapshot_ready = Signal(str, str, int)
    open_external_requested = Signal()
    sync_requested = Signal()
    login_succeeded = Signal(str)
    login_cancelled = Signal()

    def __init__(self, session_store, parent=None, *, available: bool = True) -> None:
        super().__init__(parent)
        self._session_store = session_store
        self._available = available
        self.open_login_calls = 0
        self.end_login_calls = 0
        self.toolbar_visible: bool | None = None

    @property
    def is_available(self) -> bool:
        return self._available

    def open_login(self) -> None:
        self.open_login_calls += 1

    def end_login(self) -> None:
        self.end_login_calls += 1

    def set_toolbar_visible(self, visible: bool) -> None:
        self.toolbar_visible = bool(visible)

    def current_url(self) -> QUrl:
        return QUrl("https://javdb581.com/login")

    def view_widget(self):
        return None

    def shutdown(self) -> None:
        self.end_login()


class _RejectingApiClient:
    """Offline API client that returns /api/v1/startup mirrors but requires JWT for auth endpoints."""

    def __init__(
        self,
        *,
        startup_payload: dict[str, Any] | None = None,
        startup_error: Exception | None = None,
        login_error: Exception | None = None,
    ) -> None:
        self.token = ""
        self.device_uuid = ""
        self.closed = False
        self._timeout = 2.6
        self.startup_payload = startup_payload
        self.startup_error = startup_error
        self.login_error = login_error
        self.startup_calls = 0
        self.login_calls: list[tuple[str, str]] = []
        self.api_calls: list[str] = []

    def is_closed(self) -> bool:
        return self.closed

    def set_token(self, token: str) -> None:
        self.token = str(token or "")

    def clear_token(self) -> None:
        self.token = ""

    def set_device_uuid(self, device_uuid: str) -> None:
        self.device_uuid = str(device_uuid or "")

    def close(self) -> None:
        self.closed = True

    def startup(self, **_kwargs) -> dict[str, Any]:
        self.startup_calls += 1
        if self.startup_error is not None:
            raise self.startup_error
        return dict(self.startup_payload or {})

    def login(self, username: str, password: str):
        self.login_calls.append((username, password))
        if self.login_error is not None:
            raise self.login_error
        return ("tok-api-1", {"user": {"username": username}})

    def latest_movies(self, **_kwargs):
        self.api_calls.append("latest_movies")
        return {
            "current_page": 1,
            "movies": [
                {
                    "id": "ab123",
                    "number": "DEMO-101",
                    "title": "星海航线",
                    "duration": 118,
                    "release_date": "2026-07-01",
                    "score": 4.7,
                }
            ],
        }

    def rankings(self, **_kwargs):
        self.api_calls.append("rankings")
        return self.latest_movies()

    def search(self, *_args, **_kwargs):
        self.api_calls.append("search")
        raise JavdbApiError(
            "请登录账号", state=JavdbPageState.UNAUTHENTICATED, action="JWTVerificationError"
        )

    def review_movies(self, *_args, **_kwargs):
        self.api_calls.append("review_movies")
        raise JavdbApiError(
            "请登录账号", state=JavdbPageState.UNAUTHENTICATED, action="JWTVerificationError"
        )

    def movie_detail(self, *_args, **_kwargs):
        self.api_calls.append("movie_detail")
        raise JavdbApiError(
            "请登录账号", state=JavdbPageState.UNAUTHENTICATED, action="JWTVerificationError"
        )

    def movie_magnets(self, *_args, **_kwargs):
        self.api_calls.append("movie_magnets")
        raise JavdbApiError(
            "请登录账号", state=JavdbPageState.UNAUTHENTICATED, action="JWTVerificationError"
        )

    def movie_reviews(self, *_args, **_kwargs):
        self.api_calls.append("movie_reviews")
        raise JavdbApiError(
            "请登录账号", state=JavdbPageState.UNAUTHENTICATED, action="JWTVerificationError"
        )

    def related_lists(self, *_args, **_kwargs):
        self.api_calls.append("related_lists")
        return ()

    def play(self, *_args, **_kwargs):
        self.api_calls.append("play")
        raise JavdbApiError(
            "请登录账号", state=JavdbPageState.UNAUTHENTICATED, action="JWTVerificationError"
        )


def _install_fake_site_html(ctrl: jws_mod._JavdbWorkspaceController, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict | None]]:
    """Patch ctrl.transport.get_site_html to serve realistic offline HTML fixtures."""
    requests_log: list[tuple[str, dict | None]] = []

    def _fake_get_site_html(
        path_or_url: str,
        *,
        params=None,
        session=None,
        allow_mirror_fallback: bool = True,
        timeout=None,
        referer: str = "",
        cancel_check=None,
    ) -> tuple[str, str]:
        requests_log.append((str(path_or_url), dict(params) if params else None))
        active_session = session or ctrl.session_store
        cookies = active_session.site_cookies_dict() if hasattr(active_session, "site_cookies_dict") else {}
        has_valid_cookie = bool(cookies.get("_jdb_session") or cookies.get("remember_me_token")) or bool(
            active_session.has_web_authenticated_session()
        )
        base = "https://javdb581.com"
        path = str(path_or_url or "")
        if path.startswith("/users/profile"):
            if has_valid_cookie:
                return _PROFILE_HTML, f"{base}/users/profile"
            return _LOGIN_REDIRECT_HTML, f"{base}/login"
        if path.startswith("/users/watched_videos"):
            if has_valid_cookie:
                return _WATCHED_HTML, f"{base}/users/watched_videos"
            return _LOGIN_REDIRECT_HTML, f"{base}/login"
        if path.startswith("/users/want_watch_videos"):
            if has_valid_cookie:
                return _WANT_HTML, f"{base}/users/want_watch_videos"
            return _LOGIN_REDIRECT_HTML, f"{base}/login"
        if path.startswith("/search"):
            return _SEARCH_HTML, f"{base}/search?q={(params or {}).get('q', '')}"
        if path.startswith("/v/"):
            return _DETAIL_HTML, f"{base}{path}"
        return _HOME_HTML, f"{base}/"

    monkeypatch.setattr(ctrl.transport, "get_site_html", _fake_get_site_html)
    monkeypatch.setattr(ctrl, "_fetch_poster_bytes", lambda _url: b"")
    return requests_log


# ------------------------------------------------------------------ 1. Startup mirror discovery


def test_startup_mirror_discovery_registers_official_mirrors_and_handles_offline_silently(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    startup_payload = {
        "settings": {
            "VERSION": "1.9.44|1",
            "NOTICE": "官方最新备用域名：https://javdb581.com 与 javdb582.com，请勿轻信钓鱼站点",
        }
    }
    api_ok = _RejectingApiClient(startup_payload=startup_payload)
    monkeypatch.setattr(jws_mod, "JavdbApiClient", lambda proxy_getter=None: api_ok)
    monkeypatch.setattr(jws_mod, "JavdbCredentialStore", _FakeCredStore)
    monkeypatch.setattr(jws_mod, "JavdbWebBridge", lambda store, parent=None: _FakeBridge(store, parent))

    page = jws_mod.JavdbSectionPage()
    try:
        assert api_ok.startup_calls == 0
        page.show()
        # Layout-only show() does not trigger unsolicited network calls before on_enter()
        assert api_ok.startup_calls == 0
        page.on_enter()
        assert _wait(
            qapp,
            lambda: api_ok.startup_calls == 1
            and page._controller._startup_worker is None
            and "javdb581.com" in allowed_site_hosts(),
        )
        hosts = allowed_site_hosts()
        assert "javdb581.com" in hosts
        assert "javdb582.com" in hosts
        assert "javdb.com" in hosts
        # Second on_enter does not redundantly re-run startup discovery
        page.on_enter()
        qapp.processEvents()
        assert api_ok.startup_calls == 1
        assert page.auth_panel._last_badge[1] != "err"
    finally:
        _cleanup_page(page, qapp)

    # Offline failure during startup must stay silent without alarming UI errors
    clear_official_mirror_hosts()
    api_offline = _RejectingApiClient(
        startup_error=JavdbApiError("网络连接失败", state=JavdbPageState.NETWORK_ERROR)
    )
    monkeypatch.setattr(jws_mod, "JavdbApiClient", lambda proxy_getter=None: api_offline)
    page_off = jws_mod.JavdbSectionPage()
    try:
        page_off.show()
        page_off.on_enter()
        assert _wait(qapp, lambda: api_offline.startup_calls == 1 and page_off._controller._startup_worker is None)
        assert page_off.auth_panel._last_badge[1] != "err"
        assert "失败" not in page_off.auth_panel.status_label.text()
    finally:
        _cleanup_page(page_off, qapp)


# ------------------------------------------------------------------ 2. UpgradeRequired calm handling


def test_auto_relogin_upgrade_required_shows_calm_prompt_and_skips_when_web_authed(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    saved = SimpleNamespace(
        username="demo_member",
        password="dummy_password",
        device_uuid="dev-uuid-1",
        remember=True,
    )
    upgrade_err = JavdbApiError(
        "官方接口已限制旧版密码直登（需官方客户端校验），请切换至访问令牌或使用内置网页登录",
        state=JavdbPageState.UNAUTHENTICATED,
        action="UpgradeRequired",
        status_code=200,
    )
    api = _RejectingApiClient(login_error=upgrade_err)
    monkeypatch.setattr(jws_mod, "JavdbApiClient", lambda proxy_getter=None: api)
    monkeypatch.setattr(jws_mod, "JavdbCredentialStore", lambda: _FakeCredStore(saved=saved))
    monkeypatch.setattr(jws_mod, "JavdbWebBridge", lambda store, parent=None: _FakeBridge(store, parent))

    page = jws_mod.JavdbSectionPage()
    ctrl = page._controller
    try:
        ctrl._try_auto_relogin()
        assert _wait(qapp, lambda: ctrl._login_worker is None and bool(ctrl._login_note))
        assert len(api.login_calls) == 1

        status_text = page.auth_panel.status_label.text()
        assert "点击登录（支持内置网页 / Cookie）" in status_text
        assert "自动登录失败" not in status_text
        assert "UpgradeRequired" not in status_text
        assert page.auth_panel._last_badge[1] != "err"
        assert not FORBIDDEN_DISCLOSURE_RE.search(status_text)

        # When web-authenticated session is already active, _try_auto_relogin skips password login completely
        ctrl.session_store.set_web_authenticated(True, user_label="demo_web_user")
        ctrl._try_auto_relogin()
        qapp.processEvents()
        assert len(api.login_calls) == 1
        assert ctrl._login_worker is None
    finally:
        _cleanup_page(page, qapp)


# ------------------------------------------------------------------ 3. Built-in Web Login E2E


def test_builtin_web_login_unlocks_search_detail_magnets_watched_want_and_play_with_empty_token(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    register_official_mirror_hosts(["javdb581.com"])
    api = _RejectingApiClient()
    monkeypatch.setattr(jws_mod, "JavdbApiClient", lambda proxy_getter=None: api)
    monkeypatch.setattr(jws_mod, "JavdbCredentialStore", _FakeCredStore)
    monkeypatch.setattr(jws_mod, "JavdbWebBridge", lambda store, parent=None: _FakeBridge(store, parent))

    page = jws_mod.JavdbSectionPage()
    ctrl = page._controller
    html_calls = _install_fake_site_html(ctrl, monkeypatch)

    played: list[tuple[str, str, bool]] = []
    monkeypatch.setattr(
        ctrl.player_host,
        "play_candidate",
        lambda item, cand, **kw: played.append((item.vod_id, cand.url, bool(kw.get("is_preview")))) or True,
    )

    try:
        page.resize(1100, 720)
        page.show()
        qapp.processEvents()

        # Pre-populate a calm _login_note and open a detail page BEFORE web login (unauthenticated)
        ctrl._login_note = "点击登录（支持内置网页 / Cookie）"
        page._open_detail_view("ab123")
        detail = page._detail_page
        assert detail is not None
        assert _wait(qapp, lambda: detail.state == "error" and detail.error_kind == "unauth")

        # User triggers built-in web login -> web_bridge becomes visible
        ctrl._on_web_login_requested()
        qapp.processEvents()
        assert ctrl.web_bridge.open_login_calls == 1
        assert ctrl.web_bridge.isVisibleTo(page)
        assert not ctrl.cinema_splitter.isVisibleTo(page)

        # Bridge completes interactive web login (session cookies + set_web_authenticated + login_succeeded)
        ctrl.session_store.set_site_cookies(
            {"_jdb_session": "web_sess_val", "remember_me_token": "web_rem_val"},
            host="javdb581.com",
        )
        ctrl.session_store.set_web_authenticated(
            True, user_label="demo_web_user", site_base_url="https://javdb581.com"
        )
        ctrl.web_bridge.login_succeeded.emit("demo_web_user")

        # Verify web view hidden, end_login invoked, _login_note cleared, auth badge updated
        assert not ctrl.web_bridge.isVisibleTo(page)
        assert ctrl.cinema_splitter.isVisibleTo(page)
        assert ctrl.web_bridge.end_login_calls >= 1
        assert ctrl._login_note == ""
        assert ctrl.session_store.api_token() == ""
        assert ctrl.session_store.has_web_authenticated_session() is True
        assert page.auth_panel._authenticated is True
        assert page.auth_panel._last_badge == ("已登录", "ok")
        assert page.auth_panel._account_hint == "demo_web_user"

        # Wait for initial post-login catalog reload -> settled status label reflects web session
        assert _wait(qapp, lambda: ctrl._catalog_worker is None)
        assert "已登录（网页会话）" in page.auth_panel.status_label.text()
        assert "demo_web_user" in page.auth_panel.status_label.text()

        # Wait for the open DbDetailPage to auto-reload via JavdbHybridClient HTML + magnets
        assert _wait(qapp, lambda: detail.state == "content")
        detail.set_section_expanded("magnets", True, animate=False)
        assert _wait(qapp, lambda: bool(detail.findChildren(QFrame, "dbDetailMagnetItem")))
        assert len(detail._magnets) == 1
        assert detail._magnets[0].name == "DEMO-101-1080P-SUB.mp4"

        # Play via JavdbHybridClient with api_token == "" -> resolves full HTTPS stream!
        detail.request_play.emit("ab123")
        assert _wait(qapp, lambda: bool(played))
        assert played[-1] == ("ab123", "https://cdn.example.invalid/full/ab123.m3u8", False)
        assert ctrl.session_store.api_token() == ""

        # Test search / watched / want via JavdbHybridClient

        ctrl._on_search_submitted("DEMO")
        assert _wait(
            qapp,
            lambda: ctrl._catalog_worker is None
            and [it.vod_id for it in ctrl.cinema_stage._real_items()] == ["srch01", "srch02"],
        )

        ctrl._on_category_selected("watched")
        assert _wait(
            qapp,
            lambda: ctrl._catalog_worker is None
            and [it.vod_id for it in ctrl.cinema_stage._real_items()] == ["wat01"],
        )

        ctrl._on_category_selected("want")
        assert _wait(
            qapp,
            lambda: ctrl._catalog_worker is None
            and [it.vod_id for it in ctrl.cinema_stage._real_items()] == ["wnt01"],
        )

        # Auth state remains intact after web-HTML catalog loads with api_token == ""
        assert page.auth_panel._authenticated is True
        assert ctrl.session_store.api_token() == ""
        paths_hit = [p for p, _ in html_calls]
        assert "/v/ab123" in paths_hit
        assert "/search" in paths_hit
        assert "/users/watched_videos" in paths_hit
        assert "/users/want_watch_videos" in paths_hit
    finally:
        _cleanup_page(page, qapp)


# ------------------------------------------------------------------ 4. Web login cancelled lifecycle


def test_web_login_cancelled_hides_web_view_and_calls_end_login(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = _RejectingApiClient()
    monkeypatch.setattr(jws_mod, "JavdbApiClient", lambda proxy_getter=None: api)
    monkeypatch.setattr(jws_mod, "JavdbCredentialStore", _FakeCredStore)
    monkeypatch.setattr(jws_mod, "JavdbWebBridge", lambda store, parent=None: _FakeBridge(store, parent))

    page = jws_mod.JavdbSectionPage()
    ctrl = page._controller
    try:
        page.show()
        qapp.processEvents()

        ctrl._on_web_login_requested()
        qapp.processEvents()
        assert ctrl.web_bridge.isVisibleTo(page)
        assert not ctrl.cinema_splitter.isVisibleTo(page)
        assert ctrl.web_bridge.end_login_calls == 0

        # Simulate error state during web login followed by user cancel
        ctrl._on_web_page_state_changed("network_error", "临时加载超时")
        ctrl.web_bridge.login_cancelled.emit()
        qapp.processEvents()

        assert not ctrl.web_bridge.isVisibleTo(page)
        assert ctrl.cinema_splitter.isVisibleTo(page)
        assert ctrl.web_bridge.end_login_calls == 1
        assert page.auth_panel._last_badge[1] != "err"

        # Direct _hide_web_view() also always calls end_login()
        ctrl._hide_web_view()
        assert ctrl.web_bridge.end_login_calls == 2
    finally:
        _cleanup_page(page, qapp)


# ------------------------------------------------------------------ 5. Cookie login mode E2E


def test_cookie_login_dialog_unlocks_catalog_detail_watched_want_and_never_leaks_secrets(
    qapp: QApplication, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    register_official_mirror_hosts(["javdb581.com"])
    api = _RejectingApiClient()
    monkeypatch.setattr(jws_mod, "JavdbApiClient", lambda proxy_getter=None: api)
    monkeypatch.setattr(jws_mod, "JavdbCredentialStore", _FakeCredStore)
    monkeypatch.setattr(jws_mod, "JavdbWebBridge", lambda store, parent=None: _FakeBridge(store, parent))

    page = jws_mod.JavdbSectionPage()
    ctrl = page._controller
    _install_fake_site_html(ctrl, monkeypatch)

    secret_sess = "COOKIE_SECRET_E2E_7788"
    secret_rem = "REMEMBER_SECRET_E2E_9900"
    seen_dialog_kwargs: list[dict[str, Any]] = []

    RealDialog = jld_mod.JavdbLoginDialog

    class _AutoCookieDialog(RealDialog):
        def __init__(self, parent=None, **kwargs) -> None:
            seen_dialog_kwargs.append(dict(kwargs))
            super().__init__(parent, **kwargs)

        def exec(self) -> int:
            self.show()
            self.set_login_mode("cookie")
            self.cookie_input.setPlainText(
                f"Cookie: _jdb_session={secret_sess}; remember_me_token={secret_rem}"
            )
            self._on_confirm()
            assert _wait(qapp, lambda: self.result() == RealDialog.DialogCode.Accepted)
            return int(self.result())

    monkeypatch.setattr(jws_mod, "JavdbLoginDialog", _AutoCookieDialog)

    try:
        page.resize(1100, 720)
        page.show()
        qapp.processEvents()

        ctrl._login_note = "点击登录（支持内置网页 / Cookie）"
        page._open_detail_view("ab123")
        detail = page._detail_page
        assert detail is not None
        assert _wait(qapp, lambda: detail.state == "error")

        with caplog.at_level(logging.DEBUG):
            ctrl._open_login_dialog()

        # _open_login_dialog passed real session & transport to JavdbLoginDialog
        assert seen_dialog_kwargs
        assert seen_dialog_kwargs[-1]["session"] is ctrl.session_store
        assert seen_dialog_kwargs[-1]["transport"] is ctrl.transport

        assert ctrl._login_note == ""
        assert ctrl.session_store.api_token() == ""
        assert ctrl.session_store.has_web_authenticated_session() is True
        assert ctrl.session_store.web_user_label() == "cookie_member"
        assert page.auth_panel._authenticated is True
        assert page.auth_panel._last_badge == ("已登录", "ok")
        assert page.auth_panel._account_hint == "cookie_member"

        # Wait for post-login catalog reload and verify settled status label
        assert _wait(qapp, lambda: ctrl._catalog_worker is None)
        assert "已登录（网页会话）" in page.auth_panel.status_label.text()
        assert "cookie_member" in page.auth_panel.status_label.text()

        # Active detail page reloaded via JavdbHybridClient
        assert _wait(qapp, lambda: detail.state == "content")
        detail.set_section_expanded("magnets", True, animate=False)
        assert _wait(qapp, lambda: bool(detail.findChildren(QFrame, "dbDetailMagnetItem")))

        # Watched & Want tabs work end-to-end with Cookie session
        ctrl._on_category_selected("watched")
        assert _wait(
            qapp,
            lambda: ctrl._catalog_worker is None
            and [it.vod_id for it in ctrl.cinema_stage._real_items()] == ["wat01"],
        )
        ctrl._on_category_selected("want")
        assert _wait(
            qapp,
            lambda: ctrl._catalog_worker is None
            and [it.vod_id for it in ctrl.cinema_stage._real_items()] == ["wnt01"],
        )

        # Raw cookie values NEVER leak into UI status or logs
        log_dump = "\n".join(rec.getMessage() for rec in caplog.records)
        status_dump = page.auth_panel.status_label.text()
        for secret in (secret_sess, secret_rem):
            assert secret not in log_dump
            assert secret not in status_dump
    finally:
        _cleanup_page(page, qapp)


# ------------------------------------------------------------------ 6. Logout resets both API & web session


def test_logout_clears_both_api_token_and_web_authenticated_session(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = _RejectingApiClient()
    monkeypatch.setattr(jws_mod, "JavdbApiClient", lambda proxy_getter=None: api)
    monkeypatch.setattr(jws_mod, "JavdbCredentialStore", _FakeCredStore)
    monkeypatch.setattr(jws_mod, "JavdbWebBridge", lambda store, parent=None: _FakeBridge(store, parent))

    page = jws_mod.JavdbSectionPage()
    ctrl = page._controller
    _install_fake_site_html(ctrl, monkeypatch)
    try:
        page.show()
        qapp.processEvents()

        # Populate both API token and web-authenticated session + cookies + web view open
        ctrl.session_store.set_api_auth("tok-live-99", device_uuid="du-99", account_hint="dual_user")
        api.set_token("tok-live-99")
        ctrl.session_store.set_site_cookies(
            {"_jdb_session": "s_99", "remember_me_token": "r_99"},
            host="javdb581.com",
        )
        ctrl.session_store.set_web_authenticated(
            True, user_label="dual_user", site_base_url="https://javdb581.com"
        )
        ctrl._on_web_login_requested()
        ctrl._login_note = "临时提示"
        assert ctrl.session_store.is_authenticated is True
        assert ctrl.session_store.has_web_authenticated_session() is True

        # Trigger logout
        ctrl._on_logout_requested()
        qapp.processEvents()

        assert ctrl.session_store.api_token() == ""
        assert ctrl.session_store.has_web_authenticated_session() is False
        assert ctrl.session_store.is_authenticated is False
        assert ctrl.session_store.web_user_label() == ""
        assert ctrl.session_store.site_cookies_dict() == {}
        assert api.token == ""
        assert ctrl._login_note == ""
        assert page.auth_panel._authenticated is False
        assert not ctrl.web_bridge.isVisibleTo(page)
        assert ctrl.web_bridge.end_login_calls >= 1
        assert len(ctrl._catalog_cache) == 0
        assert len(ctrl._detail_cache) == 0

        # Private user list tab is locked again after logout
        ctrl._on_category_selected("watched")
        assert _wait(
            qapp,
            lambda: ctrl._catalog_worker is None
            and page.auth_panel._last_badge[0] == "未登录",
        )
    finally:
        _cleanup_page(page, qapp)


# ------------------------------------------------------------------ 7. Legacy page.api_client monkeypatch compatibility


def test_page_api_client_monkeypatch_delegates_cleanly_to_hybrid_and_detail(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(jws_mod, "JavdbCredentialStore", _FakeCredStore)
    monkeypatch.setattr(jws_mod, "JavdbWebBridge", lambda store, parent=None: _FakeBridge(store, parent))

    page = jws_mod.JavdbSectionPage()
    ctrl = page._controller
    calls: list[tuple[str, Any]] = []

    class _CustomStub:
        def __init__(self) -> None:
            self.token = ""
            self.closed = False

        def is_closed(self) -> bool:
            return self.closed

        def set_token(self, tok: str) -> None:
            self.token = str(tok or "")

        def clear_token(self) -> None:
            self.token = ""

        def close(self) -> None:
            self.closed = True

        def search(self, kw: str, page: int = 1, **_kw):
            calls.append(("search", kw))
            return {
                "movies": [
                    {"id": "leg01", "number": "LEG-001", "title": "旧桩兼容测试"}
                ]
            }

        def movie_detail(self, movie_id: str, **_kw):
            calls.append(("movie_detail", movie_id))
            return {"movie": {"id": movie_id, "number": "LEG-001", "title": "旧桩兼容测试"}}

        def movie_magnets(self, movie_id: str, **_kw):
            calls.append(("movie_magnets", movie_id))
            return []

        def movie_reviews(self, movie_id: str, page: int = 1, limit: int = 20, **_kw):
            return []

        def related_lists(self, movie_id: str, **_kw):
            return []

    stub = _CustomStub()
    try:
        page.api_client = stub
        assert ctrl.api_client is stub
        assert ctrl.hybrid_client.api_client is stub

        ctrl._on_search_submitted("LEG")
        assert _wait(
            qapp,
            lambda: ctrl._catalog_worker is None
            and [it.vod_id for it in ctrl.cinema_stage._real_items()] == ["leg01"],
        )
        assert ("search", "LEG") in calls

        page._open_detail_view("leg01")
        detail = page._detail_page
        assert detail is not None
        assert _wait(qapp, lambda: detail.state == "content")
        assert ("movie_detail", "leg01") in calls
    finally:
        _cleanup_page(page, qapp)
