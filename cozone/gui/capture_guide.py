"""Capture-page task cards. Display only; admission stays on the existing start button."""
from __future__ import annotations

import re

from PySide6.QtCore import Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QLineEdit, QPushButton, QVBoxLayout

from . import theme

NETDISK = frozenset({"lanzou", "quark", "uc", "baidu", "pan123", "aliyun"})
GUEST = frozenset({"lanzou"})
_NAMES = {
    "lanzou": "蓝奏云", "quark": "夸克网盘", "uc": "UC网盘",
    "baidu": "百度网盘", "pan123": "123网盘", "aliyun": "阿里云盘",
}
_PWD_CLAUSE = re.compile(r"[ \t]*提取码\s*[：:]\s*[A-Za-z0-9]{0,8}")


def merge_access_code(text: str, code: str) -> str:
    """Put a typed access code where the existing share parser already reads it."""
    cleaned = _PWD_CLAUSE.sub("", text or "").rstrip()
    token = re.sub(r"[^A-Za-z0-9]", "", code or "")[:8]
    if len(token) < 3:
        return cleaned
    return cleaned + " 提取码：" + token


def _card(title: str, body: str, parent) -> tuple[QFrame, QLabel]:
    frame = QFrame(parent)
    frame.setObjectName("captureTaskCard")
    frame.setFrameShape(QFrame.NoFrame)      # the flat inset plate comes from the sheet, not a Fusion panel
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(14, 12, 14, 12)
    layout.setSpacing(6)
    heading = QLabel(title, frame)
    heading.setObjectName("sectionTitle")
    hf = QFont(heading.font())
    hf.setPointSizeF(theme.TYPE["caption"])
    heading.setFont(hf)
    layout.addWidget(heading)
    detail = QLabel(body, frame)
    detail.setObjectName("caption")
    detail.setWordWrap(True)
    layout.addWidget(detail)
    return frame, detail


class CaptureGuide(QFrame):
    """Three jobs for an empty capture page; one job after a link is recognized."""

    login_requested = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("captureGuide")
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(8)
        self.works, _detail = _card(
            "平台作品",
            "确认预览后开始下载。主页条数、日期和字幕见「下载选项」。",
            self)
        self.netdisk, self.netdisk_detail = _card(
            "网盘分享",
            "蓝奏无需登录。其他网盘在「登录」中连接。"
            "有提取码就填在下方，保持链接原样。",
            self)
        row = QHBoxLayout()
        self.pwd = QLineEdit(self.netdisk)
        self.pwd.setObjectName("netdiskAccessCode")
        self.pwd.setPlaceholderText("提取码")
        self.pwd.setMaxLength(8)
        self.pwd.setAccessibleName("网盘提取码")
        self.login_btn = QPushButton("去登录", self.netdisk)
        self.login_btn.setObjectName("netdiskLogin")
        self.login_btn.clicked.connect(self._request_login)
        row.addWidget(self.pwd, 1)
        row.addWidget(self.login_btn, 0)
        self.netdisk.layout().addLayout(row)
        root.addWidget(self.works)
        root.addWidget(self.netdisk)
        self._platform = ""
        self._mode = "empty"

    def apply(self, platforms: set[str]) -> str:
        """Show the card that matches recognized platforms. Empty shows both jobs."""
        net = platforms & NETDISK
        other = platforms - NETDISK
        if not platforms:
            mode = "empty"
        elif net and not other:
            mode = "netdisk"
        elif other and not net:
            mode = "works"
        else:
            mode = "mixed"
        self._mode = mode
        self.works.setVisible(mode in ("empty", "works", "mixed"))
        self.netdisk.setVisible(mode in ("empty", "netdisk", "mixed"))
        self._platform = next(iter(net - GUEST), next(iter(net), ""))
        if mode == "netdisk" and net <= GUEST:
            self.netdisk_detail.setText("蓝奏无需登录。有提取码就填在下方。")
            self.login_btn.hide()
        elif net:
            names = "、".join(_NAMES.get(key, key) for key in sorted(net))
            self.netdisk_detail.setText(
                f"{names}。需要账号时点「去登录」，提取码填在下方。")
            self.login_btn.setVisible(bool(net - GUEST))
        else:
            self.netdisk_detail.setText(
                "蓝奏无需登录。其他网盘在「登录」中连接。"
                "有提取码就填在下方，保持链接原样。")
            self.login_btn.show()
        return mode

    def _request_login(self):
        self.login_requested.emit(self._platform)
