"""Regression coverage for the Studio shortcut and its DB-portal JavDB section page.

Wave C (C2) rewrite: the legacy top-level ``javdbWorkspace`` Dialog became the
``dbJavdbSection`` page inside the ``dbPortal`` overlay (the help gesture now
opens the portal — C1 wiring). All workspace lookups go through the portal /
section page objectNames; the mount seam is
``javdb_workspace._mount_javdb_section`` (formerly ``_add_browser``).
"""
from __future__ import annotations

import time

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject, Qt, Signal
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QPushButton, QWidget


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


class _FakeCredStore:
    """In-memory stand-in for JavdbCredentialStore — no DPAPI, no disk (red line)."""

    def __init__(self) -> None:
        self.saved = None

    def load_credentials(self):
        return self.saved

    def save_credentials(self, username, password, *, device_uuid="", remember=False):
        from types import SimpleNamespace

        self.saved = SimpleNamespace(
            username=username,
            password=password,
            device_uuid=device_uuid,
            remember=remember,
        )

    def forget(self) -> None:
        self.saved = None


@pytest.fixture
def studio(qapp, tmp_path, monkeypatch):
    from cozone.core import settings
    from cozone.gui.studio import db_portal as db_portal_mod
    from cozone.gui.studio import javdb_workspace
    from cozone.gui.studio.db_section import (
        DbSectionProvider,
        register_db_section,
        reset_db_sections,
    )
    from cozone.gui.studio.window import StudioWindow

    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_SKIP_ONBOARDING", "1")
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    monkeypatch.setattr(settings, "app_dir", lambda: tmp_path)
    monkeypatch.setattr("cozone.gui.studio.page_live.probe_channels", lambda *a, **kw: [])
    # Wave C 红线：凭据层全 fake（monkeypatch），绝不触碰真实 DPAPI / 凭据盘
    monkeypatch.setattr(javdb_workspace, "JavdbCredentialStore", _FakeCredStore)
    # v1.1.3：默认表封存了 JavDB 板块；本文件的回归专门覆盖该板块，测试内自行启封注册
    reset_db_sections()
    db_portal_mod.register_default_db_sections()
    register_db_section(
        DbSectionProvider(
            key="javdb",
            title="JavDB",
            icon="film",
            order=10,
            enabled=True,
            factory=lambda portal: javdb_workspace._mount_javdb_section(portal),
        )
    )
    opts = settings.Settings(out_dir=str(tmp_path / "downloads"))
    opts.check_updates = opts.health_probe = False
    window = StudioWindow(opts)
    window.page_cinema._init_load_timer.stop()
    window.show()
    qapp.processEvents()
    try:
        yield window
    finally:
        window.shutdown()
        window.close()
        window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        qapp.processEvents()
        reset_db_sections()
        db_portal_mod.register_default_db_sections()


def test_question_button_has_press_feedback_without_opening_help(studio):
    button = studio.omnibar.help_btn
    idle_icon = button.icon().pixmap(14, 14).toImage()
    QTest.mousePress(button, Qt.LeftButton)
    assert button.isDown()
    assert button.icon().pixmap(14, 14).toImage() != idle_icon
    QTest.mouseRelease(button, Qt.LeftButton)
    assert button.icon().pixmap(14, 14).toImage() == idle_icon
    assert not studio.quick_help.isVisible()
    assert not button.toolTip()


# ------------------------------------------------------------------ portal open/close helpers


def _open_portal_with_section(studio, qapp):
    """Open the DB portal via the portal API; return (portal, section page)."""
    from cozone.gui.studio import db_portal

    db_portal.open_portal(studio)
    qapp.processEvents()
    portals = studio.findChildren(QWidget, "dbPortal")
    pages = studio.findChildren(QWidget, "dbJavdbSection")
    assert portals, "dbPortal overlay did not open"
    assert pages, "dbJavdbSection page did not mount"
    return portals[0], pages[0]


def _close_portal(studio, qapp):
    from cozone.gui.studio import db_portal

    db_portal.close_portal(studio)
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    qapp.processEvents()


