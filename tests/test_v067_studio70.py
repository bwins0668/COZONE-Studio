"""Studio 7.0 product contracts: dialogs, federated search and compact controls."""
from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import QColor, QGuiApplication, QImage
from PySide6.QtWidgets import QDialog, QLabel, QLineEdit, QScrollArea, QWidget

from cozone.core import settings as S
from tests import qt_helpers


@pytest.fixture(scope="module")
def app(request):
    return qt_helpers.qapp(request)


def _flush(app):
    for _ in range(6):
        app.processEvents()


@pytest.fixture
def studio(app, tmp_path, monkeypatch):
    from cozone.gui.studio.window import StudioWindow

    monkeypatch.setattr(S, "app_dir", lambda: tmp_path)
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    settings = S.Settings(out_dir=str(tmp_path / "downloads"))
    settings.check_updates = settings.health_probe = settings.minimize_to_tray = False
    settings.onboarding_state = "done"
    settings.motion_mode = "reduced"
    win = StudioWindow(settings)
    win.resize(1280, 820)
    win.show()
    _flush(app)
    yield win
    win.shutdown()
    win.close()
    win.deleteLater()
    _flush(app)
    qt_helpers.flush_deferred_deletes()


def test_confirm_safe_default_and_accept_reject(app):
    from cozone.gui.studio.widgets import StudioConfirmDialog, StudioDialogHeader

    dlg = StudioConfirmDialog(None, "删除确认", "<b>原始文件</b>", danger=True)
    try:
        assert dlg.objectName() == "ogStudioModal"
        assert len(dlg.findChildren(StudioDialogHeader)) == 1
        assert dlg.cancel_btn.isDefault() and not dlg.ok_btn.isDefault()
        body = next(label for label in dlg.findChildren(QLabel) if label.text() == "<b>原始文件</b>")
        assert body.textFormat() == Qt.PlainText
        dlg.ok_btn.click()
        assert dlg.result() == QDialog.Accepted
        dlg.cancel_btn.click()
        assert dlg.result() == QDialog.Rejected
    finally:
        dlg.deleteLater()


@pytest.mark.parametrize("password_mode", [False, True])
def test_prompt_password_reveal_roundtrip_and_value(app, password_mode):
    from cozone.gui.studio.widgets import StudioPromptDialog

    dlg = StudioPromptDialog(None, "输入密码", "压缩包密码", text="secret&<>123", password_mode=password_mode)
    try:
        assert dlg.objectName() == "ogStudioModal"
        assert dlg.value_text() == "secret&<>123"
        if password_mode:
            assert dlg.edit.echoMode() == QLineEdit.Password
            dlg._reveal_btn.click()
            assert dlg.edit.echoMode() == QLineEdit.Normal
            assert dlg._reveal_btn.text() == "隐藏"
            dlg._reveal_btn.click()
            assert dlg.edit.echoMode() == QLineEdit.Password
            assert dlg._reveal_btn.text() == "显示"
            assert dlg.value_text() == "secret&<>123"
        else:
            assert dlg.edit.echoMode() == QLineEdit.Normal
            assert dlg._reveal_btn is None
        dlg.edit.setText("changed")
        dlg.edit.returnPressed.emit()
        assert dlg.result() == QDialog.Accepted and dlg.value_text() == "changed"
        dlg.cancel_btn.click()
        assert dlg.result() == QDialog.Rejected
    finally:
        dlg.deleteLater()


@pytest.mark.parametrize("level,role", [("ok", "ok"), ("info", "accent"), ("warning", "warn"), ("error", "err")])
def test_alert_levels_and_long_plaintext_scroll(app, level, role):
    from cozone.gui.studio.widgets import StatusBadge, StudioAlertDialog

    message = "<script>literal text</script>\n" * 30
    dlg = StudioAlertDialog(None, "诊断结果", message, level=level)
    try:
        assert dlg.objectName() == "ogStudioModal"
        assert dlg.findChildren(StatusBadge)[0]._role == role
        scroll = dlg.findChild(QScrollArea)
        assert scroll is not None and scroll.maximumHeight() <= 240
        label = next(child for child in scroll.findChildren(QLabel) if "<script>" in child.text())
        assert label.textFormat() == Qt.PlainText and label.wordWrap()
        dlg.ok_btn.click()
        assert dlg.result() == QDialog.Accepted
    finally:
        dlg.deleteLater()


