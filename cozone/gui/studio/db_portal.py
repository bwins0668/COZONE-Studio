"""DB portal: full-geometry in-window overlay for DB sections (v0.89 Wave B1, A07).

The portal is a *shell takeover* inside ``StudioWindow._central`` (A07 D1), not
a new OS window: it covers the whole central surface above OmniBar/NavRail and
routes between lazily-mounted section pages registered through
``cozone.gui.studio.db_section``. Section navigation is a top ``PillSegment``
plus reserved placeholder slots for ``enabled=False`` providers; the router is
a ``FadeSlideStack`` with a protocol-level native-surface guard; enter/exit use
a 215ms snapshot veil (instant when motion is disabled or offscreen).

Code identifiers are ``db_``/``Db`` prefixed; no visible text carries any
「DB 模块」phrasing (R4).

Wave C integration points (this file is complete without them):

* ``window.py`` E1/E2 bind ``omnibar.help_clicked`` -> ``open_portal``;
* E3/E4 call ``close_portal`` from the tray-minimize / ``shutdown()`` hooks;
* G4 calls ``portal.sync_geometry()`` on resize (the portal also watches the
  central widget itself, so geometry follows without any host change);
* the JavDB factory lazily resolves ``javdb_workspace._mount_javdb_section``
  at call time (the Wave C J1 swap, in place since v0.89 Wave C).

v1.1.3: the JavDB section is sealed (``JAVDB_SECTION_SEALED``) — upstream
closed the mobile API for third-party clients, so the section is not
registered in the default table (no nav pill, not routable). The code and
its saved state are untouched; flip the flag back to restore the tab.
"""
from __future__ import annotations

import inspect
import logging
import weakref
from typing import Any, Callable

from PySide6.QtCore import QEasingCurve, QEvent, QPoint, QSettings, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QCloseEvent, QColor, QPainter
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSplitter,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

try:
    import shiboken6
except Exception:  # noqa: BLE001
    shiboken6 = None  # type: ignore[assignment]

from . import motion as _studio_motion_mod
from . import section_kit as _section_kit_mod
from . import theme as _studio_theme_mod
from .db_section import (
    DbSectionProvider,
    call_section_enter,
    call_section_escape,
    call_section_leave,
    call_section_shutdown,
    get_db_section,
    iter_db_sections,
    register_db_section,
    section_has_native_surface,
)
from .motion import FadeSlideStack, WindowThemeVeil, animate_variant, motion_enabled
from .theme import studio_icon, studio_theme
from .widgets import PillSegment

logger = logging.getLogger(__name__)

_DB_PORTAL_BAR_H = 48
_PORTAL_VEIL_MS = 215
THEATER_VERTICAL_BREAKPOINT = 980
_THEATER_RATIO_MIN = 0.35
_THEATER_RATIO_MAX = 0.78
_JAVDB_SECTION_KEY = "javdb"
_COMIC_SECTION_KEY = "comic"
_VHUB_SECTION_KEY = "vhub"
_P5VOD_SECTION_KEY = "p5vod"
_LAST_KEY = "db_portal/last_section"
# v1.1.3 封存开关：True 时默认表不注册 JavDB 板块（门户不显示、不可路由、不挂载）。
JAVDB_SECTION_SEALED = True


def _ui_state() -> QSettings:
    from ...core import settings

    return QSettings(str(settings.app_dir() / "ui_state.ini"), QSettings.IniFormat)


def _remember_section(key: str) -> None:
    _ui_state().setValue(_LAST_KEY, key)


def _last_section() -> str:
    return str(_ui_state().value(_LAST_KEY, "") or "")


def _qt_valid(obj: Any) -> bool:
    if obj is None:
        return False
    kit_fn = getattr(_section_kit_mod, "is_qt_valid", None)
    if callable(kit_fn):
        try:
            return bool(kit_fn(obj))
        except Exception:  # noqa: BLE001
            return False
    motion_fn = getattr(_studio_motion_mod, "_qt_valid", None)
    if callable(motion_fn):
        try:
            return bool(motion_fn(obj))
        except Exception:  # noqa: BLE001
            return False
    if shiboken6 is not None:
        try:
            return bool(shiboken6.isValid(obj))
        except Exception:  # noqa: BLE001
            return False
    return True


# --------------------------------------------------------------------------- reveal veil


class _PortalRevealVeil(WindowThemeVeil):
    """Lightweight translucent surface scrim veil for portal enter/exit (zero CPU grab).

    Runs ``switch_fn`` immediately and fades a translucent theme-surface scrim
    without synchronous ``host.grab()`` software rasterization. Instant when
    motion is disabled (offscreen/reduced motion). The veil is a *sibling* of
    the portal (child of the central surface, raised above the portal while
    fading), so the exit fade can outlive the portal itself; :meth:`retire_after`
    deletes it once its animation has settled, keeping the central surface
    leak-free.
    """

    def capture_and_run(self, switch_fn, *, duration: int = _PORTAL_VEIL_MS) -> None:
        if not _qt_valid(self):
            switch_fn()
            return
        host = self.parentWidget()
        if self.isVisible():
            self.hide()
        self._pix = None
        switch_fn()
        if (
            not _qt_valid(self)
            or not _qt_valid(host)
            or not motion_enabled(host)
            or host.width() < 80
            or host.height() < 80
        ):
            return
        self._opacity = 0.52
        self.setGeometry(0, 0, host.width(), host.height())
        self.show()
        self.raise_()

        def _tick(val) -> None:
            if not _qt_valid(self):
                return
            self._opacity = max(0.0, 0.52 * (1.0 - float(val)))
            self.update()

        def _end() -> None:
            if not _qt_valid(self):
                return
            self._opacity = 0.0
            self.hide()

        animate_variant(
            self,
            "theme_veil",
            0.0,
            1.0,
            _tick,
            duration=duration,
            curve=QEasingCurve.OutCubic,
            on_finished=_end,
        )

    def paintEvent(self, event) -> None:  # noqa: N802
        if self._opacity <= 0.01:
            return
        p = QPainter(self)
        col = QColor(studio_theme.token("bg"))
        col.setAlphaF(min(1.0, max(0.0, self._opacity)))
        p.fillRect(self.rect(), col)
        p.end()

    def retire_after(self, delay_ms: int) -> None:
        """Hide and delete this veil after its fade had time to settle."""
        QTimer.singleShot(max(0, int(delay_ms)) + 60, self._retire)

    def _retire(self) -> None:
        try:
            self.hide()
            self.deleteLater()
        except RuntimeError:  # C++ side already gone
            pass


# --------------------------------------------------------------------------- section stack


class DbSectionStack(FadeSlideStack):
    """Section router: 190ms FadeSlideStack transition with a native-surface gate.

    Protocol-level first gate (A07 §5.3): when either the outgoing or the
    incoming page answers ``has_native_surface() -> True`` the index change
    goes straight to ``QStackedWidget``, skipping the snapshot crossfade that
    would rasterize a native video/web surface. ``motion.py`` is untouched.
    """

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("dbSectionStack")

    def _blocks_snapshot(self, page: QWidget | None) -> bool:
        if page is None:
            return False
        return section_has_native_surface(page) or self._has_native_web_surface(page)

    def setCurrentIndex(self, index: int) -> None:  # noqa: N802
        if index != self.currentIndex() and (
            self._blocks_snapshot(self.currentWidget()) or self._blocks_snapshot(self.widget(index))
        ):
            QStackedWidget.setCurrentIndex(self, index)
            return
        super().setCurrentIndex(index)