def test_four_clicks_open_portal_once_and_keep_f1_help(studio, qapp, monkeypatch):
    # C2: 挂载接缝 monkeypatch（原 _add_browser patch 的等价替换——板块工厂返回 None 拒挂载）
    monkeypatch.setattr(
        "cozone.gui.studio.javdb_workspace._mount_javdb_section", lambda _portal: None
    )
    # 封存后默认落点 聚合视频：同样钉成拒挂载，避免真 page 起网络 worker
    monkeypatch.setattr(
        "cozone.gui.studio.vhub_section.mount_vhub_section", lambda _portal: None
    )
    button = studio.omnibar.help_btn
    for _ in range(3):
        QTest.mouseClick(button, Qt.LeftButton)
    assert not studio.quick_help.isVisible()
    assert not studio.findChildren(QWidget, "dbPortal")
    QTest.mouseClick(button, Qt.LeftButton)  # 第四击（C1 E0 用户口径）打开 DB 门户
    portal, = studio.findChildren(QWidget, "dbPortal")
    assert portal.isVisible()
    for _ in range(4):
        QTest.mouseClick(button, Qt.LeftButton)
    assert studio.findChildren(QWidget, "dbPortal") == [portal]  # open_portal 自带去重

    _close_portal(studio, qapp)
    studio.activateWindow()
    qapp.processEvents()
    QTest.keyClick(studio, Qt.Key_F1)
    assert studio.quick_help.isVisible()


def test_interrupted_click_sequence_expires(studio, qapp, monkeypatch):
    # 并行任务 C1 域方法可能未接线 —— raising=False 稳妥拦截（任务卡约定）
    monkeypatch.setattr(studio, "_open_db_portal", lambda: None, raising=False)
    bar = studio.omnibar
    triggered = []
    bar.help_clicked.connect(lambda: triggered.append(True))
    bar.show()
    try:
        for _ in range(3):
            QTest.mouseClick(bar.help_btn, Qt.LeftButton)
        QTest.qWait(1_100)
        QTest.mouseClick(bar.help_btn, Qt.LeftButton)
        assert not triggered  # 850ms 窗口过期：过期后的单击是新序列第一击
        for _ in range(3):
            QTest.mouseClick(bar.help_btn, Qt.LeftButton)
        assert triggered == [True]  # 新序列累计第四击触发
    finally:
        bar.close()


def test_lite_opens_without_webengine(studio, qapp, monkeypatch):
    import sys

    from cozone.gui.studio.javdb_player_host import JavdbPlayerHost

    monkeypatch.setitem(sys.modules, "PySide6.QtWebEngineCore", None)
    portal, page = _open_portal_with_section(studio, qapp)
    try:
        assert portal.isVisible()
        assert page.isVisible()
        assert page.findChild(QWidget, "javdbPosterGrid") is not None
        assert isinstance(page.player_window.host, JavdbPlayerHost)
        # J6/A12 方案 A：web_bridge headless —— Lite 下不可用，但影院单模式完整可用
        assert page._controller.web_bridge.is_available is False
        assert page.findChild(QPushButton, "javdbLoginAccount") is not None
        assert page.findChild(QPushButton, "javdbImportCookies") is None
    finally:
        _close_portal(studio, qapp)


def test_headless_web_bridge_profile_hardening_and_navigation_guard(studio, qapp, monkeypatch):
    from PySide6.QtCore import QUrl

    engine = pytest.importorskip("PySide6.QtWebEngineWidgets")
    opened = []
    monkeypatch.setattr(engine.QWebEngineView, "load", lambda _, url: opened.append(url.toString()))
    portal, page = _open_portal_with_section(studio, qapp)
    try:
        view = page.findChild(engine.QWebEngineView)
        assert view is not None  # headless bridge 仍构造视图（方案 A 的 HTML 兜底载体）
        # J6：启动 open_login() 已随 browser tab 退役 —— headless 零非自愿导航
        assert opened == []
        assert view.page().profile().isOffTheRecord()
        assert view.page().settings().testAttribute(
            view.page().settings().WebAttribute.PlaybackRequiresUserGesture
        )
        nav = view.page().NavigationType.NavigationTypeLinkClicked
        assert view.page().acceptNavigationRequest(QUrl("https://javdb.com/"), nav, True)
        for url in (
            "https://javdb.com.example.org/",
            "https://user@javdb.com/",
            "https://javdb.com:8443/",
            "http://javdb.com/",
            "file:///C:/Windows/win.ini",
            "magnet:?xt=urn:btih:abc",
        ):
            assert not view.page().acceptNavigationRequest(QUrl(url), nav, True), url
        from PySide6.QtCore import qInstallMessageHandler

        messages = []
        previous = qInstallMessageHandler(lambda _type, _context, text: messages.append(text))
        try:
            level = view.page().JavaScriptConsoleMessageLevel.WarningMessageLevel
            sentinel = "workspace-private-console-sentinel"
            view.page().javaScriptConsoleMessage(level, sentinel, 1, "https://javdb.com/")
        finally:
            qInstallMessageHandler(previous)
        assert not any(sentinel in message for message in messages)
    finally:
        _close_portal(studio, qapp)


