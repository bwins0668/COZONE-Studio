"""v0.16 G4: 「我使用的平台」 in the platform lists and the guards of the other windows, offscreen (no network).

* 设置's four platform tables, 登录管理, Cookie 状态 and 平台状态 show the platforms in use (a task, a subscription, a
  login file - only stat'ed), 「显示全部平台（6）」 brings back the rest: 60 rows in all; saving still goes by
  platform key; 手动 picks are saved; 平台状态 greys what is not probed automatically and 「立即探测」 never probes
  Instagram, 「探测一次」 on its row does.
* the split switch: 「平台连续失败时自动更新内核」 (auto_update_kernel) is saved on its own, apart from 检查更新.
* 退出登录 asks first (「取消」 = no logout); a login window closed with an unsaved login asks 「保存并关闭 / 不保存」;
  a saved in-app login switches the cookie choice back to 自动; the status column says what a task sends.
* Enter: in the 9 windows no button is pressed by Enter except 设置's 「保存」 and BT's 「开始下载」; Enter in an input
  changes nothing; BT's filter box moves to the list; 已下载内容's search runs at once, Esc clears it first.
* the wheel: no unfocused number box / drop-down of 设置 changes.
* 内核更新: closing while an update is applied keeps the window; while a check runs the check goes on detached.
"""
from __future__ import annotations

import time

import pytest
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QWheelEvent
from PySide6.QtNetwork import QNetworkCookie
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (QAbstractItemView, QAbstractSpinBox, QApplication, QComboBox, QDialog, QLineEdit,
                               QMessageBox, QPushButton)

from cozone.core import platforms as PF
from cozone.core import scheduler as S
from cozone.core.models import TaskSpec
from cozone.core.probe_urls import PLATFORMS as PROBE_PLATFORMS
from cozone.core.settings import LOGIN_PLATFORMS, PLATFORMS, Settings, login_cookie_file
from cozone.core.task_state import TaskState
from cozone.gui import login_dialog as ld
from cozone.gui import main_window as mw
from tests import qt_helpers

qt_helpers.silence_message_boxes(mw)


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture(autouse=True)
def no_modal(monkeypatch):
    """A message box a test did not expect fails instead of waiting for a click."""
    def boom(*_a, **_k):
        raise AssertionError("a message box opened in a test")
    monkeypatch.setattr(QMessageBox, "exec", boom)


def _spin(cond=lambda: False, timeout=0.2) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        QApplication.processEvents()
        if cond():
            return True
        time.sleep(0.01)
    return cond()


DY_LOGIN = "# Netscape HTTP Cookie File\n.douyin.com\tTRUE\t/\tFALSE\t0\tsessionid\tabc\n"


@pytest.fixture()
def win(fresh_appdata, og_tmp):
    """A window that uses Instagram (a task), 抖音 (a login file) and YouTube (a subscription)."""
    s = Settings.load()
    s.out_dir, s.restore_tasks, s.check_updates = str(og_tmp / "dl"), False, False
    s.last_seen_version = "x"
    w = mw.MainWindow(s)
    w._set_paused(True)
    st = TaskState(spec=TaskSpec(url="https://www.instagram.com/a/", platform="instagram", kind="profile",
                                 out_dir=s.out_dir))
    st.status, st.ended = S.DONE, time.time()
    w.sched.restore(st)
    w.subs.add("https://www.youtube.com/@SomeChannel")
    login_cookie_file("douyin").write_text(DY_LOGIN, "utf-8")
    _spin()
    yield w
    w.sched.shutdown()
    if w._indexer is not None:
        w._indexer.stop()
    w.hide()
    w.deleteLater()
    qt_helpers.flush_deferred_deletes()


def shown_rows(table) -> int:
    return sum(not table.isRowHidden(r) for r in range(table.rowCount()))


def platforms_shown(table, plats) -> list[str]:
    return [p for r, p in enumerate(plats) if not table.isRowHidden(r)]


