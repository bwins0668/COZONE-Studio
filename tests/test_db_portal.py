"""Wave B1 gate for the DB portal (db_portal.py / db_section.py).

Covers A07 §11 T1-T12 plus the A09 §4.4 items that are in B1 scope. All cases
run offscreen against fake section pages; the real JavDB section factory is
pinned to an offline stub in ``db_registry`` (see ``_StubJavdbSection``) so no
network path is ever touched, and the four-click entry is wired test-side
exactly the way Wave C's window.py E1/E2 bound it (``help_clicked ->
_open_db_portal -> open_portal``).

Wave-C-pending pieces (documented deviations, not testable without touching
window.py, which B1 must not):

* T3's ``_db_portal_active`` flag lives on StudioWindow (asserted here via
  ``portal_closed`` emission + no remaining ``dbPortal`` instances);
* T9's ``studio.shutdown()`` hook (E4) — asserted here via the module-level
  ``close_portal`` the host hooks will call;
* T7's full three-way fullscreen mutex arbitration (only the portal-side
  clear-on-enter is in scope).
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QRect, Qt, Signal
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QPushButton, QWidget

from cozone.gui.studio import db_portal as db_portal_mod
from cozone.gui.studio import motion as motion_mod
from cozone.gui.studio.db_portal import DbPortalOverlay, close_portal, open_portal
from cozone.gui.studio.db_section import (
    DbSectionPage,
    DbSectionProvider,
    get_db_section,
    iter_db_sections,
    register_db_section,
    reset_db_sections,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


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

    Portal-level gate tests must never instantiate the real
    ``javdb_workspace.JavdbSectionPage``: its catalog controller starts
    FnWorker threads that reach the real API host, and the offline guard in
    conftest.py fails the run. Section *content* is covered by
    test_db_full_flow.py against fake clients instead.
    """

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("dbJavdbSection")
        self.section_key = "javdb"


class _StubVhubSection(DbSectionPage):
    """Offline stand-in for the real 聚合视频 section page (portal default)."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("dbVhubSection")
        self.section_key = "vhub"


@pytest.fixture
def db_registry(monkeypatch):
    """Fresh registry with the default section table; defaults restored after.

    The section factories are pinned to offline stubs so opening the portal
    here never mounts the real javdb/vhub pages (or their network workers).
    v1.1.3: the JavDB section is sealed, so 聚合视频 is the default landing.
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


@pytest.fixture
def forced_motion():
    """Exercise the animation paths under offscreen Qt (restored afterwards)."""
    motion_mod.set_force_motion_for_tests(True)
    try:
        yield motion_mod
    finally:
        motion_mod.set_force_motion_for_tests(False)


# --------------------------------------------------------------------------- helpers


