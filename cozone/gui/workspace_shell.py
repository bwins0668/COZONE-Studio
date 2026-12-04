"""Native workspace frame. No settings, stores, workers or provider imports.

The shell owns navigation and presentation only. Capture and downloads are the existing
widgets; the resource factory is called once, on the first explicit visit. Moving the
selection rail is the only animation: table updates never create animations or effects.
"""
from __future__ import annotations

import logging
import math
import weakref
from collections.abc import Callable
from dataclasses import dataclass

import shiboken6
from PySide6.QtCore import QEvent, QPoint, QSize, Qt, Signal
from PySide6.QtGui import QFont, QKeySequence, QPainter, QPalette, QPen, QShortcut
from PySide6.QtWidgets import (QAbstractButton, QApplication, QButtonGroup, QFrame, QHBoxLayout,
                               QLabel, QLineEdit, QScrollArea, QSizePolicy, QStackedWidget, QStyle,
                               QVBoxLayout, QWidget)

from .motion_policy import _reduce_motion_env

WORKSPACES = ("capture", "resources", "downloads")
TRANSITION_MS = 140
_TITLES = {"capture": "抓取", "resources": "资源搜索", "downloads": "下载", "music": "音乐", "ebooks": "电子书"}
_HINTS = {"capture": "链接、网盘与嗅探", "resources": "搜索磁链，可复制或加入下载", "downloads": "进度与任务记录",
          "music": "搜索、歌单与播放", "ebooks": "搜索并下载"}
_DESCRIPTIONS = {
    "capture": "粘贴作品链接、网盘分享，或打开网页嗅探。确认后再加入下载队列。",
    "resources": "检索磁链，复制或加入下载。",
    "downloads": "查看进度、处理失败任务，或按平台和状态筛选。",
    "music": "搜索歌曲，或粘贴 QQ/网易云歌单、专辑链接；可在线播放或批量下载。",
    "ebooks": "搜索书名或作者，点击结果右侧的“下载”。",
}


@dataclass
class _RailTransition:
    start: QPoint
    target: QPoint
    started: float
    progress: float = 0.0


def _release_subscription(clock_ref, token: int) -> None:
    """Also safe when Qt has already disposed an owned clock during parent teardown."""
    clock = clock_ref()
    if clock is not None:
        try:
            clock.unsubscribe(token)
        except (RuntimeError, ReferenceError):
            pass