# ====================================================================== 我使用的平台
def test_the_platform_lists_show_my_platforms_and_all_on_request(win):
    from cozone.gui.cookie_dialog import CookieStatusDialog
    from cozone.gui.settings_dialog import TABS, SettingsDialog

    w = win
    assert w._platform_scope()[0] == ("instagram", "douyin", "youtube")
    total = 0
    sd = SettingsDialog(w.s, w, tab="concurrency")
    try:
        tables = ((sd.plat, PLATFORMS), (sd.ck, LOGIN_PLATFORMS), (sd.px, PLATFORMS), (sd.quality_table, PLATFORMS))
        assert platforms_shown(sd.plat, PLATFORMS) == ["instagram", "douyin", "youtube"]
        assert platforms_shown(sd.ck, LOGIN_PLATFORMS) == ["instagram", "douyin"]
        from cozone.core.platforms import ADDED          # (v0.17: the new platforms are hidden until used)

        assert sd.show_all_btn.text() == f"显示全部平台（{6 + len(ADDED)}）" and not sd.show_all_btn.isHidden()
        sd.tabs.setCurrentIndex(TABS["general"])  # BT page removed; general has no platform table
        assert sd.show_all_btn.isHidden(), "only on a page with a platform table"
        sd.tabs.setCurrentIndex(TABS["network"])
        sd.show_all_btn.click()
        assert sd.show_all_btn.text() == "只显示我使用的平台"
        for t, plats in tables:
            assert shown_rows(t) == t.rowCount() == len(plats)
            total += shown_rows(t)
        # hidden rows are saved as they are (by platform key): a value set while hidden survives
        sd._slp["weibo"].setValue(7.5)
        sd._save()
        assert Settings.load().sleep["weibo"] == 7.5
    finally:
        sd.deleteLater()
    lm = ld.LoginManager(w, w.s)
    try:
        assert platforms_shown(lm.table, LOGIN_PLATFORMS) == ["instagram", "douyin"]
        lm.show_all_btn.click()
        assert platforms_shown(lm.table, LOGIN_PLATFORMS) == list(LOGIN_PLATFORMS)
        total += shown_rows(lm.table)
    finally:
        lm.deleteLater()
    cd = CookieStatusDialog(w, w.s)
    try:
        cd.wait_idle(10)
        assert platforms_shown(cd.table, LOGIN_PLATFORMS) == ["instagram", "douyin"]
        cd.show_all_btn.click()
        assert platforms_shown(cd.table, LOGIN_PLATFORMS) == list(LOGIN_PLATFORMS)
        total += shown_rows(cd.table)
    finally:
        cd.shutdown()
        cd.deleteLater()
    hd = w._open_health()
    try:
        assert set(platforms_shown(hd.table, PROBE_PLATFORMS)) == {"instagram", "douyin", "youtube"}
        hd.show_all_btn.click()
        assert platforms_shown(hd.table, PROBE_PLATFORMS) == list(PROBE_PLATFORMS)
        total += shown_rows(hd.table)
    finally:
        hd.close()
    # Each table follows its own registry capability, including later login/probe additions.
    expected = 3 * len(PLATFORMS) + 3 * len(LOGIN_PLATFORMS) + len(PROBE_PLATFORMS)
    assert total == expected, "「显示全部平台」: every platform row of the seven lists"


def test_manual_choice_is_saved_and_platforms_with_tasks_stay(win):
    from cozone.gui.settings_dialog import SettingsDialog

    w = win
    sd = SettingsDialog(w.s, w)
    try:
        assert sd.my_mode.currentData() == "auto" and not sd.my_boxes["x"].isEnabled()
        assert [p for p, cb in sd.my_boxes.items() if cb.isChecked()] == ["instagram", "douyin", "youtube"]
        assert "Instagram、抖音、YouTube" in sd.my_now.text()
        sd.my_mode.setCurrentIndex(1)                                  # 手动: starts from what 自动 picks
        assert sd.my_boxes["x"].isEnabled()
        for p, cb in sd.my_boxes.items():
            cb.setChecked(p == "x")
        assert platforms_shown(sd.plat, PLATFORMS) == ["instagram", "x"], "a platform with tasks never hides"
        sd._save()
    finally:
        sd.deleteLater()
    assert Settings.load().my_platforms == ["x"] and w.s.my_platforms == ["x"]


def test_the_engine_update_switch_is_saved_on_its_own(win):
    from cozone.gui.settings_dialog import SettingsDialog

    w = win
    w.s.check_updates, w.s.auto_update_kernel = True, True
    sd = SettingsDialog(w.s, w)
    try:
        assert sd.auto_update_kernel.text() == "平台连续失败时自动更新内核（gallery-dl / yt-dlp）"
        assert sd.auto_update_kernel.isChecked() and sd.check_updates.isChecked()
        sd.auto_update_kernel.setChecked(False)
        sd._save()
    finally:
        sd.deleteLater()
    loaded = Settings.load()
    assert (loaded.check_updates, loaded.auto_update_kernel) == (True, False)
    assert w.sched.check_updates() is False, "the scheduler's automatic update follows the new switch"
    sd = SettingsDialog(w.s, w)
    try:
        assert not sd.auto_update_kernel.isChecked()
        sd.check_updates.setChecked(False)
        sd.auto_update_kernel.setChecked(True)
        sd._save()
    finally:
        sd.deleteLater()
    loaded = Settings.load()
    assert (loaded.check_updates, loaded.auto_update_kernel) == (False, True)