class _FakeSectionPage(QWidget):
    """Duck-typed section page (deliberately NOT a DbSectionPage subclass)."""

    exit_requested = Signal()
    switch_requested = Signal(str, dict)
    window_fullscreen_requested = Signal(bool)
    chrome_visibility_requested = Signal(bool)

    def __init__(self, key: str, native: bool = False, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName(f"dbFakeSection_{key}")
        self.section_key = key
        self.enter_log: list[dict] = []
        self.leave_count = 0
        self.shutdown_log: list[bool] = []
        self._native = bool(native)
        self._shut = False

    def on_enter(self, params=None):
        self.enter_log.append(dict(params or {}))

    def on_leave(self):
        self.leave_count += 1

    def shutdown(self):
        self.shutdown_log.append(self._shut)
        self._shut = True

    def has_native_surface(self):
        return self._native


class _FakeSectionHarness:
    """Registers fake providers and keeps the created pages reachable."""

    def __init__(self):
        self.created_keys: list[str] = []
        self.pages: dict[str, _FakeSectionPage] = {}

    def provider(self, key: str, order: int = 10, enabled: bool = True, native: bool = False):
        def factory(_portal):
            self.created_keys.append(key)
            page = _FakeSectionPage(key, native=native)
            self.pages[key] = page
            return page

        return DbSectionProvider(
            key=key, title=key.upper(), icon="", order=order, enabled=enabled, factory=factory
        )

    def use(self, *providers: DbSectionProvider) -> None:
        reset_db_sections()
        for provider in providers:
            register_db_section(provider)


def _wire_help_to_portal(window, monkeypatch) -> None:
    """Wave C E1/E2 simulation: help gesture opens the portal (window.py already
    binds it for real; open_portal dedups, so the extra test-side connect is inert)."""
    window.omnibar.help_clicked.connect(lambda: open_portal(window))


def _flush_deletes(qapp) -> None:
    qapp.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    qapp.processEvents()


def _portal_texts(root: QWidget) -> list[str]:
    texts: list[str] = []
    for widget in root.findChildren(QWidget):
        try:
            if isinstance(widget, (QLabel, QPushButton)):
                texts.append(widget.text())
            for extra in (widget.toolTip(), widget.accessibleName(), widget.statusTip()):
                if extra:
                    texts.append(extra)
        except RuntimeError:
            continue
    return texts


# --------------------------------------------------------------------------- T1 / T2 gesture entry


def test_t1_four_clicks_open_portal_once_and_dedup(studio, qapp, monkeypatch, db_registry):
    _wire_help_to_portal(studio, monkeypatch)
    button = studio.omnibar.help_btn
    for _ in range(3):
        QTest.mouseClick(button, Qt.LeftButton)
    assert studio.findChildren(QWidget, "dbPortal") == []
    QTest.mouseClick(button, Qt.LeftButton)  # 4th click inside the 850ms window
    portals = studio.findChildren(QWidget, "dbPortal")
    assert len(portals) == 1
    portal = portals[0]
    assert isinstance(portal, DbPortalOverlay)
    assert portal.isVisible()
    central = studio._central
    assert portal.geometry() == QRect(0, 0, central.width(), central.height())
    assert portal.geometry().contains(central.rect())
    # 聚合视频 is the default active section (registered first; JavDB sealed in v1.1.3)
    assert portal.active_section_key() == "vhub"
    assert portal.section_stack.count() == 1
    assert portal.section_stack.currentWidget().objectName() == "dbVhubSection"
    # four more clicks: raise the existing portal, never a second instance
    for _ in range(4):
        QTest.mouseClick(button, Qt.LeftButton)
    again = studio.findChildren(QWidget, "dbPortal")
    assert len(again) == 1 and again[0] is portal


def test_t2_interrupted_click_sequence_expires(studio, qapp, monkeypatch, db_registry):
    _wire_help_to_portal(studio, monkeypatch)
    button = studio.omnibar.help_btn
    for _ in range(3):
        QTest.mouseClick(button, Qt.LeftButton)
    QTest.qWait(1_100)  # the 850ms counter window expires
    QTest.mouseClick(button, Qt.LeftButton)
    assert studio.findChildren(QWidget, "dbPortal") == []
    for _ in range(4):
        QTest.mouseClick(button, Qt.LeftButton)
    assert len(studio.findChildren(QWidget, "dbPortal")) == 1


# --------------------------------------------------------------------------- T3 exit paths


def test_t3_all_four_exit_paths_close_portal_and_restore_main(studio, qapp, db_registry):
    closed: list[bool] = []

    # (a) exit button
    portal = open_portal(studio)
    portal.portal_closed.connect(lambda: closed.append(True))
    portal.portal_bar.exit_btn.click()
    _flush_deletes(qapp)
    assert closed == [True]
    assert studio.findChildren(QWidget, "dbPortal") == []
    assert studio.omnibar.isVisible() and studio.nav_rail.isVisible()

    # (b) Esc key
    portal = open_portal(studio)
    portal.portal_closed.connect(lambda: closed.append(True))
    portal.setFocus()
    qapp.processEvents()
    QTest.keyClick(portal, Qt.Key_Escape)
    _flush_deletes(qapp)
    assert closed == [True, True]
    assert studio.findChildren(QWidget, "dbPortal") == []
    assert studio.omnibar.isVisible()

    # (c) section page request
    harness = _FakeSectionHarness()
    harness.use(harness.provider("secA", order=10))
    portal = open_portal(studio)
    portal.portal_closed.connect(lambda: closed.append(True))
    harness.pages["secA"].exit_requested.emit()
    _flush_deletes(qapp)
    assert closed == [True, True, True]
    assert studio.findChildren(QWidget, "dbPortal") == []

    # (d) host-driven hard close (tray minimize / shutdown hook entry)
    portal = open_portal(studio)
    portal.portal_closed.connect(lambda: closed.append(True))
    close_portal(studio)
    _flush_deletes(qapp)
    assert closed == [True, True, True, True]
    assert studio.findChildren(QWidget, "dbPortal") == []


# --------------------------------------------------------------------------- T4 routing


def test_t4_section_routing_lifecycle_and_param_passthrough(studio, qapp, db_registry):
    harness = _FakeSectionHarness()
    harness.use(
        harness.provider("secA", order=10),
        harness.provider("secB", order=20),
    )
    portal = open_portal(studio)
    assert harness.created_keys == ["secA"]
    page_a = harness.pages["secA"]
    assert page_a.enter_log == [{}]
    assert portal.active_section_key() == "secA"
    assert portal.section_stack.currentWidget() is page_a

    # navigate via the segment pill (the real user path); secB mounts lazily
    portal.portal_bar.segment.findChild(QPushButton, "seg_secB").click()
    qapp.processEvents()
    page_b = harness.pages["secB"]
    assert harness.created_keys == ["secA", "secB"]
    assert page_a.leave_count == 1
    assert page_b.enter_log == [{}]
    assert portal.section_stack.currentWidget() is page_b
    assert portal.portal_bar.segment.current == "secB"

    # unknown and disabled keys are refused without side effects
    assert portal.switch_section("missing", {}) is False
    assert portal.section_stack.currentWidget() is page_b
    assert page_b.leave_count == 0

    # switch_requested from a page routes back with the params dict intact
    page_b.switch_requested.emit("secA", {"deep": "link", "n": 1})
    qapp.processEvents()
    assert page_b.leave_count == 1
    assert page_a.enter_log == [{}, {"deep": "link", "n": 1}]
    assert portal.section_stack.currentWidget() is page_a
    assert portal.portal_bar.segment.current == "secA"

    close_portal(studio)
    _flush_deletes(qapp)


# --------------------------------------------------------------------------- T5 reserved slots


def test_t5_reserved_slots_render_without_instantiating_pages(studio, qapp, monkeypatch, db_registry):
    harness = _FakeSectionHarness()
    # keep defaults (component sections + reserved) and add one more disabled provider
    register_db_section(harness.provider("secLater", order=92, enabled=False))
    portal = open_portal(studio)
    bar = portal.portal_bar
    # v1.1.3: 聚合视频 registers first (default), JavDB section is sealed (no nav pill)
    assert list(bar.segment._buttons.keys()) == ["vhub", "comic", "p5vod"]
    dots = bar.findChildren(QLabel, "dbPortalReserved")
    assert dots == []  # v0.93: reserved slots hide beside two real sections
    # nothing was instantiated besides the 聚合视频 placeholder page
    assert harness.created_keys == []
    assert portal.section_stack.count() == 1
    assert portal.active_section_key() == "vhub"
    # a reserved slot is never routable
    qapp.processEvents()
    assert portal.active_section_key() == "vhub"
    assert portal.section_stack.count() == 1
    assert portal.switch_section("secLater", {}) is False
    close_portal(studio)
    _flush_deletes(qapp)


# --------------------------------------------------------------------------- T6 section fullscreen


def test_t6_section_fullscreen_hides_chrome_and_reaches_host(studio, qapp, monkeypatch, db_registry):
    harness = _FakeSectionHarness()
    harness.use(harness.provider("secA", order=10))
    portal = open_portal(studio)
    page = harness.pages["secA"]

    calls: list[bool] = []
    monkeypatch.setattr(
        studio, "_set_db_window_fullscreen", lambda active: calls.append(bool(active)), raising=False
    )
    page.window_fullscreen_requested.emit(True)
    qapp.processEvents()
    assert calls == [True]
    assert not portal.portal_bar.isVisible()
    assert portal.section_stack.isVisible()

    page.window_fullscreen_requested.emit(False)
    qapp.processEvents()
    assert calls == [True, False]
    assert portal.portal_bar.isVisible()
    close_portal(studio)
    _flush_deletes(qapp)


# --------------------------------------------------------------------------- T7 host fullscreen mutex


def test_t7_portal_open_clears_cinema_and_live_fullscreen(studio, qapp, db_registry):
    studio._set_cinema_fullscreen(True)
    assert studio._cinema_fullscreen is True
    assert not studio.omnibar.isVisible()
    portal = open_portal(studio)
    qapp.processEvents()
    assert studio._cinema_fullscreen is False
    # v1.0.9 shell takeover intentionally hides omnibar while portal is open
    assert not studio.omnibar.isVisible()
    assert portal.isVisible()
    close_portal(studio)
    _flush_deletes(qapp)
    assert studio.omnibar.isVisible()

    # live side: flag set without invoking the real setter (page_live may be None)
    studio._live_fullscreen = True
    portal = open_portal(studio)
    qapp.processEvents()
    assert studio._live_fullscreen is False
    assert not studio.omnibar.isVisible()
    assert portal.isVisible()
    close_portal(studio)
    _flush_deletes(qapp)
    assert studio.omnibar.isVisible()


# --------------------------------------------------------------------------- T8 text red line


def test_t8_portal_ui_text_has_no_db_module_phrasing(studio, qapp, db_registry):
    portal = open_portal(studio)
    texts = _portal_texts(portal)
    assert any("聚合视频" in text for text in texts), "section title should be visible in the nav"
    for text in texts:
        assert "DB 模块" not in text, f"forbidden phrasing in {text!r}"
        assert "DB模块" not in text, f"forbidden phrasing in {text!r}"
    close_portal(studio)
    _flush_deletes(qapp)


# --------------------------------------------------------------------------- T9 hard teardown


def test_t9_hard_close_teardown_and_idempotency(studio, qapp, db_registry):
    harness = _FakeSectionHarness()
    harness.use(
        harness.provider("secA", order=10),
        harness.provider("secB", order=20),
    )
    portal = open_portal(studio)
    portal.portal_bar.segment.findChild(QPushButton, "seg_secB").click()
    qapp.processEvents()
    page_a = harness.pages["secA"]
    page_b = harness.pages["secB"]

    closed: list[bool] = []
    portal.portal_closed.connect(lambda: closed.append(True))
    close_portal(studio)
    _flush_deletes(qapp)

    assert closed == [True]
    assert studio.findChildren(QWidget, "dbPortal") == []
    assert page_a.leave_count == 1  # left when secB became active
    assert page_b.leave_count == 1  # left during teardown (active page)
    assert page_a.shutdown_log == [False]
    assert page_b.shutdown_log == [False]
    # shutdown stays idempotent after portal teardown
    page_a.shutdown()
    assert page_a.shutdown_log == [False, True]
    # closing again is a no-op, never an exception
    close_portal(studio)
    _flush_deletes(qapp)
    assert closed == [True]


# --------------------------------------------------------------------------- T10 cold start


def test_t10_cold_start_keeps_db_portal_out_of_sys_modules():
    script = (
        "import sys\n"
        "import cozone.gui.studio.window\n"
        "mods = sys.modules\n"
        "assert 'cozone.gui.studio.db_portal' not in mods, 'db_portal imported at cold start'\n"
        "assert 'cozone.gui.studio.db_section' not in mods, 'db_section imported at cold start'\n"
        "print('COLD-START-OK')\n"
    )
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", script],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        timeout=180,
    )
    out = proc.stdout.decode("utf-8", "replace")
    assert proc.returncode == 0, f"cold-start probe failed:\n{out}\n{proc.stderr.decode('utf-8', 'replace')}"
    assert "COLD-START-OK" in out