class _PortalBodySplitter(QSplitter):
    """Adaptive splitter pairing collapsible theater stage with section stack."""

    def sync_geometry(self) -> None:
        parent = self.parentWidget()
        fn = getattr(parent, "sync_geometry", None)
        if callable(fn):
            fn()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        parent = self.parentWidget()
        if not _qt_valid(parent) or getattr(parent, "_closing", False):
            return
        fn = getattr(parent, "_sync_theater_layout", None)
        if callable(fn) and not getattr(parent, "_syncing_splitter", False):
            fn()


# --------------------------------------------------------------------------- portal bar


class DbPortalBar(QFrame):
    """48px portal chrome: section segment, reserved slots, cache controls, exit button (A07 §5.2)."""

    cache_dir_requested = Signal()
    cache_drawer_requested = Signal()

    def __init__(self, providers: list[DbSectionProvider], parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("dbPortalBar")
        self.setFixedHeight(_DB_PORTAL_BAR_H)
        self._cache_active_count: int = 0
        lay = QHBoxLayout(self)
        lay.setContentsMargins(14, 7, 14, 7)
        lay.setSpacing(10)

        enabled = [p for p in providers if p.enabled]
        self.segment = PillSegment([(p.key, p.title or "") for p in enabled], self)
        self.segment.setObjectName("dbPortalSegment")
        icons = {p.key: p.icon for p in enabled if p.icon}
        if icons:
            self.segment.set_icons(icons)
        lay.addWidget(self.segment)

        self.placeholder_dots: list[QLabel] = []
        for provider in providers:
            if provider.enabled or len(enabled) > 1:     # (v0.93: no empty slots beside real sections)
                continue
            dot = QLabel("···", self)
            dot.setObjectName("dbPortalReserved")
            dot.setToolTip("预留板块")
            self.placeholder_dots.append(dot)
            lay.addWidget(dot)

        lay.addStretch(1)

        self.cache_dir_btn = QPushButton("缓存目录", self)
        self.cache_dir_btn.setObjectName("dbPortalCacheDir")
        self.cache_dir_btn.setProperty("tier", "ghost")
        self.cache_dir_btn.setFixedHeight(30)
        self.cache_dir_btn.setIconSize(QSize(13, 13))
        self.cache_dir_btn.setCursor(Qt.PointingHandCursor)
        self.cache_dir_btn.setToolTip("选择本地缓存目录")
        self.cache_dir_btn.setAccessibleName("缓存目录")
        self.cache_dir_btn.clicked.connect(self.cache_dir_requested)
        lay.addWidget(self.cache_dir_btn)

        self.cache_btn = QPushButton("本地缓存", self)
        self.cache_btn.setObjectName("dbPortalCacheBtn")
        self.cache_btn.setProperty("tier", "ghost")
        self.cache_btn.setProperty("activeBadge", False)
        self.cache_btn.setFixedHeight(30)
        self.cache_btn.setIconSize(QSize(13, 13))
        self.cache_btn.setCursor(Qt.PointingHandCursor)
        self.cache_btn.setToolTip("打开本地缓存管理")
        self.cache_btn.setAccessibleName("本地缓存")
        self.cache_btn.clicked.connect(self.cache_drawer_requested)
        lay.addWidget(self.cache_btn)

        self.exit_btn = QPushButton(self)
        self.exit_btn.setObjectName("dbPortalExit")
        self.exit_btn.setProperty("tier", "ghost")
        self.exit_btn.setFixedSize(30, 30)
        self.exit_btn.setCursor(Qt.PointingHandCursor)
        self.exit_btn.setToolTip("返回主界面")
        self.exit_btn.setAccessibleName("退出门户")
        lay.addWidget(self.exit_btn)

        self.refresh_icons()

    def cache_active_count(self) -> int:
        """Return the currently displayed active cache download count."""
        return self._cache_active_count

    def _cache_btn_icon(self) -> Any:
        if self._cache_active_count > 0:
            badge_fg = _portal_ensure_wcag(
                studio_theme.token("accent"),
                studio_theme.token("accent_bg"),
                4.5,
            )
            return studio_icon("download", badge_fg, 13)
        return studio_theme.icon("download", "muted", 13)

    def refresh_icons(self) -> None:
        """Refresh top-bar monochrome SVG icons for the active theme."""
        self.cache_dir_btn.setIcon(studio_theme.icon("folder", "muted", 13))
        self.cache_btn.setIcon(self._cache_btn_icon())
        self.exit_btn.setIcon(studio_theme.icon("x", "muted", 13))

    def set_cache_active_count(self, count: int) -> None:
        """Update the local cache button badge count without widening the left drag area."""
        n = max(0, int(count or 0))
        expected_text = f"本地缓存 ({n})" if n > 0 else "本地缓存"
        want_badge = n > 0
        if (
            n == self._cache_active_count
            and self.cache_btn.text() == expected_text
            and self.cache_btn.property("activeBadge") is want_badge
        ):
            return
        self._cache_active_count = n
        self.cache_btn.setText(expected_text)
        self.cache_btn.setProperty("activeBadge", want_badge)
        self.cache_btn.setToolTip(f"本地缓存：{n} 项下载中" if want_badge else "打开本地缓存管理")
        self.cache_btn.setAccessibleName(f"本地缓存 ({n} 项下载中)" if want_badge else "本地缓存")
        self.cache_btn.setIcon(self._cache_btn_icon())
        st = self.cache_btn.style()
        if st is not None:
            st.unpolish(self.cache_btn)
            st.polish(self.cache_btn)

    def set_active(self, key: str) -> None:
        """Sync the segment capsule to ``key`` without re-emitting the change."""
        self.segment.set_current(str(key), emit=False)

    def is_drag_region(self, local_pos: QPoint) -> bool:
        """True only on empty DbPortalBar background (never on segment pills, cache buttons, or exit button)."""
        if not self.rect().contains(local_pos):
            return False
        child = self.childAt(local_pos)
        return child is None or child in self.placeholder_dots


# --------------------------------------------------------------------------- overlay


class DbPortalOverlay(QWidget):
    """Full-geometry portal overlay hosted inside the Studio central surface.

    Exit paths all converge here (A07 §5.5): exit button, Esc, a section's
    ``exit_requested`` signal -> :meth:`request_exit` (veil-covered); the host's
    tray/shutdown hooks -> :meth:`close_now` (no veil, immediate teardown).
    """

    portal_closed = Signal()
    _cache_count_signal = Signal(int)

    def __init__(self, studio: QWidget):
        self._studio = studio
        central = getattr(studio, "_central", None)
        if not isinstance(central, QWidget):
            central = studio
        self._central = central
        super().__init__(central)
        self.setObjectName("dbPortal")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setFocusPolicy(Qt.StrongFocus)
        self._veil = _PortalRevealVeil(central)
        self._sections: dict[str, QWidget] = {}
        self._active_key = ""
        self._chrome_visible = True
        self._closing = False
        self._parked = False
        self._in_sync_geometry: bool = False
        self._docked_player: QWidget | None = None
        self._docked_fullscreen = False
        self._theater_h_ratio: float = 0.62
        self._theater_v_ratio: float = 0.52
        self._syncing_splitter: bool = False
        self._cache_dialog: QWidget | None = None
        self._unbind_cache_listener: Callable[[], None] | None = None
        self._last_badge_count: int = -1

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        self.portal_bar = DbPortalBar(iter_db_sections(), self)
        lay.addWidget(self.portal_bar)
        self._failed_key = ""
        self.notice = QFrame(self)
        self.notice.setObjectName("dbPortalNotice")
        notice_lay = QHBoxLayout(self.notice)
        notice_lay.setContentsMargins(14, 6, 14, 6)
        self.notice_label = QLabel("", self.notice)
        self.notice_label.setTextFormat(Qt.PlainText)
        self.notice_label.setWordWrap(True)
        notice_lay.addWidget(self.notice_label, 1)
        self.notice_retry = QPushButton("重试", self.notice)
        self.notice_retry.setProperty("tier", "ghost")
        self.notice_retry.clicked.connect(lambda: self._on_segment_changed(self._failed_key))
        notice_lay.addWidget(self.notice_retry)
        self.notice.hide()
        lay.addWidget(self.notice)

        self.body_splitter = _PortalBodySplitter(Qt.Horizontal, self)
        self.body_splitter.setObjectName("dbPortalBodySplitter")
        self.body_splitter.setChildrenCollapsible(False)
        self.body_splitter.setHandleWidth(4)

        self.theater_stage = QFrame(self.body_splitter)
        self.theater_stage.setObjectName("dbPortalTheaterStage")
        self.theater_stage.setMinimumWidth(320)
        self._theater_lay = QVBoxLayout(self.theater_stage)
        self._theater_lay.setContentsMargins(0, 0, 0, 0)
        self._theater_lay.setSpacing(0)
        self.theater_stage.hide()
        self.body_splitter.addWidget(self.theater_stage)

        self.section_stack = DbSectionStack(self.body_splitter)
        self.section_stack.setMinimumWidth(240)
        self.body_splitter.addWidget(self.section_stack)
        self.body_splitter.setStretchFactor(0, 62)
        self.body_splitter.setStretchFactor(1, 38)
        self.body_splitter.splitterMoved.connect(self._on_theater_splitter_moved)
        lay.addWidget(self.body_splitter, 1)

        self.portal_bar.exit_btn.clicked.connect(self.request_exit)
        self.portal_bar.segment.changed.connect(self._on_segment_changed)
        self.portal_bar.cache_dir_requested.connect(self._on_cache_dir_requested)
        self.portal_bar.cache_drawer_requested.connect(self._on_cache_drawer_requested)
        self._cache_count_signal.connect(self._on_cache_active_count_changed, Qt.QueuedConnection)

        self._apply_theme()
        self._bind_theme()
        self._bind_cache_manager()
        self._sync_geometry()
        central.installEventFilter(self)

    # --------------------------------------------------------------- chrome / theme

    def _apply_theme(self) -> None:
        self.setStyleSheet(_portal_qss())
        if _qt_valid(getattr(self, "portal_bar", None)):
            self.portal_bar.refresh_icons()

    # --------------------------------------------------------------- local cache center

    def _bind_cache_manager(self) -> None:
        if self._unbind_cache_listener is not None:
            return
        try:
            from ...core.db_cache_manager import shared_portal_cache_manager

            mgr = shared_portal_cache_manager()
            self._on_cache_active_count_changed(mgr.active_count())
            ref = weakref.ref(self)

            def _on_mgr_event(event: str, _payload: Any) -> None:
                overlay = ref()
                if overlay is None or getattr(overlay, "_closing", False):
                    return
                try:
                    cnt = int(mgr.active_count())
                    if event == "task_progress" and cnt == overlay._last_badge_count:
                        return
                    overlay._cache_count_signal.emit(cnt)
                except RuntimeError:
                    pass

            self._unbind_cache_listener = mgr.add_listener(_on_mgr_event)
        except Exception:  # noqa: BLE001
            logger.exception("db_portal: failed to bind portal cache manager")
            self._unbind_cache_listener = None

    def _unbind_cache_manager(self) -> None:
        unbind = self._unbind_cache_listener
        self._unbind_cache_listener = None
        if callable(unbind):
            try:
                unbind()
            except Exception:  # noqa: BLE001
                pass

    def _on_cache_active_count_changed(self, count: int) -> None:
        if self._closing or not _qt_valid(self) or not _qt_valid(getattr(self, "portal_bar", None)):
            return
        n = max(0, int(count or 0))
        self._last_badge_count = n
        try:
            self.portal_bar.set_cache_active_count(n)
        except RuntimeError:
            pass

    def refresh_cache_badge(self) -> int:
        """Synchronize the top-bar local cache badge with the live active download count."""
        if self._closing or not _qt_valid(self):
            return 0
        try:
            from ...core.db_cache_manager import shared_portal_cache_manager

            cnt = int(shared_portal_cache_manager().active_count())
        except Exception:  # noqa: BLE001
            return 0
        self._on_cache_active_count_changed(cnt)
        return cnt

    def _notify_cache_dir_changed(self, chosen_dir: str) -> None:
        if self._closing or not _qt_valid(self):
            return
        for page in list(self._sections.values()):
            if not _qt_valid(page):
                continue
            hint_fn = getattr(page, "refresh_cache_dir_hint", None)
            if callable(hint_fn):
                try:
                    params = inspect.signature(hint_fn).parameters
                    if len(params) >= 1:
                        hint_fn(chosen_dir)
                    else:
                        hint_fn()
                except Exception:  # noqa: BLE001
                    logger.exception("db_portal: refresh_cache_dir_hint failed")
            badge_fn = getattr(page, "refresh_cache_badges", None)
            if callable(badge_fn):
                try:
                    badge_fn()
                except Exception:  # noqa: BLE001
                    logger.exception("db_portal: refresh_cache_badges failed")
        dlg = self._cache_dialog
        if dlg is not None and _qt_valid(dlg) and not getattr(dlg, "_shut", False):
            refresh_fn = getattr(dlg, "refresh_now", None)
            if callable(refresh_fn):
                try:
                    refresh_fn()
                except RuntimeError:
                    pass

    def _on_cache_dir_requested(self) -> None:
        if self._closing:
            return
        from .db_cache_drawer import pick_portal_cache_directory

        chosen = pick_portal_cache_directory(self)
        if chosen:
            self._notify_cache_dir_changed(chosen)

    def _on_cache_drawer_requested(self) -> None:
        if self._closing:
            return
        self.open_cache_dialog(section_key="")

    def open_cache_dialog(self, section_key: str = "") -> QWidget:
        """Open or reuse the portal-owned local cache center dialog."""
        from .db_cache_drawer import PortalCacheDialog

        dlg = self._cache_dialog
        if not (isinstance(dlg, PortalCacheDialog) and _qt_valid(dlg) and not getattr(dlg, "_shut", False)):
            self._close_cache_dialog()
            dlg = PortalCacheDialog(parent=self)
            dlg.open_item_requested.connect(self._on_cache_open_item_requested)
            dlg.directory_changed.connect(self._notify_cache_dir_changed)
            self._cache_dialog = dlg
        dlg.set_section_filter(str(section_key or ""))
        self.refresh_cache_badge()
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()
        return dlg

    def _on_cache_open_item_requested(
        self,
        section_key: str,
        source_key: str,
        item_id: str,
        output_path: str,
    ) -> None:
        if self._closing:
            return
        sec = str(section_key or "").strip()
        if sec:
            self.switch_section(sec, {})
            page = self._sections.get(sec)
            if page is not None and _qt_valid(page):
                opener = getattr(page, "open_cached_item", None)
                if callable(opener):
                    try:
                        opener(str(source_key or ""), str(item_id or ""), str(output_path or ""))
                        return
                    except Exception:  # noqa: BLE001
                        logger.exception("db_portal: open_cached_item failed for %s", sec)
        from .db_cache_drawer import open_path_in_explorer

        open_path_in_explorer(output_path)

    def _close_cache_dialog(self) -> None:
        dlg = self._cache_dialog
        self._cache_dialog = None
        if dlg is None or not _qt_valid(dlg):
            return
        shut_fn = getattr(dlg, "shutdown", None)
        if callable(shut_fn):
            try:
                shut_fn()
            except RuntimeError:
                pass
        try:
            dlg.hide()
            dlg.close()
            dlg.deleteLater()
        except RuntimeError:
            pass

    def _bind_theme(self) -> None:
        ref = weakref.ref(self)
        bound = [True]

        def _unbind(*_args) -> None:
            if not bound[0]:
                return
            bound[0] = False
            try:
                studio_theme.theme_changed.disconnect(_on_theme)
            except (RuntimeError, TypeError):
                pass

        def _on_theme(_name: str = "") -> None:
            widget = ref()
            if widget is None:
                _unbind()
                return
            try:
                _ = widget.objectName()
                widget._apply_theme()
            except RuntimeError:
                _unbind()

        studio_theme.theme_changed.connect(_on_theme)
        try:
            self.destroyed.connect(_unbind)
        except (AttributeError, RuntimeError, TypeError):
            pass

    # --------------------------------------------------------------- geometry & shell takeover

    def _set_shell_takeover(self, active: bool) -> None:
        """Engage or release host shell takeover so sibling surfaces cannot bleed over the portal."""
        candidates: list[Any] = []
        if _qt_valid(self):
            try:
                win = self.window()
                if win is not None and win is not self and _qt_valid(win):
                    candidates.append(win)
            except RuntimeError:
                pass
        studio = getattr(self, "_studio", None)
        if studio is not None and studio not in candidates and _qt_valid(studio):
            candidates.append(studio)
        for win in candidates:
            handler = getattr(win, "set_portal_shell_takeover", None)
            if callable(handler):
                try:
                    handler(bool(active))
                except RuntimeError:
                    pass
                except Exception:  # noqa: BLE001
                    logger.exception("db_portal: shell takeover(%s) failed", bool(active))
                return

    def _remove_central_event_filter(self) -> None:
        central = getattr(self, "_central", None)
        if _qt_valid(central) and _qt_valid(self):
            try:
                central.removeEventFilter(self)
            except RuntimeError:
                pass

    def sync_geometry(self) -> None:
        """Follow the central surface's geometry (host resize hook, A07 G4)."""
        self._sync_geometry()

    def is_drag_region(self, local_pos: QPoint) -> bool:
        """True when local_pos hits empty draggable header space on the visible portal bar."""
        if not self.portal_bar.isVisible() or not self.portal_bar.geometry().contains(local_pos):
            return False
        if self.notice.isVisible() and self.notice.geometry().contains(local_pos):
            return False
        return self.portal_bar.is_drag_region(self.portal_bar.mapFrom(self, local_pos))

    def _sync_geometry(self) -> None:
        if self._in_sync_geometry or getattr(self, "_closing", False):
            return
        central = getattr(self, "_central", None)
        if not _qt_valid(self) or not _qt_valid(central):
            return
        self._in_sync_geometry = True
        try:
            self.setGeometry(0, 0, central.width(), central.height())
        except RuntimeError:
            pass
        finally:
            self._in_sync_geometry = False

    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        # B1 stand-in for Wave C G4: the portal watches the central widget so
        # resizes re-cover the surface even before window.py learns about it.
        if getattr(self, "_closing", False) or not _qt_valid(self):
            return False
        central = getattr(self, "_central", None)
        if not _qt_valid(central):
            return False
        if (
            watched is central
            and event is not None
            and event.type() == QEvent.Resize
            and not getattr(self, "_parked", False)
            and not self._in_sync_geometry
        ):
            self._sync_geometry()
        try:
            return super().eventFilter(watched, event)
        except RuntimeError:
            return False

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if getattr(self, "_closing", False) or not _qt_valid(self):
            return
        self._sync_theater_layout()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if getattr(self, "_closing", False) or not _qt_valid(self):
            return
        self._sync_geometry()
        self._sync_theater_layout()
        self.setFocus()

    # --------------------------------------------------------------- pointer isolation

    def mousePressEvent(self, event) -> None:  # noqa: N802
        event.accept()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        event.accept()

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        event.accept()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        event.accept()

    def wheelEvent(self, event) -> None:  # noqa: N802
        event.accept()

    def contextMenuEvent(self, event) -> None:  # noqa: N802
        event.accept()

    # --------------------------------------------------------------- keyboard / shortcut guard

    def event(self, e) -> bool:  # noqa: N802
        if e.type() == QEvent.ShortcutOverride and self.isVisible():
            # Shell takeover: while the portal subtree holds focus, window-level
            # shortcuts (F1 quick help, Ctrl+K palette, Esc routing, ...) must
            # not leak past the portal (A07 §7 G3 first-line gate; Wave C adds
            # slot guards for focus held outside the portal subtree). Accepted
            # overrides are delivered to the focus widget as normal key events.
            e.accept()
            return True
        return super().event(e)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() == Qt.Key_Escape:
            if not self._closing and not call_section_escape(self._sections.get(self._active_key)):
                self.request_exit()
            return
        super().keyPressEvent(event)

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802
        # Child widgets are never close()d by the host; if it ever happens,
        # funnel it through the same teardown as the four exit paths.
        self.close_now()
        event.accept()

    # --------------------------------------------------------------- docked theater stage

    @property
    def docked_player(self) -> QWidget | None:
        player = self._docked_player
        if player is None:
            return None
        try:
            _ = player.objectName()
        except RuntimeError:
            self._docked_player = None
            self.theater_stage.hide()
            return None
        return player

    def _on_theater_splitter_moved(self, _pos: int = 0, _index: int = 0) -> None:
        if self._syncing_splitter or self.theater_stage.isHidden() or self._docked_fullscreen:
            return
        sizes = self.body_splitter.sizes()
        total = sum(sizes)
        if len(sizes) < 2 or total <= 0:
            return
        ratio = max(_THEATER_RATIO_MIN, min(_THEATER_RATIO_MAX, sizes[0] / total))
        if self.body_splitter.orientation() == Qt.Vertical:
            self._theater_v_ratio = ratio
        else:
            self._theater_h_ratio = ratio

    def _sync_theater_layout(self) -> None:
        if (
            getattr(self, "_closing", False)
            or not _qt_valid(self)
            or not _qt_valid(self.theater_stage)
            or not _qt_valid(self.body_splitter)
            or self.theater_stage.isHidden()
            or self._docked_fullscreen
        ):
            return
        width = self.width() or self.body_splitter.width()
        if width <= 0:
            return
        self._syncing_splitter = True
        try:
            handle = max(0, self.body_splitter.handleWidth())
            if 0 < width < THEATER_VERTICAL_BREAKPOINT:
                if self.body_splitter.orientation() != Qt.Vertical:
                    self.body_splitter.setOrientation(Qt.Vertical)
                chrome_h = 0
                if not self.portal_bar.isHidden():
                    chrome_h += self.portal_bar.height() or _DB_PORTAL_BAR_H
                if not self.notice.isHidden():
                    chrome_h += self.notice.height() or self.notice.sizeHint().height()
                total_h = (self.height() - chrome_h) if self.height() > chrome_h else self.body_splitter.height()
                if total_h <= 0:
                    return
                avail_h = max(1, total_h - handle)
                ratio = max(_THEATER_RATIO_MIN, min(_THEATER_RATIO_MAX, float(self._theater_v_ratio)))
                first = max(220, int(avail_h * ratio))
                second = max(180, avail_h - first)
                if first + second > avail_h:
                    if avail_h >= 400:
                        first = max(220, avail_h - second)
                    else:
                        first = max(1, int(round(avail_h * ratio)))
                        second = max(1, avail_h - first)
                w0 = max(1, int(round(ratio * 100)))
                self.body_splitter.setStretchFactor(0, w0)
                self.body_splitter.setStretchFactor(1, max(1, 100 - w0))
                self.body_splitter.setSizes([first, second])
            else:
                if self.body_splitter.orientation() != Qt.Horizontal:
                    self.body_splitter.setOrientation(Qt.Horizontal)
                avail_w = max(1, width - handle)
                ratio = max(_THEATER_RATIO_MIN, min(_THEATER_RATIO_MAX, float(self._theater_h_ratio)))
                first = max(360, int(avail_w * ratio))
                second = max(300, avail_w - first)
                if first + second > avail_w:
                    if avail_w >= 660:
                        first = max(360, avail_w - second)
                    else:
                        first = max(1, int(round(avail_w * ratio)))
                        second = max(1, avail_w - first)
                w0 = max(1, int(round(ratio * 100)))
                self.body_splitter.setStretchFactor(0, w0)
                self.body_splitter.setStretchFactor(1, max(1, 100 - w0))
                self.body_splitter.setSizes([first, second])
        finally:
            self._syncing_splitter = False

    def _apply_theater_split_sizes(self) -> None:
        self._sync_theater_layout()

    def _attach_docked_widget(self, win: QWidget) -> None:
        prev = self.docked_player
        if prev is not None and prev is not win:
            self.undock_player_window(prev, restore_window=True)
        self._docked_player = win
        if self._theater_lay.indexOf(win) < 0:
            self._theater_lay.addWidget(win, 1)
        self.theater_stage.show()
        self._sync_theater_layout()
        if not self._closing and not self._parked and _qt_valid(self):
            self.raise_()

    def _detach_docked_widget(self, win: QWidget) -> None:
        if self._docked_fullscreen:
            self._set_docked_fullscreen(False)
        try:
            focus_child = self.focusWidget()
            if focus_child is not None and (focus_child is win or win.isAncestorOf(focus_child)):
                focus_child.clearFocus()
            win.clearFocus()
        except RuntimeError:
            pass
        try:
            self._theater_lay.removeWidget(win)
        except RuntimeError:
            pass
        if self._docked_player is win:
            self._docked_player = None
        if self._docked_player is None:
            self.theater_stage.hide()

    def dock_player_window(self, win: QWidget) -> bool:
        """Dock ``win`` into the collapsible theater pane (adaptive split orientation & ratio)."""
        if self._closing or win is None or getattr(win, "_shut", False):
            return False
        if self.docked_player is win:
            self.theater_stage.show()
            try:
                win.show()
            except RuntimeError:
                self._docked_player = None
                self.theater_stage.hide()
                return False
            self._sync_theater_layout()
            if not self._parked and _qt_valid(self):
                self.raise_()
            return True
        dock_fn = getattr(win, "dock_into_portal", None)
        if callable(dock_fn):
            ok = bool(dock_fn(self))
            if ok and not self._closing and not self._parked and _qt_valid(self):
                self.raise_()
            return ok
        win.setParent(self.theater_stage, Qt.Widget)
        self._attach_docked_widget(win)
        win.show()
        if not self._parked and _qt_valid(self):
            self.raise_()
        return True

    def undock_player_window(self, win: QWidget | None = None, *, restore_window: bool = True) -> bool:
        """Pop the docked player back out into a standalone window (or detach hidden)."""
        target = win if win is not None else self.docked_player
        if target is None or target is not self.docked_player:
            return False
        undock_fn = getattr(target, "undock_to_window", None)
        if callable(undock_fn):
            return bool(undock_fn(restore_window=restore_window))
        self._detach_docked_widget(target)
        try:
            target.setParent(None, Qt.Window)
            if restore_window:
                target.show()
            else:
                target.hide()
        except RuntimeError:
            pass
        return True

    def _set_docked_fullscreen(self, active: bool) -> None:
        want = bool(active)
        if want == self._docked_fullscreen:
            return
        self._docked_fullscreen = want
        self.section_stack.setVisible(not want)
        self._on_section_window_fullscreen(want)
        if not want and self.docked_player is not None:
            self.theater_stage.show()
            self._sync_theater_layout()

    def _teardown_docked_player(self) -> None:
        player = self.docked_player
        if player is None:
            if _qt_valid(self.theater_stage):
                self.theater_stage.hide()
            return
        if self._docked_fullscreen:
            self._set_docked_fullscreen(False)
        stop_fn = getattr(player, "stop_and_close", None)
        if callable(stop_fn):
            try:
                stop_fn()
            except RuntimeError:
                pass
            except Exception:  # noqa: BLE001
                logger.exception("db_portal: stopping docked player failed")
        if self.docked_player is not None:
            try:
                self.undock_player_window(self._docked_player, restore_window=False)
            except RuntimeError:
                self._docked_player = None
                if _qt_valid(self.theater_stage):
                    self.theater_stage.hide()

    # --------------------------------------------------------------- open / close

    def _clear_host_fullscreen_modes(self) -> None:
        """Mirror window.py's clear-on-enter pattern (:811-814) for shell takeover."""
        try:
            if getattr(self._studio, "_live_fullscreen", False):
                handler = getattr(self._studio, "_set_live_fullscreen", None)
                if callable(handler):
                    handler(False)
            if getattr(self._studio, "_cinema_fullscreen", False):
                handler = getattr(self._studio, "_set_cinema_fullscreen", None)
                if callable(handler):
                    handler(False)
        except Exception:  # noqa: BLE001 - host state is best-effort, never fatal
            logger.exception("db_portal: clearing host fullscreen state failed")

    def _reveal_open(self) -> None:
        def _show_portal() -> None:
            self._clear_host_fullscreen_modes()
            self._sync_geometry()
            self.show()
            self._set_shell_takeover(True)
            self.raise_()
            self.setFocus()

        self._veil.capture_and_run(_show_portal, duration=_PORTAL_VEIL_MS)

    def park(self) -> None:
        """Hide overlay and leave active section without destroying mounted sections (0ms reopen)."""
        if self._closing or self._parked:
            return
        self._close_cache_dialog()
        self._teardown_docked_player()
        if not self._chrome_visible or getattr(self._studio, "_db_fullscreen", False):
            self._on_section_window_fullscreen(False)
        active = self._sections.get(self._active_key)
        call_section_leave(active)
        self._parked = True
        try:
            if _qt_valid(self._veil) and self._veil.isVisible():
                self._veil.hide()
        except RuntimeError:
            pass
        self.setObjectName("dbPortalParked")
        self.setAttribute(Qt.WA_WState_ExplicitShowHide, True)
        self.hide()
        self._set_shell_takeover(False)

    def unpark(self) -> None:
        """Instantly re-reveal a parked portal and re-enter its active section."""
        if self._closing:
            return
        was_parked = self._parked
        self._parked = False
        if self.objectName() != "dbPortal":
            self.setObjectName("dbPortal")
        self._apply_theme()
        self._bind_cache_manager()
        self.refresh_cache_badge()
        self._reveal_open()
        if was_parked:
            active = self._sections.get(self._active_key)
            if active is not None:
                call_section_enter(active, {})
        self._set_shell_takeover(True)
        if _qt_valid(self):
            self.raise_()

    def request_exit(self) -> None:
        """User-driven exit (button / Esc / section request): veil-covered."""
        if self._closing:
            return
        self._closing = True
        self._remove_central_event_filter()
        active = self._sections.get(self._active_key)
        if section_has_native_surface(active) or self.docked_player is not None:
            self._exit_switch()
        else:
            self._veil.capture_and_run(self._exit_switch, duration=_PORTAL_VEIL_MS)
        self._finish_close()

    def close_now(self) -> None:
        """Host-driven teardown (tray minimize / shutdown): no veil, immediate."""
        self._remove_central_event_filter()
        if self._closing:
            self._set_shell_takeover(False)
            return
        self._closing = True
        try:
            self._exit_switch()
        finally:
            self._set_shell_takeover(False)
            self._finish_close()

    def shutdown(self) -> None:
        """Idempotently tear down any docked player, sections, and the portal overlay."""
        self._remove_central_event_filter()
        self.close_now()

    def _exit_switch(self) -> None:
        self._unbind_cache_manager()
        self._close_cache_dialog()
        self._teardown_docked_player()
        self._teardown_sections()
        if _qt_valid(self):
            try:
                self.hide()
            except RuntimeError:
                pass
        self._set_shell_takeover(False)

    def _finish_close(self) -> None:
        self._unbind_cache_manager()
        self._close_cache_dialog()
        self._remove_central_event_filter()
        self._set_shell_takeover(False)
        try:
            if _qt_valid(self):
                self.portal_closed.emit()
        finally:
            if _qt_valid(self._veil):
                self._veil.retire_after(_PORTAL_VEIL_MS)
            if _qt_valid(self):
                self.deleteLater()

    def _teardown_sections(self) -> None:
        if not self._parked:
            active = self._sections.get(self._active_key)
            call_section_leave(active)
        self._parked = False
        for key in list(self._sections.keys()):
            page = self._sections.pop(key)
            call_section_shutdown(page)
            try:
                if _qt_valid(self.section_stack):
                    self.section_stack.removeWidget(page)
            except RuntimeError:
                pass
            if _qt_valid(page):
                page.deleteLater()
        self._active_key = ""

    # --------------------------------------------------------------- routing

    def active_section_key(self) -> str:
        return self._active_key

    def switch_section(self, key: str, params: dict | None = None) -> bool:
        """Route to section ``key`` with ``params``; False when refused.

        Refused for unknown/disabled keys, missing factories and factories that
        decline by returning None (A07 §5.3 step 1).
        """
        if self._closing:
            return False
        provider = get_db_section(key)
        if provider is None or not provider.enabled:
            return False
        page = self._sections.get(key)
        if page is None:
            factory = getattr(provider, "factory", None)
            if not callable(factory):
                return False
            try:
                page = factory(self)
            except Exception:  # noqa: BLE001
                logger.exception("db_portal: section factory for %r failed", provider.key)
                return False
            if page is None:
                return False
            self.section_stack.addWidget(page)
            self._sections[key] = page
            self._wire_section_page(page)
        if key == self._active_key:
            if params:
                call_section_enter(page, params)
            if not self._parked and _qt_valid(self):
                self.raise_()
            return True
        if self.docked_player is not None:
            self._teardown_docked_player()
        call_section_leave(self._sections.get(self._active_key))
        self._active_key = key
        self.section_stack.setCurrentWidget(page)
        call_section_enter(page, params)
        self.portal_bar.set_active(key)
        self.notice.hide()
        _remember_section(key)
        if not self._parked and _qt_valid(self):
            self.raise_()
        return True

    def _wire_section_page(self, page: QWidget) -> None:
        def _try(signal_name: str, slot: Any) -> None:
            sig = getattr(page, signal_name, None)
            if sig is None:
                return
            try:
                sig.connect(slot)
            except (RuntimeError, TypeError):
                pass

        _try("exit_requested", self.request_exit)
        _try(
            "switch_requested",
            lambda key, params=None: self.switch_section(str(key), dict(params or {})),
        )
        _try("window_fullscreen_requested", self._on_section_window_fullscreen)
        _try("chrome_visibility_requested", self._set_chrome_visible)
        _try("cross_section_search_requested", self._on_cross_section_search)

    def _on_cross_section_search(self, code: str) -> None:
        clean = str(code or "").strip()
        if not clean:
            return
        if self.switch_section(_VHUB_SECTION_KEY, {"fast_maccms_query": clean}):
            vhub = self._sections.get(_VHUB_SECTION_KEY)
            if vhub is not None and hasattr(vhub, "search_across_fast_maccms"):
                vhub.search_across_fast_maccms(clean)

    def _on_segment_changed(self, key: str) -> None:
        if self.switch_section(str(key), {}) or self._closing:
            return
        # the segment already moved: put it back on the section that is really shown
        if self._active_key:
            self.portal_bar.set_active(self._active_key)
        self.show_failure(str(key))

    def show_failure(self, key: str) -> None:
        provider = get_db_section(key)
        self._failed_key = key
        self.notice_label.setText(f"「{(provider.title if provider else key) or '板块'}」没打开，可重试")
        self.notice.show()

    # --------------------------------------------------------------- fullscreen arbitration

    def _on_section_window_fullscreen(self, active: bool) -> None:
        want = bool(active)
        self._set_chrome_visible(not want)
        handler = getattr(self._studio, "_set_db_window_fullscreen", None)
        if callable(handler):
            try:
                handler(want)
            except Exception:  # noqa: BLE001
                logger.exception("db_portal: host window fullscreen arbitration failed")

    def _set_chrome_visible(self, visible: bool) -> None:
        want = bool(visible)
        if want == self._chrome_visible:
            return
        self._chrome_visible = want
        self.portal_bar.setVisible(want)


# --------------------------------------------------------------------------- default table


def register_default_db_sections() -> None:
    """Idempotent default section table: 漫画 / 聚合视频 / 精选专线 (+ reserved slots)."""
    if not JAVDB_SECTION_SEALED and get_db_section(_JAVDB_SECTION_KEY) is None:
        register_db_section(
            DbSectionProvider(
                key=_JAVDB_SECTION_KEY,
                title="JavDB",
                icon="film",
                order=10,
                enabled=True,
                # Wave C (J1)：JavDB 板块换接真身。惰性 import —— factory 调用时才解析
                # 模块属性，使测试可 monkeypatch javdb_workspace._mount_javdb_section；
                # db_portal 冷启动零 javdb_workspace 依赖（A07 §3 import 纪律不变）。
                factory=lambda portal: __import__(
                    "cozone.gui.studio.javdb_workspace", fromlist=["_mount_javdb_section"]
                )._mount_javdb_section(portal),
            )
        )
    if get_db_section(_COMIC_SECTION_KEY) is None:
        register_db_section(
            DbSectionProvider(
                key=_COMIC_SECTION_KEY,
                title="漫画",
                icon="book",
                order=20,
                factory=lambda portal: __import__(
                    "cozone.gui.studio.comic_section", fromlist=["mount_comic_section"]
                ).mount_comic_section(portal),
            )
        )
    if get_db_section(_VHUB_SECTION_KEY) is None:
        register_db_section(
            DbSectionProvider(
                key=_VHUB_SECTION_KEY,
                title="聚合视频",
                icon="tv",
                order=10,     # v1.1.3: registered first so it is the portal's default section
                # v0.94 W2：聚合视频板块（13 模块 / MissAV 全功能试点）。惰性 import，
                # 冷启动零 vhub 依赖（A07 §3 import 纪律不变）。
                factory=lambda portal: __import__(
                    "cozone.gui.studio.vhub_section", fromlist=["mount_vhub_section"]
                ).mount_vhub_section(portal),
            )
        )
    if get_db_section(_P5VOD_SECTION_KEY) is None:
        register_db_section(
            DbSectionProvider(
                key=_P5VOD_SECTION_KEY,
                title="精选专线",
                icon="play",
                order=40,
                factory=lambda portal: __import__(
                    "cozone.gui.studio.db_p5_section", fromlist=["mount_p5vod_section"]
                ).mount_p5vod_section(portal),
            )
        )
    for key, order in (("reserved_gallery", 90), ("reserved_more", 91)):
        if get_db_section(key) is None:
            register_db_section(
                DbSectionProvider(key=key, title="", icon="", order=order, enabled=False, factory=None)
            )


register_default_db_sections()


# --------------------------------------------------------------------------- module entries


def _portal_is_visible(obj: Any) -> bool:
    if not isinstance(obj, DbPortalOverlay):
        return False
    try:
        return bool(obj.isVisible())
    except RuntimeError:  # C++ object already deleted (pending DeferredDelete)
        return False


def _portal_is_live(obj: Any) -> bool:
    if not isinstance(obj, DbPortalOverlay):
        return False
    try:
        _ = obj.objectName()
        return not bool(getattr(obj, "_closing", False))
    except RuntimeError:  # C++ object already deleted (pending DeferredDelete)
        return False


def _find_live_portal(studio: QWidget) -> DbPortalOverlay | None:
    attr = getattr(studio, "_db_portal", None)
    if _portal_is_live(attr):
        return attr
    for widget in studio.findChildren(DbPortalOverlay):
        if _portal_is_live(widget):
            return widget
    for widget in studio.findChildren(QWidget, "dbPortal"):
        if _portal_is_live(widget):
            return widget
    return None


def _preferred_sections() -> list[DbSectionProvider]:
    """Enabled providers ordered for the first mount.

    The last-used section wins when it is still available; otherwise the
    registered order decides (聚合视频 is registered first since v1.1.3)."""
    enabled = [p for p in iter_db_sections() if p.enabled]
    last = _last_section()
    enabled.sort(key=lambda p: p.key != last)   # stable: last-used first, then registered order
    return enabled


def open_portal(studio: QWidget) -> DbPortalOverlay:
    """Open, unpark, or re-raise the portal inside ``studio`` (dedup, A07 D2)."""
    existing = _find_live_portal(studio)
    if existing is not None:
        if getattr(existing, "_parked", False) or existing.isHidden():
            cur_enabled_keys = [p.key for p in iter_db_sections() if p.enabled]
            bar_keys = list(getattr(existing.portal_bar.segment, "_buttons", {}).keys())
            if bar_keys == cur_enabled_keys:
                try:
                    setattr(studio, "_db_portal", existing)
                except Exception:  # noqa: BLE001 - a host that forbids the attribute still works
                    pass
                existing.unpark()
                if not existing.active_section_key():
                    failed = ""
                    for provider in _preferred_sections():
                        if existing.switch_section(provider.key, {}):
                            break
                        failed = failed or provider.key
                    if failed:
                        existing.show_failure(failed)
                return existing
            existing.close_now()
        else:
            existing._set_shell_takeover(True)
            existing.raise_()
            existing.activateWindow()
            return existing
    portal = DbPortalOverlay(studio)
    try:
        setattr(studio, "_db_portal", portal)
    except Exception:  # noqa: BLE001 - a host that forbids the attribute still works
        pass
    portal._reveal_open()
    failed = ""
    for provider in _preferred_sections():
        if portal.switch_section(provider.key, {}):
            break
        failed = failed or provider.key
    if failed:
        portal.show_failure(failed)
    return portal


def park_portal(studio: QWidget) -> None:
    """Park any active portal overlay (hide + leave active section) without destroying mounted sections."""
    portal = _find_live_portal(studio)
    if portal is not None:
        try:
            portal.park()
        except RuntimeError:
            pass
    if getattr(studio, "_db_fullscreen", False):
        handler = getattr(studio, "_set_db_window_fullscreen", None)
        if callable(handler):
            try:
                handler(False)
            except Exception:  # noqa: BLE001
                logger.exception("db_portal: clearing host fullscreen on park failed")


def close_portal(studio: QWidget) -> None:
    """Host hook (tray minimize / shutdown): hard teardown of any live or parked portal."""
    portals: list[DbPortalOverlay] = [
        w for w in studio.findChildren(DbPortalOverlay) if isinstance(w, DbPortalOverlay)
    ]
    for w in studio.findChildren(QWidget, "dbPortal"):
        if isinstance(w, DbPortalOverlay) and w not in portals:
            portals.append(w)
    attr = getattr(studio, "_db_portal", None)
    if isinstance(attr, DbPortalOverlay) and attr not in portals:
        portals.append(attr)
    for portal in portals:
        try:
            portal.close_now()
        except RuntimeError:
            continue
    try:
        setattr(studio, "_db_portal", None)
    except Exception:  # noqa: BLE001
        pass
    if _qt_valid(studio):
        takeover_fn = getattr(studio, "set_portal_shell_takeover", None)
        if callable(takeover_fn):
            try:
                takeover_fn(False)
            except RuntimeError:
                pass
            except Exception:  # noqa: BLE001
                logger.exception("db_portal: releasing shell takeover on close_portal failed")


# --------------------------------------------------------------------------- QSS


def _relative_luminance(col: QColor | str) -> float:
    fn = getattr(_studio_theme_mod, "relative_luminance", None)
    if callable(fn):
        return float(fn(col))
    c = col if isinstance(col, QColor) else QColor(str(col or ""))
    if not c.isValid():
        return 0.0

    def _lin(ch: float) -> float:
        return ch / 12.92 if ch <= 0.03928 else ((ch + 0.055) / 1.055) ** 2.4

    return 0.2126 * _lin(c.redF()) + 0.7152 * _lin(c.greenF()) + 0.0722 * _lin(c.blueF())


def _contrast_ratio(fg: QColor | str, bg: QColor | str) -> float:
    fn = getattr(_studio_theme_mod, "wcag_contrast_ratio", None)
    if callable(fn):
        return float(fn(fg, bg))
    l1, l2 = _relative_luminance(fg), _relative_luminance(bg)
    hi, lo = (l1, l2) if l1 >= l2 else (l2, l1)
    return (hi + 0.05) / (lo + 0.05)


def _ensure_wcag_contrast(fg: QColor | str, bg: QColor | str, min_ratio: float = 4.5) -> QColor:
    out = QColor(fg) if isinstance(fg, QColor) else QColor(str(fg or ""))
    bg_c = QColor(bg) if isinstance(bg, QColor) else QColor(str(bg or ""))
    if not out.isValid() or not bg_c.isValid():
        return out
    fn = getattr(_studio_theme_mod, "ensure_wcag_contrast", None)
    if callable(fn):
        res = fn(out, bg_c, min_ratio=min_ratio)
        return res if isinstance(res, QColor) else QColor(str(res))
    if _contrast_ratio(out, bg_c) >= min_ratio:
        return out
    target = QColor(0, 0, 0) if _relative_luminance(bg_c) >= 0.179 else QColor(255, 255, 255)
    lo, hi = 0.0, 1.0
    for _ in range(14):
        mid = (lo + hi) * 0.5
        cand = QColor(
            int(round(out.red() + (target.red() - out.red()) * mid)),
            int(round(out.green() + (target.green() - out.green()) * mid)),
            int(round(out.blue() + (target.blue() - out.blue()) * mid)),
            out.alpha(),
        )
        if _contrast_ratio(cand, bg_c) >= min_ratio:
            hi = mid
        else:
            lo = mid
    return QColor(
        int(round(out.red() + (target.red() - out.red()) * hi)),
        int(round(out.green() + (target.green() - out.green()) * hi)),
        int(round(out.blue() + (target.blue() - out.blue()) * hi)),
        out.alpha(),
    )


_portal_rel_lum = _relative_luminance
_portal_contrast = _contrast_ratio


def _portal_ensure_wcag(fg_tok: str, bg_tok: str, min_ratio: float = 4.5) -> str:
    fg = QColor(fg_tok)
    bg = QColor(bg_tok)
    if not fg.isValid() or not bg.isValid():
        return fg.name() if fg.isValid() else fg_tok
    return _ensure_wcag_contrast(fg, bg, min_ratio).name()


def _portal_qss() -> str:
    bg = studio_theme.token("bg")
    inp = studio_theme.token("input")
    border = studio_theme.token("border")
    border_strong = studio_theme.token("border_strong")
    card2 = studio_theme.token("card2")
    muted = _portal_ensure_wcag(studio_theme.token("muted"), bg, 4.5)
    text = _portal_ensure_wcag(studio_theme.token("text"), bg, 4.5)
    text_card2 = _portal_ensure_wcag(studio_theme.token("text"), card2, 4.5)
    accent = studio_theme.token("accent")
    accent_bg = studio_theme.token("accent_bg")
    badge_fg = _portal_ensure_wcag(accent, accent_bg, 4.5)
    return (
        "#dbPortal {"
        f" background: {bg};"
        " border: none;"
        " }\n"
        "#dbPortalBar {"
        f" background: {bg};"
        " border: none;"
        f" border-bottom: 1px solid {border};"
        " }\n"
        "#dbPortalBar QLabel#dbPortalReserved {"
        f" color: {muted};"
        " background: transparent;"
        " border: none;"
        " }\n"
        "#dbPortalSegment {"
        f" background: {inp};"
        f" border: 1px solid {border};"
        " border-radius: 10px;"
        " }\n"
        "#dbPortalSegment QPushButton {"
        " background: transparent;"
        " border: none;"
        " padding: 5px 12px;"
        f" color: {muted};"
        " }\n"
        "#dbPortalSegment QPushButton:hover, #dbPortalSegment QPushButton:checked {"
        " background: transparent;"
        f" color: {text};"
        " }\n"
        "#dbPortalNotice {"
        f" background: {card2};"
        " border: none;"
        f" border-bottom: 1px solid {border};"
        " }\n"
        "#dbPortalTheaterStage {"
        f" background: {bg};"
        " border: none;"
        f" border-right: 1px solid {border};"
        " }\n"
        "#dbPortalBodySplitter::handle {"
        f" background: {border};"
        " }\n"
        "#dbPortalCacheDir, #dbPortalCacheBtn {"
        " background: transparent;"
        f" border: 1px solid {border};"
        " border-radius: 8px;"
        " padding: 3px 10px;"
        f" color: {muted};"
        " font-weight: 500;"
        " }\n"
        "#dbPortalCacheDir:hover, #dbPortalCacheBtn:hover {"
        f" background: {card2};"
        f" border: 1px solid {border_strong};"
        f" color: {text_card2};"
        " }\n"
        "#dbPortalCacheBtn[activeBadge=\"true\"] {"
        f" background: {accent_bg};"
        f" border: 1px solid {badge_fg};"
        f" color: {badge_fg};"
        " font-weight: 600;"
        " }\n"
        "#dbPortalExit {"
        " background: transparent;"
        " border: 1px solid transparent;"
        " border-radius: 8px;"
        f" color: {muted};"
        " }\n"
        "#dbPortalExit:hover {"
        f" background: {card2};"
        f" border: 1px solid {border};"
        " }\n"
        "QLabel#dbJavdbPlaceholder {"
        f" color: {muted};"
        " background: transparent;"
        " border: none;"
        " }\n"
    )