def test_p1_reachable_dialogs_share_modal_chrome_and_qr_copy(app, fresh_appdata):
    from cozone.gui.aggregation_sources_dialog import _SourceForm
    from cozone.gui.bt_notice import BtNoticeDialog
    from cozone.gui.login_dialog import LoginManager, ManualLoginDialog
    from cozone.gui.resource_qr_dialog import ResourceQrDialog
    from cozone.gui.resource_sources_dialog import _AddBtFeedDialog
    from cozone.gui.studio.widgets import StudioDialogHeader

    settings = S.Settings()
    qr = ResourceQrDialog("https://example.org/resource?a=1&b=2")
    dialogs = [BtNoticeDialog(settings), qr, _AddBtFeedDialog(),
               ManualLoginDialog("youtube", settings=settings),
               ManualLoginDialog("pan123", settings=settings), LoginManager(settings=settings),
               _SourceForm(None, kind="music")]
    try:
        for dlg in dialogs:
            assert dlg.objectName() == "ogStudioModal", type(dlg).__name__
            headers = dlg.findChildren(StudioDialogHeader)
            assert len(headers) == 1, type(dlg).__name__
            assert headers[0].title_lbl.textFormat() == Qt.PlainText
        qr.copy_button.click()
        assert QGuiApplication.clipboard().text() == qr.text
    finally:
        for dlg in dialogs:
            dlg.close()
            dlg.deleteLater()
        _flush(app)


def test_web_login_chrome_without_starting_webengine(app, fresh_appdata, monkeypatch):
    from cozone.gui import login_dialog as LD
    from cozone.gui.studio.widgets import StudioDialogHeader

    class CookieStore(QObject):
        cookieAdded = Signal(object)
        cookieRemoved = Signal(object)

        def loadAllCookies(self):
            pass

    class BrowserView(QWidget):
        urlChanged = Signal(object)
        loadFinished = Signal(bool)

        def setPage(self, page):
            self.page_object = page

        def load(self, url):
            self.requested_url = url

    class BrowserPage(QObject):
        def __init__(self, profile, parent):
            super().__init__(parent)

    store = CookieStore()
    profile = SimpleNamespace(cookieStore=lambda: store)
    monkeypatch.setattr(LD, "_web_profile", lambda _platform: profile)
    monkeypatch.setitem(sys.modules, "PySide6.QtWebEngineCore", SimpleNamespace(QWebEnginePage=BrowserPage))
    monkeypatch.setitem(sys.modules, "PySide6.QtWebEngineWidgets", SimpleNamespace(QWebEngineView=BrowserView))
    dlg = LD.WebLoginBrowser("youtube", url="https://example.org/login", cookie_domains=("example.org",))
    try:
        assert dlg.objectName() == "ogStudioModal"
        assert len(dlg.findChildren(StudioDialogHeader)) == 1
        assert dlg.view.requested_url.toString() == "https://example.org/login"
    finally:
        dlg._shutdown()
        dlg.deleteLater()
        _flush(app)


def test_discover_federated_search_builds_four_tabs_and_count_signals(studio, app, monkeypatch):
    from cozone.core.resource_models import ResourceHit

    page = studio.page_discover
    calls = []
    # Keep the production construction and result-signal wiring; only substitute
    # outbound search actions so this contract is deterministic and offline.
    init_subview = page._init_subview

    def init(key, idx):
        init_subview(key, idx)
        widget = page._widgets[key]
        action = "start_search" if hasattr(widget, "start_search") else "search"
        monkeypatch.setattr(widget, action, lambda k=key: calls.append(k))

    monkeypatch.setattr(page, "_init_subview", init)
    page.search_all_tabs("   Studio 7.0   ")
    assert calls == ["magnet", "netdisk", "ebooks"]
    assert all(page._built[k] for k in calls)
    assert page.current_tab() == "magnet"
    assert page.fed_input.text() == "Studio 7.0"
    assert {k: page._tab_counts[k] for k in calls} == dict.fromkeys(calls, 0)
    for key in calls:
        widget = page._widgets[key]
        box = next(getattr(widget, attr) for attr in ("keyword", "query_edit", "search_box", "query")
                   if hasattr(widget, attr))
        assert box.text() == "Studio 7.0", key
    page._widgets["magnet"].model.set_hits([ResourceHit("demo", "First"), ResourceHit("demo", "Second")])
    page._widgets["netdisk"].results_updated.emit(3)
    for key, n in (("ebooks", 5),):
        widget = page._widgets[key]
        if hasattr(widget, "results_table"):
            widget.results_table.setRowCount(n)
        else:
            widget._all_items = [None] * n
        page._collection_ctrls[key].search_finished.emit(0, [])
    _flush(app)
    assert {k: page._tab_counts[k] for k in calls} == {"magnet": 2, "netdisk": 3, "ebooks": 5}
    for key in calls:
        count = page._tab_counts[key]
        assert page.seg._buttons[key].text().endswith(f"({count})")
    page.search_all_tabs(" ")
    assert len(calls) == 3


