"""小红书 in the GUI (offscreen, in-process Qt): the 8th row of every per-platform table of 设置 (并发 / Cookie /
网络 / 画质) incl. saving, Cookie 状态, 登录管理 and 平台状态, and the platform colour (>= 3:1 on the window in the
light and the dark theme, like the other platform tints)."""
from __future__ import annotations

import time

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from cozone.core.settings import LOGIN_PLATFORMS, PLATFORMS, Settings, login_cookie_file
from tests import qt_helpers

ROW = PLATFORMS.index("xiaohongshu")


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture(autouse=True)
def no_registry_no_webengine(monkeypatch):
    from cozone.core import autostart
    from cozone.gui import login_dialog as ld

    monkeypatch.setattr(autostart, "set_enabled", lambda on: True)
    monkeypatch.setattr(ld, "_webengine", False)          # the lite dialogs: never import QtWebEngine here


def test_settings_dialog_rows_and_save(fresh_appdata, og_tmp):
    from cozone.gui.settings_dialog import SettingsDialog

    s = Settings.load()
    s.out_dir = str(og_tmp / "dl")
    dlg = SettingsDialog(s, None)
    try:
        for t in (dlg.plat, dlg.px, dlg.quality_table):
            assert t.rowCount() == len(PLATFORMS) and t.item(ROW, 0).text() == "小红书"
        # v0.14: the Cookie table has the platforms with a login only (YouTube is anonymous)
        assert dlg.ck.rowCount() == len(LOGIN_PLATFORMS) and dlg.ck.item(ROW, 0).text() == "小红书"
        assert dlg._lim["xiaohongshu"].value() == 1 and dlg._slp["xiaohongshu"].value() == 3.0
        assert dlg._pxw["xiaohongshu"][0].currentData() == "global" and dlg._qcap["xiaohongshu"].currentData() == 0
        dlg._lim["xiaohongshu"].setValue(2)
        dlg._slp["xiaohongshu"].setValue(4.5)
        pol = dlg._pxw["xiaohongshu"][0]
        pol.setCurrentIndex(pol.findData("direct"))
        cb = dlg._qcap["xiaohongshu"]
        cb.setCurrentIndex(cb.findData(720))
        dlg._save()
    finally:
        dlg.deleteLater()
    t = Settings.load()
    assert (t.limits["xiaohongshu"], t.sleep["xiaohongshu"], t.proxy_policy["xiaohongshu"],
            t.quality_cap["xiaohongshu"]) == (2, 4.5, "direct", 720)
    assert t.proxy_for("xiaohongshu") is None


def test_cookie_status_and_login_manager_rows(fresh_appdata):
    from cozone.gui.cookie_dialog import COL_PLATFORM, COL_SOURCE, COL_STATE, CookieStatusDialog
    from cozone.gui.login_dialog import LoginManager

    s = Settings.load()
    exp = int(time.time() + 120 * 86400)
    login_cookie_file("xiaohongshu").write_text(
        "# Netscape HTTP Cookie File\n"
        f".xiaohongshu.com\tTRUE\t/\tTRUE\t{exp}\ta1\tdummy\n"
        f".xiaohongshu.com\tTRUE\t/\tTRUE\t{exp}\tweb_session\tdummy\n", "utf-8")
    dlg = CookieStatusDialog(None, s)
    try:
        assert dlg.wait_idle(10), "cookie read did not finish"
        t = dlg.table
        assert t.rowCount() == len(LOGIN_PLATFORMS) and t.item(ROW, COL_PLATFORM).text() == "小红书"
        assert t.item(ROW, COL_SOURCE).text() == "登录助手" and t.item(ROW, COL_STATE).text() == "正常"
        assert dlg._logout_buttons["xiaohongshu"].isEnabled()
    finally:
        dlg.shutdown()
        dlg.deleteLater()
    lm = LoginManager(None, s)
    try:
        assert lm.table.rowCount() == len(LOGIN_PLATFORMS)
        assert lm.table.item(ROW, 0).text() == "小红书" and lm.table.item(ROW, 1).text() == "✅ 已登录"
        assert lm.table.cellWidget(ROW, 2).text() == "退出登录"
    finally:
        lm.deleteLater()


def test_health_dialog_row(og_tmp):
    from cozone.core import probe_urls
    from cozone.core.health import HealthStore, ProbeResult
    from cozone.gui.health_dialog import HealthDialog

    store = HealthStore(og_tmp / "health.json")
    store.add_run({"xiaohongshu": ProbeResult(True, None, "解析到 2 个文件", time.time(), 0.8)})
    dlg = HealthDialog(store, lambda: False, lambda: False)
    try:
        rows = {dlg.table.item(r, 0).data(Qt.UserRole): r for r in range(dlg.table.rowCount())}
        assert set(rows) == set(probe_urls.PLATFORMS) and "xiaohongshu" in rows    # (the probed platforms)
        r = rows["xiaohongshu"]
        assert dlg.table.item(r, 0).text() == "小红书" and dlg.table.item(r, 2).text() == "正常"
        assert dlg.table.item(r, 3).text() == "0.8 秒"
    finally:
        dlg.deleteLater()


def test_platform_colour_contrast_in_both_themes():
    from PySide6.QtGui import QPalette

    from cozone.gui import app as A
    from cozone.gui.task_model import PLATFORM_COLORS, _label_platform, platform_color

    assert PLATFORM_COLORS["xiaohongshu"] == "xiaohongshu" and _label_platform("xiaohongshu") == "小红书"
    seen = {}
    for theme in ("light", "dark"):
        A.apply_theme(theme)
        pal = QApplication.instance().palette()
        c = A.ui_color("xiaohongshu")
        assert c.isValid() and platform_color("xiaohongshu") == c
        for role in (QPalette.Window, QPalette.Base):
            assert A.contrast(c, pal.color(role)) >= 3.0, (theme, c.name(), role)
        seen[theme] = c.name()
    assert seen["light"] != seen["dark"]
    # distinguishable from the other red platform tints
    for other in ("weibo", "douyin"):
        assert A.SEMANTIC_COLORS["xiaohongshu"] != A.SEMANTIC_COLORS[other]
    A.apply_theme("light")