def test_health_probes_never_instagram_unless_its_row_asks(win, monkeypatch):
    w = win
    calls: list = []
    monkeypatch.setattr(w, "_start_health_probe",
                        lambda platforms=None, busy_wait=30.0: calls.append(list(platforms or [])) or True)
    hd = w._open_health()
    try:
        row = {hd.table.item(r, 0).data(Qt.UserRole): r for r in range(hd.table.rowCount())}
        assert hd.table.item(row["instagram"], 2).text() == "不自动探测"
        assert "限流" in hd.table.item(row["instagram"], 0).toolTip()
        hd.btn_probe.click()
        assert calls[-1] == ["douyin", "youtube"], "立即探测: the listed platforms, never Instagram"
        hd.set_running(False)
        hd.table.selectRow(row["instagram"])
        assert hd.btn_one.isEnabled() and hd.btn_one.text() == "探测一次"
        hd.btn_one.click()
        assert calls[-1] == ["instagram"], "探测一次 on its row may"
    finally:
        hd.close()
    # the daily run: 我使用的平台 without Instagram
    monkeypatch.setattr(w, "_health_running", lambda: False)
    calls.clear()
    assert w._health_tick(w._started_at + 1e6) is True and calls == [["douyin", "youtube"]]


def test_the_probe_worker_keeps_an_empty_list(fresh_appdata):
    from cozone.core import health as H
    from cozone.gui.health_dialog import HealthWorker

    assert "instagram" not in H.AUTO_PLATFORMS and set(H.AUTO_PLATFORMS) == set(PROBE_PLATFORMS) - {"instagram"}
    assert HealthWorker(H.HealthProbe(), []).platforms == [], "an empty list probes nothing (not every platform)"
    assert HealthWorker(H.HealthProbe(), None).platforms is None
    probe = H.HealthProbe(runner=lambda *a, **k: (_ for _ in ()).throw(AssertionError("probed")))
    assert probe.run([]) == {}


# ====================================================================== login windows
def test_logout_asks_first(win, monkeypatch):
    from cozone.gui.cookie_dialog import CookieStatusDialog

    w = win
    asked: list = []
    answer = {"v": False}

    def fake_confirm(parent, title, text, *, ok_text, danger=False):
        asked.append((title, text, ok_text, danger))
        return answer["v"]

    monkeypatch.setattr(ld, "confirm", fake_confirm)
    lm = ld.LoginManager(w, w.s)
    try:
        lm._toggle("douyin")
        assert login_cookie_file("douyin").exists(), "「取消」: still logged in"
        assert asked[-1][0] == "退出登录" and asked[-1][2] == "退出登录" and asked[-1][3] is True
        assert asked[-1][1].startswith("移除 抖音 在本程序保存的登录")
        assert "cookies.txt 或外部浏览器仍可能提供登录" in asked[-1][1]
        answer["v"] = True
        lm._toggle("douyin")
        assert not login_cookie_file("douyin").exists()
    finally:
        lm.deleteLater()
    login_cookie_file("douyin").write_text(DY_LOGIN, "utf-8")
    cd = CookieStatusDialog(w, w.s)
    try:
        cd.wait_idle(10)
        answer["v"] = False
        assert cd._logout_clicked("douyin") is False and login_cookie_file("douyin").exists()
        answer["v"] = True
        assert cd._logout_clicked("douyin") is True and not login_cookie_file("douyin").exists()
    finally:
        cd.shutdown()
        cd.deleteLater()


class _Window(ld.WebLoginBrowser):
    """WebLoginBrowser without a page (no QtWebEngine): the close / save rules only."""

    def __init__(self, parent, platform="instagram", answer="cancel"):
        QDialog.__init__(self, parent)
        self.platform, self.verify, self.result, self._closed = platform, False, "", False
        self.domains = ld.COOKIE_DOMAINS[platform]
        self.cookies: dict = {}
        self.account: dict = {}
        self.answer, self.asked, self.saved = answer, 0, 0

    def _shutdown(self) -> None:
        self._closed = True

    def _ask_unsaved(self) -> str:
        self.asked += 1
        return self.answer

    def _save(self) -> str:
        self.saved += 1
        self.result = "saved"
        self.accept()
        return "saved"

    def set_session(self, value: str, name: bytes = b"sessionid", domain: str = ".instagram.com") -> None:
        c = QNetworkCookie(name, value.encode())
        c.setDomain(domain)
        self.cookies = {("x",): c}


def test_closing_with_an_unsaved_login_asks(win):
    w = win
    dlg = _Window(w)
    dlg.show()
    dlg.reject()
    assert not dlg.isVisible() and dlg.asked == 0, "no login on the page: closes without a question"
    dlg = _Window(w, answer="cancel")
    dlg.set_session("NEW")
    dlg.show()
    assert dlg.unsaved_session()
    dlg.reject()
    assert dlg.isVisible() and dlg.asked == 1, "「取消」: the window stays"
    dlg.answer = "discard"
    dlg.reject()
    assert not dlg.isVisible() and dlg.saved == 0
    dlg = _Window(w, answer="save")
    dlg.set_session("NEW")
    dlg.show()
    dlg.reject()
    assert dlg.saved == 1 and not dlg.isVisible() and dlg.result == "saved"
    # a visitor's cookie is no login: 小红书 gives visitors web_session too
    dlg = _Window(w, platform="xiaohongshu")
    dlg.set_session("GUEST", b"web_session", ".xiaohongshu.com")
    assert not dlg.unsaved_session(), "the page did not say who is logged in"
    dlg.account = {"state": "logged_in", "nick": "小号"}
    assert dlg.unsaved_session()
    dlg.account = {"state": "guest"}
    assert not dlg.unsaved_session()
    # the same session as the one saved: nothing to ask
    login_cookie_file("instagram").write_text(
        "# Netscape HTTP Cookie File\n.instagram.com\tTRUE\t/\tTRUE\t0\tsessionid\tNEW\n", "utf-8")
    dlg = _Window(w)
    dlg.set_session("NEW")
    assert not dlg.unsaved_session()


