"""prefix dlg (audit017 dialogs-2 / dialogs-7): 内核更新 - 「恢复内置版本」 and 「关闭」 once the worker has ended.

Offscreen, temp %APPDATA%, no network: updater.check / active_versions / apply_updates / refresh_cached are faked.
Before the fix ``_on_finished`` ran ``_busy(False)`` and ``_show_active()`` while ``self._worker`` was still set, so
「恢复内置版本」 stayed grey after the opening check (an automatically updated kernel that broke downloads could not be
rolled back in the window) and 「关闭」 stayed grey after every update.
"""
from __future__ import annotations

import time

import pytest
from PySide6.QtWidgets import QApplication, QMessageBox

from cozone.core import updater
from cozone.gui import update_dialog as UD
from tests import qt_helpers


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def _spin(cond, timeout=5.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        QApplication.processEvents()
        if cond():
            return True
        time.sleep(0.01)
    return cond()


NO_UPDATE = {"gallery_dl": {"latest": "1.31.0", "update_available": False},
             "yt_dlp": {"latest": "2026.10.26", "update_available": False}}


@pytest.fixture()
def fake_updater(monkeypatch):
    """gallery-dl runs an updated kernel (what the automatic kernel update leaves behind)."""
    active = {"gallery_dl": ("1.31.0", updater.UPDATED), "yt_dlp": ("2026.10.26", updater.BUILTIN)}
    monkeypatch.setattr(updater, "active_versions", lambda: dict(active))
    monkeypatch.setattr(updater, "check", lambda: {k: dict(v) for k, v in NO_UPDATE.items()})
    monkeypatch.setattr(updater, "refresh_cached", lambda info: info)

    def boom(*_a, **_k):
        raise AssertionError("a message box opened in a test")
    monkeypatch.setattr(QMessageBox, "exec", boom)
    return active


def _open() -> UD.UpdateDialog:
    dlg = UD.UpdateDialog(None)
    assert _spin(lambda: not dlg._running()), "the opening check never ended"
    QApplication.processEvents()
    return dlg


def _apply(dlg: UD.UpdateDialog) -> None:
    dlg._info = {"gallery_dl": {"latest": "9.9", "update_available": True},
                 "yt_dlp": {"latest": "2026.10.26", "update_available": False}}
    dlg.update_all()
    assert dlg._applying(), "the update started"
    assert _spin(lambda: not dlg._running()), "the update never ended"
    QApplication.processEvents()


def _close(dlg: UD.UpdateDialog) -> None:
    dlg.done(0)
    dlg.deleteLater()


def test_restore_is_clickable_once_the_opening_check_ends(fresh_appdata, fake_updater):
    dlg = _open()
    try:
        assert dlg.btn_restore.isEnabled(), "an updated kernel can be rolled back: 「恢复内置版本」 is clickable"
        assert dlg.btn_close.isEnabled() and dlg.btn_check.isEnabled()
    finally:
        _close(dlg)


def test_restore_stays_grey_without_an_updated_kernel(fresh_appdata, fake_updater):
    fake_updater["gallery_dl"] = ("1.30.0", updater.BUILTIN)
    dlg = _open()
    try:
        assert not dlg.btn_restore.isEnabled(), "nothing to roll back"
        assert dlg.btn_close.isEnabled()
    finally:
        _close(dlg)


def test_close_and_restore_after_an_update_that_shows_no_box(fresh_appdata, fake_updater, monkeypatch):
    monkeypatch.setattr(updater, "apply_updates", lambda progress, info: {"gallery_dl": {"status": "skipped"},
                                                                           "yt_dlp": {"status": "skipped"}})
    dlg = _open()
    try:
        _apply(dlg)
        assert dlg.btn_close.isEnabled(), "「关闭」 is clickable again once the update has ended"
        assert dlg.btn_restore.isEnabled() and dlg.btn_check.isEnabled()
    finally:
        _close(dlg)


def test_close_and_restore_after_an_update_with_its_done_box(fresh_appdata, fake_updater, monkeypatch):
    """The usual update: the 「更新完成」 box's own event loop delivers ``finished`` before ``_on_applied`` goes on."""
    monkeypatch.setattr(updater, "apply_updates", lambda progress, info: {"gallery_dl": {"status": "updated",
                                                                                          "version": "9.9"}})
    shown: list = []

    def done_box(parent, title, *_a, **_k):
        shown.append(title)
        _spin(lambda: parent._worker is None, 3.0)          # what the modal box's loop does meanwhile
        return QMessageBox.Ok
    monkeypatch.setattr(QMessageBox, "information", done_box)
    dlg = _open()
    try:
        _apply(dlg)
        assert shown == ["更新完成"]
        assert dlg.btn_close.isEnabled(), "「关闭」 is clickable again after a successful update"
        assert dlg.btn_restore.isEnabled() and dlg.btn_check.isEnabled()
    finally:
        _close(dlg)
