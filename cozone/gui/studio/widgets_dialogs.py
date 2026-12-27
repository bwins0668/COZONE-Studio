"""Studio-themed modal confirmation, input prompt & alert dialogs (extracted from widgets.py in Studio 9.0 P6)."""
from __future__ import annotations

from collections.abc import Callable
from typing import Any, TypeVar

from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from .qt_utils import is_qt_valid

_T = TypeVar("_T")


def exec_and_cleanup_menu(
    menu: QMenu,
    pos: QPoint | None = None,
    action: QAction | None = None,
) -> QAction | None:
    """Execute a popup ``QMenu`` with ``WA_DeleteOnClose`` and deterministic ``deleteLater()`` cleanup."""
    if not is_qt_valid(menu):
        return None
    try:
        menu.setAttribute(Qt.WA_DeleteOnClose, True)
    except RuntimeError:
        return None
    try:
        if pos is None:
            return menu.exec()
        if action is None:
            return menu.exec(pos)
        return menu.exec(pos, action)
    finally:
        if is_qt_valid(menu):
            try:
                menu.hide()
                menu.deleteLater()
            except RuntimeError:
                pass


def exec_and_cleanup_dialog(
    dialog: QDialog,
    *,
    after_exec: Callable[[QDialog, int], _T] | None = None,
) -> int | _T:
    """Execute a modal ``QDialog`` with ``WA_DeleteOnClose`` and deterministic ``deleteLater()`` cleanup.

    When ``after_exec`` is supplied, ``WA_DeleteOnClose`` is temporarily suspended across
    ``QDialog.exec()`` because Qt's C++ ``QDialog::exec()`` synchronously deletes dialogs with
    ``WA_DeleteOnClose`` before returning; ``finally`` always restores the flag and calls
    ``deleteLater()`` so zero child dialogs leak.
    """
    if not is_qt_valid(dialog):
        rejected = int(QDialog.Rejected)
        return after_exec(dialog, rejected) if after_exec is not None else rejected
    try:
        dialog.setAttribute(Qt.WA_DeleteOnClose, after_exec is None)
    except RuntimeError:
        rejected = int(QDialog.Rejected)
        return after_exec(dialog, rejected) if after_exec is not None else rejected
    try:
        res = int(dialog.exec())
        if after_exec is not None:
            return after_exec(dialog, res)
        return res
    finally:
        if is_qt_valid(dialog):
            try:
                dialog.setAttribute(Qt.WA_DeleteOnClose, True)
                dialog.hide()
                dialog.deleteLater()
            except RuntimeError:
                pass


def _attach_studio_modal_body(
    dialog: QDialog,
    title: str,
    subtitle: str,
    message: str,
    *,
    badge_text: str = "",
    badge_role: str = "accent",
    min_width: int = 420,
    max_width: int = 560,
) -> QVBoxLayout:
    """Shared chrome, header, optional status badge, and scrollable plain-text body for Studio dialogs."""
    from .widgets import StatusBadge, polish_studio_dialog

    dialog.setObjectName("ogStudioModal")
    dialog.setAttribute(Qt.WA_DeleteOnClose, True)
    dialog.setWindowTitle(title)
    dialog.setMinimumWidth(min_width)
    dialog.setMaximumWidth(max_width)
    lay = QVBoxLayout(dialog)
    header = polish_studio_dialog(
        dialog,
        lay,
        title,
        subtitle,
        margins=(20, 18, 20, 18),
        spacing=12,
    )
    if badge_text:
        header.add_action(StatusBadge(badge_text, badge_role, header))

    text = str(message or "").strip()
    if text:
        lbl = QLabel(text, dialog)
        lbl.setTextFormat(Qt.PlainText)
        lbl.setWordWrap(True)
        lbl.setProperty("role", "muted" if subtitle else "body")
        if text.count("\n") >= 6 or len(text) > 260:
            sc = QScrollArea(dialog)
            sc.setWidgetResizable(True)
            sc.setFrameShape(QFrame.NoFrame)
            sc.setMaximumHeight(240)
            wrap = QWidget(sc)
            wl = QVBoxLayout(wrap)
            wl.setContentsMargins(0, 2, 4, 2)
            wl.addWidget(lbl)
            wl.addStretch(1)
            sc.setWidget(wrap)
            lay.addWidget(sc)
        else:
            lay.addWidget(lbl)
    return lay