def test_a_saved_login_is_the_one_tasks_send(win):
    w = win
    w.s.cookies["instagram"] = {"mode": "file", "file": "C:/nowhere/cookies.txt", "browser": "firefox"}
    assert ld.cookie_status("instagram", w.s) == "📄 cookies.txt 找不到 · 当前不登录下载"
    login_cookie_file("instagram").write_text(
        "# Netscape HTTP Cookie File\n.instagram.com\tTRUE\t/\tTRUE\t0\tsessionid\tv\n", "utf-8")
    assert ld.cookie_status("instagram", w.s) == "📄 cookies.txt 找不到 · 当前不登录下载", \
        "a saved login the cookie choice does not use is not shown as in use"
    text = ld.use_saved_login(w, "instagram")
    assert "已改为使用程序内登录" in text and "cookies.txt 文件" in text
    assert w.s.cookie_choice("instagram").mode == "auto" and Settings.load().cookie_choice("instagram").mode == "auto"
    assert ld.cookie_status("instagram", w.s) == "✅ 已登录"
    assert ld.use_saved_login(w, "instagram") == "", "自动 already"
    w.s.cookies["instagram"] = {"mode": "none"}
    assert ld.cookie_status("instagram", w.s) == "不使用登录状态（已保存的登录没有用上）"


# ====================================================================== Enter and the wheel
def _inputs(dlg) -> list:
    out = []
    for x in dlg.findChildren(QLineEdit) + dlg.findChildren(QComboBox) + dlg.findChildren(QAbstractSpinBox) \
            + dlg.findChildren(QAbstractItemView):
        if x.isVisibleTo(dlg) and x.isEnabled() and not isinstance(x.parent(), QComboBox):
            out.append(x)
    return out


def _defaults(dlg) -> list[str]:
    return [b.text() for b in dlg.findChildren(QPushButton) if b.isDefault() or b.autoDefault()]


def _enter_changes_nothing(dlg, skip=()) -> list:
    clicks: list = []
    for b in dlg.findChildren(QPushButton):
        b.clicked.connect(lambda *_a, b=b: clicks.append(b.text()))
    tried = 0
    for x in _inputs(dlg) + [dlg]:                       # (and the window itself: one without inputs)
        if x in skip:
            continue
        QTest.keyClick(x, Qt.Key_Return)
        QApplication.processEvents()
        tried += 1
        assert dlg.isVisible(), f"Enter in {type(x).__name__} closed the window"
    assert tried, "no input tried"
    return clicks


def test_enter_presses_no_button_in_the_windows(win, og_tmp, monkeypatch):
    from cozone.gui import update_dialog as ud
    from cozone.gui.cookie_dialog import CookieStatusDialog
    from cozone.gui.maintenance_dialog import MaintenanceDialog
    from cozone.gui.settings_dialog import SettingsDialog

    w = win
    monkeypatch.setattr(ud.UpdateDialog, "check", lambda self: None)       # (never the network)
    sd = SettingsDialog(w.s, w)
    sd.show()
    _spin()
    assert _defaults(sd) == ["保存"], "设置: Enter saves, nothing else is a default"
    sd.reject()
    sd.deleteLater()
    made = []
    try:
        lm = ld.LoginManager(w, w.s)
        cd = CookieStatusDialog(w, w.s)
        hd = w._open_health()
        up = ud.UpdateDialog(w)
        mt = MaintenanceDialog(w.s, lib=w.library, sched=w.sched, parent=w)
        sub = w._open_subscriptions()
        made = [lm, cd, up, mt]
        for d in (lm, cd, up, mt):
            d.show()
        cd.wait_idle(10)
        mt.wait_idle(20)
        _spin()
        for d in (lm, cd, hd, up, mt, sub):
            assert _defaults(d) == [], type(d).__name__
            clicks = _enter_changes_nothing(d)
            assert clicks == [], (type(d).__name__, clicks)
        assert hd.btn_probe.isEnabled() and "上次探测" in hd.status.text() or "还没有探测过" in hd.status.text(), \
            "Enter on a 平台状态 row starts no probe"
    finally:
        for d in made:
            if hasattr(d, "shutdown"):
                d.shutdown()
            d.close()
            d.deleteLater()
        if w._health_dlg is not None:
            w._health_dlg.close()
        if w._subs_dlg is not None:
            w._subs_dlg.close()
        _spin()