class _NavigationButton(QAbstractButton):
    """Two-line, palette-backed navigation with a real keyboard focus outline."""

    def __init__(self, key: str, parent: QWidget, *, shell):
        super().__init__(parent)
        self.key = key
        self._shell_ref = weakref.ref(shell)
        self.setObjectName("workspaceNav_" + key)
        self.setText(_TITLES[key])
        self.setAccessibleName(_TITLES[key])
        self.setAccessibleDescription(_HINTS[key])
        self.setToolTip(f"{_TITLES[key]}：{_HINTS[key]}（Alt+{shell.workspace_keys.index(key) + 1}）")
        self.setCheckable(True)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setCursor(Qt.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

    def sizeHint(self):  # noqa: N802
        fm = self.fontMetrics()
        return QSize(max(132, fm.horizontalAdvance(_HINTS[self.key]) + 34), max(64, fm.lineSpacing() * 2 + 22))

    def minimumSizeHint(self):  # noqa: N802
        return self.sizeHint()

    def keyPressEvent(self, event):  # noqa: N802
        # Tab enters/leaves the rail normally; arrows move and activate within it.
        offsets = {Qt.Key_Up: -1, Qt.Key_Left: -1, Qt.Key_Down: 1, Qt.Key_Right: 1}
        if event.key() in offsets or event.key() in (Qt.Key_Home, Qt.Key_End):
            shell = self._shell_ref()
            if shell is None or not shiboken6.isValid(shell) or shell._closed:
                event.ignore()
                return
            workspaces = shell.workspace_keys
            index = workspaces.index(self.key)
            if event.key() == Qt.Key_Home:
                index = 0
            elif event.key() == Qt.Key_End:
                index = len(workspaces) - 1
            else:
                index = (index + offsets[event.key()]) % len(workspaces)
            shell.nav_buttons[workspaces[index]].setFocus(Qt.ShortcutFocusReason)
            shell._navigate(workspaces[index], focus=False)
            event.accept()
            return
        super().keyPressEvent(event)

    def paintEvent(self, event):  # noqa: N802
        palette = self.palette()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        area = self.rect().adjusted(5, 3, -5, -3)
        if self.isChecked() or self.underMouse() or self.isDown():
            color = palette.color(QPalette.Highlight if self.isChecked() else QPalette.Midlight)
            color.setAlpha(30 if self.isChecked() else 46)
            painter.setPen(Qt.NoPen)
            painter.setBrush(color)
            painter.drawRoundedRect(area, 8, 8)
        if self.hasFocus():
            painter.setBrush(Qt.NoBrush)
            painter.setPen(QPen(palette.color(QPalette.Highlight), 1))
            painter.drawRoundedRect(area.adjusted(1, 1, -1, -1), 7, 7)
        font = QFont(self.font())
        font.setWeight(QFont.DemiBold if self.isChecked() else QFont.Normal)
        painter.setFont(font)
        painter.setPen(palette.color(QPalette.WindowText))
        line = self.fontMetrics().lineSpacing()
        top = (self.height() - line * 2 - 2) // 2
        painter.drawText(18, top, self.width() - 30, line + 2, Qt.AlignLeft | Qt.AlignVCenter, self.text())
        painter.setFont(self.font())
        painter.setPen(palette.color(QPalette.PlaceholderText))
        hint = self.fontMetrics().elidedText(_HINTS[self.key], Qt.ElideRight, self.width() - 30)
        painter.drawText(18, top + line + 2, self.width() - 30, line, Qt.AlignLeft | Qt.AlignVCenter, hint)
        painter.end()


class WorkspacePage(QWidget):
    """A plain heading and a scrollable work area, not a collection of cards."""

    def __init__(self, key: str, content: QWidget, action: QWidget | None = None, parent=None,
                 *, show_header: bool = True):
        super().__init__(parent)
        self.setObjectName("workspacePage_" + key)
        layout = QVBoxLayout(self)
        if show_header:
            layout.setContentsMargins(12, 10, 12, 6)
        else:
            layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8 if show_header else 0)
        self.header = QWidget(self)
        header = QHBoxLayout(self.header)
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(8)
        words = QVBoxLayout()
        words.setSpacing(3)
        self.title = QLabel(_TITLES[key])
        self.title.setObjectName("workspaceTitle_" + key)
        font = QFont(self.title.font())
        font.setPointSizeF(13)
        font.setWeight(QFont.DemiBold)
        self.title.setFont(font)
        self.description = QLabel(_DESCRIPTIONS[key])
        self.description.setWordWrap(True)
        self.description.setForegroundRole(QPalette.PlaceholderText)
        words.addWidget(self.title)
        words.addWidget(self.description)
        header.addLayout(words, 1)
        if action is not None:
            header.addWidget(action, 0, Qt.AlignTop)
        layout.addWidget(self.header)
        self.header.setVisible(show_header)
        self.scroll = QScrollArea()
        self.scroll.setObjectName("workspaceScroll_" + key)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setWidgetResizable(True)
        # A larger system font or a third-party source widget must remain reachable,
        # even if its minimum size is wider than a small window.
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.scroll.setWidget(content)
        layout.addWidget(self.scroll, 1)
        self.content = content


