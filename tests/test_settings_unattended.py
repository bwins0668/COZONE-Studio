"""Offscreen GUI tests for unattended operation: the new settings widgets round-trip (autostart,
download window, speed limit), the registry is only touched when autostart is toggled, the status
bar shows the download-window / speed-limit state, and ``--tray`` starts the window hidden.

Same in-process Qt pattern as test_gui_tray_filter.py (tests/qt_helpers.py): isolated %APPDATA% per test
through ``fresh_appdata``, hard exit after the session.

v0.11 (G2): notices with clickable actions and what a click on a balloon opens (``_tray_route``), and - in a
child process, because ``run_gui`` builds its own QApplication - that start-up hands the saved 开机自启 setting
to ``autostart.refresh_command`` (the packaged build re-points a Run value left by an older copy).
"""
from __future__ import annotations

import subprocess
import sys
import time

import pytest
from PySide6.QtCore import QTime
from PySide6.QtWidgets import QApplication

from cozone.core import autostart
from cozone.core.scheduler import QUEUED
from cozone.core.settings import Settings
from cozone.gui import main_window as mw
from cozone.gui import mw_subscriptions as MS
from cozone.gui import settings_dialog as sdmod
from cozone.gui.main_window import MainWindow
from cozone.gui.settings_dialog import SettingsDialog
from tests import qt_helpers

qt_helpers.silence_message_boxes(mw, sdmod)


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture(autouse=True)
def no_registry(monkeypatch):
    """Every test: the real registry is off limits; record what the dialog asked for instead."""
    calls: list = []
    monkeypatch.setattr(autostart, "set_enabled", lambda on: calls.append(on) or True)
    monkeypatch.setattr(autostart, "winreg", None)
    return calls


def _settings(out_dir) -> Settings:
    s = Settings.load()
    s.out_dir = str(out_dir)
    s.restore_tasks = False
    s.check_updates = False
    return s


@pytest.fixture()
def win(app, fresh_appdata, og_tmp):
    w = MainWindow(_settings(og_tmp / "dl"))
    w._set_paused(True)
    yield w
    w.sched.shutdown()
    if w._indexer is not None:
        w._indexer.stop()
    QApplication.instance().setQuitOnLastWindowClosed(True)


def ts(hour: int, minute: int = 0) -> float:
    lt = time.localtime()
    return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, hour, minute, 0, 0, 0, -1))


# ====================================================================== settings widgets
def test_unattended_settings_roundtrip(win, no_registry):
    w, s = win, win.s
    sd = SettingsDialog(s, w, tab="concurrency")
    assert sd.tabs.currentIndex() == 1
    # defaults
    assert sd.speed_limit.value() == 0 and sd.speed_limit.specialValueText() == "不限"
    assert not sd.window_enabled.isChecked() and not sd.window_start.isEnabled()
    assert sd.window_start.time() == QTime(2, 0) and sd.window_end.time() == QTime(7, 0)
    assert not sd.autostart.isChecked() and sd.autostart.text() == "开机自动启动（最小化到托盘）"
    # change everything
    sd.speed_limit.setValue(400)
    sd.window_enabled.setChecked(True)
    assert sd.window_start.isEnabled() and sd.window_end.isEnabled()
    sd.window_start.setTime(QTime(23, 0))
    sd.window_end.setTime(QTime(6, 30))
    sd.autostart.setChecked(True)
    sd._save()
    assert (s.speed_limit_kb, s.window_enabled, s.window_start, s.window_end, s.autostart) == (400, True, "23:00", "06:30", True)
    saved = Settings.load()
    assert (saved.speed_limit_kb, saved.window_enabled, saved.window_start, saved.window_end, saved.autostart) == \
        (400, True, "23:00", "06:30", True)
    assert no_registry == [True], "turning autostart on must write the Run key once"
    # the live window picks the values up without a restart
    assert w._task_options("x", 0).speed_limit_kb == 400
    assert w.sched.get_window() == ("23:00", "06:30")
    # a second dialog shows the saved values (round-trip)
    sd2 = SettingsDialog(s, w, tab="general")
    assert sd2.speed_limit.value() == 400 and sd2.window_enabled.isChecked()
    assert sd2.window_start.time() == QTime(23, 0) and sd2.window_end.time() == QTime(6, 30)
    assert sd2.autostart.isChecked()
    sd2.autostart.setChecked(False)
    sd2._save()
    assert s.autostart is False and no_registry == [True, False]
    # window off again
    sd3 = SettingsDialog(s, w)
    sd3.window_enabled.setChecked(False)
    sd3.speed_limit.setValue(0)
    sd3._save()
    assert w.sched.get_window() is None and w._task_options("x", 0).speed_limit_kb == 0
    assert no_registry == [True, False], "saving with autostart left off must not touch the registry"


