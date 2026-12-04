"""CNHiFi VIP 登录与防风控状态窗口：密码仅用于本次登录交换，不落盘、不入日志。"""
from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
)

from ..core import cnhifi_account
from . import theme
from .qthreads import FnWorker, disconnect_all, release
from .studio.widgets import polish_studio_dialog, style_dialog_buttons


class CnhifiLoginDialog(QDialog):
    changed = Signal()

    def __init__(self, parent=None, *, proxy=None):
        super().__init__(parent)
        self.setObjectName("cnhifiLoginDialog")
        self.setWindowTitle("CNHiFi (Hi-Res 会员库) 账号")
        self.setMinimumWidth(500)
        self._proxy = proxy
        self._worker = None
        self._verify_worker = None
        self._build_ui()
        self._refresh_state()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        polish_studio_dialog(
            self,
            layout,
            "CNHiFi 会员登录",
            "Cookie 按当前 Windows 用户加密。密码只用于本次登录，不写入磁盘或日志。",
            margins=(18, 16, 18, 16),
            spacing=10,
        )
        self.state_label = QLabel(self)
        self.state_label.setObjectName("cnhifiLoginState")
        self.state_label.setWordWrap(True)
        self.state_label.setTextFormat(Qt.PlainText)
        layout.addWidget(self.state_label)

        form = QFormLayout()
        self.phone_edit = QLineEdit(self)
        self.phone_edit.setObjectName("cnhifiPhone")
        self.phone_edit.setAccessibleName("注册手机号")
        self.phone_edit.setMaxLength(16)
        self.password_edit = QLineEdit(self)
        self.password_edit.setObjectName("cnhifiPassword")
        self.password_edit.setEchoMode(QLineEdit.Password)
        self.password_edit.setMaxLength(256)
        self.password_edit.setAccessibleName("密码")
        form.addRow("手机号", self.phone_edit)
        form.addRow("密码", self.password_edit)
        layout.addLayout(form)

        note = QLabel(
            "请求逐条发送，每次至少间隔 2.5 秒并随机延迟。结果本地缓存，仅播放或下载时读取曲目详情。"
            "遇到 403、429 或异常提示时暂停请求 30 分钟。",
            self,
        )
        note.setWordWrap(True)
        note.setTextFormat(Qt.PlainText)
        note.setProperty("role", "muted")
        layout.addWidget(note)

        buttons = QHBoxLayout()
        self.login_button = QPushButton("登录", self)
        self.login_button.setObjectName("cnhifiLoginSubmit")
        theme.set_tier(self.login_button, "primary")
        self.login_button.clicked.connect(self._login)

        self.check_button = QPushButton("核验 VIP", self)
        self.check_button.setObjectName("cnhifiCheckVip")
        self.check_button.clicked.connect(self._check_status)

        self.reset_cd_button = QPushButton("解除冷却保护", self)
        self.reset_cd_button.setObjectName("cnhifiResetCooldown")
        self.reset_cd_button.clicked.connect(self._reset_cooldown)
        self.reset_cd_button.setVisible(False)

        self.logout_button = QPushButton("退出登录", self)
        self.logout_button.setObjectName("cnhifiLogout")
        self.logout_button.clicked.connect(self._logout)

        self.close_button = QPushButton("关闭", self)
        self.close_button.clicked.connect(self.reject)

        buttons.addWidget(self.login_button)
        buttons.addWidget(self.check_button)
        buttons.addWidget(self.reset_cd_button)
        buttons.addWidget(self.logout_button)
        buttons.addStretch(1)
        buttons.addWidget(self.close_button)
        style_dialog_buttons(
            primary=(self.login_button,),
            pill=(self.check_button, self.reset_cd_button, self.logout_button, self.close_button),
        )
        layout.addLayout(buttons)
        self.password_edit.returnPressed.connect(self._login)

    def _refresh_state(self) -> None:
        account = cnhifi_account.active_account()
        logged = account is not None and account.logged_in
        cd = account.cooldown_remaining if account is not None else 0.0
        self.reset_cd_button.setVisible(cd > 0)
        if logged:
            vip = f" · {account.vip_level}" if account.vip_level else ""
            daily = f"今日请求 {account.daily_requests}/{account.max_daily}"
            if cd > 0:
                mins = max(1, int((cd + 59) // 60))
                self.state_label.setText(
                    f"已登录：{account.account_label or 'VIP 账号'}{vip}。暂停请求约 {mins} 分钟（{daily}）。"
                )
            else:
                self.state_label.setText(
                    f"已登录：{account.account_label or 'VIP 账号'}{vip}（{daily}）。可搜索 Hi-Res 专辑并转网盘下载。"
                )
            self.login_button.setText("重新登录")
            self.logout_button.setEnabled(True)
            self.check_button.setEnabled(True)
        else:
            self.state_label.setText("未登录，音乐搜索不访问 CNHiFi。")
            self.login_button.setText("登录")
            self.logout_button.setEnabled(False)
            self.check_button.setEnabled(False)

    def _login(self) -> None:
        if self._worker is not None:
            return
        phone = self.phone_edit.text().strip()
        password = self.password_edit.text()
        if not phone or not password:
            self.state_label.setText("请输入 11 位手机号和密码。")
            return
        self.login_button.setEnabled(False)
        self.state_label.setText("正在登录 CNHiFi…")
        proxy = self._proxy

        def work(stop):
            return cnhifi_account.CnhifiAccount().login(phone, password, cancel=stop, proxy=proxy)

        worker = self._worker = FnWorker(work, abandon=False)
        worker.done.connect(self._login_done)
        worker.start()

    def _login_done(self, result, error) -> None:
        worker, self._worker = self._worker, None
        if worker is not None:
            disconnect_all(worker.done)
            release(worker)
        self.password_edit.clear()
        self.login_button.setEnabled(True)
        if error:
            text = str(error)
            for prefix in ("CnhifiAccountError: ", "MediaTransportError: "):
                if text.startswith(prefix):
                    text = text[len(prefix):]
            self.state_label.setText(f"登录失败：{text[:220]}")
            self._refresh_state()
            return
        self.changed.emit()
        self._refresh_state()
        self.state_label.setText(f"登录成功：{result}。可搜索 Hi-Res 专辑。")

    def _check_status(self) -> None:
        account = cnhifi_account.active_account()
        if account is None or not account.logged_in or self._verify_worker is not None:
            return
        self.check_button.setEnabled(False)
        self.state_label.setText("正在核验会员中心会话状态…")
        proxy = self._proxy

        def work(stop):
            return account.account_status(cancel=stop, proxy=proxy)

        worker = self._verify_worker = FnWorker(work, abandon=True)
        worker.done.connect(self._check_done)
        worker.start()

    def _check_done(self, result, error) -> None:
        worker, self._verify_worker = self._verify_worker, None
        if worker is not None:
            disconnect_all(worker.done)
            release(worker)
        self._refresh_state()
        if error:
            self.state_label.setText(f"核验异常：{str(error)[:200]}")
            return
        if isinstance(result, dict):
            if not result.get("authenticated"):
                self.state_label.setText("会话已失效，请重新登录账号。")
            else:
                vip = result.get("vip_level") or "已验证会员"
                self.state_label.setText(
                    f"核验通过：{result.get('account') or 'VIP 账号'} · {vip}（今日请求 {result.get('daily_requests', 0)}/{result.get('max_daily', 180)}）。"
                )
            self.changed.emit()

    def _reset_cooldown(self) -> None:
        account = cnhifi_account.active_account()
        if account is not None:
            account.reset_risk_cooldown()
        self._refresh_state()
        self.changed.emit()

    def _logout(self) -> None:
        account = cnhifi_account.active_account()
        if account is not None:
            account.logout()
        self.changed.emit()
        self._refresh_state()

    def shutdown(self) -> None:
        """Cancel and release both owned workers; idempotent, safe from every close path."""
        for attr in ("_worker", "_verify_worker"):
            worker = getattr(self, attr, None)
            setattr(self, attr, None)
            if worker is not None:
                disconnect_all(worker.done)
                worker.cancel()
                release(worker)

    def reject(self) -> None:  # noqa: D102 - Esc must also release the owned workers
        self.shutdown()
        super().reject()

    def accept(self) -> None:  # noqa: D102
        self.shutdown()
        super().accept()

    def closeEvent(self, event) -> None:  # noqa: N802
        self.shutdown()
        super().closeEvent(event)


__all__ = ["CnhifiLoginDialog"]