def test_workspace_login_home_and_external_browser_use_official_addresses(studio, qapp, monkeypatch):
    from PySide6.QtCore import QUrl

    from cozone.gui.studio import javdb_workspace

    engine = pytest.importorskip("PySide6.QtWebEngineWidgets")
    loaded, launched = [], []
    monkeypatch.setattr(engine.QWebEngineView, "load", lambda _, url: loaded.append(url.toString()))
    monkeypatch.setattr(engine.QWebEngineView, "url", lambda _: QUrl("https://outside.example/video"))
    monkeypatch.setattr(
        javdb_workspace.QDesktopServices, "openUrl", lambda url: launched.append(url.toString()) or True
    )

    class _CancelledLoginDialog(QObject):
        # B4 换绑 seam：模拟用户取消登录（不登录、不导航）
        login_succeeded = Signal(str, str, str)

        def __init__(self, parent=None, *, client, creds=None, device_uuid=""):
            super().__init__(parent)

        def exec(self):  # noqa: N802 - QDialog API
            return 0  # Rejected

    monkeypatch.setattr(javdb_workspace, "JavdbLoginDialog", _CancelledLoginDialog)

    portal, page = _open_portal_with_section(studio, qapp)
    auth = page.auth_panel
    try:
        auth.findChild(QPushButton, "javdbHome").click()  # J6：首页回目录（不再开官方网页）
        auth.findChild(QPushButton, "javdbLoginAccount").click()  # J6：软件内登录入口
        qapp.processEvents()
        # J6：browser tab 退役 + 启动 open_login 删除 —— WebEngine 零导航
        assert loaded == []
        assert launched == []
        auth.findChild(QPushButton, "javdbExternal").click()
        assert launched == ["https://javdb.com/login?locale=en"]
        monkeypatch.setattr(
            engine.QWebEngineView, "url", lambda _: QUrl("https://javdb.com/v/Ab3?session=fixture#part")
        )
        auth.findChild(QPushButton, "javdbExternal").click()
        assert launched[-1] == "https://javdb.com/v/Ab3"
    finally:
        _close_portal(studio, qapp)


def test_successful_web_load_reports_regional_block(studio, qapp, monkeypatch):
    from PySide6.QtCore import QUrl

    engine = pytest.importorskip("PySide6.QtWebEngineWidgets")
    monkeypatch.setattr(engine.QWebEngineView, "load", lambda *_: None)
    monkeypatch.setattr(
        engine.QWebEngineView, "url", lambda _: QUrl("https://javdb.com/login?locale=en")
    )
    portal, page = _open_portal_with_section(studio, qapp)
    view = page.findChild(engine.QWebEngineView)
    queued = []
    monkeypatch.setattr(
        type(view.page()), "runJavaScript", lambda _page, _js, _world, callback: queued.append(callback)
    )
    status = page.findChild(QLabel, "javdbStatus")
    try:
        view.loadFinished.emit(True)
        queued.pop()(True)
        assert "地区限制" in status.text()
        view.loadFinished.emit(True)
        view.loadStarted.emit()
        queued.pop()(True)
        assert "地区限制" not in status.text()
        view.loadFinished.emit(False)
        assert "未能加载" in status.text()
    finally:
        _close_portal(studio, qapp)