def test_save_without_autostart_change_leaves_registry_alone(win, no_registry):
    sd = SettingsDialog(win.s, win)
    sd._save()
    assert no_registry == [] and win.s.autostart is False


# ====================================================================== 网络 tab: per-platform proxy policy (v0.7)
def test_network_tab_proxy_policy_roundtrip(app, fresh_appdata, og_tmp, monkeypatch, no_registry):
    monkeypatch.setattr(sdmod, "system_proxy", lambda: "http://127.0.0.1:7890")
    import cozone.core.settings as SET

    monkeypatch.setattr(SET, "system_proxy", lambda: "http://127.0.0.1:7890")
    s = _settings(og_tmp / "dl")
    sd = SettingsDialog(s, None, tab="network")
    assert sd.tabs.currentIndex() == 3 and sd.tabs.tabText(3) == "网络"
    # the global proxy fields moved here and keep their names
    assert sd.proxy.text() == "" and sd.sysproxy.isChecked()
    # 7 rows: policy combo (跟随全局 / 直连 / 自定义) + URL field enabled only for 自定义
    assert sd.px.rowCount() == len(sdmod.PLATFORMS)
    for p, (pol, url) in sd._pxw.items():
        assert [pol.itemText(i) for i in range(pol.count())] == ["跟随全局", "直连", "自定义"]
        assert pol.currentData() == "global" and not url.isEnabled()
    pol_wb, url_wb = sd._pxw["weibo"]
    pol_x, url_x = sd._pxw["x"]
    pol_wb.setCurrentIndex(pol_wb.findData("direct"))
    assert not url_wb.isEnabled()
    pol_x.setCurrentIndex(pol_x.findData("custom"))
    assert url_x.isEnabled(), "the URL field is enabled as soon as 自定义 is picked"
    url_x.setText("socks5://127.0.0.1:1080 ")
    sd.proxy.setText(" http://10.0.0.1:3128 ")
    assert sd.invalid_proxy_rows() == []
    sd._save()
    assert s.proxy == "http://10.0.0.1:3128"
    assert s.proxy_policy["weibo"] == "direct" and s.proxy_policy["x"] == "custom" and s.proxy_policy["instagram"] == "global"
    assert s.proxy_custom["x"] == "socks5://127.0.0.1:1080"
    assert (s.proxy_for("weibo"), s.proxy_for("x"), s.proxy_for("instagram")) == (None, "socks5://127.0.0.1:1080", "http://10.0.0.1:3128")
    saved = Settings.load()
    assert saved.load_errors == [] and saved.proxy_policy == s.proxy_policy and saved.proxy_custom == s.proxy_custom
    # the next dialog shows the saved values
    sd2 = SettingsDialog(s, None, tab="network")
    assert sd2._pxw["weibo"][0].currentData() == "direct"
    assert sd2._pxw["x"][0].currentData() == "custom" and sd2._pxw["x"][1].text() == "socks5://127.0.0.1:1080"
    assert sd2._pxw["x"][1].isEnabled() and not sd2._pxw["weibo"][1].isEnabled()
    # an invalid custom URL refuses to save (warning silenced), nothing changes, the 网络 tab is shown
    sd2.tabs.setCurrentIndex(0)
    sd2._pxw["x"][1].setText("127.0.0.1:1080")
    sd2.proxy.setText("http://other:1")
    assert sd2.invalid_proxy_rows() == ["x"]
    sd2._save()
    assert s.proxy == "http://10.0.0.1:3128" and s.proxy_custom["x"] == "socks5://127.0.0.1:1080"
    assert sd2.tabs.currentIndex() == 3 and sd2.result() == 0
    # back to 跟随全局 saves even with the junk text (it is simply not used)
    sd2._pxw["x"][0].setCurrentIndex(0)
    assert sd2.invalid_proxy_rows() == []
    sd2._save()
    assert s.proxy_policy["x"] == "global" and s.proxy_custom["x"] == "127.0.0.1:1080"
    assert s.proxy_for("x") == "http://other:1"
    assert Settings.load().load_errors == [], "a kept-but-unused custom text is not an error"


