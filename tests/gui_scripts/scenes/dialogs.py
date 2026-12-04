"""Scene ``dialogs`` (G4): every secondary window of the main window - 设置 (every page), 订阅, 平台状态,
已下载内容 (list, grid, 新内容, 大图浏览), 内核更新, 登录 (lite) and 登录管理, Cookie 状态, 维护 (three pages) - each
at 1280×800 and at its own default size (``@default``)."""
from __future__ import annotations

WINDOWS = ("settings", "subscriptions", "health", "library", "update", "login", "cookie", "maintenance")
TITLES = {
    "settings_general": "设置 → 常规", "settings_concurrency": "设置 → 并发与速度",
    "settings_cookie": "设置 → 登录 / Cookie", "settings_quality": "设置 → 画质与大小",
    "settings_network": "设置 → 网络",
    "settings_bt": "设置 → BT 下载", "settings_youtube": "设置 → YouTube",
    "settings_platforms": "设置 → 平台：下载方式、登录、节奏、保存位置和状态（只读）",
    "subscriptions": "订阅更新（4 个订阅，连续失败 3 / 1）", "health": "平台状态（正常 / 限流 / 当前版本不支持）",
    "subscriptions_filtered": "订阅更新：筛到 Instagram，「全部更新」变成「更新显示的 1 个」"
                              "（「更多 ▾」里是「更新全部」）",
    "settings_concurrency_all": "设置 → 并发与速度：点了「显示全部平台」（全部网页平台，含 v0.17 新增的）",
    "settings_network_all": "设置 → 网络：点了「显示全部平台」",
    "settings_quality_all": "设置 → 画质与大小：点了「显示全部平台」",
    "library_list": "已下载内容 · 列表（含 5 条「新」）",
    "library_grid": "已下载内容 · 网格（「新」角标）",
    "library_new": "已下载内容 · 新内容（订阅自动更新带来、还没看过的作品）",
    "viewer": "大图浏览（九图作品第 2 / 9 张，收藏 + 标签）", "update": "内核更新（空闲）",
    "login_manual": "登录（精简版 ManualLoginDialog）", "login_manager": "登录管理（精简版）",
    "cookie": "Cookie 状态（正常 / 7 天内过期 / 已过期 / 文件不存在 / 浏览器 / 未配置）",
    "maintenance_storage": "维护 → 存储占用（8 个平台的占比条 + 表格）",
    "maintenance_cleanup": "维护 → 清理（缩略图 / .part / 旧日志 / 旧诊断包）",
    "maintenance_diag": "维护 → 诊断",
}