def test_bt_file_list_enter(fresh_appdata, og_tmp):
    from cozone.core import torrent_meta as TM
    from cozone.gui import bt_files_dialog as BF
    from tests.test_gui_v014_input import multi_torrent

    info = TM.read_torrent(multi_torrent(4))
    dlg = BF.BtFilesDialog(info, str(og_tmp / "bt"), out_dir=str(og_tmp), selected=[0, 1])
    try:
        dlg.show()
        _spin()
        assert _defaults(dlg) == [dlg.ok.text()], "Enter = 「开始下载」, never 「全选」"
        before = dlg.selection()
        assert before == [0, 1]
        focused: list = []
        orig = dlg.tree.setFocus                         # (offscreen: no active window - record the focus request)
        dlg.tree.setFocus = lambda *a: (focused.append(1), orig(*a))
        QTest.keyClick(dlg.filter, Qt.Key_Return)
        _spin()
        assert dlg.isVisible() and dlg.result() == 0, "Enter in the filter box starts nothing"
        assert dlg.selection() == before, "and ticks nothing (it used to press 全选)"
        assert focused == [1], "it moves to the file list"
        QTest.keyClick(dlg.tree, Qt.Key_Return)
        _spin()
        assert dlg.result() == QDialog.Accepted, "Enter in the list = 开始下载"
        assert dlg.selection() == before, "the files ticked, not every file"
    finally:
        dlg.deleteLater()


def test_library_search_enter_and_esc(win):
    w = win
    dlg = w._open_library()
    try:
        dlg.wait_idle(15)
        assert _defaults(dlg) == []
        ran: list = []
        orig = dlg.refresh
        dlg.refresh = lambda *a, **k: (ran.append(1), orig(*a, **k))[1]
        dlg.search.setText("nasa")
        assert dlg._search_timer.isActive()
        QTest.keyClick(dlg.search, Qt.Key_Return)
        assert ran == [1] and not dlg._search_timer.isActive(), "Enter searches at once"
        assert dlg.search.text() == "nasa", "Enter no longer clears the search"
        QTest.keyClick(dlg.search, Qt.Key_Escape)
        assert dlg.search.text() == "" and dlg.isVisible(), "Esc clears the search first"
        QTest.keyClick(dlg.search, Qt.Key_Escape)
        assert not dlg.isVisible(), "then Esc closes"
    finally:
        dlg.wait_idle(15)
        _spin()


def test_the_wheel_changes_no_unfocused_box_in_settings(win):
    from cozone.gui.settings_dialog import SettingsDialog

    w = win
    sd = SettingsDialog(w.s, w)
    sd.show()
    _spin()
    changed, n_spin, n_combo = [], 0, 0
    try:
        for i in range(sd.tabs.count()):
            sd.tabs.setCurrentIndex(i)
            _spin(timeout=0.05)
            sd.show_all_btn.show_all = True
            sd.show_all_btn.apply()
            for x in sd.tabs.currentWidget().findChildren(QAbstractSpinBox) + \
                    sd.tabs.currentWidget().findChildren(QComboBox):
                if x.hasFocus():
                    continue
                before = x.value() if isinstance(x, QAbstractSpinBox) and hasattr(x, "value") else \
                    (x.currentIndex() if isinstance(x, QComboBox) else x.text())
                for delta in (120, -120):
                    ev = QWheelEvent(QPointF(5, 5), QPointF(x.mapToGlobal(QPoint(5, 5))), QPoint(0, 0),
                                     QPoint(0, delta), Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False)
                    QApplication.sendEvent(x, ev)
                after = x.value() if isinstance(x, QAbstractSpinBox) and hasattr(x, "value") else \
                    (x.currentIndex() if isinstance(x, QComboBox) else x.text())
                if isinstance(x, QComboBox):
                    n_combo += 1
                else:
                    n_spin += 1
                if after != before:
                    changed.append((type(x).__name__, before, after))
    finally:
        sd.reject()
        sd.deleteLater()
    assert n_spin >= 38 and n_combo >= 38, (n_spin, n_combo)
    assert changed == [], changed


# ====================================================================== 内核更新
def test_update_window_closes_only_when_nothing_is_applied(fresh_appdata, monkeypatch):
    from cozone.gui import update_dialog as ud

    monkeypatch.setattr(ud.UpdateDialog, "check", lambda self: None)
    dlg = ud.UpdateDialog(None)
    try:
        dlg.show()

        class Applying:
            mode = "apply"

        dlg._worker = Applying()
        dlg.reject()
        assert dlg.isVisible() and ud.CLOSE_WHILE_APPLYING in dlg.logbox.toPlainText()
        QTest.keyClick(dlg, Qt.Key_Escape)
        assert dlg.isVisible(), "Esc never closes the window while an update is applied"
        dlg._worker = None
        dlg.reject()
        assert not dlg.isVisible()
    finally:
        dlg._worker = None
        dlg.deleteLater()