def test_general_tab_archive_fields_roundtrip(app, fresh_appdata, og_tmp, no_registry):
    s = _settings(og_tmp / "dl")
    assert (s.archive_days, s.archive_keep) == (30, 2000)
    sd = SettingsDialog(s, None)
    assert sd.archive_days.value() == 30 and sd.archive_days.suffix() == " 天" and sd.archive_days.specialValueText() == "不归档"
    assert sd.archive_keep.value() == 2000 and sd.archive_keep.minimum() == 100
    sd.archive_days.setValue(0)
    sd.archive_keep.setValue(500)
    sd._save()
    assert (s.archive_days, s.archive_keep) == (0, 500)
    saved = Settings.load()
    assert (saved.archive_days, saved.archive_keep) == (0, 500) and saved.load_errors == []
    sd2 = SettingsDialog(s, None)
    assert sd2.archive_days.value() == 0 and sd2.archive_days.text() == "不归档" and sd2.archive_keep.value() == 500


def test_status_bar_shows_window_wait_and_speed_limit(win):
    w, s = win, win.s
    s.window_enabled, s.window_start, s.window_end, s.speed_limit_kb = True, "23:00", "06:30", 400
    w.sched.clock = lambda: ts(12, 0)
    w.input.setPlainText("https://x.com/nasa/status/123")
    w._add_tasks()
    QApplication.processEvents()
    tasks = list(w.sched.tasks.values())
    assert len(tasks) == 1 and tasks[0].status == QUEUED
    assert tasks[0].spec.options.speed_limit_kb == 400
    w._update_status()
    text = w.status_text
    assert "等待下载时段 23:00–06:30（1 个任务）" in text, text
    assert "限速 400 KB/s" in text
    # the compact left label never carries the long state text; the state label / tooltip do
    assert w.status_label.text() == "运行 0 · 排队 1"
    assert "限速 400 KB/s" in w.state_label.toolTip()
    # inside the window nothing is shown (the queue is paused in this test, so the task stays queued)
    w.sched.clock = lambda: ts(23, 30)
    w._update_status()
    assert "等待下载时段" not in w.status_text
    s.window_enabled, s.speed_limit_kb = False, 0


def test_platform_notice_reaches_notice_bar_and_tray(win, monkeypatch):
    w = win
    shown: list = []
    monkeypatch.setattr(w, "_tray_message", lambda title, text, force=False: shown.append((title, text)))
    w.sched.on_notice("平台多次失败", "Instagram 的多个任务连续失败")
    QApplication.processEvents()
    assert shown == [("平台多次失败", "Instagram 的多个任务连续失败")]
    assert w.notices.current == "平台多次失败：Instagram 的多个任务连续失败"
    assert w.statusBar().currentMessage().startswith("平台多次失败：Instagram")       # legacy accessor
    assert not w.notices.isHidden()
    # a scheduler notice is persistent: a later transient notice replaces the display but the history keeps it
    w.notify("后来的提示", timeout_ms=60_000)
    assert w.notices.texts()[-2:] == ["平台多次失败：Instagram 的多个任务连续失败", "后来的提示"]


