"""Z-Library 账密登录：密码只用于本次登录交换，不落盘、不入日志。

登录成功后仅保存站点颁发的会话 cookie（当前 Windows 用户 DPAPI 加密）。
下载仍须本人账号授权；请遵守站点条款与版权法规。
"""
from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QPushButton,
                               QVBoxLayout)

from ..core import zlib_account
from . import theme
from .qthreads import FnWorker, disconnect_all, release
from .studio.widgets import polish_studio_dialog, style_dialog_buttons


class ZlibLoginDialog(QDialog):
    changed = Signal()

    def __init__(self, parent=None, *, proxy=None):
        super().__init__(parent)
        self.setObjectName("zlibLoginDialog")
        self.setWindowTitle("Z-Library 账号")
        self.setMinimumWidth(480)
        self._proxy = proxy
        self._worker = None
        self._verify_worker = None
        self._resend_worker = None
        self._build_ui()
        self._refresh_state()
        self._check_verification()

    def _build_ui(self):
        layout = QVBoxLayout(self)
        polish_studio_dialog(
            self,
            layout,
            "Z-Library 账号登录",
            margins=(18, 16, 18, 16),
            spacing=10,
        )
        self.state_label = QLabel(self)
        self.state_label.setObjectName("zlibLoginState")
        self.state_label.setWordWrap(True)
        self.state_label.setTextFormat(Qt.PlainText)
        layout.addWidget(self.state_label)
        form = QFormLayout()
        self.email_edit = QLineEdit(self)
        self.email_edit.setObjectName("zlibEmail")
        self.email_edit.setAccessibleName("注册邮箱")
        self.email_edit.setMaxLength(254)
        self.password_edit = QLineEdit(self)
        self.password_edit.setObjectName("zlibPassword")
        self.password_edit.setEchoMode(QLineEdit.Password)
        self.password_edit.setMaxLength(256)
        self.password_edit.setAccessibleName("密码")
        form.addRow("邮箱", self.email_edit)
        form.addRow("密码", self.password_edit)
        layout.addLayout(form)
        note = QLabel("仅保存站点 Cookie，按当前 Windows 用户加密。密码不写入磁盘或日志。"
                      "下载需本人账号授权，并遵守站点条款和版权法规。", self)
        note.setWordWrap(True)
        note.setTextFormat(Qt.PlainText)
        note.setProperty("role", "muted")
        layout.addWidget(note)
        buttons = QHBoxLayout()
        self.login_button = QPushButton("登录", self)
        self.login_button.setObjectName("zlibLoginSubmit")
        theme.set_tier(self.login_button, "primary")
        self.login_button.clicked.connect(self._login)
        self.logout_button = QPushButton("退出登录", self)
        self.logout_button.setObjectName("zlibLogout")
        self.logout_button.clicked.connect(self._logout)
        self.resend_button = QPushButton("重发验证邮件", self)
        self.resend_button.setObjectName("zlibResendVerification")
        self.resend_button.setToolTip("下载前需完成邮箱验证")
        self.resend_button.clicked.connect(self._resend)
        self.resend_button.setVisible(False)
        self.close_button = QPushButton("关闭", self)
        self.close_button.clicked.connect(self.reject)
        buttons.addWidget(self.login_button)
        buttons.addWidget(self.logout_button)
        buttons.addWidget(self.resend_button)
        buttons.addStretch(1)
        buttons.addWidget(self.close_button)
        style_dialog_buttons(
            primary=(self.login_button,),
            pill=(self.logout_button, self.resend_button, self.close_button),
        )
        layout.addLayout(buttons)
        self.password_edit.returnPressed.connect(self._login)

    def _refresh_state(self):
        account = zlib_account.active_account()
        if account is not None and account.logged_in:
            self.state_label.setText(f"已登录：{account.email or 'Z-Library 账号'}。"
                                     "会话有效期内可下载本人账号已授权的条目。")
            if account.email and not self.email_edit.text():
                self.email_edit.setText(account.email)
            self.login_button.setText("重新登录")
            self.logout_button.setEnabled(True)
        else:
            self.state_label.setText("未登录。匿名搜索仅书目；登录后“下载”按钮即可取得文件。")
            self.login_button.setText("登录")
            self.logout_button.setEnabled(False)

    def _login(self):
        if self._worker is not None:
            return
        email = self.email_edit.text().strip()
        password = self.password_edit.text()
        if not email or not password:
            self.state_label.setText("请输入邮箱和密码。")
            return
        self.login_button.setEnabled(False)
        self.state_label.setText("正在登录…")
        proxy = self._proxy

        def work(stop):
            return zlib_account.ZlibAccount().login(email, password, cancel=stop, proxy=proxy)

        worker = self._worker = FnWorker(work, abandon=False)
        worker.done.connect(self._login_done)
        worker.start()

    def _login_done(self, result, error):
        worker, self._worker = self._worker, None
        if worker is not None:
            disconnect_all(worker.done)
            release(worker)
        self.password_edit.clear()
        self.login_button.setEnabled(True)
        if error:
            text = str(error)
            for prefix in ("ZlibAccountError: ", "MediaTransportError: "):
                if text.startswith(prefix):
                    text = text[len(prefix):]
            self.state_label.setText(f"登录失败：{text[:200]}")
            return
        self.changed.emit()
        self._refresh_state()
        self.state_label.setText(f"登录成功：{result}。关闭本窗口后重新点击“下载”即可。")
        self._check_verification()

    def _logout(self):
        account = zlib_account.active_account()
        if account is not None:
            account.logout()
        self.resend_button.setVisible(False)
        self.changed.emit()
        self._refresh_state()

    def _check_verification(self):
        account = zlib_account.active_account()
        if account is None or not account.logged_in or self._verify_worker is not None:
            return
        proxy = self._proxy

        def work(stop):
            return account.account_status(cancel=stop, proxy=proxy)

        worker = self._verify_worker = FnWorker(work, abandon=True)
        worker.done.connect(self._verify_done)
        worker.start()

    def _verify_done(self, result, error):
        worker, self._verify_worker = self._verify_worker, None
        if worker is not None:
            disconnect_all(worker.done)
            release(worker)
        if error or not isinstance(result, dict):
            self.resend_button.setVisible(False)
            return
        if result.get("email_verified") is False:
            self.resend_button.setVisible(True)
            self.state_label.setText("邮箱未验证，暂不能下载。可重发邮件，在收件箱或垃圾邮件中完成验证后重试。")
            return
        self.resend_button.setVisible(False)
        account = zlib_account.active_account()
        who = account.email if account is not None and account.email else "Z-Library 账号"
        if result.get("is_premium") is True:
            self.state_label.setText(f"已登录：{who}（高级会员）。可下载站点已发放下载入口的条目。")
        elif result.get("is_premium") is False:
            self.state_label.setText(f"已登录：{who}（免费账号）。部分书籍需付费授权才能下载，可试用免费来源（如 Internet Archive）。")

    def _resend(self):
        if self._resend_worker is not None:
            return
        account = zlib_account.active_account()
        if account is None or not account.logged_in:
            return
        self.resend_button.setEnabled(False)
        self.state_label.setText("正在请求重发验证邮件…")
        proxy = self._proxy

        def work(stop):
            return account.resend_verification(cancel=stop, proxy=proxy)

        worker = self._resend_worker = FnWorker(work, abandon=False)
        worker.done.connect(self._resend_done)
        worker.start()

    def _resend_done(self, result, error):
        worker, self._resend_worker = self._resend_worker, None
        if worker is not None:
            disconnect_all(worker.done)
            release(worker)
        self.resend_button.setEnabled(True)
        if error:
            text = str(error)
            for prefix in ("ZlibAccountError: ", "MediaTransportError: "):
                if text.startswith(prefix):
                    text = text[len(prefix):]
            self.state_label.setText(f"重发失败：{text[:200]}")
            return
        self.state_label.setText("验证邮件已发送。到收件箱或垃圾邮件中完成验证，关闭窗口后重试下载。")

    def shutdown(self):
        for attr in ("_worker", "_verify_worker", "_resend_worker"):
            worker = getattr(self, attr, None)
            setattr(self, attr, None)
            if worker is not None:
                disconnect_all(worker.done)
                worker.cancel()
                release(worker)

    def reject(self):  # noqa: D102 - Esc must also release the owned worker
        self.shutdown()
        super().reject()

    def accept(self):  # noqa: D102
        self.shutdown()
        super().accept()

    def closeEvent(self, event):  # noqa: N802
        self.shutdown()
        super().closeEvent(event)


__all__ = ["ZlibLoginDialog"]