def test_platform_registry_labels_used_in_texts():
    assert PF.label("instagram") == "Instagram" and PF.label("douyin") == "抖音"


# ====================================================================== P1: Instagram 节奏, 下载目录, a failed save
def test_instagram_pacing_mode_and_estimate(win):
    from cozone.gui.settings_dialog import SettingsDialog

    w = win
    sd = SettingsDialog(w.s, w)
    try:
        assert sd.ig_mode.currentData() == "on"
        assert sd.ig_mode.currentText().startswith("开：每下完一个主页休息 30–90 秒，连续下载 3 小时休息 20 分钟")
        assert sd.ig_estimate.text() == "按任务列表里的 1 个 Instagram 主页估算：每轮约多用 1 分钟。"
        sd.ig_mode.setCurrentIndex(sd.ig_mode.findData("after_block"))
        sd._save()
    finally:
        sd.deleteLater()
    assert Settings.load().ig_pacing_config()["mode"] == "after_block"
    assert w.sched.pacing_for("instagram")["mode"] == "after_block"


def test_the_download_dir_is_checked_when_it_changes(win, og_tmp, monkeypatch):
    from cozone.gui import settings_dialog as sdm

    w = win
    warned: list = []
    monkeypatch.setattr(sdm.QMessageBox, "warning", lambda *a, **k: warned.append(a[2]))
    sd = sdm.SettingsDialog(w.s, w)
    try:
        sd.out.setText("downloads")                               # a relative name
        sd._save()
        assert warned and warned[-1].startswith("无法使用下载目录（需要完整路径") and sd.result() == 0
        good = og_tmp / "新的下载目录"
        sd.out.setText(f'"{good}"')                              # pasted with its quotes
        sd._save()
        assert sd.result() == QDialog.Accepted and w.s.out_dir == str(good) and good.is_dir()
        assert not any(p.name.startswith(".cozone_write_test") for p in good.iterdir())
    finally:
        sd.deleteLater()
    assert sdm.out_dir_problem("C:relative") != ""


def test_a_failed_save_changes_nothing(win, monkeypatch):
    from cozone.gui import settings_dialog as sdm

    w = win
    warned: list = []
    monkeypatch.setattr(sdm.QMessageBox, "warning", lambda *a, **k: warned.append(a[2]))
    before = (w.s.max_tasks, w.s.my_platforms, w.s.auto_update_kernel)

    def disk_full(self):
        raise OSError(28, "磁盘已满")

    monkeypatch.setattr(Settings, "save", disk_full)
    sd = sdm.SettingsDialog(w.s, w)
    try:
        sd.max_tasks.setValue(w.s.max_tasks + 3)
        sd.auto_update_kernel.setChecked(not w.s.auto_update_kernel)
        sd._save()
        assert warned == ["设置没有保存：磁盘已满"] and sd.result() == 0, "the window stays with the values"
        assert (w.s.max_tasks, w.s.my_platforms, w.s.auto_update_kernel) == before, "rolled back"
    finally:
        sd.deleteLater()


def test_a_quiet_library_refresh_keeps_the_cursor(og_tmp, fresh_appdata):
    from cozone.core.library import Library
    from cozone.gui.library_dialog import LibraryDialog
    from tests.test_library_dialog import _tree

    dl = _tree(og_tmp)
    lib = Library(og_tmp / "library.db")
    lib.scan(dl)
    dlg = LibraryDialog(lib, lambda: str(dl))
    try:
        assert dlg.wait_idle(10)
        dlg.set_view("list", persist=False)
        dlg.table.setCurrentIndex(dlg.table.model().index(1, 0))
        dlg.refresh(keep=True)                         # (what the 3-second poll does while files download)
        assert dlg.wait_idle(10)
        assert dlg.table.currentIndex().row() == 1, "the cursor stays where it was (the next ↓ went to the top)"
    finally:
        dlg.shutdown()
        dlg.deleteLater()
        lib.close()


# ====================================================================== review additions
def test_a_probe_run_without_a_list_never_probes_instagram(fresh_appdata, og_tmp):
    from cozone.core import health as H

    seen: list = []

    def runner(spec, **_k):
        seen.append(spec.platform)
        return H.ProbeResult(ok=True, at=time.time())

    res = H.HealthProbe(runner=runner, out_dir=str(og_tmp / "probe"), busy_wait=0).run()
    assert seen and "instagram" not in seen and set(res) == set(seen), seen
    assert set(seen) == {p for p in H.AUTO_PLATFORMS if p in H.PROBE_SINGLE}