# ====================================================================== --tray start
def test_tray_start_hides_window_when_tray_available(app, monkeypatch, fresh_appdata, og_tmp):
    monkeypatch.setattr(MainWindow, "_tray_available", staticmethod(lambda: True))
    w = MainWindow(_settings(og_tmp / "dl"), start_in_tray=True)
    try:
        w._set_paused(True)
        shown: list = []
        monkeypatch.setattr(w, "_tray_message", lambda title, text, force=False: shown.append(text))
        assert w.start_hidden is True
        w.show_initial()
        QApplication.processEvents()
        assert not w.isVisible(), "--tray must start hidden"
        assert w.tray is not None and w.tray.contextMenu() is not None
        assert QApplication.instance().quitOnLastWindowClosed() is False
        assert shown and "后台启动" in shown[0]
        assert w._tray_hint_shown is True
        # the window is fully usable from the tray
        w._show_from_tray()
        QApplication.processEvents()
        assert w.isVisible()
    finally:
        w.sched.shutdown()
        QApplication.instance().setQuitOnLastWindowClosed(True)


def test_tray_start_without_tray_shows_window(app, monkeypatch, fresh_appdata, og_tmp):
    monkeypatch.setattr(MainWindow, "_tray_available", staticmethod(lambda: False))
    w = MainWindow(_settings(og_tmp / "dl"), start_in_tray=True)
    try:
        w._set_paused(True)
        assert w.start_hidden is False
        w.show_initial()
        QApplication.processEvents()
        assert w.isVisible()
        w2 = MainWindow(_settings(og_tmp / "dl"))
        assert w2.start_hidden is False
        w2.sched.shutdown()
    finally:
        w.sched.shutdown()


def test_main_passes_tray_flag(monkeypatch):
    import cozone.__main__ as entry
    import cozone.gui.app as appmod

    calls: list = []
    monkeypatch.setattr(appmod, "run_gui", lambda start_in_tray=False: calls.append(start_in_tray) or 0)
    monkeypatch.setattr(sys, "argv", ["cozone", "--tray"])
    assert entry.main() == 0
    monkeypatch.setattr(sys, "argv", ["cozone"])
    assert entry.main() == 0
    assert calls == [True, False]


# ====================================================================== v0.11: notice actions, balloon routes
def test_notice_actions_survive_a_transient_notice_and_run_once_per_click(win):
    w = win
    clicks: list = []
    w.notify("2 个订阅失败", level="warn", actions=[("查看", lambda: clicks.append("a")), ("忽略", None),
                                                     ("bad",)])
    assert w.notices.action_labels == ["查看"], "junk actions are dropped"
    assert not w.notices.actions_box.isHidden()
    assert w.notices.trigger_action(0) and clicks == ["a"]
    assert w.notices.current == "2 个订阅失败", "clicking an action keeps the notice"
    # a transient notice covers it (no actions), the persistent one comes back with its action
    w.notify("已添加 1 个链接", timeout_ms=50)
    assert w.notices.action_labels == [] and w.notices.actions_box.isHidden()
    t0 = time.time()
    while w.notices.current != "2 个订阅失败" and time.time() - t0 < 3:
        QApplication.processEvents()
        time.sleep(0.02)
    assert w.notices.action_labels == ["查看"]
    w.notices.action_buttons[0].click()
    assert clicks == ["a", "a"]
    # a failing action is logged, never raised into Qt
    w.notify("x", actions=[("坏", lambda: 1 / 0)])
    assert w.notices.trigger_action(0) and w.notices.current == "x"
    w.notices.clear()
    assert w.notices.action_labels == [] and not w.notices.trigger_action(0)


