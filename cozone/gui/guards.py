"""v0.16 guards against accidental input (contract C5).

* ``install_wheel_guard(app)`` (``theme.bootstrap`` calls it): a drop-down list, number box or date / time box that does
  not have the keyboard focus ignores the mouse wheel - the wheel scrolls the page or table under it instead - and such
  controls take the focus by click or Tab only (``Qt.StrongFocus``), never by hovering with the wheel.
* ``settle_default(dialog, default=None)``: no button of the dialog is pressed by Enter except ``default`` (none when
  None), also after a QDialogButtonBox made its first accept button the default when it was shown.
* ``confirm(parent, title, text, *, ok_text, danger=False)``: a yes / no question whose default button is 「取消」.
"""
from __future__ import annotations

from PySide6.QtCore import QEvent, QObject, QPointF, Qt, QTimer
from PySide6.QtGui import QWheelEvent
from PySide6.QtWidgets import (QAbstractScrollArea, QAbstractSpinBox, QApplication, QComboBox, QDialogButtonBox,
                               QMessageBox, QPushButton, QWidget)

CANCEL_TEXT = "取消"
_GUARD_NAME = "og_wheel_guard"


def _guarded(obj) -> bool:
    return isinstance(obj, (QComboBox, QAbstractSpinBox))


class WheelGuard(QObject):
    """Application-wide event filter of :func:`install_wheel_guard`."""

    def eventFilter(self, obj, ev):  # noqa: N802 - Qt override
        t = ev.type()
        if t == QEvent.Wheel:
            if _guarded(obj) and not obj.hasFocus():
                self._pass_on(obj, ev)
                ev.accept()                      # (handled: no further propagation to the parents)
                return True
            return False
        if t == QEvent.Polish and _guarded(obj) and obj.focusPolicy() == Qt.WheelFocus:
            obj.setFocusPolicy(Qt.StrongFocus)
        return False

    @staticmethod
    def _pass_on(obj: QWidget, ev: QWheelEvent) -> None:
        """Hand the wheel to the nearest scrolling area above ``obj`` (a settings page, a table), as if the control
        were not there."""
        p = obj.parentWidget()
        while p is not None and not isinstance(p, QAbstractScrollArea):
            p = p.parentWidget()
        if p is None:
            return
        vp = p.viewport()
        pos = QPointF(vp.mapFromGlobal(ev.globalPosition().toPoint()))
        fwd = QWheelEvent(pos, ev.globalPosition(), ev.pixelDelta(), ev.angleDelta(), ev.buttons(), ev.modifiers(),
                          ev.phase(), ev.inverted())
        QApplication.sendEvent(vp, fwd)


def install_wheel_guard(app: QApplication | None = None) -> WheelGuard | None:
    """Install the wheel guard on the application (once; a second call returns the first guard)."""
    app = app or QApplication.instance()
    if app is None:
        return None
    for child in app.children():
        if isinstance(child, WheelGuard) and child.objectName() == _GUARD_NAME:
            return child
    guard = WheelGuard(app)
    guard.setObjectName(_GUARD_NAME)
    app.installEventFilter(guard)
    for w in app.allWidgets():                   # controls built before the guard: no wheel focus either
        if _guarded(w) and w.focusPolicy() == Qt.WheelFocus:
            w.setFocusPolicy(Qt.StrongFocus)
    return guard


# ====================================================================== default buttons
class _Settler(QObject):
    """Re-applies :func:`settle_default` right after a QDialogButtonBox picked its own default on Show."""

    def __init__(self, dialog: QWidget):
        # (the dialog is the Qt parent, never stored here: a Python wrapper cycle could be collected on another
        # thread, deleting a widget there)
        super().__init__(dialog)

    def eventFilter(self, obj, ev):  # noqa: N802 - Qt override
        if ev.type() == QEvent.Show:
            QTimer.singleShot(0, self, self._again)
        return False

    def _again(self) -> None:
        dialog = self.parent()
        try:
            if dialog is not None:
                _settle(dialog, getattr(dialog, "_og_default_button", None))
        except RuntimeError:                     # the dialog is gone
            pass


def _settle(dialog: QWidget, default) -> None:
    for b in dialog.findChildren(QPushButton):
        b.setAutoDefault(False)
        if b is not default:
            b.setDefault(False)
    if default is not None:
        default.setAutoDefault(False)
        default.setDefault(True)


def settle_default(dialog: QWidget, default: QPushButton | None = None) -> None:
    """Every push button of ``dialog`` loses ``autoDefault`` (Enter in a text box no longer presses whatever button had
    the focus last); only ``default`` is the default button - with None, Enter presses no button at all."""
    dialog._og_default_button = default
    _settle(dialog, default)
    settler = next((c for c in dialog.children() if isinstance(c, _Settler)), None)
    if settler is None:
        settler = _Settler(dialog)
        dialog.installEventFilter(settler)
    for box in dialog.findChildren(QDialogButtonBox):
        if not box.property("og_settled"):
            box.setProperty("og_settled", True)
            box.installEventFilter(settler)


# ====================================================================== confirmation
def confirm_box(parent, title: str, text: str, *, ok_text: str, danger: bool = False) -> QMessageBox:
    """The message box :func:`confirm` shows (not yet shown): ``ok_text`` and 「取消」, 「取消」 being the default
    and the Esc button.  ``danger``: a warning icon and the ok button in the danger look."""
    box = QMessageBox(parent)
    box.setWindowTitle(title)
    box.setText(text)
    box.setIcon(QMessageBox.Warning if danger else QMessageBox.Question)
    ok = box.addButton(ok_text, QMessageBox.DestructiveRole if danger else QMessageBox.AcceptRole)
    cancel = box.addButton(CANCEL_TEXT, QMessageBox.RejectRole)
    box.setDefaultButton(cancel)
    box.setEscapeButton(cancel)
    if danger:
        from .theme import set_tier

        set_tier(ok, "danger")
    box._og_ok, box._og_cancel = ok, cancel
    return box


def confirm(parent, title: str, text: str, *, ok_text: str, danger: bool = False) -> bool:
    """Ask before doing something that cannot be taken back easily.  True only when the user clicked ``ok_text``;
    Enter, Esc and closing the box all mean 「取消」."""
    box = confirm_box(parent, title, text, ok_text=ok_text, danger=danger)
    try:
        box.exec()
        return box.clickedButton() is box._og_ok
    finally:
        box.deleteLater()