def test_control_toolchain_badges_and_search_empty_recovery(studio, app, monkeypatch):
    from cozone.gui.studio import page_control_center as CC

    page = studio.page_control
    monkeypatch.setattr(CC.updater, "recorded_versions", lambda: {"yt_dlp": ("1", "bundled"), "gallery_dl": ("?", "bundled")})
    monkeypatch.setattr(CC.shutil, "which", lambda name: "ffmpeg.exe" if name == "ffmpeg" else None)
    monkeypatch.setattr(CC.importlib.util, "find_spec", lambda name: None)
    monkeypatch.setattr(CC, "bt_enabled", lambda: False)
    page._bridge_port = 19626
    page._refresh_toolchain_pills()
    badges = [page._toolchain_flow.itemAt(i).widget() for i in range(page._toolchain_flow.count())]
    assert len(badges) == 7
    expected = {"yt-dlp": "ok", "gallery-dl": "warn", "ffmpeg": "ok", "aria2c": "muted",
                "BT 内核": "muted", "WebEngine": "warn", "浏览器伴侣": "ok"}
    assert {b.text().split(" · ")[0]: b._role for b in badges} == expected
    assert any(":19626" in b.text() for b in badges)
    page.search_box.setText("zzzz_no_such_setting_70")
    _flush(app)
    assert not page.search_empty.isHidden() and page.stack.isHidden()
    assert page.page_header.height() < 120
    assert all(b.text().endswith("(0)") for b in page.sub_seg._buttons.values())
    page.search_box.clear()
    _flush(app)
    assert page.search_empty.isHidden() and not page.stack.isHidden()
    assert all("(" not in b.text() for b in page.sub_seg._buttons.values())
    page.search_box.setText("代理")
    _flush(app)
    assert page.search_empty.isHidden()
    assert any(not b.text().endswith("(0)") for b in page.sub_seg._buttons.values())


def test_first_start_is_marked_done_without_an_overlay_and_keeps_the_download_dir(studio, app, fresh_appdata):
    """v0.91: the welcome overlay is gone; the state old settings carry still ends as done and survives a reload."""
    from cozone.gui.studio import mini_pill as MP

    assert not hasattr(MP, "StudioOnboardingOverlay")
    before = studio.s.out_dir
    studio.s.onboarding_state = "pending"
    studio.show_initial()
    _flush(app)
    assert studio.s.onboarding_state == "done"
    reloaded = S.Settings.load()
    assert reloaded.onboarding_state == "done" and reloaded.out_dir == before


def test_mini_pause_button_toggles_real_scheduler_and_metrics(studio, app):
    from types import SimpleNamespace

    pill = studio.mini_pill
    assert not pill.pause_btn.icon().isNull()
    # Seed a queued task so v1.4.0 empty-queue pause guard reflects active pause toggling.
    studio.host.sched.tasks["_mini_pause_probe"] = SimpleNamespace(status="queued", current_speed=lambda: 0)
    try:
        before = bool(studio.host.sched.paused)
        pill.pause_btn.click()
        assert bool(studio.host.sched.paused) is not before
        studio._update_mini_pill_metrics()
        _flush(app)
        assert pill._paused is not before
        assert not pill.pause_btn.icon().isNull()
        pill.pause_btn.click()
        assert bool(studio.host.sched.paused) is before
        studio._update_mini_pill_metrics()
        assert pill._paused is before
    finally:
        studio.host.sched.tasks.pop("_mini_pause_probe", None)


@pytest.mark.parametrize("theme", ["obsidian", "alabaster"])
def test_lightbox_1280_bottom_actions_fit_without_overlap(app, tmp_path, theme):
    from cozone.gui.studio.page_library import LightboxOverlay
    from cozone.gui.studio.theme import studio_theme

    studio_theme.apply(theme, app=app, reduced_motion=True)
    image = QImage(900, 600, QImage.Format_RGB32)
    image.fill(QColor("#4d72c8"))
    path = tmp_path / ("长文件名用于检查底部信息不能挤压操作按钮" * 4 + ".png")
    assert image.save(str(path))
    lb = LightboxOverlay()
    try:
        lb.resize(1280, 820)
        lb.show()
        lb.show_row({"id": 1, "platform": "x", "work_id": "w1", "author": "Tester", "caption": "Studio 7", "tags": ""},
                    [{"path": str(path)}], has_prev=False, has_next=False)
        _flush(app)
        assert lb.size().width() == 1280 and lb.size().height() == 820
        buttons = [lb.prev_file_btn, lb.next_file_btn, lb.open_sys_btn]
        for button in buttons:
            assert button.isVisible()
            assert button.width() >= button.sizeHint().width()
            assert button.parentWidget().rect().contains(button.geometry())
            assert button.width() > button.fontMetrics().horizontalAdvance(button.text())
        rects = [lb.file_info_lbl.geometry(), *(b.geometry() for b in buttons)]
        assert all(not a.intersects(b) for i, a in enumerate(rects) for b in rects[i + 1:])
    finally:
        lb.close()
        lb.deleteLater()
        _flush(app)
