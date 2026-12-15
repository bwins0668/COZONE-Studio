"""Wave C C1 gate: StudioWindow DB-portal wiring (E0-E5 / G3 / G4 / FS).

Covers the window.py side of the portal integration against the real
StudioWindow shell: the omnibar four-click entry bound to ``_open_db_portal``
(E0/E1/E2), page-switch cleanup guards (E5), the F1/Ctrl+K gags while the
portal is alive (G3), the fullscreen three-state arbitration (FS), and the
ImportError hard-teardown fallback of ``_close_db_portal`` (E3).
"""
from __future__ import annotations

import sys

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from cozone.gui.studio import db_portal as db_portal_mod
from cozone.gui.studio.db_portal import close_portal, open_portal
from cozone.gui.studio.db_section import DbSectionPage, reset_db_sections


# --------------------------------------------------------------------------- fixtures


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def studio(qapp, tmp_path, monkeypatch):
    from cozone.core import settings
    from cozone.gui.studio.window import StudioWindow

    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_SKIP_ONBOARDING", "1")
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    monkeypatch.setattr(settings, "app_dir", lambda: tmp_path)
    monkeypatch.setattr("cozone.gui.studio.page_live.probe_channels", lambda *a, **kw: [])
    opts = settings.Settings(out_dir=str(tmp_path / "downloads"))
    opts.check_updates = opts.health_probe = False
    window = StudioWindow(opts)
    if getattr(window, "page_cinema", None) is not None:
        window.page_cinema._init_load_timer.stop()
    window.show()
    qapp.processEvents()
    try:
        yield window
    finally:
        try:
            close_portal(window)
        except Exception:  # noqa: BLE001 - teardown must never mask a failure
            pass
        window.shutdown()
        window.close()
        window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        qapp.processEvents()


class _StubJavdbSection(DbSectionPage):
    """Offline stand-in for the real javdb section page.

    Window-level gate tests open the real portal overlay but must never
    instantiate ``javdb_workspace.JavdbSectionPage``: its catalog controller
    starts FnWorker threads that reach the real API host, and the offline
    guard in conftest.py fails the run.
    """

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("dbJavdbSection")
        self.section_key = "javdb"


class _StubVhubSection(DbSectionPage):
    """Offline stand-in for the 聚合视频 section page (portal default in v1.1.3)."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("dbVhubSection")
        self.section_key = "vhub"


@pytest.fixture
def db_registry(monkeypatch):
    """Fresh registry with the default section table; defaults restored after.

    v1.1.3: the JavDB section is sealed, so the default landing is 聚合视频;
    its factory is pinned to an offline stub so opening the portal here never
    mounts the real vhub page (or its network workers).
    """
    monkeypatch.setattr(
        "cozone.gui.studio.vhub_section.mount_vhub_section",
        lambda _portal: _StubVhubSection(),
    )
    reset_db_sections()
    db_portal_mod.register_default_db_sections()
    try:
        yield
    finally:
        reset_db_sections()
        db_portal_mod.register_default_db_sections()


# --------------------------------------------------------------------------- helpers


def _flush(qapp) -> None:
    qapp.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    qapp.processEvents()


# --------------------------------------------------------------------------- T1 four-click entry


def test_open_db_portal_wired_to_four_clicks(studio, qapp, monkeypatch, db_registry):
    """E0/E1/E2: omnibar four clicks emit help_clicked -> _open_db_portal (spy),
    a fifth click inside the window does not re-trigger, and no real portal opens."""
    calls: list = []
    monkeypatch.setattr(db_portal_mod, "open_portal", lambda w: calls.append(w))
    emissions: list[int] = []
    studio.omnibar.help_clicked.connect(lambda: emissions.append(1))
    assert calls == []
    button = studio.omnibar.help_btn
    for _ in range(4):
        QTest.mouseClick(button, Qt.LeftButton)
    assert calls == [studio]
    assert len(emissions) == 1
    # 5th click: the counter restarted on the 4th, so nothing fires again
    QTest.mouseClick(button, Qt.LeftButton)
    assert calls == [studio]
    assert len(emissions) == 1
    assert studio.findChildren(QWidget, "dbPortal") == []


# --------------------------------------------------------------------------- T2 E5 cleanup guard


def test_e5_switch_page_closes_live_portal(studio, qapp, db_registry):
    portal = open_portal(studio)
    qapp.processEvents()
    assert portal in studio.findChildren(QWidget, "dbPortal")
    assert studio._db_portal_active
    studio.switch_page("library")
    _flush(qapp)
    assert studio.findChildren(QWidget, "dbPortal") == []
    assert not studio._db_portal_active


def test_e5_switch_workspace_closes_live_portal(studio, qapp, db_registry):
    open_portal(studio)
    qapp.processEvents()
    assert studio._db_portal_active
    studio.switch_workspace("grab")
    _flush(qapp)
    assert studio.findChildren(QWidget, "dbPortal") == []
    assert not studio._db_portal_active


# --------------------------------------------------------------------------- T3 G3 shortcut gags


def test_g3_f1_and_ctrl_k_gagged_while_portal_alive(studio, qapp, db_registry):
    assert not studio.quick_help.isVisible()
    assert not studio.cmd_palette.isVisible()
    open_portal(studio)
    qapp.processEvents()
    assert studio._db_portal_active
    studio._toggle_quick_help()  # F1 slot
    studio._popup_cmd_palette()  # Ctrl+K slot
    qapp.processEvents()
    assert not studio.quick_help.isVisible()
    assert not studio.cmd_palette.isVisible()
    # once the portal is gone the slots work again
    close_portal(studio)
    _flush(qapp)
    assert not studio._db_portal_active
    studio._toggle_quick_help()
    qapp.processEvents()
    assert studio.quick_help.isVisible()


# --------------------------------------------------------------------------- T4 FS arbitration


def test_fs_db_fullscreen_exits_cinema(studio, qapp):
    studio._set_cinema_fullscreen(True)
    assert studio._cinema_fullscreen
    assert not studio._db_fullscreen
    studio._set_db_window_fullscreen(True)
    assert studio._db_fullscreen
    # one-way mutex: entering db fullscreen exits cinema fullscreen
    assert not studio._cinema_fullscreen
    # leaving db fullscreen does not auto-restore other fullscreen states
    studio._set_db_window_fullscreen(False)
    assert not studio._db_fullscreen
    assert not studio._cinema_fullscreen


def test_fs_db_fullscreen_exits_live(studio, qapp):
    studio._live_fullscreen = True
    studio._set_db_window_fullscreen(True)
    assert studio._db_fullscreen
    assert not studio._live_fullscreen


# --------------------------------------------------------------------------- T5 E3 hard teardown


def test_e3_import_error_hard_teardown(studio, qapp, monkeypatch):
    stub = QWidget(studio)
    stub.setObjectName("dbPortal")
    qapp.processEvents()
    assert studio._db_portal_active
    # simulate the db_portal module being unavailable to the lazy import
    monkeypatch.setitem(sys.modules, "cozone.gui.studio.db_portal", None)
    studio._close_db_portal()
    _flush(qapp)
    assert studio.findChildren(QWidget, "dbPortal") == []
    assert not studio._db_portal_active