def test_balloon_routes_follow_the_latest_balloon(win, monkeypatch):
    w = win
    shown: list = []

    def balloon(title, text, force=False):          # like the real one: a new balloon forgets the old route
        w._tray_route = None
        shown.append((title, text))

    monkeypatch.setattr(w, "_tray_message", balloon)
    opened: list = []
    monkeypatch.setattr(w, "_open_login_manager", lambda: opened.append("login"))
    monkeypatch.setattr(w, "_open_subscriptions", lambda only_failed=False: opened.append(("subs", only_failed)))
    monkeypatch.setattr(w, "_open_library_new", lambda src=None: opened.append(("new", src)))
    w.notify("登录即将过期", title="登录", tray=True, route=MS.TRAY_ROUTE_LOGIN)
    assert shown[-1] == ("登录", "登录即将过期") and w._tray_route == MS.TRAY_ROUTE_LOGIN
    w._balloon_clicked()
    assert opened == ["login"] and w._tray_route is None
    w.notify("4 个订阅失败", tray=True, route=MS.TRAY_ROUTE_SUBS_FAILED)
    w._balloon_clicked()
    assert opened[-1] == ("subs", True)
    w._tray_route = MS.TRAY_ROUTE_NEW
    w._balloon_clicked()
    assert opened[-1] == ("new", None), "the 新内容 balloon still opens every new work (no source)"
    # a later balloon without a route replaces a routed one: its click only shows the window
    w.notify("登录即将过期", tray=True, route=MS.TRAY_ROUTE_LOGIN)
    w.notify("平台多次失败", title="抖音", tray=True)
    assert w._tray_route is None and shown[-1] == ("抖音", "平台多次失败")
    w._balloon_clicked()
    assert len(opened) == 3
    # 托盘气泡提示 off: no balloon, so nothing to route a click for
    w.s.tray_notify = False
    w.notify("登录即将过期", tray=True, route=MS.TRAY_ROUTE_LOGIN)
    assert w._tray_route is None
    w._balloon_clicked()
    assert len(opened) == 3
    w.s.tray_notify = True


# ====================================================================== v0.11: start-up re-points the Run value
RUN_GUI_CHILD = r'''
import json, os, sys
from pathlib import Path

app_dir = Path(os.environ["APPDATA"]) / "COZONE"
app_dir.mkdir(parents=True, exist_ok=True)
(app_dir / "settings.json").write_text(json.dumps({"autostart": sys.argv[1] == "on", "check_updates": False,
                                                  "restore_tasks": False}), "utf-8")
from cozone.core import autostart
calls = []
autostart.refresh_command = lambda enabled: calls.append(enabled) or False
import cozone.gui.main_window as mwmod


class FakeWindow:
    def __init__(self, settings, start_in_tray=False, resume_restored=False):
        self.s = settings

    def _show_from_tray(self):
        pass

    def quit_app(self, force=False):
        pass

    def show_initial(self):
        pass


mwmod.MainWindow = FakeWindow
from cozone.gui import app as appmod


class App(appmod.QApplication):
    def exec(self):
        return 0


appmod.QApplication = App
code = appmod.run_gui()
print("REFRESH", calls, "CODE", code, flush=True)
os._exit(0)
'''


@pytest.mark.parametrize("setting", ["on", "off"])
def test_start_up_hands_the_autostart_setting_to_refresh_command(setting, og_tmp, child_env):
    env = child_env(og_tmp / "appdata")
    p = subprocess.run([sys.executable, "-X", "utf8", "-c", RUN_GUI_CHILD, setting], env=env, capture_output=True,
                       timeout=120)
    out = p.stdout.decode("utf-8", "replace")
    assert p.returncode == 0, out + p.stderr.decode("utf-8", "replace")
    assert f"REFRESH [{setting == 'on'}] CODE 0" in out, out