def test_close_to_tray_deletes_workspace_session(studio, qapp, monkeypatch):
    from types import SimpleNamespace

    # 板块工厂返回 None（原 _add_browser stub 语义）：只验证门户在托盘关闭路径被清场
    monkeypatch.setattr(
        "cozone.gui.studio.javdb_workspace._mount_javdb_section", lambda _portal: None
    )
    # 封存后默认落点 聚合视频：同样钉成拒挂载，避免真 page 起网络 worker
    monkeypatch.setattr(
        "cozone.gui.studio.vhub_section.mount_vhub_section", lambda _portal: None
    )
    for _ in range(4):
        QTest.mouseClick(studio.omnibar.help_btn, Qt.LeftButton)
    portal, = studio.findChildren(QWidget, "dbPortal")
    assert portal.isVisible()
    monkeypatch.setattr(studio.s, "minimize_to_tray", True)
    with monkeypatch.context() as scoped:
        scoped.setattr(studio, "_tray", SimpleNamespace(isVisible=lambda: True, showMessage=lambda *args: None))
        studio.close()
        qapp.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        assert not studio.isVisible()
        assert not studio._shut
        assert not studio.findChildren(QWidget, "dbPortal")


def _block_live_network(monkeypatch) -> None:
    """Prevent real internet HTTP or DNS traffic during offline workspace regression tests."""
    import ipaddress
    import socket
    import urllib.request
    import requests
    from cozone.core import live_catalog

    def _no_http(*_args, **_kwargs):
        raise RuntimeError("offline test: live HTTP request blocked")

    def _fake_resolve(host: str, port: int, *, deadline=None):
        clean = str(host or "").strip().rstrip(".").lower()
        if not clean or clean == "localhost" or clean.endswith(".local"):
            raise live_catalog.PublicHTTPURLError("blocked local host")
        try:
            ip = ipaddress.ip_address(clean)
            if not ip.is_global:
                raise live_catalog.PublicHTTPURLError("blocked non-public ip")
            addr = (str(ip), port, 0, 0) if ip.version == 6 else (str(ip), port)
            fam = socket.AF_INET6 if ip.version == 6 else socket.AF_INET
            return ((fam, socket.SOCK_STREAM, socket.IPPROTO_TCP, addr),)
        except ValueError:
            pass
        return ((socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, ("93.184.216.34", port)),)

    monkeypatch.setattr(requests.Session, "request", _no_http)
    monkeypatch.setattr(urllib.request, "urlopen", _no_http)
    monkeypatch.setattr(live_catalog, "resolve_public_addresses", _fake_resolve)


@pytest.fixture(autouse=True)
def _offline_by_default(monkeypatch):
    # A11 item 3: offline by guard, not by coincidence - every test in this file
    # (current or future) runs with the requests layer and DNS resolution blocked.
    _block_live_network(monkeypatch)


def _extract_candidate_urls(value) -> list[str]:
    if isinstance(value, str):
        return [value]
    urls: list[str] = []
    direct = getattr(value, "url", None)
    if isinstance(direct, str):
        urls.append(direct)
    for route in getattr(value, "routes", ()) or ():
        for ep in getattr(route, "episodes", ()) or ():
            ep_url = getattr(ep, "url", None)
            if isinstance(ep_url, str):
                urls.append(ep_url)
    return urls