class StudioConfirmDialog(QDialog):
    """Studio-themed modal confirmation dialog replacing native QMessageBox.question."""

    def __init__(
        self,
        parent: QWidget | None,
        title: str,
        message: str,
        *,
        subtitle: str = "",
        ok_text: str = "确定",
        cancel_text: str = "取消",
        danger: bool = False,
        default_ok: bool = True,
    ):
        from .widgets import style_dialog_buttons

        super().__init__(parent)
        badge = "危险操作" if danger else ""
        lay = _attach_studio_modal_body(
            self,
            title,
            subtitle,
            message,
            badge_text=badge,
            badge_role="warn" if danger else "accent",
        )

        row = QHBoxLayout()
        row.setContentsMargins(0, 4, 0, 0)
        row.setSpacing(8)
        row.addStretch(1)
        self.cancel_btn = QPushButton(cancel_text, self)
        self.cancel_btn.clicked.connect(self.reject)
        self.ok_btn = QPushButton(ok_text, self)
        self.ok_btn.clicked.connect(self.accept)
        if danger:
            style_dialog_buttons(danger=(self.ok_btn,), ghost=(self.cancel_btn,))
        else:
            style_dialog_buttons(primary=(self.ok_btn,), ghost=(self.cancel_btn,))
        if default_ok and not danger:
            self.ok_btn.setDefault(True)
        else:
            self.cancel_btn.setDefault(True)
        row.addWidget(self.cancel_btn)
        row.addWidget(self.ok_btn)
        lay.addLayout(row)


class StudioPromptDialog(QDialog):
    """Studio-themed modal text/password prompt replacing native QInputDialog.getText."""

    def __init__(
        self,
        parent: QWidget | None,
        title: str,
        prompt: str,
        *,
        text: str = "",
        placeholder: str = "",
        ok_text: str = "确定",
        cancel_text: str = "取消",
        password_mode: bool = False,
        subtitle: str = "",
    ):
        from .widgets import style_dialog_buttons

        super().__init__(parent)
        lay = _attach_studio_modal_body(self, title, subtitle, prompt)

        inp_row = QHBoxLayout()
        inp_row.setSpacing(8)
        self.edit = QLineEdit(self)
        self.edit.setText(str(text or ""))
        if placeholder:
            self.edit.setPlaceholderText(placeholder)
        if password_mode:
            self.edit.setEchoMode(QLineEdit.Password)
        self.edit.returnPressed.connect(self.accept)
        inp_row.addWidget(self.edit, 1)

        if password_mode:
            self._reveal_btn = QPushButton("显示", self)
            self._reveal_btn.setProperty("pill", True)
            self._reveal_btn.setCheckable(True)
            self._reveal_btn.setCursor(Qt.PointingHandCursor)
            self._reveal_btn.toggled.connect(self._toggle_reveal)
            inp_row.addWidget(self._reveal_btn)
        else:
            self._reveal_btn = None
        lay.addLayout(inp_row)

        row = QHBoxLayout()
        row.setContentsMargins(0, 4, 0, 0)
        row.setSpacing(8)
        row.addStretch(1)
        self.cancel_btn = QPushButton(cancel_text, self)
        self.cancel_btn.clicked.connect(self.reject)
        self.ok_btn = QPushButton(ok_text, self)
        self.ok_btn.setDefault(True)
        self.ok_btn.clicked.connect(self.accept)
        style_dialog_buttons(primary=(self.ok_btn,), ghost=(self.cancel_btn,))
        row.addWidget(self.cancel_btn)
        row.addWidget(self.ok_btn)
        lay.addLayout(row)
        self.edit.selectAll()
        self.edit.setFocus()

    def _toggle_reveal(self, checked: bool) -> None:
        self.edit.setEchoMode(QLineEdit.Normal if checked else QLineEdit.Password)
        if self._reveal_btn is not None:
            self._reveal_btn.setText("隐藏" if checked else "显示")

    def value_text(self) -> str:
        if not is_qt_valid(self.edit):
            return ""
        return self.edit.text()