def test_the_logout_button_of_cookie_status_asks_first(win, monkeypatch):
    from cozone.gui.cookie_dialog import CookieStatusDialog

    w = win
    asked: list = []
    monkeypatch.setattr(ld, "confirm", lambda parent, title, text, **k: asked.append(title) or False)
    cd = CookieStatusDialog(w, w.s)
    try:
        cd.wait_idle(10)
        btn = cd._logout_buttons["douyin"]
        assert btn.isEnabled() and btn.text() == "退出登录"
        btn.click()
        assert asked == ["退出登录"] and login_cookie_file("douyin").exists(), "「取消」: still logged in"
    finally:
        cd.shutdown()
        cd.deleteLater()


class _Saving(_Window):
    """The login window's real 「保存登录状态」 (``_save``) without a page: a logged-in account on the page."""

    _save = ld.WebLoginBrowser._save

    def __init__(self, parent, platform="instagram"):
        super().__init__(parent, platform)
        self.address = QLineEdit("https://www.instagram.com/")
        self.messages: list = []

    def refresh_account(self, timeout: float = 4.0) -> dict:
        return self.account

    def decide(self) -> tuple:
        return "logged_in", "小号"

    def export_text(self) -> tuple:
        return "# Netscape HTTP Cookie File\n.instagram.com\tTRUE\t/\tTRUE\t0\tsessionid\tNEW\n", 1

    def _message(self, kind: str, title: str, text: str) -> None:
        self.messages.append((title, text))


def test_saving_a_login_in_the_window_uses_it_and_tells_the_main_window(win, monkeypatch):
    w = win
    w.s.cookies["instagram"] = {"mode": "none", "browser": "firefox", "file": ""}
    told: list = []
    monkeypatch.setattr(w, "_login_saved", lambda p: told.append(p))
    dlg = _Saving(w)
    try:
        assert dlg._save() == "saved" and ld.is_logged_in("instagram")
        assert told == ["instagram"], "the main window is told (「重试 N 个等待登录的任务」)"
        assert w.s.cookie_choice("instagram").mode == "auto"
        assert Settings.load().cookie_choice("instagram").mode == "auto"
        assert dlg.messages and "已改为使用程序内登录" in dlg.messages[-1][1] and "不使用" in dlg.messages[-1][1]
    finally:
        dlg.deleteLater()


def test_the_show_all_toggle_reads_as_a_link():
    from cozone.gui import platform_rows, theme

    for th in ("light", "dark"):
        assert f"QPushButton#showAllPlatforms {{ color: {theme.token_hex('accent_text', th)}; }}" in \
            theme.stylesheet(th)
    assert platform_rows.ShowAllButton().objectName() == "showAllPlatforms"


# ====================================================================== second review additions
def test_a_download_dir_on_a_missing_drive_is_refused():
    import os

    from cozone.gui.settings_dialog import out_dir_problem

    free = next((d for d in "ZYXWVUTSRQPONMLKJ" if not os.path.exists(f"{d}:\\")), "")
    if not free:
        pytest.skip("every drive letter is in use")
    assert out_dir_problem(f"{free}:\\下载\\OmniGrab") == f"找不到磁盘 {free}:"


def test_the_close_button_with_cancel_keeps_the_window_working(win):
    """The title bar's ✕ with an unsaved login: 「取消」 keeps the window open and still watching the page."""
    dlg = _Window(win, answer="cancel")
    dlg.set_session("NEW")
    dlg.show()
    dlg.close()
    assert dlg.isVisible() and dlg.asked == 1 and not dlg._closed
    dlg.answer = "discard"
    dlg.close()
    assert not dlg.isVisible() and dlg._closed


def test_logout_names_the_tasks_that_carry_the_login(win, monkeypatch):
    w = win
    texts: list = []
    monkeypatch.setattr(ld, "confirm", lambda parent, title, text, **k: texts.append(text) or False)
    w.sched.add(TaskSpec(url="https://www.douyin.com/user/abc", platform="douyin", kind="profile",
                         out_dir=w.s.out_dir, cookies={"file": str(login_cookie_file("douyin"))}))
    w.sched.add(TaskSpec(url="https://www.douyin.com/user/def", platform="douyin", kind="profile",
                         out_dir=w.s.out_dir))                      # (no login: not counted)
    assert ld.confirm_logout(w, "douyin") is False
    assert "\n1 个排队或下载中的 抖音 任务正使用登录来源" in texts[-1], texts
    assert "已开始的下载不会因此立即切换身份" in texts[-1] and "之后开始或重试时重新读取设置" in texts[-1]


def test_the_lite_login_window_tells_the_main_window(win, og_tmp, monkeypatch):
    w = win
    told: list = []
    monkeypatch.setattr(w, "_login_saved", lambda p: told.append(p))
    f = og_tmp / "ig.txt"
    f.write_text("# Netscape HTTP Cookie File\n.instagram.com\tTRUE\t/\tTRUE\t0\tsessionid\tv\n", "utf-8")
    dlg = ld.ManualLoginDialog("instagram", w, w.s)
    try:
        dlg.apply_cookie_file(str(f))
        assert told == ["instagram"] and w.s.cookie_choice("instagram").mode == "file"
    finally:
        dlg.deleteLater()