def test_workspace_mounts_cinema_stage_and_player_host_in_full_and_lite(studio, qapp, monkeypatch):
    import sys
    from PySide6.QtWidgets import QTabWidget

    from cozone.gui.studio.javdb_cinema_stage import JavdbCinemaStage
    from cozone.gui.studio.javdb_player_host import JavdbPlayerHost

    engine = pytest.importorskip("PySide6.QtWebEngineWidgets")
    monkeypatch.setattr(engine.QWebEngineView, "load", lambda *_: None)

    # 1. Full build: section page mounts the cinema surface; mode machinery retired (J6)
    portal, page = _open_portal_with_section(studio, qapp)
    try:
        assert page.isVisible()
        assert page.findChild(QTabWidget, "javdbModeTabs") is None  # J6 退役
        assert page.findChild(QWidget, "javdbPosterGrid") is not None
        assert isinstance(page.player_window.host, JavdbPlayerHost)
        assert page.findChild(JavdbCinemaStage) is not None
        # 方案 A：headless bridge 的视图仍存在（HTML 兜底载体），但永不显示
        assert page.findChild(engine.QWebEngineView) is not None
        assert page._controller.web_bridge.isVisible() is False
    finally:
        _close_portal(studio, qapp)

    # 2. Lite build (no QtWebEngineCore): cinema surface still mounts, bridge degrades
    with monkeypatch.context() as lite:
        lite.setitem(sys.modules, "PySide6.QtWebEngineCore", None)
        portal, lite_page = _open_portal_with_section(studio, qapp)
        try:
            assert lite_page.isVisible()
            assert lite_page.findChild(QWidget, "javdbPosterGrid") is not None
            assert isinstance(lite_page.player_window.host, JavdbPlayerHost)
            assert lite_page.findChild(QPushButton, "javdbImportCookies") is None  # J6 退役
            assert lite_page.findChild(QPushButton, "javdbLoginAccount") is not None
            assert lite_page._controller.web_bridge.is_available is False
        finally:
            _close_portal(studio, qapp)


def test_workspace_close_and_tray_cleanup_stops_proxy_and_clears_session(studio, qapp, monkeypatch):
    from types import SimpleNamespace

    from PySide6.QtGui import QPixmap

    from cozone.core.javdb_session import JavdbSessionStore

    portal, page = _open_portal_with_section(studio, qapp)
    ctrl = page._controller
    assert ctrl is not None
    session_store = page.session_store
    assert isinstance(session_store, JavdbSessionStore)
    cinema_stage = page.cinema_stage
    player_host = page.player_host

    session_store.set_cookie(name="_jdb_session", value="fixture-workspace-session-token", domain="javdb.com")
    assert session_store.has_session_cookie()

    poster_cache = cinema_stage._poster_cache
    assert poster_cache._disk is None
    pix = QPixmap(16, 16)
    pix.fill(Qt.black)
    poster_cache.put("https://c0.jdbstatic.com/covers/cleanup-fixture.jpg", pix)
    assert len(poster_cache._data) == 1

    proxy = player_host.player._proxy
    proxy.start()
    assert proxy.port > 0

    try:
        monkeypatch.setattr(studio.s, "minimize_to_tray", True)
        with monkeypatch.context() as scoped:
            scoped.setattr(studio, "_tray", SimpleNamespace(isVisible=lambda: True, showMessage=lambda *args: None))
            studio.close()
            qapp.processEvents()
            QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
            qapp.processEvents()
            assert not studio.isVisible()
            assert not studio._shut
            assert not studio.findChildren(QWidget, "dbPortal")
            assert not studio.findChildren(QWidget, "dbJavdbSection")
            assert not session_store.has_session_cookie()
            assert len(poster_cache._data) == 0
            assert proxy.port == 0
    finally:
        proxy.stop()


class _StubApiClient:
    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.token = ""
        self.device_uuid = ""
        self.closed = False

    def is_closed(self) -> bool:
        return self.closed

    def set_proxy_getter(self, *_args):
        pass

    def set_token(self, token: str) -> None:
        self.token = str(token or "")

    def set_device_uuid(self, uuid: str) -> None:
        self.device_uuid = str(uuid or "")

    def clear_token(self) -> None:
        self.token = ""

    def close(self) -> None:
        self.closed = True

    def login(self, username: str, password: str):
        self.calls.append(("login", username, password))
        return "tok-fixture-1", {"user": {"id": 9}}

    def latest_movies(self, **kwargs):
        self.calls.append(("latest", kwargs.get("type"), kwargs.get("filter_by")))
        return {
            "current_page": 1,
            "movies": [
                {"id": "e8Vr1p", "number": "MDVR-451", "title": "T1", "duration": 72, "release_date": "2026-11-05"},
                {"id": "zz9x", "number": "N-2", "title": "T2", "duration": 61},
            ],
        }

    def search(self, *_args, **_kwargs):
        return {"movies": []}

    def rankings(self, **_kwargs):
        return {"movies": []}

    def review_movies(self, *_args, **_kwargs):
        return {"movies": []}

    def movie_detail(self, movie_id, **_kwargs):
        return {
            "id": movie_id,
            "number": "MDVR-451",
            "title": "T1",
            "duration": 72,
            "summary": "fixture",
            "preview_video_url": "https://tp.spfcas.com/preview/fixture.mp4",
        }

    def play(self, *_args, **_kwargs):
        self.calls.append(("play", "e8Vr1p"))
        return {"url": "https://cdn.example.com/a/index.m3u8"}


