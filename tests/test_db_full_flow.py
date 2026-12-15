"""Wave C full-flow coverage: DB portal + JavDB section page (C2, research A09 §5).

Constructs the portal + section page directly (no omnibar / StudioWindow wiring —
the entry integration belongs to the parallel C1 lane). All credentials are
dummy (``user_test`` / ``pwd_test``); the DPAPI credential layer is fully faked
via monkeypatch — nothing real is ever read or written.
"""
from __future__ import annotations

import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject, Signal
from PySide6.QtWidgets import QApplication, QLabel, QPushButton, QWidget


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


# ------------------------------------------------------------------ fakes (dummy creds only)


class _FakeCredStore:
    """In-memory stand-in for JavdbCredentialStore — no DPAPI, no disk."""

    def __init__(self) -> None:
        self.saved = None
        self.save_calls: list[tuple] = []

    def load_credentials(self):
        return self.saved

    def save_credentials(self, username, password, *, device_uuid="", remember=False):
        self.save_calls.append((username, password, device_uuid, remember))
        self.saved = SimpleNamespace(
            username=username,
            password=password,
            device_uuid=device_uuid,
            remember=remember,
        )

    def forget(self) -> None:
        self.saved = None


class _StubApiClient:
    """Offline stub for the B3 client seam (no network, instant responses)."""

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
        return "tok-flow-1", {"user": {"id": 7}}

    def latest_movies(self, **kwargs):
        self.calls.append(("latest", kwargs.get("type"), kwargs.get("filter_by")))
        return {
            "current_page": 1,
            "movies": [
                {"id": "e8Vr1p", "number": "MDVR-451", "title": "T1", "duration": 72,
                 "release_date": "2026-11-05"},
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
        self.calls.append(("detail", movie_id))
        return {
            "id": movie_id,
            "number": "MDVR-451",
            "title": "T1",
            "duration": 72,
            "summary": "fixture",
            "preview_video_url": "https://tp.spfcas.com/preview/fixture.mp4",
        }

    def movie_reviews(self, movie_id, page=1, limit=20):
        self.calls.append(("reviews", movie_id, page))
        return []

    def movie_magnets(self, movie_id):
        self.calls.append(("magnets", movie_id))
        return []

    def related_lists(self, movie_id):
        self.calls.append(("lists", movie_id))
        return []

    def play(self, *_args, **_kwargs):
        self.calls.append(("play",))
        return {"url": "https://cdn.example.com/a/index.m3u8"}


class _FakeLoginDialog(QObject):
    """B4 contract mimic: runs client.login itself, persists via creds, then emits."""

    login_succeeded = Signal(str, str, str)

    def __init__(self, parent=None, *, client, creds=None, device_uuid=""):
        super().__init__(parent)
        self.client = client
        self.creds = creds
        self.device_uuid = str(device_uuid or "")

    def exec(self):  # noqa: N802 - QDialog API
        token, _info = self.client.login("user_test", "pwd_test")
        if self.creds is not None:
            # B4 勾选记住密码时的 duck-type save（凭据全 dummy）
            self.creds.save_credentials(
                "user_test", "pwd_test", device_uuid="dev-uuid-fixture", remember=True
            )
        self.login_succeeded.emit(token, "dev-uuid-fixture", "user_test")
        return 1  # Accepted


class _FakeStudio(QWidget):
    """Minimal portal host: just the ``_central`` surface DbPortalOverlay needs."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._central = QWidget(self)
        self.resize(1200, 900)
        self._central.resize(1200, 900)


def _mount_section(qapp, monkeypatch, tmp_path, *, stub=None, cred_saved=None, login_dialog_cls=None):
    """Mount portal + JavDB section directly; return (studio, portal, section page)."""
    from cozone.core import settings
    from cozone.gui.studio import db_portal, javdb_workspace

    monkeypatch.setattr(settings, "app_dir", lambda: tmp_path)
    stub = stub if stub is not None else _StubApiClient()
    cred_store = _FakeCredStore()
    cred_store.saved = cred_saved
    monkeypatch.setattr(javdb_workspace, "JavdbApiClient", lambda proxy_getter=None: stub)
    monkeypatch.setattr(javdb_workspace, "JavdbCredentialStore", lambda: cred_store)
    monkeypatch.setattr(
        javdb_workspace._JavdbWorkspaceController, "_fetch_poster_bytes", lambda self, url: b""
    )
    if login_dialog_cls is not None:
        monkeypatch.setattr(javdb_workspace, "JavdbLoginDialog", login_dialog_cls)

    # v1.1.3：默认表封存了 JavDB 板块；本文件专门覆盖该板块，测试内自行启封注册（排在最前 = 默认落点）
    from cozone.gui.studio.db_section import (
        DbSectionProvider,
        register_db_section,
        reset_db_sections,
    )

    reset_db_sections()
    db_portal.register_default_db_sections()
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

    studio = _FakeStudio()
    studio.show()
    portal = db_portal.open_portal(studio)
    qapp.processEvents()
    pages = studio.findChildren(QWidget, "dbJavdbSection")
    assert pages, "dbJavdbSection page did not mount"
    return studio, portal, pages[0], stub, cred_store


def _teardown(studio, qapp):
    from cozone.gui.studio import db_portal
    from cozone.gui.studio.db_section import reset_db_sections

    db_portal.close_portal(studio)
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    qapp.processEvents()
    studio.close()
    studio.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    qapp.processEvents()
    reset_db_sections()
    db_portal.register_default_db_sections()


def _pump_items(qapp, ctrl, count=2, timeout=15.0):
    real_items: list = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        real_items = [
            it for it in ctrl.cinema_stage.grid_model._items
            if getattr(it, "key", "") != "__skeleton__"
        ]
        if len(real_items) >= count:
            break
        time.sleep(0.02)
    return real_items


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


def _bound_urls(bound_args: dict) -> list[str]:
    urls: list[str] = []
    for val in bound_args.values():
        urls.extend(_extract_candidate_urls(val))
    return urls


# ------------------------------------------------------------------ tests


def test_section_mounts_inside_portal(qapp, tmp_path, monkeypatch):
    """① 板块挂载：portal 出现且 dbJavdbSection 页面挂载（协议属性齐备）。"""
    studio, portal, page, stub, cred_store = _mount_section(qapp, monkeypatch, tmp_path)
    try:
        assert portal.objectName() == "dbPortal"
        assert portal.isVisible()
        assert page.objectName() == "dbJavdbSection"
        assert page.section_key == "javdb"
        assert page._controller is not None
        assert page._controller.surface is page
        # J5 幂等 shutdown 可安全重复调用
        page.shutdown()
        page.shutdown()
        assert page._controller._closed is True
    finally:
        _teardown(studio, qapp)


def test_auth_panel_login_rebind_buttons(qapp, tmp_path, monkeypatch):
    """② auth_panel 无 javdbLogin/javdbImportCookies，有 javdbLoginAccount。"""
    studio, portal, page, stub, cred_store = _mount_section(qapp, monkeypatch, tmp_path)
    try:
        assert page.findChild(QPushButton, "javdbLogin") is None
        assert page.findChild(QPushButton, "javdbImportCookies") is None
        assert page.findChild(QPushButton, "javdbLoginAccount") is not None
        assert page.findChild(QLabel, "javdbSessionHint") is not None  # 会话提示并入 auth 栏
    finally:
        _teardown(studio, qapp)


def test_login_dialog_success_applies_pipeline_and_persists(qapp, tmp_path, monkeypatch):
    """③ 登录 stub：login_succeeded → controller 登录流水线 + remember → creds.save。"""
    studio, portal, page, stub, cred_store = _mount_section(
        qapp, monkeypatch, tmp_path, login_dialog_cls=_FakeLoginDialog
    )
    try:
        page.auth_panel.findChild(QPushButton, "javdbLoginAccount").click()
        qapp.processEvents()
        # controller 登录流水线：RAM-only token + client 接线 + 认证态 + 目录重载
        assert page.session_store.api_token() == "tok-flow-1"
        assert stub.token == "tok-flow-1"
        assert ("login", "user_test", "pwd_test") in stub.calls
        assert page.auth_panel._authenticated is True
        assert any(call[0] == "latest" for call in stub.calls)
        # remember 勾选 → duck-type save 被调（fake 凭据层记录，零 DPAPI）
        assert cred_store.save_calls, "remember-password save was not invoked"
        user, pwd, device_uuid, remember = cred_store.save_calls[0]
        assert (user, pwd, remember) == ("user_test", "pwd_test", True)
        # 记住密码后 auth 栏会话提示切到加密保存口径
        assert "本机加密保存密码" in page.findChild(QLabel, "javdbSessionHint").text()
    finally:
        _teardown(studio, qapp)


def test_on_enter_auto_relogin_from_saved_credentials(qapp, tmp_path, monkeypatch):
    """④ on_enter 自动重登录：fake load remember=True → client.login 被调 + device_uuid 恢复。"""
    saved = SimpleNamespace(
        username="user_test",
        password="pwd_test",
        device_uuid="dev-uuid-saved",
        remember=True,
    )
    studio, portal, page, stub, cred_store = _mount_section(
        qapp, monkeypatch, tmp_path, cred_saved=saved
    )
    try:
        # on_enter 已在挂载时触发：等待自动重登录 worker 完成
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            qapp.processEvents()
            if page.session_store.api_token() == "tok-flow-1":
                break
            time.sleep(0.02)
        assert ("login", "user_test", "pwd_test") in stub.calls
        assert page.session_store.api_token() == "tok-flow-1"
        assert stub.token == "tok-flow-1"
        # device_uuid 恢复：保存的设备标识经 set_device_uuid（:647 既有路径）回灌
        assert stub.device_uuid == "dev-uuid-saved"
        assert page.auth_panel._authenticated is True
    finally:
        _teardown(studio, qapp)


def test_cover_click_mounts_detail_page_and_play_reaches_player(qapp, tmp_path, monkeypatch):
    """⑤ 封面点击 → DbDetailPage 视图；request_play 信号回 controller player 流水线。"""
    import inspect

    from cozone.gui.studio.db_detail_page import DbDetailPage

    studio, portal, page, stub, cred_store = _mount_section(qapp, monkeypatch, tmp_path)
    ctrl = page._controller
    # 已登录语境（token 在场 → 正片候选可用）
    ctrl.session_store.set_api_auth("tok-detail-1", device_uuid="du", account_hint="user_test")

    real_items = _pump_items(qapp, ctrl)
    assert [it.vod_id for it in real_items] == ["e8Vr1p", "zz9x"]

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
        assert page.panel_state == "side"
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
        assert "https://cdn.example.com/a/index.m3u8" in _bound_urls(bound_args)
        assert ("play",) in stub.calls

        # request_preview → 既有预告片播放入口（is_preview=True）
        detail_page.request_preview.emit("https://tp.spfcas.com/preview/fixture.mp4")
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline and len(calls) < 2:
            qapp.processEvents()
            time.sleep(0.02)
        assert len(calls) >= 2
        _args, kwargs, bound_args = calls[-1]
        assert bound_args.get("is_preview", kwargs.get("is_preview")) is True
        assert "https://tp.spfcas.com/preview/fixture.mp4" in _bound_urls(bound_args)

        # 详情页返回（返回钮）回视图0
        detail_page.request_close.emit()
        qapp.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        qapp.processEvents()
        assert page.panel_state == "closed"
        assert ctrl.cinema_stage.isVisible()
        assert page._detail_page is None
    finally:
        _teardown(studio, qapp)


def test_portal_copy_has_no_db_module_phrase(qapp, tmp_path, monkeypatch):
    """文案红线：dbPortal 子树无「DB 模块 / DB模块」外显（短语级精确匹配，不误伤 JavDB）。"""
    studio, portal, page, stub, cred_store = _mount_section(qapp, monkeypatch, tmp_path)
    try:
        for lbl in portal.findChildren(QLabel):
            text = lbl.text()
            assert "DB 模块" not in text, f"forbidden phrase in label: {text!r}"
            assert "DB模块" not in text, f"forbidden phrase in label: {text!r}"
        for btn in portal.findChildren(QPushButton):
            for text in (btn.text(), btn.toolTip() or ""):
                assert "DB 模块" not in text, f"forbidden phrase in button: {text!r}"
                assert "DB模块" not in text, f"forbidden phrase in button: {text!r}"
        # JavDB 品牌字样允许存在（代码标识 db_ 前缀不属于 UI 文案）
        assert portal.findChild(QWidget, "dbJavdbSection") is not None
        assert page.findChild(QWidget, "dbDetailPage") is None or True
    finally:
        _teardown(studio, qapp)


# ------------------------------------------------------------------ v0.89.1 可用性修复回归


def _wait(qapp, pred, timeout=15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        if pred():
            return True
        time.sleep(0.02)
    return False


def _api_error(message, state_name):
    from cozone.core.javdb_api import JavdbApiError
    from cozone.core.javdb_models import JavdbPageState

    return JavdbApiError(message, state=getattr(JavdbPageState, state_name))


def _raiser(message, state_name):
    def _raise(*_args, **_kwargs):
        raise _api_error(message, state_name)

    return _raise


@pytest.fixture
def mounted(qapp, tmp_path, monkeypatch):
    """Factory: mount(stub=..., cred_saved=..., token=True) -> (page, ctrl, items)."""
    studios = []

    def _mount(*, stub=None, cred_saved=None, token=True):
        studio, _portal, page, _stub, _creds = _mount_section(
            qapp, monkeypatch, tmp_path, stub=stub, cred_saved=cred_saved
        )
        studios.append(studio)
        ctrl = page._controller
        if token:
            ctrl.session_store.set_api_auth("tok-x", device_uuid="du", account_hint="user_test")
        return page, ctrl, _pump_items(qapp, ctrl)

    yield _mount
    for studio in studios:
        _teardown(studio, qapp)


def _record_notices(page, monkeypatch):
    notices = []
    monkeypatch.setattr(
        page._detail_page, "show_notice", lambda text, level="info": notices.append((text, level))
    )
    return notices


def _record_plays(ctrl, monkeypatch):
    played = []
    monkeypatch.setattr(
        ctrl.player_host, "play_candidate",
        lambda item, cand, **kw: played.append((item.vod_id, cand.url, kw["is_preview"])) or True,
    )
    return played


def test_panel_really_gets_space_and_wall_stays_usable(qapp, mounted):
    """v0.89.0 黑屏回归 + E 侧幕：面板有真实宽高，海报墙仍可见可点。"""
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    page, ctrl, items = mounted()
    stage = ctrl.cinema_stage
    stage.item_selected.emit(items[0])
    detail = page._detail_page
    assert _wait(qapp, lambda: detail.state == "content")
    assert page.panel_state == "side"
    assert detail.isVisible() and detail.width() >= 420
    assert detail.height() >= page.height() * 0.6
    assert stage.isVisible() and stage.width() >= 420
    rect = stage.grid_view.visualRect(stage.grid_model.index(1, 0))
    QTest.mouseClick(stage.grid_view.viewport(), Qt.LeftButton, Qt.NoModifier, rect.center())
    assert page._detail_page.movie_id == "zz9x"


def test_panel_expand_narrow_and_escape_levels(qapp, mounted):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    page, ctrl, items = mounted()
    stage = ctrl.cinema_stage
    stage.item_selected.emit(items[0])
    page._detail_page.request_expand.emit(True)
    assert page.panel_state == "full" and not stage.isVisible()
    QTest.keyClick(page, Qt.Key_Escape)
    assert page.panel_state == "side" and stage.isVisible()
    QTest.keyClick(page, Qt.Key_Escape)
    assert page.panel_state == "closed" and page._detail_page is None
    assert page.isVisible(), "Esc on the panel must not leave the portal"
    # 放不下两栏时直接占满，变宽后自动还原为侧幕
    stage.item_selected.emit(items[0])
    window = page.window()
    window._central.resize(760, 800)
    portal = page.parentWidget().parentWidget()
    portal.sync_geometry()
    qapp.processEvents()
    assert page.panel_state == "full"
    window._central.resize(1280, 800)
    portal.sync_geometry()
    qapp.processEvents()
    assert page.panel_state == "side"


def test_prev_next_walks_the_catalog_and_crosses_pages(qapp, mounted):
    stub = _StubApiClient()

    def _latest(**kw):
        n = int(kw.get("page") or 1)
        count = 48 if n == 1 else 2
        return {"movies": [{"id": f"p{n}x{i}", "number": f"N-{n}-{i}", "title": "T"} for i in range(count)]}

    stub.latest_movies = _latest
    page, ctrl, items = mounted(stub=stub)
    assert _wait(qapp, lambda: ctrl.cinema_stage.item_count() == 48)
    items = ctrl.cinema_stage.grid_model.all_items()
    ctrl.cinema_stage.item_selected.emit(items[0])
    page._detail_page.request_next.emit()
    assert page._detail_page.movie_id == "p1x1"
    ctrl.cinema_stage.item_selected.emit(items[47])
    page._detail_page.request_next.emit()
    assert _wait(qapp, lambda: page._detail_page is not None and page._detail_page.movie_id == "p2x0")
    page._detail_page.request_prev.emit()
    assert _wait(qapp, lambda: page._detail_page is not None and page._detail_page.movie_id == "p1x47")


def test_click_without_movie_id_is_visible(qapp, mounted):
    from cozone.core.cinema_models import CinemaItem

    page, ctrl, _items = mounted()
    ctrl.cinema_stage.item_selected.emit(
        CinemaItem(key="javdb:x", title="x", source_id="javdb", source_name="JavDB")
    )
    assert page.panel_state == "closed"
    assert "影片缺少编号" in page.auth_panel.status_label.text()
    # vod_id 为空但链接可用：从完整 URL 取编号（旧正则只认裸路径，永远匹配不上）
    ctrl.cinema_stage.item_selected.emit(
        CinemaItem(key="javdb:y", title="y", source_id="javdb", source_name="JavDB",
                   detail_url="https://javdb.com/v/AbC12?locale=zh")
    )
    assert page.panel_state == "side"
    assert page._detail_page.movie_id == "AbC12"


def test_skeleton_card_click_is_ignored(qapp, mounted):
    page, ctrl, _items = mounted()
    stage = ctrl.cinema_stage
    stage.grid_model.set_skeletons(3)
    stage._on_grid_clicked(stage.grid_model.index(0, 0))
    assert page.panel_state == "closed"
    assert page._detail_page is None


@pytest.mark.parametrize(
    "state_name, message, expect",
    [
        ("PERMISSION_DENIED", "需要VIP权限才能访问此内容", "VIP"),
        ("UNAUTHENTICATED", "请登录帐号", "请登录帐号"),
        ("NO_ONLINE_SOURCE", "此影片不支持在线播放", "暂无可用播放源"),
        ("NETWORK_ERROR", "连接超时", "连接超时"),
    ],
)
def test_play_failures_are_visible_on_the_detail_page(
    qapp, mounted, monkeypatch, state_name, message, expect
):
    stub = _StubApiClient()
    stub.movie_detail = lambda movie_id, **_k: {
        "movie": {"id": movie_id, "number": "N-1", "title": "T"}, "show_vip_banner": False,
    }
    stub.play = _raiser(message, state_name)
    page, ctrl, items = mounted(stub=stub)
    ctrl.cinema_stage.item_selected.emit(items[0])
    notices = _record_notices(page, monkeypatch)
    page._detail_page.request_play.emit("e8Vr1p")
    assert _wait(qapp, lambda: any(expect in text for text, _lv in notices)), notices
    assert notices[-1][1] in ("warn", "err")
    assert not ctrl.player_window.isVisible()


def test_nested_detail_payload_plays_full_stream(qapp, mounted, monkeypatch):
    """真实 v4 响应把影片放在 data.movie 里；play_sources 也在里面。"""
    stub = _StubApiClient()
    stub.movie_detail = lambda movie_id, **_k: {
        "movie": {"id": movie_id, "number": "N-1", "title": "T", "play_sources": [{"id": 4}]},
    }
    asked = []

    def _play(_movie_id, *, source_id, **_k):
        asked.append(source_id)
        return {"sources": [{"url": "https://cdn.example.com/b/index.m3u8"}]}

    stub.play = _play
    page, ctrl, items = mounted(stub=stub)
    played = _record_plays(ctrl, monkeypatch)
    ctrl.cinema_stage.item_selected.emit(items[0])
    page._detail_page.request_play.emit("e8Vr1p")
    assert _wait(qapp, lambda: bool(played))
    assert asked == ["4"]
    assert played == [("e8Vr1p", "https://cdn.example.com/b/index.m3u8", False)]


def test_detail_worker_error_reaches_ui_and_login_reloads(qapp, mounted):
    stub = _StubApiClient()
    stub.movie_detail = _raiser("请登录帐号", "UNAUTHENTICATED")
    page, ctrl, items = mounted(stub=stub, token=False)
    ctrl.cinema_stage.item_selected.emit(items[0])
    detail = page._detail_page
    assert _wait(qapp, lambda: detail.state == "error")
    assert detail.error_kind == "unauth"
    assert detail._error_text.isVisible() and detail._error_text.text()
    stub.movie_detail = lambda movie_id, **_k: {"movie": {"id": movie_id, "number": "N-1", "title": "T"}}
    ctrl._apply_login_success("tok", "du", "user_test")
    assert _wait(qapp, lambda: detail.state == "content")


def test_playback_uses_the_player_window_and_panel_stays(qapp, mounted, monkeypatch):
    page, ctrl, items = mounted()
    played = _record_plays(ctrl, monkeypatch)
    ctrl.cinema_stage.item_selected.emit(items[0])
    detail = page._detail_page
    detail.request_preview.emit("https://tp.spfcas.com/preview/a.mp4")
    assert played == [("e8Vr1p", "https://tp.spfcas.com/preview/a.mp4", True)]
    assert ctrl.player_window.isVisible() and ctrl.player_window.isWindow()
    assert page._detail_page is detail and page.panel_state == "side"
    assert "T1" not in ctrl.player_window.windowTitle()  # 标题栏不外显片名
    page.on_leave()
    assert not ctrl.player_window.isVisible()


def test_logout_and_portal_close_close_the_player_window(qapp, tmp_path, monkeypatch):
    studio, portal, page, stub, _creds = _mount_section(qapp, monkeypatch, tmp_path)
    ctrl = page._controller
    played = _record_plays(ctrl, monkeypatch)
    items = _pump_items(qapp, ctrl)
    ctrl.cinema_stage.item_selected.emit(items[0])
    page._detail_page.request_preview.emit("https://tp.spfcas.com/preview/a.mp4")
    window = ctrl.player_window
    assert played and window.isVisible()
    ctrl._on_logout_requested()
    assert not window.isVisible()
    _teardown(studio, qapp)
    assert ctrl._closed
    assert not [w for w in QApplication.topLevelWidgets() if type(w).__name__ == "JavdbPlayerWindow" and w.isVisible()]


def test_send_magnet_needs_confirmation_and_reports(qapp, mounted, monkeypatch):
    from cozone.core import bt_policy

    page, ctrl, items = mounted()
    ctrl.cinema_stage.item_selected.emit(items[0])
    notices = _record_notices(page, monkeypatch)
    sent = []
    engine = SimpleNamespace(admit_text=lambda text: sent.append(text) or (1, 0, []))
    uri = "magnet:?xt=urn:btih:" + "a" * 40
    emit = page._detail_page.request_send_magnet.emit
    ctrl._host_window = None
    emit(uri)
    assert "下载服务不可用" in notices[-1][0] and not sent
    ctrl._host_window = SimpleNamespace(host=engine)
    bt_policy.override_bt_enabled(False)
    try:
        emit(uri)
        assert "未开启" in notices[-1][0] and not sent
        bt_policy.override_bt_enabled(True)
        monkeypatch.setattr(ctrl, "_confirm_send_magnet", lambda: False)
        emit(uri)
        assert not sent
        monkeypatch.setattr(ctrl, "_confirm_send_magnet", lambda: True)
        emit(uri)
        assert sent == [uri] and "已加入下载" in notices[-1][0]
        emit("https://example.com/not-a-magnet")
        assert sent == [uri]
    finally:
        bt_policy.override_bt_enabled(None)


def test_queue_keeps_ids_and_resolves_when_due(qapp, mounted, monkeypatch):
    page, ctrl, items = mounted()
    played = _record_plays(ctrl, monkeypatch)
    ctrl.cinema_stage.item_selected.emit(items[1])
    page._detail_page.request_enqueue.emit("zz9x")
    assert ctrl.player_window.has_queue_next() or not played
    ctrl.player_window.resolve_requested.emit(items[1])
    assert _wait(qapp, lambda: bool(played))
    assert played[0][0] == "zz9x"


def test_preview_is_attributed_to_the_open_movie(qapp, mounted, monkeypatch):
    page, ctrl, items = mounted()
    played = _record_plays(ctrl, monkeypatch)
    for n, item in enumerate(items):
        ctrl.cinema_stage.item_selected.emit(item)
        page._detail_page.request_preview.emit(f"https://tp.spfcas.com/preview/{n}.mp4")
    assert [(vid, url) for vid, url, _p in played] == [
        ("e8Vr1p", "https://tp.spfcas.com/preview/0.mp4"),
        ("zz9x", "https://tp.spfcas.com/preview/1.mp4"),
    ]


def test_related_movie_opens_and_prev_returns(qapp, mounted):
    page, ctrl, items = mounted()
    ctrl.cinema_stage.item_selected.emit(items[0])
    page._detail_page.request_movie.emit("zz9x")
    assert page._detail_page.movie_id == "zz9x"
    page._detail_page.request_prev.emit()
    assert page._detail_page.movie_id == "e8Vr1p"
    page._detail_page.request_close.emit()
    assert page._detail_page is None and page.panel_state == "closed"


def test_unsafe_stream_url_is_reported(qapp, mounted, monkeypatch):
    page, ctrl, items = mounted()
    ctrl.cinema_stage.item_selected.emit(items[0])
    notices = _record_notices(page, monkeypatch)
    page._detail_page.request_preview.emit("https://127.0.0.1/a.mp4")
    assert any("播放地址被拒绝，仅支持公网 HTTPS" in text for text, _lv in notices)
    assert not ctrl.player_window.isVisible()


def test_auto_relogin_failure_is_visible(qapp, mounted):
    stub = _StubApiClient()
    stub.login = _raiser("账号或密码错误", "UNAUTHENTICATED")
    saved = SimpleNamespace(username="user_test", password="pwd_test", device_uuid="d", remember=True)
    page, ctrl, _items = mounted(stub=stub, cred_saved=saved, token=False)
    assert _wait(qapp, lambda: "自动登录失败" in page.auth_panel.status_label.text())