# ====================================================================== integration (safety track)
def test_a_failed_save_leaves_the_autostart_entry_alone(win, monkeypatch):
    """开机自启 is written to the registry only after settings.json was saved (a failed save changes nothing)."""
    from cozone.gui import settings_dialog as sdm

    w = win
    written: list = []
    monkeypatch.setattr(sdm.autostart, "set_enabled", lambda on: written.append(on) or True)
    monkeypatch.setattr(sdm.QMessageBox, "warning", lambda *a, **k: None)
    real_save = Settings.save

    def disk_full(self):
        raise OSError(28, "磁盘已满")
    monkeypatch.setattr(Settings, "save", disk_full)
    sd = sdm.SettingsDialog(w.s, w)
    try:
        sd.autostart.setChecked(not w.s.autostart)
        sd._save()
        assert written == [] and sd.result() == 0, "nothing written to the registry"
        monkeypatch.setattr(Settings, "save", real_save)
        want = sd.autostart.isChecked()
        sd._save()
        assert written == [want] and w.s.autostart is want
    finally:
        sd.deleteLater()


def test_my_platforms_has_no_bt_box(win):
    from cozone.gui.settings_dialog import SettingsDialog

    sd = SettingsDialog(win.s, win)
    try:
        assert list(sd.my_boxes) == list(PF.keys(web=True)) and "bt" not in sd.my_boxes
    finally:
        sd.deleteLater()


def test_the_health_window_never_probes_something_else_after_an_error(fresh_appdata):
    """「探测一次」 whose probe raises a TypeError: that is the probe's own error, never 「立即探测」 of all."""
    from cozone.core import health as H
    from cozone.gui.health_dialog import HealthDialog

    calls: list = []

    def broken(platforms=None):
        calls.append(platforms)
        raise TypeError("a bug inside the probe")
    dlg = HealthDialog(H.HealthStore(), broken, lambda: False)
    try:
        with pytest.raises(TypeError):
            dlg._start(["instagram"])
        assert calls == [["instagram"]], "not retried without the list"
        old: list = []
        dlg.start_probe = lambda: old.append("all") or True       # (a caller that only knows 「立即探测」)
        assert dlg._start(["douyin"]) is True and old == ["all"]
    finally:
        dlg.deleteLater()


def test_login_manager_follows_a_login_saved_while_it_is_open(win, monkeypatch):
    """登录管理 works out 「我使用的平台」 at each refresh: a login saved from one of its rows shows at once."""
    w = win

    class SavesLogin:
        def __init__(self, platform, parent=None, settings=None, **_k):
            self.platform = platform

        def exec(self):                                # (what the login window writes when it saves)
            login_cookie_file(self.platform).write_text(
                "# Netscape HTTP Cookie File\n.weibo.com\tTRUE\t/\tFALSE\t0\tSUB\tv\n", "utf-8")
            return 1

    monkeypatch.setattr(ld, "LoginBrowser", SavesLogin)
    lm = ld.LoginManager(w, w.s)
    try:
        row = LOGIN_PLATFORMS.index("weibo")
        assert lm.table.isRowHidden(row) and "weibo" not in lm.show_all_btn.visible_platforms
        lm._toggle("weibo")                            # (its row's 登录, reached through 「显示全部平台」)
        assert "weibo" in lm.show_all_btn.visible_platforms and not lm.table.isRowHidden(row)
    finally:
        lm.deleteLater()


def test_cookie_status_and_platform_status_follow_my_platforms_at_each_refresh(win):
    """Cookie 状态 (each read of the files) and 平台状态 (each refresh) work out 「我使用的平台」 again: a login file
    written and a task added while they are open show at once."""
    from cozone.gui.cookie_dialog import CookieStatusDialog

    w = win
    row = LOGIN_PLATFORMS.index("weibo")
    cd = CookieStatusDialog(w, w.s)
    try:
        assert cd.wait_idle(10) and cd.table.isRowHidden(row)
        login_cookie_file("weibo").write_text(
            "# Netscape HTTP Cookie File\n.weibo.com\tTRUE\t/\tFALSE\t0\tSUB\tv\n", "utf-8")
        cd.refresh()                                   # (「刷新」, or the window's own read after a login)
        assert cd.wait_idle(10) and not cd.table.isRowHidden(row), "the new login file's platform shows at once"
    finally:
        cd.shutdown()
        cd.deleteLater()
    hd = w._open_health()
    try:
        prow = list(PROBE_PLATFORMS).index("bilibili")
        assert hd.table.isRowHidden(prow)
        w.sched.add(TaskSpec(url="https://space.bilibili.com/9100", platform="bilibili", kind="profile",
                             out_dir=w.s.out_dir))
        hd.refresh()                                   # (what the main window calls when a probe run ends)
        assert not hd.table.isRowHidden(prow), "a platform with a task shows at once"
    finally:
        hd.close()