class _FakeLoginDialog(QObject):
    """B4 contract mimic: runs client.login itself, persists via creds, then emits."""

    login_succeeded = Signal(str, str, str)

    def __init__(self, parent=None, *, client, creds=None, device_uuid=""):
        super().__init__(parent)
        self.client = client
        self.creds = creds

    def exec(self):  # noqa: N802 - QDialog API
        token, _info = self.client.login("tester", "secret-fixture")
        device_uuid = "uuid-fixture"
        if self.creds is not None:
            self.creds.save_credentials(
                "tester", "secret-fixture", device_uuid=device_uuid, remember=True
            )
        self.login_succeeded.emit(token, device_uuid, "tester")
        return 1  # Accepted


def test_workspace_account_login_via_api_loads_catalog(studio, qapp, monkeypatch):
    """Wave C: javdbLoginAccount → JavdbLoginDialog(B4) → controller pipeline → catalog reload."""
    from cozone.gui.studio import javdb_workspace

    engine = pytest.importorskip("PySide6.QtWebEngineWidgets")
    monkeypatch.setattr(engine.QWebEngineView, "load", lambda *_: None)
    monkeypatch.setattr(javdb_workspace, "JavdbLoginDialog", _FakeLoginDialog)

    portal, page = _open_portal_with_section(studio, qapp)
    ctrl = page._controller
    session_store = page.session_store
    auth = page.auth_panel
    cred_store = ctrl.cred_store
    stub = _StubApiClient()
    ctrl.api_client = stub

    try:
        auth.findChild(QPushButton, "javdbLoginAccount").click()
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            qapp.processEvents()
            if session_store.api_token() == "tok-fixture-1":
                break
            time.sleep(0.02)
        # account token stored in RAM-only session store + client wired
        assert session_store.api_token() == "tok-fixture-1"
        assert stub.token == "tok-fixture-1"
        assert ("login", "tester", "secret-fixture") in stub.calls
        assert auth._authenticated is True
        # B4 对话框 duck-type save（remember 勾选语义）由 fake 凭据层记录
        assert cred_store.saved is not None and cred_store.saved.remember is True
        # post-login catalog reload went through the API client
        real_items: list = []
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            qapp.processEvents()
            real_items = [
                it for it in ctrl.cinema_stage.grid_model._items
                if getattr(it, "key", "") != "__skeleton__"
            ]
            if len(real_items) == 2:
                break
            time.sleep(0.02)
        assert ("latest", "all", "all") in stub.calls
        assert any(call[0] == "latest" for call in stub.calls)
        assert [it.vod_id for it in real_items] == ["e8Vr1p", "zz9x"]
        # logout wipes the RAM token
        auth.findChild(QPushButton, "javdbLogout").click()
        qapp.processEvents()
        assert session_store.api_token() == ""
        assert stub.token == ""
        assert auth._authenticated is False
    finally:
        _close_portal(studio, qapp)


