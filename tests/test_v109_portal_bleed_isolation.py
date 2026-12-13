"""COZONE v1.0.9 VHub / DbPortalOverlay click-bleed & teardown isolation tests.

Covers Root Cause #1 (shell takeover hiding/disabling sibling surfaces &
AA_DontCreateNativeWidgetSiblings) and Root Cause #3 (pointer event absorption,
re-entrant _sync_geometry guard, shiboken6 validity checks, and eventFilter
detachment on teardown). Strictly 100% offline.
"""
from __future__ import annotations

import ast
from pathlib import Path
import socket
from typing import Any

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPoint, QPointF, QRect, QSize, Qt
from PySide6.QtGui import QContextMenuEvent, QMouseEvent, QResizeEvent, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from cozone.gui.studio import db_portal as db_portal_mod
from cozone.gui.studio.db_portal import (
    DbPortalOverlay,
    close_portal,
    open_portal,
    park_portal,
)
from cozone.gui.studio.db_section import (
    DbSectionPage,
    DbSectionProvider,
    register_db_section,
    reset_db_sections,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


# --------------------------------------------------------------------------- fixtures & helpers


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush_qt(qapp: QApplication) -> None:
    qapp.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    qapp.processEvents()


class _StubSection(DbSectionPage):
    """Offline stand-in section with optional teardown hook."""

    def __init__(self, key: str, *, on_leave_cb=None, on_shutdown_cb=None, parent: QWidget | None = None):
        super().__init__(parent)
        self.section_key = key
        self.setObjectName(f"dbStubSection_{key}")
        self._on_leave_cb = on_leave_cb
        self._on_shutdown_cb = on_shutdown_cb

    def on_leave(self) -> None:
        if callable(self._on_leave_cb):
            self._on_leave_cb()

    def shutdown(self) -> None:
        if callable(self._on_shutdown_cb):
            self._on_shutdown_cb()


class _PointerEventSpy(QObject):
    """Records pointer/wheel/context events reaching watched widgets."""

    _TYPES = {
        QEvent.MouseButtonPress,
        QEvent.MouseButtonRelease,
        QEvent.MouseButtonDblClick,
        QEvent.MouseMove,
        QEvent.Wheel,
        QEvent.ContextMenu,
    }

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self.events: list[tuple[QObject, QEvent.Type]] = []

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802
        if event is not None and event.type() in self._TYPES:
            self.events.append((watched, event.type()))
        return False


def _visible_central_stack(central: QWidget) -> list[QWidget]:
    """Direct QWidget children of central in paint/Z stacking order (topmost last)."""
    return [c for c in central.children() if isinstance(c, QWidget) and c.isVisible()]


@pytest.fixture
def studio(qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from cozone.core import settings
    from cozone.gui.studio.window import StudioWindow

    app_root = tmp_path / "app"
    app_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_SKIP_ONBOARDING", "1")
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    monkeypatch.setattr(settings, "app_dir", lambda: app_root)
    monkeypatch.setattr("cozone.gui.studio.page_live.probe_channels", lambda *a, **kw: [])

    def _deny_socket(*args: Any, **kwargs: Any):
        raise AssertionError(f"Offline test attempted real network egress: {args!r}")

    monkeypatch.setattr(socket, "create_connection", _deny_socket)

    opts = settings.Settings(out_dir=str(tmp_path / "downloads"))
    opts.check_updates = opts.health_probe = False
    window = StudioWindow(opts)
    window.resize(1120, 720)
    if getattr(window, "page_cinema", None) is not None:
        window.page_cinema._init_load_timer.stop()
    window.show()
    qapp.processEvents()
    try:
        yield window
    finally:
        try:
            close_portal(window)
        except Exception:  # noqa: BLE001
            pass
        window.shutdown()
        window.close()
        window.deleteLater()
        _flush_qt(qapp)


@pytest.fixture
def offline_registry(monkeypatch: pytest.MonkeyPatch):
    """Register offline javdb + vhub stubs so portal switching never touches network."""
    monkeypatch.setattr(
        "cozone.gui.studio.javdb_workspace._mount_javdb_section",
        lambda _portal: _StubSection("javdb"),
    )
    monkeypatch.setattr(
        "cozone.gui.studio.vhub_section.mount_vhub_section",
        lambda _portal: _StubSection("vhub"),
    )
    reset_db_sections()
    db_portal_mod.register_default_db_sections()
    try:
        yield
    finally:
        reset_db_sections()
        db_portal_mod.register_default_db_sections()


# --------------------------------------------------------------------------- 1. shell takeover on open


def test_open_portal_hides_and_disables_omnibar_and_body_and_raises_portal(
    studio, qapp: QApplication, offline_registry
) -> None:
    assert studio.omnibar.isVisible() is True
    assert studio.omnibar.isEnabled() is True
    assert studio._body.isVisible() is True
    assert studio._body.isEnabled() is True

    portal = open_portal(studio)
    qapp.processEvents()

    assert portal.isVisible() is True
    assert portal.isEnabled() is True
    assert portal.geometry() == QRect(0, 0, studio._central.width(), studio._central.height())
    assert studio._portal_shell_takeover is True
    assert studio.omnibar.isVisible() is False
    assert studio.omnibar.isEnabled() is False
    assert studio._body.isVisible() is False
    assert studio._body.isEnabled() is False
    if getattr(studio, "page_cinema", None) is not None:
        assert studio.page_cinema.isVisible() is False
        assert studio.page_cinema.isEnabled() is False

    visible_children = _visible_central_stack(studio._central)
    assert portal in visible_children
    assert visible_children[-1] is portal

    # Docking a player into the portal keeps the portal raised at the top of _central.
    sibling = QWidget(studio._central)
    sibling.setGeometry(0, 0, 120, 40)
    sibling.show()
    sibling.raise_()
    qapp.processEvents()
    assert _visible_central_stack(studio._central)[-1] is sibling

    fake_player = QWidget()
    fake_player.setObjectName("fakeDockedPlayer")
    assert portal.dock_player_window(fake_player) is True
    qapp.processEvents()
    assert _visible_central_stack(studio._central)[-1] is portal

    sibling.hide()
    sibling.deleteLater()
    close_portal(studio)
    _flush_qt(qapp)


# --------------------------------------------------------------------------- 2. vhub switch & click-bleed isolation


def test_vhub_section_keeps_body_isolated_and_portal_clicks_never_bleed_to_page_cinema(
    studio, qapp: QApplication, offline_registry
) -> None:
    studio.switch_workspace("cinema")
    qapp.processEvents()
    page_cinema = studio.page_cinema
    assert page_cinema is not None
    assert page_cinema.isVisible() is True

    portal = open_portal(studio)
    qapp.processEvents()
    assert portal.switch_section("vhub") is True
    qapp.processEvents()

    assert portal.active_section_key() == "vhub"
    assert studio._body.isVisible() is False
    assert studio._body.isEnabled() is False
    assert studio.omnibar.isVisible() is False
    assert studio.omnibar.isEnabled() is False
    assert page_cinema.isVisible() is False
    assert page_cinema.isEnabled() is False
    assert _visible_central_stack(studio._central)[-1] is portal

    cinema_spy = _PointerEventSpy()
    body_spy = _PointerEventSpy()
    central_spy = _PointerEventSpy()
    page_cinema.installEventFilter(cinema_spy)
    studio._body.installEventFilter(body_spy)
    studio._central.installEventFilter(central_spy)
    try:
        # Click empty/background area on portal bar and section surface
        bg_pt = QPoint(portal.width() // 2, portal.height() // 2)
        QTest.mouseClick(portal, Qt.LeftButton, Qt.NoModifier, bg_pt)
        QTest.mouseDClick(portal, Qt.LeftButton, Qt.NoModifier, bg_pt)
        qapp.processEvents()

        # Dispatch every absorbed pointer/wheel/context event directly onto DbPortalOverlay
        local_f = QPointF(bg_pt)
        global_f = QPointF(portal.mapToGlobal(bg_pt))
        synthetic_events = [
            QMouseEvent(QEvent.MouseButtonPress, local_f, global_f, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier),
            QMouseEvent(QEvent.MouseMove, local_f, global_f, Qt.NoButton, Qt.LeftButton, Qt.NoModifier),
            QMouseEvent(QEvent.MouseButtonRelease, local_f, global_f, Qt.LeftButton, Qt.NoButton, Qt.NoModifier),
            QMouseEvent(
                QEvent.MouseButtonDblClick, local_f, global_f, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier
            ),
            QWheelEvent(
                local_f,
                global_f,
                QPoint(0, 0),
                QPoint(0, -120),
                Qt.NoButton,
                Qt.NoModifier,
                Qt.ScrollPhase.NoScrollPhase,
                False,
            ),
            QContextMenuEvent(QContextMenuEvent.Mouse, bg_pt, portal.mapToGlobal(bg_pt)),
        ]
        for ev in synthetic_events:
            ev.ignore()
            QApplication.sendEvent(portal, ev)
            assert ev.isAccepted() is True, f"{ev.type()} was not accepted by DbPortalOverlay"

        qapp.processEvents()
        assert cinema_spy.events == []
        assert body_spy.events == []
        assert central_spy.events == []
    finally:
        page_cinema.removeEventFilter(cinema_spy)
        studio._body.removeEventFilter(body_spy)
        studio._central.removeEventFilter(central_spy)

    close_portal(studio)
    _flush_qt(qapp)


def test_portal_overlay_pointer_events_do_not_propagate_to_host_central_even_without_takeover(
    qapp: QApplication, offline_registry
) -> None:
    """Even on a minimal host without set_portal_shell_takeover, unhandled pointer events stop at DbPortalOverlay."""
    host = QWidget()
    host.resize(800, 600)
    host.show()
    qapp.processEvents()

    parent_spy = _PointerEventSpy()
    host.installEventFilter(parent_spy)
    portal = DbPortalOverlay(host)
    portal._reveal_open()
    qapp.processEvents()
    try:
        pt = QPoint(400, 300)
        local_f = QPointF(pt)
        global_f = QPointF(portal.mapToGlobal(pt))
        for ev in (
            QMouseEvent(QEvent.MouseButtonPress, local_f, global_f, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier),
            QMouseEvent(QEvent.MouseMove, local_f, global_f, Qt.NoButton, Qt.LeftButton, Qt.NoModifier),
            QMouseEvent(QEvent.MouseButtonRelease, local_f, global_f, Qt.LeftButton, Qt.NoButton, Qt.NoModifier),
            QMouseEvent(
                QEvent.MouseButtonDblClick, local_f, global_f, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier
            ),
            QWheelEvent(
                local_f,
                global_f,
                QPoint(0, 0),
                QPoint(0, 120),
                Qt.NoButton,
                Qt.NoModifier,
                Qt.ScrollPhase.NoScrollPhase,
                False,
            ),
            QContextMenuEvent(QContextMenuEvent.Mouse, pt, portal.mapToGlobal(pt)),
        ):
            ev.ignore()
            QApplication.sendEvent(portal, ev)
            assert ev.isAccepted() is True
        qapp.processEvents()
        assert parent_spy.events == []
    finally:
        host.removeEventFilter(parent_spy)
        portal.close_now()
        host.close()
        host.deleteLater()
        _flush_qt(qapp)


# --------------------------------------------------------------------------- 3. park / unpark / exit / close lifecycle


def test_park_unpark_exit_and_close_restore_and_reengage_shell_takeover(
    studio, qapp: QApplication, offline_registry
) -> None:
    portal = open_portal(studio)
    qapp.processEvents()
    assert studio._portal_shell_takeover is True
    assert not studio.omnibar.isVisible() and not studio.omnibar.isEnabled()
    assert not studio._body.isVisible() and not studio._body.isEnabled()

    # Park releases shell takeover and restores omnibar + _body
    park_portal(studio)
    qapp.processEvents()
    assert portal.isHidden() is True
    assert studio._portal_shell_takeover is False
    assert studio.omnibar.isVisible() is True
    assert studio.omnibar.isEnabled() is True
    assert studio._body.isVisible() is True
    assert studio._body.isEnabled() is True

    # Unpark re-engages shell takeover and re-raises portal
    portal.unpark()
    qapp.processEvents()
    assert portal.isVisible() is True
    assert studio._portal_shell_takeover is True
    assert studio.omnibar.isVisible() is False
    assert studio.omnibar.isEnabled() is False
    assert studio._body.isVisible() is False
    assert studio._body.isEnabled() is False
    assert _visible_central_stack(studio._central)[-1] is portal

    # User-driven exit (request_exit) restores omnibar + _body
    portal.request_exit()
    _flush_qt(qapp)
    assert studio._portal_shell_takeover is False
    assert studio.omnibar.isVisible() is True
    assert studio.omnibar.isEnabled() is True
    assert studio._body.isVisible() is True
    assert studio._body.isEnabled() is True

    # Re-open then host hard close (close_portal / close_now) restores omnibar + _body
    portal2 = open_portal(studio)
    qapp.processEvents()
    assert studio._portal_shell_takeover is True
    assert not studio.omnibar.isVisible()
    assert not studio._body.isVisible()

    close_portal(studio)
    _flush_qt(qapp)
    assert studio._portal_shell_takeover is False
    assert studio.omnibar.isVisible() is True
    assert studio.omnibar.isEnabled() is True
    assert studio._body.isVisible() is True
    assert studio._body.isEnabled() is True
    assert portal2 is not None


# --------------------------------------------------------------------------- 4. teardown resize & re-entrancy safety


def test_close_now_removes_event_filter_and_synthetic_resize_during_close_never_crashes(
    studio, qapp: QApplication, monkeypatch: pytest.MonkeyPatch, offline_registry
) -> None:
    central = studio._central
    resize_fired: list[str] = []

    def _fire_synthetic_resize(tag: str) -> None:
        resize_fired.append(tag)
        ev = QResizeEvent(QSize(central.width() + 20, central.height() + 10), central.size())
        QApplication.sendEvent(central, ev)

    reset_db_sections()
    register_db_section(
        DbSectionProvider(
            key="teardown_probe",
            title="探针",
            icon="",
            order=10,
            enabled=True,
            factory=lambda _p: _StubSection(
                "teardown_probe",
                on_leave_cb=lambda: _fire_synthetic_resize("on_leave"),
                on_shutdown_cb=lambda: _fire_synthetic_resize("shutdown"),
            ),
        )
    )

    portal = open_portal(studio)
    qapp.processEvents()

    sync_calls_after_close_start = 0
    orig_sync = portal._sync_geometry

    def _spy_sync() -> None:
        nonlocal sync_calls_after_close_start
        if portal._closing:
            sync_calls_after_close_start += 1
        orig_sync()

    monkeypatch.setattr(portal, "_sync_geometry", _spy_sync)

    removed_filters: list[QObject] = []
    orig_remove = central.removeEventFilter

    def _spy_remove(obj: QObject) -> None:
        removed_filters.append(obj)
        orig_remove(obj)

    monkeypatch.setattr(central, "removeEventFilter", _spy_remove)

    portal.close_now()
    # Synthetic resize after close_now must also be completely ignored (eventFilter detached)
    _fire_synthetic_resize("post_close")
    # Calling shutdown() again must stay idempotent and safe
    portal.shutdown()
    _flush_qt(qapp)

    assert portal in removed_filters
    assert resize_fired == ["on_leave", "shutdown", "post_close"]
    assert sync_calls_after_close_start == 0
    assert studio._portal_shell_takeover is False
    assert studio.omnibar.isVisible() is True
    assert studio._body.isVisible() is True


def test_sync_geometry_reentrancy_and_invalid_shiboken_guards(
    studio, qapp: QApplication, monkeypatch: pytest.MonkeyPatch, offline_registry
) -> None:
    portal = open_portal(studio)
    qapp.processEvents()
    central = studio._central

    # 1. Re-entrancy guard: nested QResizeEvent triggered inside setGeometry must not recurse
    calls = 0
    orig_set_geometry = portal.setGeometry

    def _reentrant_set_geometry(*args) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            ev = QResizeEvent(QSize(central.width() + 4, central.height() + 4), central.size())
            QApplication.sendEvent(central, ev)
        orig_set_geometry(*args)

    monkeypatch.setattr(portal, "setGeometry", _reentrant_set_geometry)
    portal._sync_geometry()
    assert calls == 1
    assert portal._in_sync_geometry is False

    # 2. shiboken6.isValid guard: invalid self or invalid central short-circuits without crashing
    orig_is_valid = db_portal_mod.shiboken6.isValid
    monkeypatch.setattr(
        db_portal_mod.shiboken6,
        "isValid",
        lambda obj: False if obj is portal else orig_is_valid(obj),
    )
    ev = QResizeEvent(central.size(), central.size())
    assert portal.eventFilter(central, ev) is False
    portal._sync_geometry()
    assert calls == 1

    monkeypatch.setattr(
        db_portal_mod.shiboken6,
        "isValid",
        lambda obj: False if obj is central else orig_is_valid(obj),
    )
    assert portal.eventFilter(central, ev) is False
    portal._sync_geometry()
    assert calls == 1

    monkeypatch.setattr(db_portal_mod.shiboken6, "isValid", orig_is_valid)
    close_portal(studio)
    _flush_qt(qapp)


# --------------------------------------------------------------------------- 5. AA_DontCreateNativeWidgetSiblings


def test_app_sets_dont_create_native_widget_siblings_attribute() -> None:
    app_path = REPO_ROOT / "cozone" / "gui" / "app.py"
    source = app_path.read_text(encoding="utf-8-sig")
    tree = ast.parse(source)

    attr_lines: list[int] = []
    qapp_ctor_lines: list[int] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func_src = ast.unparse(node.func)
            call_src = ast.unparse(node)
            if func_src.endswith(".setAttribute") and "AA_DontCreateNativeWidgetSiblings" in call_src:
                attr_lines.append(node.lineno)
            elif func_src == "QApplication":
                qapp_ctor_lines.append(node.lineno)

    assert attr_lines, "cozone/gui/app.py must enable Qt.ApplicationAttribute.AA_DontCreateNativeWidgetSiblings"
    assert qapp_ctor_lines, "expected QApplication instantiation in cozone/gui/app.py"
    assert min(attr_lines) < min(qapp_ctor_lines), (
        f"AA_DontCreateNativeWidgetSiblings (line {min(attr_lines)}) must be set before "
        f"QApplication(...) (line {min(qapp_ctor_lines)})"
    )
