"""「BT / 磁力下载须知」 (v0.14): read once before the first BT task the user adds by hand.

Only the manual paths ask (开始下载 with a magnet link, a dropped or opened .torrent): autostart, restored tasks,
继续 / 重试, a takeover, the tray and every other unattended path never open a modal window, and BT tasks are never
created by them.  The confirmed version is ``Settings.bt_notice_ack``; raising :data:`NOTICE_VERSION` asks again once.
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import QDialog, QHBoxLayout, QLabel, QPushButton, QVBoxLayout

from .app import break_path, plain
from .studio.widgets import polish_studio_dialog, style_dialog_buttons

NOTICE_VERSION = 1
TITLE = "BT / 磁力下载须知"
GO, SETTINGS, CANCEL = "go", "settings", "cancel"
BTN_GO, BTN_SETTINGS, BTN_CANCEL = "我知道了，开始下载", "先去 BT 设置", "取消"
POINTS = (
    "① 下载时会把已下载的部分上传给同种子的用户，无法完全关闭。"
    "默认限速 1 MB/s，下载完成即停，不做种。",
    "② 同种子的用户、Tracker 和 DHT 节点可见你的公网 IP。"
    "BT 流量也会经过已开启的 VPN 或 Clash TUN，很多 VPN / 机场的条款禁止 BT / P2P，可能被封号。",
    "③ 在日本，下载或上传未经授权的作品违法，部分情形可受刑事处罚。"
    "权利人可要求网络运营商提供上传者信息。只下载有权下载的内容，如 Linux 发行版或公开授权的作品。",
)
SETTINGS_LINE = "④ 当前设置：{up}（下载时，每个种子）；端口映射（UPnP / NAT-PMP）{upnp}；保存位置 {root}"
FOOT = "确认后不再提示。开关在资源搜索「更多 → 启用内置 BT 下载」。"


def need_notice(settings) -> bool:
    """The user has not confirmed the current version of the notice yet."""
    try:
        return int(getattr(settings, "bt_notice_ack", 0) or 0) < NOTICE_VERSION
    except (TypeError, ValueError):
        return True


def up_text(kb) -> str:
    """bt_up_kb as 「1 MB/s」 / 「512 KB/s」 / 「不限速」."""
    try:
        kb = int(kb or 0)
    except (TypeError, ValueError):
        kb = 0
    if kb <= 0:
        return "不限速"
    if kb % 1024 == 0:
        return f"{kb // 1024} MB/s"
    return f"{kb} KB/s" if kb < 1024 else f"{kb / 1024:.1f} MB/s"


def settings_line(settings) -> str:
    try:
        root = settings.bt_root()
    except Exception:  # noqa: BLE001 - a stand-in without the helper
        root = ""
    up = up_text(getattr(settings, "bt_up_kb", 0))
    up = "上传不限速" if up == "不限速" else f"上传限速 {up}"           # (v0.14 review ux_docs-6)
    return SETTINGS_LINE.format(up=up, upnp="开" if getattr(settings, "bt_upnp", False) else "关",
                                root=root or "下载目录\\bt")


def notice_text(settings) -> str:
    """The whole notice as plain text (①–④)."""
    return "\n\n".join([*POINTS, settings_line(settings)])


class BtNoticeDialog(QDialog):
    """The notice with 「我知道了，开始下载」 / 「先去 BT 设置」 / 「取消」; ``choice`` is GO / SETTINGS / CANCEL."""

    def __init__(self, settings, parent=None):
        super().__init__(parent)
        self.setObjectName("ogStudioModal")
        self.setWindowTitle(TITLE)
        self.choice = CANCEL
        lay = QVBoxLayout(self)
        polish_studio_dialog(self, lay, TITLE)
        self.labels = []
        for text in (*POINTS, settings_line(settings)):
            lab = QLabel(break_path(text))          # (known (c): a long BT folder wraps, the notice keeps its width)
            lab.setWordWrap(True)
            lab.setTextInteractionFlags(Qt.TextSelectableByMouse)
            lay.addWidget(lab)
            self.labels.append(lab)
        foot = QLabel(FOOT)
        foot.setWordWrap(True)
        foot.setForegroundRole(QPalette.PlaceholderText)
        lay.addWidget(foot)
        lay.addStretch(1)
        self.btn_go = QPushButton(BTN_GO)
        self.btn_go.setObjectName("primary")
        self.btn_settings = QPushButton(BTN_SETTINGS, self)
        self.btn_settings.hide()  # 「设置 → BT 下载」页已移除；保留隐藏属性兼容旧测试
        self.btn_cancel = QPushButton(BTN_CANCEL)
        style_dialog_buttons(primary=(self.btn_go,), ghost=(self.btn_cancel,))
        for b, choice in ((self.btn_go, GO), (self.btn_settings, SETTINGS), (self.btn_cancel, CANCEL)):
            b.setAutoDefault(False)              # (Enter never confirms by accident)
            b.clicked.connect(lambda _=False, c=choice: self._choose(c))
        row = QHBoxLayout()
        row.addStretch(1)
        row.addWidget(self.btn_go)
        row.addWidget(self.btn_cancel)
        lay.addLayout(row)
        self.resize(560, 420)

    def _choose(self, choice: str) -> None:
        self.choice = choice
        if choice == GO:
            self.accept()
        else:
            self.reject()

    def text(self) -> str:
        return "\n\n".join(plain(lab.text()) for lab in self.labels)


def ask_notice(parent, settings) -> str:
    """GO without asking when the notice was confirmed; else the dialog's choice.  GO remembers the version in
    ``bt_notice_ack`` (saved)."""
    if not need_notice(settings):
        return GO
    dlg = BtNoticeDialog(settings, parent)
    try:
        dlg.exec()
        choice = dlg.choice
    finally:
        dlg.deleteLater()
    if choice == GO:
        settings.bt_notice_ack = NOTICE_VERSION
        try:
            settings.save()
        except Exception:  # noqa: BLE001 - asked again next time at worst
            pass
    return choice