# --------------------------------------------------------------------------- T11 focus guard


def test_t11_focus_guard_blocks_window_shortcuts_while_open(studio, qapp, db_registry):
    portal = open_portal(studio)
    portal.setFocus()
    qapp.processEvents()
    QTest.keyClick(portal, Qt.Key_F1)
    qapp.processEvents()
    assert not studio.quick_help.isVisible()
    QTest.keyClick(portal, Qt.Key_K, Qt.ControlModifier)
    qapp.processEvents()
    assert not studio.cmd_palette.isVisible()
    close_portal(studio)
    _flush_deletes(qapp)
    # guard is gone with the portal: F1 works again on the main window
    QTest.keyClick(studio, Qt.Key_F1)
    qapp.processEvents()
    assert studio.quick_help.isVisible()
    studio.quick_help.dismiss()
    qapp.processEvents()


# --------------------------------------------------------------------------- T12 snapshot guard


def test_t12_native_surface_switches_skip_snapshot_transition(studio, qapp, monkeypatch, forced_motion, db_registry):
    # relax the frame-budget guards so the crossfade path is deterministic
    monkeypatch.setattr(motion_mod, "_GRAB_BUDGET_MS", 10_000.0)
    monkeypatch.setattr(motion_mod, "_MAX_SNAPSHOT_HEIGHT_PX", 100_000)
    harness = _FakeSectionHarness()
    harness.use(
        harness.provider("secPlainA", order=10),
        harness.provider("secNative", order=20, native=True),
        harness.provider("secPlainC", order=30),
    )
    portal = open_portal(studio)
    stack = portal.section_stack
    veil = stack._veil
    transitions: list[int] = []
    original = veil.start_transition

    def _spy(old_pix, new_pix=None, **kwargs):
        transitions.append(1)
        return original(old_pix, new_pix, **kwargs)

    monkeypatch.setattr(veil, "start_transition", _spy)

    def _switch(key):
        assert portal.switch_section(key) is True
        qapp.processEvents()
        return stack.currentWidget()

    # plain -> plain: the 190ms snapshot crossfade runs
    assert _switch("secPlainC") is harness.pages["secPlainC"]
    assert transitions == [1]
    # plain -> native and native -> plain: direct index change, no snapshot
    assert _switch("secNative") is harness.pages["secNative"]
    assert transitions == [1]
    assert _switch("secPlainA") is harness.pages["secPlainA"]
    assert transitions == [1]

    QTest.qWait(300)  # let the running crossfade settle
    assert not veil.isVisible()
    close_portal(studio)
    _flush_deletes(qapp)


# --------------------------------------------------------------------------- extras: registry + reopen


def test_t13_registry_dedup_order_and_lookup(db_registry):
    harness = _FakeSectionHarness()
    reset_db_sections()
    register_db_section(harness.provider("secA", order=30))
    register_db_section(harness.provider("secB", order=10))
    register_db_section(harness.provider("secA", order=1))  # duplicate key refused
    assert [p.key for p in iter_db_sections()] == ["secB", "secA"]
    assert get_db_section("secA").order == 30  # first registration wins
    assert get_db_section("secB").order == 10
    assert get_db_section("missing") is None


def test_t14_reopen_after_close_creates_fresh_portal(studio, qapp, db_registry):
    first = open_portal(studio)
    first.request_exit()
    _flush_deletes(qapp)
    QTest.qWait(400)  # let the veil retire timer fire
    _flush_deletes(qapp)
    assert studio.findChildren(QWidget, "dbPortal") == []

    second = open_portal(studio)
    assert second is not first
    assert second.isVisible()
    assert second.active_section_key() == "vhub"
    assert studio.findChildren(QWidget, "dbPortal") == [second]
    close_portal(studio)
    _flush_deletes(qapp)