class WorkspaceShell(QWidget):
    workspace_changed = Signal(str)
    workspace_failed = Signal(str)

    def __init__(self, capture: QWidget, downloads: QWidget, *, resource_factory: Callable[[QWidget], QWidget],
                 capture_action: QWidget | None = None, download_action: QWidget | None = None,
                 parent=None, animations_enabled: bool = True, resource_has_heading: bool = False,
                 motion_policy=None, frame_clock=None,
                 music_factory: Callable[[QWidget], QWidget] | None = None,
                 ebook_factory: Callable[[QWidget], QWidget] | None = None,
                 music_has_heading: bool = True, ebook_has_heading: bool = True):
        super().__init__(parent)
        if not callable(resource_factory) or any(factory is not None and not callable(factory)
                                                 for factory in (music_factory, ebook_factory)):
            raise TypeError("Workspace factories must be callable")
        self.setObjectName("workspaceShell")
        self._resource_factory = resource_factory
        self._resource_has_heading = bool(resource_has_heading)
        self._resource_widget: QWidget | None = None
        self._optional_factories = {key: factory for key, factory in
                                    (("music", music_factory), ("ebooks", ebook_factory)) if factory is not None}
        self._optional_has_heading = {"music": bool(music_has_heading), "ebooks": bool(ebook_has_heading)}
        self._optional_widgets: dict[str, QWidget] = {}
        self._workspace_keys = WORKSPACES + tuple(self._optional_factories)
        self._creating_workspace: str | None = None
        self._closed = False
        self._current = "capture"
        self._animations_enabled = bool(animations_enabled)
        self._motion_policy = (motion_policy if motion_policy is not None
                               else getattr(frame_clock, "policy", None))
        self._owns_policy = self._motion_policy is None
        self._frame_clock = frame_clock
        self._owns_clock = frame_clock is None
        self._frame_token: int | None = None
        self._rail_transition: _RailTransition | None = None
        self._motion_host_ref = None
        self._policy_connected = False
        self._focus_targets: dict[str, QWidget] = {}
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.navigation = QWidget(self)
        self.navigation.setObjectName("workspaceNavigation")
        self.navigation.setAccessibleName("工作区导航")
        self.navigation.setAutoFillBackground(True)
        self.navigation.setBackgroundRole(QPalette.AlternateBase)
        nav_layout = QVBoxLayout(self.navigation)
        nav_layout.setContentsMargins(6, 18, 6, 10)
        nav_layout.setSpacing(6)
        brand = QLabel("COZONE")
        brand.setObjectName("workspaceBrand")
        brand.setContentsMargins(12, 0, 0, 14)
        brand_font = QFont(brand.font())
        brand_font.setWeight(QFont.DemiBold)
        if brand_font.pointSizeF() > 0:
            brand_font.setPointSizeF(brand_font.pointSizeF() + 1)
        brand.setFont(brand_font)
        nav_layout.addWidget(brand)
        caption = QLabel("工作区")
        caption.setObjectName("workspaceNavigationCaption")
        caption.setContentsMargins(12, 0, 0, 2)
        caption.setForegroundRole(QPalette.PlaceholderText)
        nav_layout.addWidget(caption)
        self.nav_buttons: dict[str, _NavigationButton] = {}
        self._group = QButtonGroup(self)
        self._group.setExclusive(True)
        for key in self.workspace_keys:
            button = _NavigationButton(key, self.navigation, shell=self)
            self._group.addButton(button)
            self.nav_buttons[key] = button
            button.clicked.connect(lambda _checked=False, key=key: self._navigate(key))
            button.installEventFilter(self)
            nav_layout.addWidget(button)
        nav_layout.addStretch(1)
        self.navigation_scroll: QScrollArea | None = None
        if self._optional_factories:
            self.navigation_scroll = QScrollArea(self)
            self.navigation_scroll.setObjectName("workspaceNavigationScroll")
            self.navigation_scroll.setAccessibleName("工作区导航滚动区域")
            self.navigation_scroll.setFrameShape(QFrame.NoFrame)
            self.navigation_scroll.setWidgetResizable(True)
            self.navigation_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            self.navigation_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
            self.navigation_scroll.setBackgroundRole(QPalette.AlternateBase)
            self.navigation_scroll.setWidget(self.navigation)
            self.navigation_scroll.verticalScrollBar().valueChanged.connect(
                lambda _value: self._move_rail(animate=False))
            layout.addWidget(self.navigation_scroll)
        else:
            layout.addWidget(self.navigation)
        self._update_navigation_width()
        separator = QFrame()
        separator.setFrameShape(QFrame.VLine)
        separator.setFrameShadow(QFrame.Plain)
        separator.setForegroundRole(QPalette.Mid)
        layout.addWidget(separator)
        self.stack = QStackedWidget()
        self.stack.setObjectName("workspaceStack")
        self.stack.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Expanding)
        layout.addWidget(self.stack, 1)
        self.pages = {
            "capture": WorkspacePage("capture", capture, capture_action),
            "downloads": WorkspacePage("downloads", downloads, download_action),
        }
        for key in ("capture", "downloads"):
            self.stack.addWidget(self.pages[key])
        self.nav_buttons["capture"].setChecked(True)
        self._rail = QFrame(self.navigation)
        self._rail.setObjectName("workspaceSelectionRail")
        self._rail.setAutoFillBackground(True)
        self._rail.setBackgroundRole(QPalette.Highlight)
        self._rail.setFixedSize(3, 24)
        self._rail.setAttribute(Qt.WA_TransparentForMouseEvents)
        self._connect_motion_policy()
        self.shortcuts = []
        for number, key in enumerate(self.workspace_keys, 1):
            shortcut = QShortcut(QKeySequence(f"Alt+{number}"), self)
            shortcut.activated.connect(lambda key=key: self._navigate(key))
            self.shortcuts.append(shortcut)

    def _navigate(self, workspace: str, *, focus: bool = True) -> None:
        if self._closed or not shiboken6.isValid(self):
            return
        try:
            self.set_workspace(workspace, focus=focus)
        except Exception:  # an unavailable optional page must not blank the other workspaces
            if self._closed or not shiboken6.isValid(self):
                return
            self.nav_buttons[self._current].setChecked(True)
            self.nav_buttons[self._current].setFocus(Qt.OtherFocusReason)
            self._ensure_navigation_visible(self._current)
            self._move_rail(animate=False)
            logging.getLogger("cozone.gui").exception("打开工作区 %s 失败", workspace)
            self.workspace_failed.emit(f"{_TITLES[workspace]}未能打开，请重试或查看程序日志。")

    @property
    def workspace_keys(self) -> tuple[str, ...]:
        """The instance's routes; the legacy three-route constant stays unchanged."""
        return self._workspace_keys

    @property
    def current_workspace(self) -> str:
        return self._current

    @property
    def resource_widget(self) -> QWidget | None:
        """No construction as a side effect of inspection or shutdown."""
        return self._resource_widget

    @property
    def music_widget(self) -> QWidget | None:
        return self._optional_widgets.get("music")

    @property
    def ebook_widget(self) -> QWidget | None:
        return self._optional_widgets.get("ebooks")

    def _update_navigation_width(self) -> None:
        if not hasattr(self, "nav_buttons") or not self.nav_buttons:
            return
        width = max(button.sizeHint().width() for button in self.nav_buttons.values()) + 12
        self.navigation.setFixedWidth(width)
        if getattr(self, "navigation_scroll", None) is not None:
            # Reserve the scrollbar lane so its appearance never cuts a title.
            extent = self.style().pixelMetric(QStyle.PM_ScrollBarExtent)
            self.navigation_scroll.setFixedWidth(width + extent)

    def _ensure_navigation_visible(self, workspace: str) -> bool:
        if self.navigation_scroll is None:
            return False
        bar = self.navigation_scroll.verticalScrollBar()
        before = bar.value()
        self.navigation_scroll.ensureWidgetVisible(self.nav_buttons[workspace], 0, 8)
        return before != bar.value()

    def set_focus_target(self, workspace: str, widget: QWidget) -> None:
        if workspace not in self.workspace_keys:
            raise ValueError(f"Unknown workspace: {workspace!r}")
        self._focus_targets[workspace] = widget

    def set_animations_enabled(self, enabled: bool) -> None:
        self._animations_enabled = bool(enabled)
        if not enabled:
            self._move_rail(animate=False)

    @property
    def navigation_motion_active(self) -> bool:
        return self._rail_transition is not None

    def _connect_motion_policy(self) -> None:
        if self._motion_policy is not None and not self._policy_connected:
            self._motion_policy.changed.connect(self._motion_policy_changed)
            self._policy_connected = True

    def _motion_policy_changed(self) -> None:
        if not self._closed and not self._can_animate():
            self._move_rail(animate=False)

    def _can_animate(self) -> bool:
        app = QApplication.instance()
        allowed = bool(not self._closed and self._animations_enabled and self.isVisible()
                       and not self.window().isMinimized() and app is not None
                       and app.platformName() not in ("offscreen", "minimal")
                       and not app.property("cozone.reduceMotion")
                       and _reduce_motion_env().lower() not in ("1", "true", "yes"))
        if not allowed:
            return False
        if self._motion_policy is None:
            from .motion_policy import MotionPolicy

            self._motion_policy = MotionPolicy(parent=self)
            self._connect_motion_policy()
        return bool(self._motion_policy.enabled and not self._motion_policy.reduced)

    def _ensure_clock(self) -> None:
        if self._frame_clock is None:
            from .frame_clock import FrameClock

            self._frame_clock = FrameClock(self.window(), policy=self._motion_policy, parent=self)
        if self._frame_token is None:
            owner_ref = weakref.ref(self)

            def advance(now):
                owner = owner_ref()
                if owner is not None and shiboken6.isValid(owner):
                    owner._advance_rail(now)

            self._frame_token = self._frame_clock.subscribe(advance, active=False)
            clock_ref, token = weakref.ref(self._frame_clock), self._frame_token
            # The slot has no reference to self: a borrowed clock never keeps a
            # disposed workspace alive, even without an explicit shutdown call.
            self.destroyed.connect(lambda _object=None: _release_subscription(clock_ref, token))

    def _stop_rail(self) -> None:
        self._rail_transition = None
        if self._frame_clock is not None and self._frame_token is not None:
            try:
                self._frame_clock.update_active(self._frame_token, False)
            except RuntimeError:  # the parent may already have destroyed a shared Qt clock
                self._frame_token = None

    def _advance_rail(self, now: float) -> None:
        transition = self._rail_transition
        if self._closed or transition is None:
            return
        if not self._can_animate() or not math.isfinite(now):
            self._move_rail(animate=False)
            return
        progress = min(1.0, max(transition.progress, (now - transition.started) / (TRANSITION_MS / 1000)))
        transition.progress = progress
        eased = 1 - (1 - progress) ** 3
        self._rail.move(QPoint(round(transition.start.x() + (transition.target.x() - transition.start.x()) * eased),
                               round(transition.start.y() + (transition.target.y() - transition.start.y()) * eased)))
        if progress >= 1:
            self._rail.move(transition.target)
            self._stop_rail()

    def _attach_motion_host(self) -> None:
        previous = self._motion_host_ref() if self._motion_host_ref is not None else None
        host = self.window()
        if previous is host:
            return
        if previous is not None and shiboken6.isValid(previous) and previous is not self:
            previous.removeEventFilter(self)
        self._motion_host_ref = weakref.ref(host)
        if host is not self:
            host.installEventFilter(self)

    def _move_rail(self, *, animate: bool) -> None:
        if not hasattr(self, "_rail"):
            return
        button = self.nav_buttons[self._current]
        target = QPoint(3, button.y() + (button.height() - self._rail.height()) // 2)
        self._stop_rail()
        if animate and self._can_animate() and self._rail.pos() != target:
            self._ensure_clock()
            self._rail_transition = _RailTransition(self._rail.pos(), target, self._frame_clock.now())
            self._frame_clock.update_active(self._frame_token, True)
        else:
            self._rail.move(target)
        self._rail.raise_()

    def eventFilter(self, obj, event):  # noqa: N802
        if event.type() in (QEvent.Move, QEvent.Resize) and obj is self.nav_buttons.get(self._current):
            self._move_rail(animate=False)
        host = self._motion_host_ref() if self._motion_host_ref is not None else None
        if obj is host and (event.type() in (QEvent.Hide, QEvent.Close)
                            or (event.type() == QEvent.WindowStateChange and obj.isMinimized())):
            self._move_rail(animate=False)
        return super().eventFilter(obj, event)

    def showEvent(self, event):  # noqa: N802
        super().showEvent(event)
        self._attach_motion_host()
        self._ensure_navigation_visible(self._current)
        self._move_rail(animate=False)

    def hideEvent(self, event):  # noqa: N802
        self._move_rail(animate=False)
        super().hideEvent(event)

    def changeEvent(self, event):  # noqa: N802
        if event.type() == QEvent.WindowStateChange and self.isMinimized():
            self._move_rail(animate=False)
        elif event.type() in (QEvent.FontChange, QEvent.ApplicationFontChange, QEvent.StyleChange):
            self._update_navigation_width()
        super().changeEvent(event)

    def _build_lazy_page(self, workspace: str) -> None:
        if self._creating_workspace is not None:
            raise RuntimeError("Workspace factory is already running")
        factory = self._resource_factory if workspace == "resources" else self._optional_factories[workspace]
        widget = None
        page = None
        owns_widget = False
        self._creating_workspace = workspace
        try:
            widget = factory(self.stack)
            if not isinstance(widget, QWidget) or not shiboken6.isValid(widget):
                raise TypeError("Workspace factory must return a live QWidget")
            if (widget is self or widget is self.stack or widget is self.navigation
                    or (shiboken6.isValid(self) and widget.isAncestorOf(self))
                    or any(shiboken6.isValid(known) and (known is widget or known.isAncestorOf(widget))
                           for known in self.pages.values())
                    or widget.parentWidget() not in (None, self.stack)):
                raise TypeError("Workspace factory must return a new QWidget")
            owns_widget = True
            if self._closed or not shiboken6.isValid(self):
                raise RuntimeError("Workspace shell is shut down")
            has_heading = (self._resource_has_heading if workspace == "resources"
                           else self._optional_has_heading[workspace])
            page = WorkspacePage(workspace, widget, show_header=not has_heading)
            self.stack.addWidget(page)
            if self._closed or not shiboken6.isValid(self):
                raise RuntimeError("Workspace shell is shut down")
            # Publish all lazy state only after the complete page is attached.
            self.pages[workspace] = page
            if workspace == "resources":
                self._resource_widget = widget
            else:
                self._optional_widgets[workspace] = widget
        except Exception:
            if owns_widget and widget is not None and shiboken6.isValid(widget):
                close = getattr(widget, "shutdown" if workspace == "resources" else "close_workspace", None)
                if callable(close):
                    try:
                        close()
                    except Exception:
                        logging.getLogger("cozone.gui").exception("关闭未启用工作区失败")
                widget.deleteLater()
            if page is not None and shiboken6.isValid(page):
                if shiboken6.isValid(self.stack):
                    self.stack.removeWidget(page)
                page.deleteLater()
            raise
        finally:
            self._creating_workspace = None

    def set_workspace(self, workspace: str, *, focus: bool = False) -> QWidget:
        if workspace not in self.workspace_keys:
            raise ValueError(f"Unknown workspace: {workspace!r}")
        if self._closed:
            raise RuntimeError("Workspace shell is shut down")
        # Build first: a failing factory must not strand navigation on an empty page.
        if self._creating_workspace is not None:
            raise RuntimeError("Workspace factory is already running")
        if workspace not in self.pages:
            self._build_lazy_page(workspace)
        page = self.pages[workspace]
        changed = workspace != self._current
        self._current = workspace
        self.stack.setCurrentWidget(page)
        self.nav_buttons[workspace].setChecked(True)
        scrolled = self._ensure_navigation_visible(workspace)
        self._move_rail(animate=changed and not scrolled)
        if focus:
            target = self._focus_targets.get(workspace)
            if target is None:
                target = page.content.focusProxy()
                if target is None and page.content.focusPolicy() != Qt.NoFocus:
                    target = page.content
                # Embedded workbenches commonly begin with nonfocusable headings.
                # Prefer their first usable editor, not nextInFocusChain's QLabel.
                if target is None:
                    target = next((editor for editor in page.content.findChildren(QLineEdit)
                                   if editor.isEnabled() and editor.isVisibleTo(page)), None)
                if target is None:
                    candidate = page.content.nextInFocusChain()
                    while candidate is not page.content:
                        if (page.content.isAncestorOf(candidate) and candidate.isEnabled()
                                and candidate.isVisibleTo(page) and candidate.focusPolicy() != Qt.NoFocus):
                            target = candidate
                            break
                        candidate = candidate.nextInFocusChain()
            if (target is not None and target.isEnabled() and target.isVisibleTo(page)
                    and (target is page.content or page.content.isAncestorOf(target))):
                target.setFocus(Qt.ShortcutFocusReason)
        if changed:
            self.workspace_changed.emit(workspace)
        return page.content

    def shutdown(self) -> None:
        """Only for final application exit, never an ordinary hide-to-tray."""
        if self._closed:
            return
        self._closed = True
        self._stop_rail()
        if self._frame_clock is not None:
            try:
                if self._frame_token is not None:
                    self._frame_clock.unsubscribe(self._frame_token)
                    self._frame_token = None
                if self._owns_clock:
                    self._frame_clock.close()
            except RuntimeError:  # shared parent-owned Qt objects can be destroyed first
                self._frame_token = None
        if self._motion_policy is not None:
            try:
                if self._policy_connected:
                    self._motion_policy.changed.disconnect(self._motion_policy_changed)
                    self._policy_connected = False
                if self._owns_policy:
                    self._motion_policy.close()
            except RuntimeError:
                self._policy_connected = False
        widgets = ((self._resource_widget, "shutdown"),
                   *((widget, "close_workspace") for widget in self._optional_widgets.values()))
        for widget, method in widgets:
            if widget is not None and shiboken6.isValid(widget):
                shutdown = getattr(widget, method, None)
                if callable(shutdown):
                    try:
                        shutdown()
                    except Exception:
                        logging.getLogger("cozone.gui").exception("关闭工作区失败")