class StudioAlertDialog(QDialog):
    """Studio-themed notification/warning dialog replacing native QMessageBox.warning/information."""

    _LEVEL_MAP = {
        "ok": ("完成", "ok"),
        "info": ("提示", "accent"),
        "warn": ("注意", "warn"),
        "warning": ("注意", "warn"),
        "error": ("失败", "err"),
        "err": ("失败", "err"),
    }

    def __init__(
        self,
        parent: QWidget | None,
        title: str,
        message: str,
        *,
        level: str = "warn",
        ok_text: str = "知道了",
        subtitle: str = "",
    ):
        from .widgets import style_dialog_buttons

        super().__init__(parent)
        badge_txt, role = self._LEVEL_MAP.get(str(level or "warn").lower(), ("注意", "warn"))
        lay = _attach_studio_modal_body(self, title, subtitle, message, badge_text=badge_txt, badge_role=role)

        row = QHBoxLayout()
        row.setContentsMargins(0, 4, 0, 0)
        row.setSpacing(8)
        row.addStretch(1)
        self.ok_btn = QPushButton(ok_text, self)
        self.ok_btn.setDefault(True)
        self.ok_btn.clicked.connect(self.accept)
        style_dialog_buttons(primary=(self.ok_btn,))
        row.addWidget(self.ok_btn)
        lay.addLayout(row)


def studio_confirm(
    parent: QWidget | None,
    title: str,
    message: str,
    *,
    subtitle: str = "",
    ok_text: str = "确定",
    cancel_text: str = "取消",
    danger: bool = False,
    default_ok: bool = True,
) -> bool:
    """Show a themed Studio confirmation dialog and return True if confirmed."""
    dlg = StudioConfirmDialog(
        parent,
        title,
        message,
        subtitle=subtitle,
        ok_text=ok_text,
        cancel_text=cancel_text,
        danger=danger,
        default_ok=default_ok,
    )
    return exec_and_cleanup_dialog(dlg) == QDialog.Accepted


def studio_prompt(
    parent: QWidget | None,
    title: str,
    prompt: str,
    *,
    text: str = "",
    placeholder: str = "",
    ok_text: str = "确定",
    cancel_text: str = "取消",
    password_mode: bool = False,
    subtitle: str = "",
) -> tuple[str, bool]:
    """Show a themed Studio input prompt dialog and return (text, accepted)."""
    dlg = StudioPromptDialog(
        parent,
        title,
        prompt,
        text=text,
        placeholder=placeholder,
        ok_text=ok_text,
        cancel_text=cancel_text,
        password_mode=password_mode,
        subtitle=subtitle,
    )
    return exec_and_cleanup_dialog(
        dlg,
        after_exec=lambda d, r: (d.value_text(), True) if r == QDialog.Accepted else ("", False),
    )


def studio_alert(
    parent: QWidget | None,
    title: str,
    message: str,
    *,
    level: str = "warn",
    ok_text: str = "知道了",
    subtitle: str = "",
) -> None:
    """Show a themed Studio alert dialog (info/warn/error)."""
    dlg = StudioAlertDialog(
        parent,
        title,
        message,
        level=level,
        ok_text=ok_text,
        subtitle=subtitle,
    )
    exec_and_cleanup_dialog(dlg)


__all__ = [
    "StudioAlertDialog",
    "StudioConfirmDialog",
    "StudioPromptDialog",
    "_attach_studio_modal_body",
    "exec_and_cleanup_dialog",
    "exec_and_cleanup_menu",
    "studio_alert",
    "studio_confirm",
    "studio_prompt",
]