def test_detail_page_mount_and_play_signal_reaches_player(studio, qapp, monkeypatch):
    """Wave C 详情页挂载：封面点击 → DbDetailPage 视图；request_play → player 流水线。"""
    import inspect

    from cozone.gui.studio import javdb_workspace
    from cozone.gui.studio.db_detail_page import DbDetailPage

    engine = pytest.importorskip("PySide6.QtWebEngineWidgets")
    monkeypatch.setattr(engine.QWebEngineView, "load", lambda *_: None)
    monkeypatch.setattr(javdb_workspace, "JavdbLoginDialog", _FakeLoginDialog)

    portal, page = _open_portal_with_section(studio, qapp)
    ctrl = page._controller
    stub = _StubApiClient()
    ctrl.api_client = stub
    ctrl.session_store.set_api_auth("tok-detail-1", device_uuid="du", account_hint="tester")
    # 挂载时的首轮目录走的是真实客户端（离线失败）；换桩后显式刷新触发既有目录流水线
    ctrl._on_refresh_requested()

    # 目录条目到位（封面点击的数据前提；桩客户端即时返回）
    real_items: list = []
    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline:
        qapp.processEvents()
        real_items = [
            it for it in ctrl.cinema_stage.grid_model._items
            if getattr(it, "key", "") != "__skeleton__"
        ]
        if len(real_items) == 2:
            break
        time.sleep(0.02)
    assert real_items

    sig = inspect.signature(ctrl.player_host.play_candidate)
    calls: list[tuple[tuple, dict, dict]] = []

    def _fake_play_candidate(*args, **kwargs):
        bound = sig.bind(*args, **kwargs)
        bound.apply_defaults()
        calls.append((args, kwargs, dict(bound.arguments)))

    monkeypatch.setattr(ctrl.player_host, "play_candidate", _fake_play_candidate)

    try:
        # 封面点击（cinema item_selected）→ 切视图1 并构造 DbDetailPage
        ctrl.cinema_stage.item_selected.emit(real_items[0])
        qapp.processEvents()
        detail_page = page.findChild(DbDetailPage)
        assert detail_page is not None
        assert page.panel_state in ("side", "full")
        assert detail_page.movie_id == "e8Vr1p"

        # request_play → controller 既有 detail+player 流水线（已登录 → 正片）
        detail_page.request_play.emit("e8Vr1p")
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline and not calls:
            qapp.processEvents()
            time.sleep(0.02)
        assert calls, "request_play did not reach the player pipeline"
        _args, kwargs, bound_args = calls[0]
        assert bound_args.get("is_preview", kwargs.get("is_preview")) is False
        observed_urls = [u for val in bound_args.values() for u in _extract_candidate_urls(val)]
        assert "https://cdn.example.com/a/index.m3u8" in observed_urls
        assert ("play", "e8Vr1p") in stub.calls

        # request_preview → 既有预告片播放入口（is_preview=True）
        detail_page.request_preview.emit("https://tp.spfcas.com/preview/fixture.mp4")
        qapp.processEvents()
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline and len(calls) < 2:
            qapp.processEvents()
            time.sleep(0.02)
        assert len(calls) >= 2
        _args, kwargs, bound_args = calls[-1]
        assert bound_args.get("is_preview", kwargs.get("is_preview")) is True
        observed_urls = [u for val in bound_args.values() for u in _extract_candidate_urls(val)]
        assert "https://tp.spfcas.com/preview/fixture.mp4" in observed_urls

        # 详情页返回（返回钮）回视图0
        detail_page.request_close.emit()
        qapp.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        qapp.processEvents()
        assert page.panel_state == "closed"
        assert page._detail_page is None
    finally:
        _close_portal(studio, qapp)


def _assert_no_db_module_phrase(portal) -> None:
    """文案红线：dbPortal 子树无「DB 模块 / DB模块」外显（短语级精确匹配）。"""
    for lbl in portal.findChildren(QLabel):
        text = lbl.text()
        assert "DB 模块" not in text, f"forbidden phrase in label: {text!r}"
        assert "DB模块" not in text, f"forbidden phrase in label: {text!r}"
    for btn in portal.findChildren(QPushButton):
        for text in (btn.text(), btn.toolTip() or ""):
            assert "DB 模块" not in text, f"forbidden phrase in button: {text!r}"
            assert "DB模块" not in text, f"forbidden phrase in button: {text!r}"


def test_portal_copy_has_no_db_module_phrase(studio, qapp, monkeypatch):
    portal, page = _open_portal_with_section(studio, qapp)
    try:
        _assert_no_db_module_phrase(portal)
        # JavDB 品牌字样允许存在（短语级精确匹配不误伤 JavDB）
        assert portal.findChild(QWidget, "dbJavdbSection") is not None
    finally:
        _close_portal(studio, qapp)
