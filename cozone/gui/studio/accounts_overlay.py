"""Unified Accounts, Cookies, Z-Library & Search Proxy Matrix Dialog."""
from __future__ import annotations

from PySide6.QtCore import QObject, Qt, SIGNAL, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ...core import cookies as CK, login_guard
from ...core.models import PLATFORM_LABELS, Platform
from ...core.platform_groups import LOGIN_PROMPT_NETDISK_KEYS
from ...core.settings import LOGIN_PLATFORMS
from ..login_dialog import LoginBrowser, confirm_logout, is_logged_in, logout, webengine_available
from ..qthreads import FnWorker, disconnect_all, release
from .theme import apply_windows_titlebar
from .widgets import KpiMetricCard, PlatformAvatar, StatusBadge, StudioDialogHeader, apply_studio_chrome


class AccountsDialog(QDialog):
    """Clean single-matrix dialog uniting LoginManager, CookieStatus, Z-Library, and Clash Proxy."""

    credentials_changed = Signal()

    def __init__(self, host_obj, parent: QWidget | None = None, *, focus_platform: str = ""):
        super().__init__(parent)
        self.setObjectName("ogStudioModal")
        self.setWindowTitle("账号与会员中心")
        self.resize(880, 620)
        self._host = host_obj
        self._focus_platform = focus_platform
        self._closed = False
        self._check_workers: list = []

        root = QVBoxLayout(self)
        root.setContentsMargins(22, 18, 22, 18)
        root.setSpacing(14)

        self._header = StudioDialogHeader(
            "账号与会员中心",
            "管理各平台登录凭据与会员状态",
            self,
        )
        if self._focus_platform == "cnhifi":
            self.cnhifi_quick_btn = QPushButton("登录 CNHiFi 会员…", self)
            self.cnhifi_quick_btn.setProperty("tier", "primary")
            self.cnhifi_quick_btn.setCursor(Qt.PointingHandCursor)
            self.cnhifi_quick_btn.clicked.connect(self._open_cnhifi_login)
            self._header.add_action(self.cnhifi_quick_btn)

        self.ext_members_btn = QPushButton("扩展会员", self)
        self.ext_members_btn.setProperty("pill", True)
        self.ext_members_btn.setCursor(Qt.PointingHandCursor)
        self.ext_members_btn.setToolTip("管理独立站点会员凭据")
        ext_menu = QMenu(self.ext_members_btn)
        ext_menu.addAction("CNHiFi Hi-Res 会员…", self._open_cnhifi_login)
        ext_menu.addAction("Z-Library 书库账号…", self._open_zlib_login)
        self.ext_members_btn.setMenu(ext_menu)
        self._header.add_action(self.ext_members_btn)
        root.addWidget(self._header)

        # Health Summary KPI Row
        kpi_row = QHBoxLayout()
        kpi_row.setContentsMargins(0, 0, 0, 0)
        kpi_row.setSpacing(10)
        self._kpi_logged = KpiMetricCard("已登录凭据", "0", f"共 {len(LOGIN_PLATFORMS)} 个平台", role="ok", parent=self)
        self._kpi_held = KpiMetricCard("待处理验证", "0", "风控或滑块验证", role="warn", parent=self)
        self._kpi_pending = KpiMetricCard("未配置账号", "0", "按需点击卡片登录", role="text", parent=self)
        for card in (self._kpi_logged, self._kpi_held, self._kpi_pending):
            kl = card.layout()
            if kl is not None:
                kl.setContentsMargins(12, 6, 12, 6)
                kl.setSpacing(1)
            card.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Maximum)
            kpi_row.addWidget(card, 1)
        root.addLayout(kpi_row)

        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        self._scroll = scroll
        self._grid_host = QWidget()
        self._sections_lay = QVBoxLayout(self._grid_host)
        self._sections_lay.setContentsMargins(2, 2, 6, 4)
        self._sections_lay.setSpacing(12)
        self._card_grids: list[QGridLayout] = []
        self._platform_cards: dict[str, QFrame] = {}
        self._grid = self
        scroll.setWidget(self._grid_host)
        root.addWidget(scroll, 1)

        foot = QHBoxLayout()
        self._status_lbl = QLabel("", self)
        self._status_lbl.setProperty("role", "muted")
        foot.addWidget(self._status_lbl, 1)
        close_btn = QPushButton("完成", self)
        close_btn.setProperty("tier", "primary")
        close_btn.setMinimumWidth(88)
        close_btn.setCursor(Qt.PointingHandCursor)
        close_btn.clicked.connect(self.accept)
        foot.addWidget(close_btn)
        root.addLayout(foot)

        apply_studio_chrome(self, animate=True)
        self.refresh()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        apply_windows_titlebar(self)
        focus_card = self._platform_cards.get(self._focus_platform)
        if focus_card is not None:
            self._scroll.ensureWidgetVisible(focus_card)

    def count(self) -> int:
        return sum(g.count() for g in self._card_grids)

    def refresh(self) -> None:
        self._card_grids.clear()
        self._platform_cards.clear()
        while self._sections_lay.count():
            item = self._sections_lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()

        netdisk_keys = [p for p in LOGIN_PLATFORMS if p in LOGIN_PROMPT_NETDISK_KEYS]
        social_keys = [p for p in LOGIN_PLATFORMS if p not in netdisk_keys]

        logged_n = 0
        held_n = 0
        for p in LOGIN_PLATFORMS:
            if is_logged_in(p):
                logged_n += 1
            try:
                if login_guard.held(p):
                    held_n += 1
            except Exception:
                pass
        self._kpi_logged.set_value(f"{logged_n} / {len(LOGIN_PLATFORMS)}")
        self._kpi_held.set_value(str(held_n))
        self._kpi_pending.set_value(str(max(0, len(LOGIN_PLATFORMS) - logged_n)))

        for section_title, group in (("登录网盘通道", netdisk_keys), ("社交与内容平台", social_keys)):
            if not group:
                continue
            sec_wrap = QWidget(self._grid_host)
            sec_lay = QVBoxLayout(sec_wrap)
            sec_lay.setContentsMargins(0, 0, 0, 0)
            sec_lay.setSpacing(8)
            sec_lbl = QLabel(f"{section_title} ({len(group)})", sec_wrap)
            sec_lbl.setProperty("role", "section")
            sec_lay.addWidget(sec_lbl)
            grid = QGridLayout()
            grid.setContentsMargins(0, 0, 0, 0)
            grid.setSpacing(10)
            for idx, p in enumerate(group):
                card = self._build_platform_card(p)
                self._platform_cards[p] = card
                grid.addWidget(card, idx // 2, idx % 2)
                card.show()
            sec_lay.addLayout(grid)
            self._card_grids.append(grid)
            self._sections_lay.addWidget(sec_wrap)
        self._sections_lay.addStretch(1)

    def _build_platform_card(self, p: str) -> QFrame:
        card = QFrame(self._grid_host)
        card.setProperty("card", True)
        if p == self._focus_platform:
            card.setProperty("focusActive", True)
        lay = QVBoxLayout(card)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(8)

        label = PLATFORM_LABELS[Platform(p)]
        logged = is_logged_in(p)
        try:
            hold = login_guard.held(p)
        except Exception:
            hold = None
        choice = self._host.s.cookie_choice(p)
        acc = CK.account_text(p) if logged else ""

        top = QHBoxLayout()
        top.setSpacing(10)
        top.addWidget(PlatformAvatar(p, label[:2], card, size=34))
        info = QVBoxLayout()
        info.setSpacing(1)
        name_row = QHBoxLayout()
        name_row.setSpacing(6)
        name_lbl = QLabel(label, card)
        nf = QFont(name_lbl.font())
        nf.setWeight(QFont.Weight.DemiBold)
        name_lbl.setFont(nf)
        name_row.addWidget(name_lbl)
        if hold:
            name_row.addWidget(StatusBadge("需验证", "warn", card))
        elif logged:
            name_row.addWidget(StatusBadge("已登录", "ok", card))
        else:
            name_row.addWidget(StatusBadge("未登录", "muted", card))
        name_row.addStretch(1)
        info.addLayout(name_row)

        ck_st = CK.cookie_status(p, self._host.s)
        detail_summary = f"{ck_st.source_text} · {ck_st.state_text}"
        det_lbl = QLabel(str(acc or detail_summary), card)
        det_lbl.setProperty("role", "muted")
        try:
            det_lbl.setToolTip(str(ck_st.detail()))
        except Exception:
            pass
        info.addWidget(det_lbl)
        top.addLayout(info, 1)
        lay.addLayout(top)

        bottom = QHBoxLayout()
        bottom.setSpacing(6)
        mode_combo = QComboBox(card)
        for m, txt in (("auto", "自动"), ("browser", "读取系统浏览器"), ("file", "cookies.txt"), ("none", "不使用")):
            mode_combo.addItem(txt, m)
        ci = mode_combo.findData(choice.mode)
        if ci >= 0:
            mode_combo.setCurrentIndex(ci)
        mode_combo.currentIndexChanged.connect(
            lambda _i, pp=p, cb=mode_combo: self._change_cookie_mode(pp, str(cb.currentData() or "auto"))
        )
        bottom.addWidget(mode_combo, 1)

        if hold:
            v_btn = QPushButton("处理验证", card)
            v_btn.setProperty("tier", "primary")
            v_btn.clicked.connect(lambda _c=False, pp=p: self._login(pp, verify=True))
            bottom.addWidget(v_btn)

        if logged:
            out_btn = QPushButton("退出", card)
            out_btn.setProperty("tier", "danger")
            out_btn.clicked.connect(lambda _c=False, pp=p: self._logout(pp))
            bottom.addWidget(out_btn)
        else:
            in_btn = QPushButton("登录" if webengine_available() else "配置凭据", card)
            in_btn.setProperty("tier", "primary")
            in_btn.clicked.connect(lambda _c=False, pp=p: self._login(pp, verify=False))
            bottom.addWidget(in_btn)

        chk_btn = QPushButton("核验", card)
        chk_btn.clicked.connect(lambda _c=False, pp=p: self._check_one(pp))
        bottom.addWidget(chk_btn)
        lay.addLayout(bottom)
        return card

    def _change_cookie_mode(self, p: str, mode: str) -> None:
        ck = dict(self._host.s.cookies or {})
        entry = dict(ck.get(p) or {"mode": "auto", "file": "", "browser": "firefox"})
        if mode == "file":
            f, _ = QFileDialog.getOpenFileName(self, f"选择 {p} 的 cookies.txt", "", "Cookie 文件 (*.txt);;所有文件 (*)")
            if not f:
                self.refresh()
                return
            entry["mode"] = "file"
            entry["file"] = f
        else:
            entry["mode"] = mode
        ck[p] = entry
        self._host.s.cookies = ck
        self._host.s.save()
        self._host.refresh_queued_specs()
        self._status_lbl.setText(f"已更新 {PLATFORM_LABELS[Platform(p)]} 的 Cookie 来源为「{mode}」")

    def _login(self, p: str, *, verify: bool = False) -> None:
        dlg = LoginBrowser(p, self, self._host.s, verify=verify)
        res = dlg.exec()
        saved = res == QDialog.Accepted or getattr(dlg, "result", "") in ("saved", "verified") or is_logged_in(p)
        dlg.deleteLater()
        if saved and getattr(self._host, "_bulk_dispatcher", None) is not None:
            try:
                self._host._bulk_dispatcher.login_saved(p)
            except Exception:
                pass
        self._host.refresh_queued_specs()
        self.refresh()
        self._status_lbl.setText(
            f"已刷新 {PLATFORM_LABELS[Platform(p)]} 授权状态" if saved
            else f"{PLATFORM_LABELS[Platform(p)]} 登录弹窗已关闭（未保存新凭据）"
        )

    def _logout(self, p: str) -> None:
        if not confirm_logout(self, p):
            return
        logout(p, self._host.s, keep_choice=True)
        self._host.refresh_queued_specs()
        self.refresh()

    def _check_one(self, p: str) -> None:
        label = PLATFORM_LABELS[Platform(p)]
        self._status_lbl.setText(f"正在后台核验 {label} 登录状态…")
        settings_copy = self._host.s

        def _work(_stop):
            return CK.check_login(p, settings_copy, "")

        w = FnWorker(_work)
        self._check_workers.append(w)

        def _done(res, err):
            if w in self._check_workers:
                self._check_workers.remove(w)
            release(w)
            if self._closed:
                return
            if err:
                self._status_lbl.setText(f"{label} 核验出错：{err}")
            else:
                self._status_lbl.setText(f"{label} 核验：{getattr(res, 'detail', str(res))}")
            self.refresh()

        QObject.connect(w, SIGNAL("done(PyObject,PyObject)"), self, _done, Qt.QueuedConnection)
        w.start()

    def shutdown(self) -> None:
        self._closed = True
        for w in list(self._check_workers):
            w.cancel()
            disconnect_all(w.done)
            release(w)
        self._check_workers.clear()

    def done(self, result: int) -> None:  # noqa: N802
        self.shutdown()
        super().done(result)

    def closeEvent(self, event) -> None:  # noqa: N802
        self.shutdown()
        super().closeEvent(event)

    def _open_proxy_manager(self) -> None:
        from ..proxy_manager_dialog import ProxyManagerDialog
        dlg = ProxyManagerDialog(self, manager=self._host.proxy_manager())
        dlg.exec()
        dlg.deleteLater()

    def _open_zlib_login(self) -> None:
        from ..zlib_login_dialog import ZlibLoginDialog
        dlg = ZlibLoginDialog(self, proxy=self._host.s.proxy_for("sites"))
        dlg.exec()
        dlg.deleteLater()

    def _open_cnhifi_login(self) -> None:
        from ..cnhifi_login_dialog import CnhifiLoginDialog
        dlg = CnhifiLoginDialog(self, proxy=self._host.s.proxy_for("sites"))
        dlg.changed.connect(self.credentials_changed)
        dlg.exec()
        dlg.deleteLater()