def shoot(ctx) -> None:
    sh, w, shots, only = ctx.sh, ctx.w, ctx.shots, ctx.only
    from PySide6.QtCore import QItemSelectionModel, QPoint, QRect, Qt

    from cozone.gui import login_dialog as ld
    from cozone.gui.cookie_dialog import CookieStatusDialog
    from cozone.gui.maintenance_dialog import MaintenanceDialog
    from cozone.gui.settings_dialog import SettingsDialog
    from cozone.gui.update_dialog import UpdateDialog
    from cozone.gui.viewer import ViewerDialog

    FULL, pump, show_hidden, step = sh.FULL, sh.pump, sh.show_hidden, sh.step

    # ---- settings: every page
    if "settings" in only:
        probe = SettingsDialog(w.s, w)
        n_tabs = probe.tabs.count()
        probe.deleteLater()
        # (v0.14: bt, youtube)
        names = ["general", "concurrency", "cookie", "network", "quality", "bt", "youtube", "platforms"]
        for i in range(n_tabs):
            name = names[i] if i < len(names) else f"tab{i + 1}"
            dlg = SettingsDialog(w.s, w, tab=i)
            show_hidden(dlg)
            sh.WINDOW_TITLES.setdefault(f"settings_{name}", f"设置 → {dlg.tabs.tabText(i)}")
            shots.grab(dlg, f"settings_{name}@default", None)
            shots.grab(dlg, f"settings_{name}", FULL)
            dlg.close()
            dlg.deleteLater()
            pump(0.05)
        # 「显示全部平台」 brings back every row of the three tables that list the web platforms (v0.17: with the
        # platforms added then - one row each)
        for name in ("concurrency", "network", "quality"):
            dlg = SettingsDialog(w.s, w, tab=name)
            show_hidden(dlg)
            dlg.show_all_btn.show_all = True
            dlg.show_all_btn.apply()
            shots.grab(dlg, f"settings_{name}_all@default", None)
            dlg.close()
            dlg.deleteLater()
            pump(0.05)

    # ---- subscriptions
    if "subscriptions" in only:
        sh.seed_new(w)                            # v0.9: NASA and 人民日报 carry a 「新 N」 pill
        w._open_subscriptions()
        dlg = w._subs_dlg
        dlg.hide()
        show_hidden(dlg)
        w._update_status()                        # 下次订阅自动更新 line
        dlg.table.selectRow(0)
        shots.grab(dlg, "subscriptions@default", None)
        shots.grab(dlg, "subscriptions", FULL)
        # v0.16: with a filter on, the update button names what it updates
        dlg.platform_filter.setCurrentIndex(max(0, dlg.platform_filter.findData("instagram")))
        shots.grab(dlg, "subscriptions_filtered", None)
        dlg.platform_filter.setCurrentIndex(0)
        dlg.close()
        pump(0.05)

    # ---- platform health
    if "health" in only:
        dlg = w._open_health()
        dlg.hide()
        show_hidden(dlg)
        shots.grab(dlg, "health@default", None)
        shots.grab(dlg, "health", FULL)
        dlg.close()
        pump(0.05)

    # ---- library: list + grid
    if "library" in only:
        n = sh.seed_library(sh.OUT_DIR)
        res = w.library.scan(sh.OUT_DIR)
        step(f"library: {n} posts seeded, scan -> {res}")
        # v0.8: a few favorites (★ column / grid star) and tags (标签 column + combo)
        lib_ids = [r["id"] for r in w.library.search(limit=40)]
        if hasattr(w.library, "set_favorite") and lib_ids:
            w.library.set_favorite(lib_ids[0:6:2], True)
            w.library.add_tags(lib_ids[:4], "旅行, 风景")
            w.library.add_tags(lib_ids[4:7], "美食")
        step(f"library: {sh.seed_new(w)} posts marked 「新」")
        dlg = w._open_library()
        dlg.hide()
        show_hidden(dlg)
        default = (dlg.width(), dlg.height())
        dlg.set_view("list")
        dlg.refresh()
        dlg.wait_idle(15)
        pump(0.2)
        dlg.table.selectRow(1)
        shots.grab(dlg, "library_list@default", default)
        shots.grab(dlg, "library_list", FULL)
        dlg.resize(*default)
        dlg.set_view("grid")
        pump(0.3)                                 # the view paints -> requests thumbnails for visible tiles
        for _ in range(3):
            dlg.loader.wait_idle(30)
            pump(0.3)
            dlg.grid.viewport().update()
            pump(0.2)
        dlg.grid.selectionModel().clearSelection()
        dlg.grid.setCurrentIndex(dlg.grid_model.index(2, 0))
        dlg.grid.selectionModel().select(dlg.grid_model.index(2, 0), QItemSelectionModel.Select)
        pump(0.2)

        def tiles() -> list[QRect]:
            out_rects = []
            vp = dlg.grid.viewport()
            for i in range(dlg.grid_model.rowCount()):
                r = dlg.grid.visualRect(dlg.grid_model.index(i, 0))
                if r.isValid() and r.intersects(vp.rect()):
                    tl = vp.mapTo(dlg, r.topLeft())
                    out_rects.append(QRect(tl, r.size()))
            return out_rects

        shots.grab(dlg, "library_grid@default", default, exclude=tiles())
        dlg.resize(*FULL)
        pump(0.3)
        for _ in range(3):
            dlg.loader.wait_idle(30)
            pump(0.3)
        shots.grab(dlg, "library_grid", FULL, exclude=tiles())

        # v0.9: the 新内容 list (5 posts) and 大图浏览 on the nine-picture post, page 2 / 9
        dlg.resize(*default)
        dlg.set_view("list", persist=False)
        dlg.cb_new.setChecked(True)
        dlg.refresh()
        dlg.wait_idle(15)
        pump(0.2)
        dlg.table.selectRow(0)
        shots.grab(dlg, "library_new", FULL)
        dlg.cb_new.setChecked(False)
        dlg.refresh()
        dlg.wait_idle(15)
        nine = next((r for r in dlg.rows if r["work_id"] == sh.NINE), None)
        if nine is not None:
            w.library.add_tags([nine["id"]], "九宫格, 新闻")
            w.library.set_favorite([nine["id"]], True)
            dlg.refresh()
            dlg.wait_idle(15)
            idx = next(i for i, r in enumerate(dlg.rows) if r["work_id"] == sh.NINE)
            v = ViewerDialog(dlg, dlg.rows, idx, dlg.query(), dlg.total, parent=dlg)
            v.setAttribute(Qt.WA_DontShowOnScreen, True)
            v.resize(1180, 780)                       # viewer.DEFAULT_SIZE (ui_state.ini may hold the last pass's)
            v.show()
            pump(0.2)
            v.decoder.wait_idle(20)
            v.show_file(1)                            # 「2 / 9」

            def settle_viewer(size: tuple[int, int]) -> list[QRect]:
                v.resize(*size)
                pump(0.4)                             # the resize debounce re-decodes for the bigger canvas
                v.decoder.wait_idle(20)
                pump(0.2)
                return [QRect(v.canvas.mapTo(v, QPoint(0, 0)), v.canvas.size())]

            shots.grab(v, "viewer@default", None, exclude=settle_viewer((1180, 780)))
            shots.grab(v, "viewer", None, exclude=settle_viewer(FULL))
            v.close()
            pump(0.1)
        else:
            step(f"viewer: post {sh.NINE} not in the library - no viewer shot")
        dlg.loader.shutdown()
        dlg.close()
        pump(0.05)

    # ---- update dialog (idle, offline stub)
    if "update" in only:
        dlg = UpdateDialog(w)
        show_hidden(dlg)
        sh.wait_until(lambda: dlg._worker is None, 15)
        pump(0.2)
        shots.grab(dlg, "update@default", None)
        shots.grab(dlg, "update", FULL)
        dlg.close()
        dlg.deleteLater()
        pump(0.05)

    # ---- lite login dialog + login manager
    if "login" in only:
        dlg = ld.ManualLoginDialog("douyin", w)
        show_hidden(dlg)
        shots.grab(dlg, "login_manual@default", None)
        shots.grab(dlg, "login_manual", FULL)
        dlg.close()
        dlg.deleteLater()
        lm = ld.LoginManager(w)
        show_hidden(lm)
        shots.grab(lm, "login_manager@default", None)
        shots.grab(lm, "login_manager", FULL)
        lm.close()
        lm.deleteLater()
        pump(0.05)

    # ---- Cookie 状态 (synthetic cookies.txt files in the redirected %APPDATA%)
    if "cookie" in only:
        sh.seed_cookies(w)
        dlg = CookieStatusDialog(w, w.s)
        show_hidden(dlg)
        dlg.wait_idle(10)                        # v0.7.1: the cookie files are read in a worker thread
        pump(0.05)
        shots.grab(dlg, "cookie@default", None)
        shots.grab(dlg, "cookie", FULL)
        dlg.close()
        dlg.deleteLater()
        pump(0.05)

    # ---- 维护: 存储占用 / 清理 / 诊断 (fake download tree + fake appdata)
    if "maintenance" in only:
        sh.seed_library(sh.OUT_DIR)
        sh.seed_maintenance(sh.OUT_DIR)
        if w.library is not None and "library" not in only:
            w.library.scan(sh.OUT_DIR)
        dlg = MaintenanceDialog(w.s, lib=w.library, sched=w.sched, parent=w)
        show_hidden(dlg)
        dlg.wait_idle(20)
        pump(0.2)
        default = (dlg.width(), dlg.height())
        for i, name in enumerate(("storage", "cleanup", "diag")):
            dlg.tabs.setCurrentIndex(i)
            pump(0.1)
            if i == 0:
                dlg.table.selectRow(0)
            sh.WINDOW_TITLES.setdefault(f"maintenance_{name}", f"维护 → {dlg.tabs.tabText(i)}")
            shots.grab(dlg, f"maintenance_{name}@default", default)
            shots.grab(dlg, f"maintenance_{name}", FULL)
        dlg.close()
        dlg.deleteLater()
        pump(0.05)
