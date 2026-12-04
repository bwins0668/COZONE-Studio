"""MainWindow part 1: widgets (toolbar, 更多 menu, body, status bar) and window-state persistence.

Split out of ``gui/main_window.py``; :class:`LayoutMixin` is mixed into ``MainWindow`` and only builds / lays
out widgets.  The slots it wires up live in the sibling ``mw_*`` mixins.

The capture workspace accepts webpage downloads. Legacy BT records remain readable in the task table.

v0.17 (contract C8): 开始下载 on Ctrl+Return and on the keypad's Ctrl+Enter; the link box grows to 7 lines and hands
dropped files to ``_dropped_files``; the buttons with a glyph and a label go through ``icons.icon_button`` (the label
keeps its distance from the glyph); the toolbar's overflow button is wide enough to hit (``theme.toolbar_ext_style``).
"""
from __future__ import annotations

from PySide6.QtCore import QDate, QEvent, QObject, QPoint, QPointF, QRectF, QSettings, QSize, QTimer, QUrl, Qt
from PySide6.QtGui import (QAction, QColor, QDesktopServices, QFont, QFontMetrics, QGuiApplication, QIcon, QKeySequence,
                           QPainter, QPalette, QPen, QPixmap, QShortcut)
from PySide6.QtWidgets import (QAbstractButton, QAbstractItemView, QApplication, QCheckBox, QComboBox, QDateEdit,
                               QFrame, QHBoxLayout, QHeaderView, QLabel, QLayout, QLineEdit, QMenu, QPlainTextEdit, QPushButton,
                               QSizePolicy,
                               QSpinBox, QSplitter, QStatusBar, QTableView, QToolBar, QToolButton, QVBoxLayout, QWidget)

from ..core.models import LONG_PLATFORMS
from ..core.settings import PLATFORMS, logs_dir
from . import icons, theme
from .facets import FacetBar, FacetModel
from .mw_dialogs import UPDATE_TIP
from .mw_health import HEALTH_TIP
from .mw_tasks import (CLEAR_TEXT, KEY_BACK, KEY_FRONT, KEY_PAUSE, KEY_REMOVE, PAUSE_PLATFORM_TIP, PAUSE_TEXT,
                       RESUME_PLATFORM_TIP, RETRY_TEXT)
from .notice_bar import NoticeBar
from .status_strip import StatusStrip
from .workspace_shell import WorkspaceShell
from .bulk_input import GO_TEXT, GO_TIP, INPUT_PLACEHOLDER, INPUT_TIP, PASTE_TIP, LinkInput
from .input_details import InputDetailsPanel
from .task_archive import ARCHIVE_FILE
from .task_model import (COL_FILES, COL_INFO, COL_PROGRESS, COL_STATUS, COL_TARGET, SOURCE_FILTERS, SOURCE_TIP,
                         STATUS_FILTERS, FilesDelegate, InfoDelegate, MutedDelegate, PlatformDelegate,
                         ProgressDelegate, StatusDelegate, TargetDelegate, TaskFilterProxy, TaskModel, label_platform)

UI_STATE_FILE = "ui_state.ini"    # window geometry / splitter / log verbosity (QSettings ini in the app dir)
MORE_TIP = "更多：批量操作（重试全部失败 / 清除已完成 / 暂停或继续本平台 / 全选）和任务归档"
# v0.16 (direction A): a one-line link box that grows with its content; the longer help is its tooltip.  v0.17: the
# words of the link box, 粘贴 and 开始下载 live with the box (gui/bulk_input.py: INPUT_PLACEHOLDER, INPUT_TIP,
# PASTE_TIP, GO_TEXT, GO_TIP) and are only put on the widgets here
INPUT_MAX_LINES = 7               # the box grows up to this many lines, then scrolls
INPUT_MIN_H = 34                  # the empty box: one line (px)
BAND_H = 34                       # the buttons next to it
# 开始下载 from the keyboard: the main Enter key and the keypad's (two different keys for Qt)
GO_SHORTCUTS = ("Ctrl+Return", "Ctrl+Enter")
BULK_TEXT = "批量导入…"
BULK_TIP = "批量导入：粘贴或导入 TXT / CSV（最多 100 万行），在批量管理里查看、暂停和重试"
OPTIONS_TEXT = "下载选项"
OPTIONS_TIP = "图片 / 视频 / 音频 / 文档、主页最多下载、只补新内容、日期范围、保存文案：点开修改"
OPTIONS_CAPTION = "对之后「开始下载」加入的链接生效"
INCR_CAPTION = "连续遇到 {n} 个已下载的作品就停止翻页"
OPTIONS_MAX_W = 520
INPUT_MIN_W = 320                 # the link box keeps this much before 下载选项 shrinks
# the toolbar: one Segoe Fluent glyph per action (gui.icons), grouped by purpose.  The icon box is wider than the
# glyph and each glyph is placed for its label (icons.label_lead): the label starts the same distance after every
# glyph, as on the buttons of icons.icon_button (the style's own icons stay 16 x 16)
TOOLBAR_ICON, TOOLBAR_GLYPH_ICON = QSize(16, 16), QSize(icons.BUTTON_ICON_BOX)
PAUSE_TIP = "暂停 / 继续队列（正在下载的任务不会被中断）"
CLEAR_TIP = "从列表中移除已完成和已取消的任务（移入归档）；有筛选时只清除看得见的行"
# the log drawer under the table (collapsed to its header line by default)
LOG_TITLE = "日志"
LOG_NONE = "选中一个任务查看日志"
LOG_OPEN_TIP, LOG_CLOSE_TIP = "展开日志（选中任务的下载记录）", "收起日志"
LOG_FOLDER_TEXT = "打开日志文件夹"
LOG_FOLDER_TIP = "打开日志文件夹（每个任务一个 .log，程序日志 app.log）"
LOG_OPEN_H = 190                  # the drawer's height when it is opened the first time (px)
# the two labelled filter rows (gui.facets)
STATUS_TITLE, PLATFORM_TITLE = "状态", "平台"
SEARCH_PLACEHOLDER = "搜索链接、用户名、状态…"
SEARCH_W = 210
TABLE_WIDTHS = (112, 64, 200, 92, 208, 104)    # 平台 类型 目标 状态 进度 文件 (信息 takes the rest)
FIRST_SHARE = 0.8                 # the window's share of the screen at the first start
TABLE_HEADER_VER = 1              # ui_state.ini table/header is used only when it was saved for these columns
# v0.17: a window saved at the old default size grows to FIRST_SHARE of a larger screen, once (_migrate_window_v017)
WINDOW_OLD_SIZE, WINDOW_OLD_SLACK, WINDOW_MIGRATE_ROOM = (1180, 760), 10, 1.25
WINDOW_MIGRATED_KEY = "window/migrated_v017"
# (a finished task whose login stopped working half-way also counts as 需要登录 / 需要验证: retrying it without a new
# login cannot help, so it is left to its own right-click entry)
RETRY_FAILED_TIP = ("重新排队所有状态为「失败 / 需要登录 / 需要验证」的任务（已完成但中途需要登录 / 验证的任务，"
                    "请右键「登录 … 并重试」或「处理验证」）")
MORE_SHORTCUT = "Alt+M"
SEARCH_DELAY_MS = 200             # task search box debounce (same as library_dialog.SEARCH_DELAY_MS)
# v0.17 keys of the task table (QShortcut on the table; only InputMixin overrides the window's keyPressEvent): Enter
# opens the folder (as a double click), Ctrl+F the search box, Esc clears the filter
TABLE_OPEN_KEYS = ("Return", "Enter")
TABLE_SEARCH_KEY = "Ctrl+F"
TABLE_CLEAR_KEY = "Esc"
SEARCH_TIP = "搜索链接、用户名、状态（在任务列表里按 Ctrl+F 跳到这里）"
FILTER_CLEAR_TIP = "清除搜索和筛选条件（在任务列表里按 Esc）"
# v0.13: the 图片 box also decides a B站 主页's 图文 (engines.bili_opus.enabled), for links and subscriptions alike
IMAGES_TIP = "下载图片；B站 主页（链接或订阅）还会下载 UP主 的图文（只勾「视频」时不下）"


def _more_icon(color: QColor, size: int = 16) -> QIcon:
    """A ⋯ glyph for the toolbar's 更多 button (Qt's » extension icon would read as "does not fit")."""
    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.setBrush(color)
    p.setPen(Qt.NoPen)
    r = max(1, size // 9)
    for k in (0.22, 0.5, 0.78):
        p.drawEllipse(int(size * k) - r, size // 2 - r, 2 * r, 2 * r)
    p.end()
    return QIcon(pm)


class _NoticeStatusBar(QStatusBar):
    """Status bar whose temporary messages go to the :class:`NoticeBar` above it.

    The temporary-message area used to be squeezed to 0 px by the permanent summary label, so
    ``showMessage`` notices were invisible.  ``showMessage`` / ``currentMessage`` / ``clearMessage``
    keep their meaning (the notice bar is the single place notices are displayed), so every existing
    caller works unchanged and the status bar itself only carries the compact summary labels."""

    def __init__(self, notices: NoticeBar, parent=None):
        super().__init__(parent)
        self._notices = notices
        self.setSizeGripEnabled(True)

    def showMessage(self, text: str, timeout: int = 0) -> None:  # noqa: N802
        self._notices.push(text, timeout_ms=int(timeout or 0))

    def currentMessage(self) -> str:  # noqa: N802
        return self._notices.current

    def clearMessage(self) -> None:  # noqa: N802
        self._notices.clear()


# ====================================================================== v0.16 direction A widgets
def _main_qss(th: str) -> str:
    """The main window's own rules (theme.register_qss, every selector scoped by an objectName)."""
    t = theme.TOKENS[th]
    return (f"QFrame#optionsFlyout {{ background: {t['surface']}; border: 1px solid {t['border_strong']}; "
            f"border-radius: {theme.RADIUS['card']}px; }}\n"
            "QFrame#optionsFlyout QLabel { background: transparent; }\n"
            "QLabel#flyoutTitle { font-weight: 600; }\n"
            f"QFrame#flyoutLine {{ background: {t['divider']}; border: none; max-height: 1px; }}\n"
            f"QFrame#logDrawer {{ background: {t['surface']}; border: 1px solid {t['border']}; "
            f"border-radius: {theme.RADIUS['control']}px; }}\n"
            "QFrame#logDrawer QLabel { background: transparent; }\n"
            "QPlainTextEdit#drawerLog { border: none; background: transparent; }\n"
            "QLabel#emptyHint { background: transparent; }\n"
            f"QToolBar#mainToolBar QToolButton {{ padding: 3px 2px; }}\n")


theme.register_qss("main", _main_qss)


class OptionsButton(QAbstractButton):
    """「下载选项」: [glyph] 下载选项 [what is chosen now, muted] [chevron]; a click opens the options card.  It paints
    itself (the summary is elided to the room it gets); the accessible name and the tooltip carry the whole text."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.summary = ""
        self.open = False
        self.hover = False
        self.setObjectName("optionsButton")
        self.setFixedHeight(BAND_H)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        self.setAccessibleName(OPTIONS_TEXT)
        self.setToolTip(OPTIONS_TIP)

    def set_summary(self, text: str) -> None:
        if text == self.summary:
            return
        self.summary = text
        self.setAccessibleName(f"{OPTIONS_TEXT}：{text}" if text else OPTIONS_TEXT)
        self.setToolTip(f"{OPTIONS_TEXT}：{text}\n{OPTIONS_TIP}" if text else OPTIONS_TIP)
        self.updateGeometry()
        self.update()

    def _bold(self) -> QFont:
        f = QFont(self.font())
        f.setWeight(QFont.DemiBold)
        return f

    def _base(self) -> int:
        return 10 + 16 + 8 + QFontMetrics(self._bold()).horizontalAdvance(OPTIONS_TEXT) + 10 + 12 + 10

    def sizeHint(self):  # noqa: N802 - Qt override
        w = self._base()
        if self.summary:
            w += 8 + QFontMetrics(self.font()).horizontalAdvance(self.summary)
        return QSize(w, BAND_H)

    def minimumSizeHint(self):  # noqa: N802 - Qt override
        return QSize(self._base(), BAND_H)

    def enterEvent(self, e):  # noqa: N802 - Qt override
        self.hover = True
        self.update()
        super().enterEvent(e)

    def leaveEvent(self, e):  # noqa: N802 - Qt override
        self.hover = False
        self.update()
        super().leaveEvent(e)

    def paintEvent(self, e):  # noqa: N802 - Qt override
        p = QPainter(self)
        try:
            p.setRenderHint(QPainter.Antialiasing, True)
            r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
            down = self.isDown() or self.open
            bg = theme.token("pressed" if down else ("btn_hover" if self.hover else "btn"))
            edge = theme.token("accent_text" if (self.hasFocus() or self.open) else
                               ("border_hover" if self.hover else "border_strong"))
            p.setPen(QPen(edge, 1))
            p.setBrush(bg)
            p.drawRoundedRect(r, theme.RADIUS["control"], theme.RADIUS["control"])
            text, muted = theme.token("text"), theme.token("muted")
            x = 10.0
            icons.draw(p, QRectF(x, r.center().y() - 8, 16, 16), "sliders", text, 15)
            x += 16 + 8
            bold = self._bold()
            p.setFont(bold)
            p.setPen(text)
            tw = QFontMetrics(bold).horizontalAdvance(OPTIONS_TEXT)
            p.drawText(QRectF(x, 0, tw + 2, self.height()), Qt.AlignVCenter | Qt.AlignLeft, OPTIONS_TEXT)
            x += tw
            fm = QFontMetrics(self.font())
            room = self.width() - x - 8 - 10 - 12 - 10
            if self.summary and room > 24:
                shown = fm.elidedText(self.summary, Qt.ElideRight, int(room))
                p.setFont(self.font())
                p.setPen(muted)
                p.drawText(QRectF(x + 8, 0, room + 2, self.height()), Qt.AlignVCenter | Qt.AlignLeft, shown)
            cx = self.width() - 10 - 6
            if not icons.draw(p, QRectF(cx - 6, r.center().y() - 6, 12, 12), "chev_down", muted, 10):
                pen = QPen(muted, 1.3)
                pen.setCapStyle(Qt.RoundCap)
                p.setPen(pen)
                cy = r.center().y()
                p.drawPolyline([QPointF(cx - 3.5, cy - 1.5), QPointF(cx, cy + 2), QPointF(cx + 3.5, cy - 1.5)])
        finally:
            p.end()


class OptionsFlyout(QFrame):
    """The card 「下载选项」 opens under its button (a child of the window, so it never leaves it): the option widgets
    of the old two rows, moved here unchanged.  A click outside it, Esc or the button again closes it."""

    def __init__(self, host: QWidget, anchor: QWidget):
        super().__init__(host)
        self.setObjectName("optionsFlyout")
        self.anchor = anchor
        self._watching = False
        self.hide()

    def popup(self) -> None:
        self.adjustSize()
        self.resize(max(420, self.sizeHint().width()), self.sizeHint().height())
        self.place()
        self.show()
        self.raise_()
        if not self._watching:
            QApplication.instance().installEventFilter(self)
            self._watching = True

    def dismiss(self) -> None:
        if self._watching:
            app = QApplication.instance()
            if app is not None:
                app.removeEventFilter(self)
            self._watching = False
        if self.isVisible():
            self.hide()

    def place(self) -> None:
        host, a = self.parentWidget(), self.anchor
        if host is None:
            return
        br = a.mapTo(host, QPoint(a.width(), a.height()))
        x = max(0, min(br.x() - self.width(), host.width() - self.width()))
        y = br.y() + 6
        if y + self.height() > host.height():
            y = max(0, host.height() - self.height())
        self.move(x, y)

    def _inside(self, w) -> bool:
        return w is self or self.isAncestorOf(w) or w is self.anchor or self.anchor.isAncestorOf(w)

    def eventFilter(self, obj, ev):  # noqa: N802 - Qt override
        t = ev.type()
        if t == QEvent.MouseButtonPress and self.isVisible() and isinstance(obj, QWidget):
            if QApplication.activePopupWidget() is None and not self._inside(obj):
                self.dismiss()
        elif (t == QEvent.KeyPress and ev.key() == Qt.Key_Escape and self.isVisible()
              and QApplication.activePopupWidget() is None and QApplication.activeWindow() is self.window()):
            self.dismiss()
            return True
        return False

    def hideEvent(self, e):  # noqa: N802 - Qt override
        super().hideEvent(e)
        if self._watching:
            self.dismiss()
        if getattr(self.anchor, "open", False):
            self.anchor.open = False
            self.anchor.update()


class _Follow(QObject):
    """Calls the window's method ``name`` whenever the watched widget is resized or shown (the inline 粘贴 button, the
    empty-list hint, the elided preview line).  (By name, looked up when needed: no Python reference to the window.)"""

    def __init__(self, watched: QWidget, name: str):
        super().__init__(watched)
        self._name = name
        watched.installEventFilter(self)

    def eventFilter(self, obj, ev):  # noqa: N802 - Qt override
        if ev.type() in (QEvent.Resize, QEvent.Show):
            fn = getattr(obj.window(), self._name, None)
            if callable(fn):
                fn()
        return False


class LayoutMixin:
    """Builds the toolbar / body / status bar and remembers geometry, splitter and the log switch."""

    # ================================================================ UI
    def _build_toolbar(self):
        """Compact labels + icons so all actions fit the default 1180 px window; details live in tooltips."""
        tb = QToolBar("main")
        tb.setObjectName("mainToolBar")
        tb.setMovable(False)
        tb.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        tb.setIconSize(TOOLBAR_GLYPH_ICON if icons.family() else TOOLBAR_ICON)
        self.addToolBar(tb)
        self.toolbar = tb
        theme.toolbar_ext_style(tb)             # v0.17: an overflow button wide enough to hit (24 px, not 12)

        def act(text, slot, tip, shortcut=None, icon=None, on_toolbar=True):
            a = QAction(text, self)
            a.triggered.connect(slot)
            if shortcut:
                a.setShortcut(QKeySequence(shortcut))
                tip = f"{tip}（{shortcut}）"
            a.setToolTip(tip)
            if icon is not None:
                # a Segoe Fluent glyph in the text colour, placed for the label after it
                a.setIcon(icons.icon(icon, lead=icons.label_lead(text, tb.font())))
            if on_toolbar:
                tb.addAction(a)
            return a

        act("打开目录", self._open_out_dir, "在资源管理器中打开下载目录", icon="folder_open")
        act("订阅", self._open_subscriptions, "订阅更新：一键补齐已订阅主页的新作品", "Ctrl+U", "sync")
        act("内容", self._open_library, "已下载内容：搜索 / 浏览本地已下载的作品", "Ctrl+L", "library")
        act("登录", self._open_login_manager, "登录管理：各平台的登录状态与 Cookie", icon="contact")
        act("设置", self._open_settings, "设置", "Ctrl+,", "settings")
        tb.addSeparator()
        self.pause_act = act(PAUSE_TEXT, self._toggle_pause, PAUSE_TIP, icon="pause")
        # 重试失败 ▾: a click retries the failed rows shown (all without a filter); the arrow adds 补齐不完整 and
        # 重试全部失败 (filled when it opens)
        self.retry_act = act(RETRY_TEXT, self._retry_failed_scoped, RETRY_FAILED_TIP, icon="retry")
        self.retry_menu = QMenu(self)
        self.retry_menu.setToolTipsVisible(True)
        self.retry_menu.aboutToShow.connect(self._fill_retry_menu)
        self.retry_act.setMenu(self.retry_menu)
        rb = tb.widgetForAction(self.retry_act)
        if isinstance(rb, QToolButton):
            rb.setPopupMode(QToolButton.MenuButtonPopup)
        # 清除完成 is housekeeping. Keep the QAction (tests read clear_act.text()) but
        # show it in 更多, next to 清除已完成. The scoped count is mirrored onto 更多's tip.
        self.clear_act = act(CLEAR_TEXT, self._clear_finished_scoped, CLEAR_TIP, icon="broom", on_toolbar=False)
        # v0.41 A2: diagnostics moved off the toolbar into the 更多 menu (12→9 buttons).
        # Keep the QAction attributes (tests trigger them by name); the update red dot still
        # rides on update_act and _set_ext_glyph mirrors it onto the 更多 button.
        self.log_act = act("日志", lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(logs_dir()))),
                           "打开日志文件夹（每个任务一个 .log，程序日志 app.log）", icon="log", on_toolbar=False)
        self.health_act = act("状态", self._open_health, HEALTH_TIP, icon="health", on_toolbar=False)
        self.update_act = act("内核", self._open_update_dialog, UPDATE_TIP, icon="kernel", on_toolbar=False)
        self._update_badge = False
        # overflow menu: batch operations + the task archive (filled right before it opens, so the
        # 暂停/继续本平台 entries follow the current selection)
        self.more_menu = QMenu(self)
        self.more_menu.setToolTipsVisible(True)         # QMenu hides action tooltips by default
        self.more_menu.aboutToShow.connect(self._fill_more_menu)
        self.more_act = QAction("更多", self)
        self.more_act.setToolTip(f"{MORE_TIP}（{MORE_SHORTCUT}）")
        self.more_act.setIcon(icons.icon("more", lead=icons.CENTERED))     # ⋯, not Qt's » overflow arrow; no label
        self.more_act.setMenu(self.more_menu)
        tb.addSeparator()
        tb.addAction(self.more_act)
        btn = tb.widgetForAction(self.more_act)
        if isinstance(btn, QToolButton):
            btn.setPopupMode(QToolButton.InstantPopup)
            btn.setToolButtonStyle(Qt.ToolButtonIconOnly)       # the ⋯ glyph alone keeps the toolbar inside 1180 px
            btn.setAccessibleName("更多")
            # keyboard access to the batch operations: the shortcut opens the menu (a QAction that carries a
            # menu is not "triggered" by its shortcut on its own)
            self.more_act.setShortcut(QKeySequence(MORE_SHORTCUT))
            self.more_act.triggered.connect(btn.showMenu)
        self.clear_act.changed.connect(self._mirror_clear_cue)
        self._fill_more_menu()
        self._set_ext_glyph()                   # v0.17: ⋯ on the overflow button too (mw_dialogs)

    def _fill_more_menu(self) -> None:
        """Rebuild webpage queue operations and read-only history navigation.

        v0.41 A1: one flat menu in three separator groups — 任务 / 数据 / 维护与诊断.
        Kept flat (no submenus) so every entry stays one click away and the leaf-action
        lookups (next(a for a in more_menu.actions() if a.text()==…)) keep working.
        """
        m = self.more_menu
        m.clear()
        # ── 任务 ──
        m.addAction("重试全部失败", self._retry_failed).setToolTip(RETRY_FAILED_TIP)
        m.addAction(self.clear_act)
        m.addAction("清除已完成", self._clear_finished).setToolTip(
            "从列表移除已完成和已取消的任务（移入归档，日志保留）")
        sel = self._selected() if hasattr(self, "table") else []
        p = sel[0].spec.platform if sel and sel[0].spec.platform != "bt" else ""
        label = label_platform(p) if p in PLATFORMS or p in LONG_PLATFORMS else ""
        a = m.addAction(f"暂停本平台（{label}）" if label else "暂停本平台", lambda: self._pause_platform(p))
        a.setEnabled(bool(p))
        a.setToolTip(PAUSE_PLATFORM_TIP)
        a = m.addAction(f"继续本平台（{label}）" if label else "继续本平台", lambda: self._resume_platform(p))
        a.setEnabled(bool(p))
        a.setToolTip(RESUME_PLATFORM_TIP)
        m.addAction("全选", self._select_all).setToolTip("选中列表中的全部任务（表格里 Ctrl+A 也可以）")
        m.addSeparator()
        # ── 数据 ──
        m.addAction("查看归档…", self._open_archive).setToolTip(
            f"已归档的历史任务（{ARCHIVE_FILE}：完成 / 取消 / 失败超过 N 天或超出数量上限的任务）")
        m.addAction(BULK_TEXT, self._open_bulk).setToolTip(BULK_TIP)
        m.addAction("Cookie 状态…", self._open_cookie_status).setToolTip(
            "各平台登录 Cookie 的来源、有效期和最近检查结果")
        m.addSeparator()
        # ── 维护与诊断 (v0.41 A2: 日志/状态/内核 sank here from the toolbar) ──
        # These QActions are parented to the window, so m.clear() above removes but does
        # not delete them — re-adding on every aboutToShow is safe.
        m.addAction(self.log_act)
        m.addAction(self.health_act)
        m.addAction(self.update_act)
        m.addAction("维护…", self._open_maintenance).setToolTip("维护：诊断包、清理临时文件 / 旧日志、磁盘占用统计")
        m.addAction("使用提示", self._show_input_help).setToolTip("重看粘贴、保存位置与开始下载的使用提示")

    def _mirror_clear_cue(self) -> None:
        """The scoped clear count used to sit on the toolbar. Keep it visible on 更多 while the menu is closed."""
        base = f"{MORE_TIP}（{MORE_SHORTCUT}）"
        text = self.clear_act.text()
        self.more_act.setToolTip(base if text == CLEAR_TEXT else f"{base}；{text}")

    def _build_statusbar(self):
        """Compact permanent summary (运行 / 排队 / 速度) + an elided state label; every notice goes to the
        notice bar above the status bar (see _NoticeStatusBar / notify)."""
        self.setStatusBar(_NoticeStatusBar(self.notices, self))
        self.status_label = QLabel()
        self.status_label.setContentsMargins(4, 0, 0, 0)
        self.status_text = ""                 # full summary (also the tooltip of both labels)
        self.state_label = QLabel()
        self.state_label.setForegroundRole(QPalette.PlaceholderText)
        self.state_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self._state_full = ""
        self.statusBar().addWidget(self.status_label)
        self.statusBar().addPermanentWidget(self.state_label, 1)
        # v0.17 (gui/status_strip.py): why nothing downloads, 「需要处理 N ›」 and 「通知 N」 (the history on disk)
        self.notices.attach_store()
        strip = self.status_strip = StatusStrip(self, self.statusBar(), self.notices)
        self.reason_label, self.attention_btn = strip.reason_label, strip.attention_btn
        self.notice_btn = strip.notice_btn
        self.attention_btn.clicked.connect(lambda *_: self._show_attention())
        self._ui_timer = QTimer(self, interval=800, singleShot=True, timeout=self._save_ui_state)
        self.cb_verbose.toggled.connect(self._ui_dirty)

    # ------------------------------------------------------------ window state (geometry / splitter)
    def _ui_settings(self) -> QSettings:
        from ..core.settings import app_dir

        return QSettings(str(app_dir() / UI_STATE_FILE), QSettings.IniFormat)

    def _restore_ui_state(self) -> None:
        """Window geometry, splitter sizes and the 显示详细日志 switch from the last session; the first start
        (or a vanished monitor) falls back to a size that fits the available screen area."""
        st = self._ui_settings()
        geo = st.value("window/geometry")
        restored = False
        if geo is not None:
            try:
                restored = bool(self.restoreGeometry(geo))
            except Exception:  # noqa: BLE001
                restored = False
        screen = self.screen() or QGuiApplication.primaryScreen()
        avail = screen.availableGeometry() if screen is not None else None
        if not restored and avail is not None:
            # v0.16: the first start takes 80 % of the screen's work area (at least the old 1180 × 760 where it fits)
            w = max(min(1180, avail.width() - 40), int(avail.width() * FIRST_SHARE))
            h = max(min(760, avail.height() - 80), int(avail.height() * FIRST_SHARE))
            self.resize(max(700, min(w, avail.width())), max(480, min(h, avail.height())))
        elif avail is not None and not avail.intersects(self.frameGeometry()):
            self.move(avail.topLeft())        # saved position is on a monitor that is gone
        if restored and avail is not None:
            self._migrate_window_v017(st, avail)
        split = st.value("window/splitter")
        if split is not None:
            try:
                self.split.restoreState(split)
            except Exception:  # noqa: BLE001
                pass
        try:
            h = int(st.value("log/height", 0) or 0)
        except (TypeError, ValueError):
            h = 0
        if h >= LOG_OPEN_H // 2:
            self._log_h = h                          # (v0.16: the height the log drawer had open)
        verbose = st.value("window/verbose_log", False)
        self.cb_verbose.setChecked(str(verbose).lower() in ("true", "1"))
        # v0.16: the log drawer (open / closed) and the filter chips / 来源 of the last session
        self._set_log_open(str(st.value("log/open", False)).lower() in ("true", "1"), save=False)
        for key, bar in (("filter/status", self.status_chips), ("filter/platforms", self.platform_chips)):
            saved = st.value(key)
            if saved:
                bar.restore_state(str(saved))
        src = st.value("filter/source")
        i = self.filter_source.findData(str(src)) if src else -1
        if i > 0:
            self.filter_source.setCurrentIndex(i)
        head = st.value("table/header")
        if head is not None and str(st.value("table/header_ver", "")) == str(TABLE_HEADER_VER):
            try:
                self.table.horizontalHeader().restoreState(head)
            except Exception:  # noqa: BLE001 - the column widths of the last session are a convenience
                pass

    def _migrate_window_v017(self, st: QSettings, avail) -> bool:
        """v0.17, once: a window still at the old default size (WINDOW_OLD_SIZE ± WINDOW_OLD_SLACK, saved before v0.16
        - no table/header_ver) on a screen at least WINDOW_MIGRATE_ROOM larger takes FIRST_SHARE of it; then
        window/migrated_v017 is written and it is never touched again.  True when it was resized."""
        try:
            if st.value(WINDOW_MIGRATED_KEY) is not None:
                return False
            if self.isMaximized() or self.isFullScreen():
                return False
            w, h = self.width(), self.height()
            ow, oh = WINDOW_OLD_SIZE
            if abs(w - ow) > WINDOW_OLD_SLACK or abs(h - oh) > WINDOW_OLD_SLACK:
                return False
            if avail.width() < ow * WINDOW_MIGRATE_ROOM or avail.height() < oh * WINDOW_MIGRATE_ROOM:
                return False
            nw, nh = int(avail.width() * FIRST_SHARE), int(avail.height() * FIRST_SHARE)
            self.resize(nw, nh)
            self.move(avail.x() + (avail.width() - nw) // 2, avail.y() + (avail.height() - nh) // 2)
            st.setValue(WINDOW_MIGRATED_KEY, True)
            st.sync()
            return True
        except Exception:  # noqa: BLE001 - the window size is a convenience
            return False

    def _save_ui_state(self) -> None:
        try:
            st = self._ui_settings()
            st.setValue("window/geometry", self.saveGeometry())
            if getattr(self, "_log_open", True):     # (closed: the drawer's open height stays as it was)
                st.setValue("window/splitter", self.split.saveState())
                sizes = self.split.sizes()
                if len(sizes) == 2 and sizes[1] >= LOG_OPEN_H // 2:
                    st.setValue("log/height", int(sizes[1]))
            st.setValue("window/verbose_log", bool(self.cb_verbose.isChecked()))
            st.setValue("log/open", bool(getattr(self, "_log_open", False)))
            st.setValue("filter/status", self.status_chips.save_state())
            st.setValue("filter/platforms", self.platform_chips.save_state())
            st.setValue("filter/source", str(self.filter_source.currentData() or ""))
            st.setValue("table/header", self.table.horizontalHeader().saveState())
            st.setValue("table/header_ver", TABLE_HEADER_VER)
            st.sync()
        except Exception:  # noqa: BLE001 - remembering the layout must never break the UI
            pass

    def _ui_dirty(self, *a) -> None:
        t = getattr(self, "_ui_timer", None)
        if t is not None:
            t.start()

    def _relayout_state_label(self) -> None:
        lab = getattr(self, "state_label", None)
        if lab is None:
            return
        full = self._state_full
        width = max(80, lab.width() - 6)
        lab.setText(lab.fontMetrics().elidedText(full, Qt.ElideRight, width) if full else "")

    def _relayout_preview(self) -> None:
        """Elide the 识别到 preview (SizePolicy.Ignored: it may be narrower than its text) to the label's
        *content* rect - eliding to width() let the text run a few px into the frame at 1000 px."""
        lab = getattr(self, "preview", None)
        if lab is None:
            return
        full = getattr(self, "_preview_full", "")
        if not full:
            lab.setText("")
            return
        width = max(40, lab.contentsRect().width())
        lab.setText(lab.fontMetrics().elidedText(full, Qt.ElideRight, width))

    def _apply_search(self) -> None:
        """Debounce timer slot: hand the search text to the filter proxy (tests call it to skip the wait)."""
        self._search_timer.stop()
        self.proxy.set_text(self.search.text())
        self._update_filter_count()

    def _source_filter_cleared(self) -> None:
        """The proxy's filters were reset (清除): the 来源 combo shows 全部 again without re-filtering."""
        combo = getattr(self, "filter_source", None)
        if combo is not None and combo.currentIndex() != 0:
            combo.blockSignals(True)
            combo.setCurrentIndex(0)
            combo.blockSignals(False)

    def resizeEvent(self, e):  # noqa: N802
        super().resizeEvent(e)
        self._ui_dirty()
        self._relayout_state_label()
        self._relayout_preview()
        flyout = getattr(self, "options_flyout", None)
        if flyout is not None and flyout.isVisible():
            flyout.place()

    def moveEvent(self, e):  # noqa: N802
        super().moveEvent(e)
        self._ui_dirty()

    def hideEvent(self, e):  # noqa: N802
        super().hideEvent(e)
        if getattr(self, "_ui_timer", None) is not None:
            self._ui_timer.stop()
            self._save_ui_state()
        stop = getattr(self, "_stop_task_animation", None)
        if callable(stop):
            stop()

    def showEvent(self, e):  # noqa: N802
        super().showEvent(e)
        if hasattr(self, "frame_clock"):
            self._anim_check()

    # ------------------------------------------------------------ v0.16 the input band and the 下载选项 card
    def _fit_input(self, *_a) -> None:
        """The link box: one line while empty, growing with its lines up to INPUT_MAX_LINES (then it scrolls)."""
        inp = getattr(self, "input", None)
        if inp is None:
            return
        lines = max(1, min(INPUT_MAX_LINES, int(inp.document().size().height() + 0.5)))
        h = INPUT_MIN_H + (lines - 1) * inp.fontMetrics().lineSpacing()
        if inp.height() != h or inp.minimumHeight() != h:
            inp.setFixedHeight(h)
        self._place_paste()
        has_text = bool(inp.document().characterCount() > 1)
        prev = getattr(self, "preview", None)
        if prev is not None and prev.isVisibleTo(self) != has_text and self.centralWidget() is not None:
            prev.setVisible(has_text)

    def _place_paste(self) -> None:
        """The inline 粘贴 button at the right end of the link box's first line."""
        btn = getattr(self, "paste_btn", None)
        inp = getattr(self, "input", None)
        if btn is None or inp is None:
            return
        btn.adjustSize()
        x = inp.width() - btn.width() - inp.frameWidth() - 4
        y = max(0, (INPUT_MIN_H - btn.height()) // 2)
        btn.move(max(0, x), y)

    def _options_summary(self) -> str:
        """A summary of the content types and options used by the next explicit start."""
        chosen = [name for name, widget in (("图片", self.cb_img), ("视频", self.cb_vid),
                  ("音频", self.cb_audio), ("文档", self.cb_documents)) if widget.isChecked()]
        parts = [" + ".join(chosen) if len(chosen) > 1 else "仅" + chosen[0] if chosen else "未选择下载内容"]
        n = self.max_items.value()
        if n:
            parts.append(f"主页最多 {n} 条")
        if self.cb_incr.isChecked():
            parts.append("只补新内容")
        if self.cb_date.isChecked():
            a, b = self.date_from.date(), self.date_to.date()
            parts.append(f"{a.toString('MM-dd')}–{b.toString('MM-dd')}")
        else:
            parts.append("不限日期")
        if self.cb_captions.isChecked():
            parts.append("存文案")
        choice = getattr(self, "_youtube_subtitle_choice", None)
        if choice and choice.get("tracks"):
            parts.append(f"字幕 {len(choice['tracks'])} 项（本视频）")
        return " · ".join(parts)

    def _update_options_summary(self, *_a) -> None:
        btn = getattr(self, "options_btn", None)
        if btn is not None:
            btn.set_summary(self._options_summary())

    def _incr_caption_text(self) -> str:
        """The 只补新内容 caption with the number 设置 has now."""
        try:
            n = int(getattr(self.s, "stop_on_existing", 10) or 10)
        except (TypeError, ValueError):
            n = 10
        return INCR_CAPTION.format(n=n)

    def _toggle_options(self) -> None:
        fly = self.options_flyout
        if fly.isVisible():
            fly.dismiss()
        else:
            cap = getattr(self, "incr_caption", None)
            if cap is not None:
                cap.setText(self._incr_caption_text())      # (设置 may have changed the number since the start)
            fly.popup()
        self.options_btn.open = fly.isVisible()
        self.options_btn.update()

    def _build_options(self, host: QWidget) -> OptionsFlyout:
        """The 下载选项 card with the widgets of the old option rows (object names and attributes unchanged)."""
        fly = OptionsFlyout(host, self.options_btn)
        v = QVBoxLayout(fly)
        v.setContentsMargins(16, 12, 16, 14)
        v.setSpacing(8)
        title = QLabel(OPTIONS_TEXT)
        title.setObjectName("flyoutTitle")
        cap = QLabel(OPTIONS_CAPTION)
        cap.setObjectName("caption")
        v.addWidget(title)
        v.addWidget(cap)

        def row(name: str, *widgets, caption: str = "") -> QLabel | None:
            line = QFrame()
            line.setObjectName("flyoutLine")
            line.setFixedHeight(1)
            v.addWidget(line)
            r = QHBoxLayout()
            r.setSpacing(8)
            tv = QVBoxLayout()
            tv.setSpacing(0)
            tv.addWidget(QLabel(name))
            c = None
            if caption:
                c = QLabel(caption)
                c.setObjectName("caption")
                tv.addWidget(c)
            r.addLayout(tv, 1)
            for w in widgets:
                r.addWidget(w)
            v.addLayout(r)
            return c

        row("内容", self.cb_img, self.cb_vid, self.cb_audio, self.cb_documents)
        row("主页最多下载", self.max_items, caption="0 = 全部")
        self.incr_caption = row("只补新内容", self.cb_incr, caption=self._incr_caption_text())
        dash = QLabel("–")
        row("日期范围", self.cb_date, self.date_from, dash, self.date_to)
        row("文案", self.cb_captions, caption="标题、正文、发布时间、原链接")
        self.youtube_subtitles_button = QPushButton("选择 YouTube 字幕…")
        self.youtube_subtitles_button.setToolTip("仅针对输入框中的一个 YouTube 单视频；默认不下载，显式读取实际语言后可多选。")
        self.youtube_subtitles_button.clicked.connect(self._choose_youtube_subtitles)
        row("YouTube 字幕", self.youtube_subtitles_button, caption="独立于文案；多选 VTT 原字幕或不下载")
        return fly

    def _filter_band(self) -> QWidget:
        """Status/platform chips and search/source controls wrapped in two compact rows for narrow 720px shells."""
        band = QWidget()
        col = QVBoxLayout(band)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(6)
        chips_row = QHBoxLayout()
        chips_row.setContentsMargins(0, 0, 0, 0)
        chips_row.setSpacing(8)
        chips_row.addWidget(self.status_chips, 3)
        chips_row.addWidget(self.platform_chips, 2)
        col.addLayout(chips_row)
        tools_row = QHBoxLayout()
        tools_row.setContentsMargins(0, 0, 0, 0)
        tools_row.setSpacing(8)
        tools_row.addWidget(self._filter_trail, 1)
        make_controls = getattr(self, "_make_queue_control_strip", None)
        if callable(make_controls):
            self.queue_control_btn = QToolButton()
            self.queue_control_btn.setText("任务操作…")
            self.queue_control_btn.setAccessibleName("打开任务范围操作与结果")
            self.queue_control_btn.setToolTip("打开固定范围的任务操作与结果，不改变全局队列开关")
            self.queue_control_btn.clicked.connect(self._open_queue_controls)
            tools_row.addWidget(self.queue_control_btn, 0, Qt.AlignVCenter)
        col.addLayout(tools_row)
        return band

    def _build_body(self):
        # Capture owns only the original input and options. Downloads owns only the
        # original table/filter/log splitter; switching workspaces never copies state.
        central = QWidget()
        central.setObjectName("captureContent")
        root = QVBoxLayout(central)
        root.setSizeConstraint(QLayout.SetMinAndMaxSize)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(8)

        # ---- the input band (v0.26): full-width editor, then a compact actions row
        self.input = LinkInput()
        self.input.setObjectName("linkInput")
        self.input.rejected.connect(lambda text: self.notify(text, level="warn", timeout_ms=12000))
        self.input.setPlaceholderText(INPUT_PLACEHOLDER)
        self.input.setToolTip(INPUT_TIP)
        self.input.setTabChangesFocus(True)                   # Tab moves on, it never types a tab into the links
        self.input.setFixedHeight(INPUT_MIN_H)
        self.input.setMinimumWidth(INPUT_MIN_W)
        self.input.textChanged.connect(getattr(self, "_schedule_preview", self._preview_links))
        self.input.textChanged.connect(self._fit_input)
        self.input.files_dropped.connect(self._dropped_files)      # v0.17: local files dropped on the box (mw_input)
        self.paste_btn = QToolButton(self.input)
        self.paste_btn.setObjectName("inlinePaste")
        self.paste_btn.setAutoRaise(True)
        self.paste_btn.setText("粘贴")
        icons.icon_button(self.paste_btn, "paste")
        self.paste_btn.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self.paste_btn.setToolTip(PASTE_TIP)
        self.paste_btn.setCursor(Qt.PointingHandCursor)
        self.paste_btn.clicked.connect(self._paste)
        self.paste_btn.adjustSize()
        self.input.setViewportMargins(0, 0, self.paste_btn.sizeHint().width() + 6, 0)   # text never runs under it
        _Follow(self.input, "_fit_input")

        self.options_btn = OptionsButton()
        self.options_btn.setMaximumWidth(OPTIONS_MAX_W)      # (wider gives the link box less room; the summary elides)
        self.options_btn.clicked.connect(self._toggle_options)
        bulk = QPushButton(BULK_TEXT)
        bulk.setObjectName("bulkImport")
        icons.icon_button(bulk, "import")
        bulk.setToolTip(BULK_TIP)
        bulk.clicked.connect(self._open_bulk)
        go = QPushButton(GO_TEXT)
        go.setObjectName("primary")
        theme.set_tier(go, "primary")
        icons.icon_button(go, "download", role="on_accent")
        go.setToolTip(GO_TIP)
        go.setDefault(True)
        go.clicked.connect(self._add_tasks)
        self.go_btn, self.bulk_btn = go, bulk
        for b in (bulk, go):
            b.setFixedHeight(BAND_H)
        self.input_shortcut = QAction(self, triggered=self._add_tasks)
        self.input_shortcut.setShortcuts([QKeySequence(k) for k in GO_SHORTCUTS])
        # Keep the window action for existing callers; workspace changes disable it
        # outside capture, so a resource search cannot submit a hidden link editor.
        self.addAction(self.input_shortcut)
        root.addWidget(self.input)
        band = QHBoxLayout()
        band.setSpacing(8)
        band.addWidget(self.options_btn, 1, Qt.AlignTop)
        band.addWidget(bulk, 0, Qt.AlignTop)
        band.addWidget(go, 0, Qt.AlignTop)
        root.addLayout(band)
        # 识别到：… under the band while the box has text
        self.preview = QLabel("")
        self.preview.setObjectName("muted")
        self.preview.setForegroundRole(QPalette.PlaceholderText)
        # may shrink below its text (full text in the tooltip): otherwise it pins the window's minimum width > 1000
        self.preview.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.preview.hide()
        _Follow(self.preview, "_relayout_preview")
        root.addWidget(self.preview)
        self.input_experience = InputDetailsPanel()
        root.addWidget(self.input_experience)
        from .capture_guide import CaptureGuide
        self.capture_guide = CaptureGuide(central)
        self.capture_guide.pwd.textEdited.connect(self._sync_netdisk_code)
        self.capture_guide.login_requested.connect(self._open_login_manager)
        self._netdisk_code_sync = False
        root.addWidget(self.capture_guide)
        root.addWidget(self._build_media_workbench(central))
        root.addStretch(1)

        # the option widgets of the old two rows, moved into the 下载选项 card unchanged
        self.max_items = QSpinBox()
        self.max_items.setRange(0, 100000)
        self.max_items.setSpecialValueText("全部")
        self.max_items.setValue(self.s.default_max_items)
        self.max_items.setSuffix(" 条")
        self.max_items.setFixedWidth(112)
        self.cb_img = QCheckBox("图片")
        self.cb_img.setChecked(self.s.images)
        self.cb_img.setToolTip(IMAGES_TIP)
        self.cb_vid = QCheckBox("视频")
        self.cb_vid.setChecked(self.s.videos)
        self.cb_audio = QCheckBox("音频")
        self.cb_audio.setChecked(bool(getattr(self.s, "audios", True)))
        self.cb_audio.setToolTip("保存平台提供的独立音频；只有音频格式时不会伪造视频。")
        self.cb_documents = QCheckBox("文档")
        self.cb_documents.setChecked(bool(getattr(self.s, "documents", True)))
        self.cb_documents.setToolTip("保存明确识别的文档与显式选中的字幕；YouTube 字幕仍单独选择。")
        self.cb_incr = QCheckBox("开启")
        self.cb_incr.setChecked(self.s.incremental)
        self.cb_incr.setToolTip(
            "增量更新：再次下载同一个主页时，连续遇到 N 个已经下载过的作品就停止翻页，\n"
            "不再把整个主页重新扫描一遍（N 在设置里调整，默认 10）。\n"
            "取消勾选 = 完整扫描主页，逐个文件检查是否已存在。")
        self.cb_date = QCheckBox("限定")
        self.cb_date.setToolTip("只下载这段日期内发布的作品（含首尾两天）；不勾选 = 不限日期。")
        today = QDate.currentDate()
        self.date_from = QDateEdit(today.addDays(-30))
        self.date_to = QDateEdit(today)
        for de in (self.date_from, self.date_to):
            de.setCalendarPopup(True)
            de.setDisplayFormat("yyyy-MM-dd")
            de.setEnabled(False)
            de.setFixedWidth(118)
            de.dateChanged.connect(self._preview_links)
            de.dateChanged.connect(self._update_options_summary)
        self.cb_date.toggled.connect(self._date_toggled)
        self.cb_captions = QCheckBox("保存 .txt")
        self.cb_captions.setChecked(bool(self.s.captions))
        self.cb_captions.setToolTip("在每个作品的图片/视频旁保存一个同名 .txt：标题、正文文案、发布时间、原链接。")
        for cb in (self.cb_img, self.cb_vid, self.cb_audio, self.cb_documents,
                   self.cb_incr, self.cb_date, self.cb_captions):
            cb.toggled.connect(self._update_options_summary)
        self.max_items.valueChanged.connect(self._update_options_summary)
        self.options_flyout = self._build_options(self)
        self._update_options_summary()

        # ---- the two labelled filter rows (v0.16, gui.facets) above the task table
        self.model = TaskModel(self)
        self.proxy = TaskFilterProxy(self)
        self.proxy.setSourceModel(self.model)
        table_box = QWidget()
        self.search = QLineEdit()
        self.search.setPlaceholderText(SEARCH_PLACEHOLDER)
        self.search.setClearButtonEnabled(True)
        self.search.addAction(icons.icon("search", role="muted"), QLineEdit.LeadingPosition)
        self.search.setMinimumWidth(120)
        self.search.setMaximumWidth(SEARCH_W)
        self.search.setToolTip(SEARCH_TIP)
        # debounced: the filter runs over every task per change, so wait until the typing pauses
        self._search_timer = QTimer(self, interval=SEARCH_DELAY_MS, singleShot=True, timeout=self._apply_search)
        self.search.textChanged.connect(self._search_timer.start)
        # the v0.15 status / platform combos stay (hidden, both ways in step with the chips): older callers and
        # tests pick filters through them
        self.filter_status = QComboBox(table_box)
        for label, statuses in STATUS_FILTERS:
            self.filter_status.addItem(label, statuses)
        self.filter_status.setToolTip("按状态筛选")
        self.filter_status.currentIndexChanged.connect(self._status_combo_changed)
        self.filter_status.hide()
        self.filter_platform = QComboBox(table_box)
        self.filter_platform.addItem("全部", "")
        for p in [p for p in [*PLATFORMS, *LONG_PLATFORMS] if p != "bt"]:
            self.filter_platform.addItem(label_platform(p), p)
        self.filter_platform.setToolTip("按平台筛选")
        self.filter_platform.currentIndexChanged.connect(self._platform_combo_changed)
        self.filter_platform.hide()
        # v0.11: 来源 (手动 / 订阅自动更新 / v0.16 批量导入); follows the proxy when 清除 resets it
        self.filter_source = QComboBox()
        self.filter_source.setMinimumContentsLength(6)
        self.filter_source.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        for label, src in SOURCE_FILTERS:
            self.filter_source.addItem(label, src)
        self.filter_source.setToolTip(SOURCE_TIP)
        self.filter_source.currentIndexChanged.connect(
            lambda i: self.proxy.set_source(self.filter_source.itemData(i) or ""))
        self.filter_source.currentIndexChanged.connect(self._ui_dirty)
        self.proxy.cleared.connect(self._source_filter_cleared)
        self.filter_clear = QPushButton("清除")
        theme.set_tier(self.filter_clear, "quiet")
        self.filter_clear.setToolTip(FILTER_CLEAR_TIP)
        self.filter_clear.clicked.connect(self._clear_filter)
        self.filter_count = QLabel("")
        self.filter_count.setObjectName("muted")
        self.filter_count.setForegroundRole(QPalette.PlaceholderText)
        self.filter_count.hide()
        trail = QWidget()
        tl = QHBoxLayout(trail)
        tl.setContentsMargins(0, 0, 0, 0)
        tl.setSpacing(6)
        tl.addWidget(self.search)
        tl.addWidget(self.filter_source)
        tl.addWidget(self.filter_clear)
        tl.addWidget(self.filter_count)
        self.status_facets = FacetModel(self)
        self.status_chips = FacetBar(STATUS_TITLE, self.status_facets, multi=False, max_rows=1)
        self._filter_trail = trail
        self.status_facets.selection_changed.connect(self._status_chips_changed)
        self.platform_facets = FacetModel(self)
        self.platform_chips = FacetBar(PLATFORM_TITLE, self.platform_facets, multi=True, max_rows=1)
        self.platform_facets.selection_changed.connect(self._platform_chips_changed)
        self.platform_chips.context_requested.connect(self._platform_chip_menu)
        # (connected after the proxy slots above, so the count reflects the new filter; also fires when a
        #  filter change leaves the row count unchanged, e.g. clearing a filter that matched everything)
        for sig in (self.proxy.rowsInserted, self.proxy.rowsRemoved, self.proxy.modelReset, self.proxy.layoutChanged,
                    self.model.rowsInserted, self.model.rowsRemoved, self.model.modelReset,
                    self.filter_status.currentIndexChanged, self.filter_platform.currentIndexChanged,
                    self.filter_source.currentIndexChanged):
            sig.connect(self._update_filter_count)      # (_apply_search applies the search text and updates it)

        # ---- task table (direction A: 32 px rows, no grid, whole-row hover, a soft selection with an accent bar)
        self.table = QTableView()
        self.table.setObjectName("taskTable")
        self.table.setModel(self.proxy)
        self.table.setItemDelegateForColumn(0, PlatformDelegate(self.table))
        self.table.setItemDelegateForColumn(1, MutedDelegate(self.table))
        self.table.setItemDelegateForColumn(COL_TARGET, TargetDelegate(self.table))     # (v0.14)
        self.table.setItemDelegateForColumn(COL_STATUS, StatusDelegate(self.table))
        self.table.setItemDelegateForColumn(COL_PROGRESS, ProgressDelegate(self.table))
        self.table.setItemDelegateForColumn(COL_FILES, FilesDelegate(self.table))
        self.table.setItemDelegateForColumn(COL_INFO, InfoDelegate(self.table))
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.setWordWrap(False)
        theme.style_table(self.table)
        h = self.table.horizontalHeader()
        for c, w in enumerate(TABLE_WIDTHS):
            h.resizeSection(c, w)
        h.setSectionResizeMode(6, QHeaderView.Stretch)
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._context_menu)
        self.table.doubleClicked.connect(lambda idx: self._open_task_folder(self._task_at(idx)))
        self.table.selectionModel().selectionChanged.connect(self._show_log)
        self.table.verticalScrollBar().valueChanged.connect(self._anim_check)
        # keyboard access to the per-task actions (the context menu shows the same keys)
        self.table_actions: dict[str, QAction] = {}
        for key, slot, text in ((KEY_PAUSE, self._toggle_pause_selected, "暂停 / 继续所选任务"),
                                (KEY_REMOVE, self._remove_selected, "从列表移除所选任务（文件保留）"),
                                (KEY_FRONT, self._move_front_selected, "置顶所选排队任务"),
                                (KEY_BACK, self._move_back_selected, "所选排队任务移到队尾")):
            a = QAction(text, self.table)
            a.setShortcut(QKeySequence(key))
            a.setShortcutContext(Qt.WidgetShortcut)      # only while the table has focus
            a.triggered.connect(slot)
            self.table.addAction(a)
            self.table_actions[key] = a
        # v0.17: Enter / Ctrl+F / Esc on the table
        self.table_shortcuts: dict[str, QShortcut] = {}
        for key, slot in ([(k, self._table_open_current) for k in TABLE_OPEN_KEYS]
                          + [(TABLE_SEARCH_KEY, self._focus_search), (TABLE_CLEAR_KEY, self._table_escape)]):
            sc = QShortcut(QKeySequence(key), self.table)
            sc.setContext(Qt.WidgetWithChildrenShortcut)
            sc.activated.connect(slot)
            self.table_shortcuts[key] = sc
        # what an empty list (or an empty filter result) means, in the middle of the table
        self.empty_hint = QLabel("", self.table.viewport())
        self.empty_hint.setObjectName("emptyHint")
        self.empty_hint.setForegroundRole(QPalette.PlaceholderText)
        self.empty_hint.setAlignment(Qt.AlignCenter)
        self.empty_hint.setWordWrap(True)
        self.empty_hint.hide()
        _Follow(self.table.viewport(), "_place_empty_hint")
        tbl = QVBoxLayout(table_box)
        tbl.setContentsMargins(0, 0, 0, 0)
        tbl.setSpacing(6)
        tbl.addWidget(self._filter_band())
        self.run_scope_box = QWidget()
        run_row = QHBoxLayout(self.run_scope_box)
        run_row.setContentsMargins(0, 0, 0, 0)
        self.run_scope_label = QLabel()
        self.run_scope_label.setTextFormat(Qt.PlainText)
        self.run_scope_label.setWordWrap(True)
        run_row.addWidget(self.run_scope_label, 1)
        self.run_scope_clear = QToolButton()
        self.run_scope_clear.setText("返回完整列表")
        self.run_scope_clear.setAccessibleName("退出本次结果范围，返回完整任务列表")
        self.run_scope_clear.clicked.connect(self._clear_run_scope)
        run_row.addWidget(self.run_scope_clear)
        self.run_scope_box.hide()
        tbl.addWidget(self.run_scope_box)
        self.proxy.cleared.connect(self._clear_run_scope_banner)
        for signal in (self.proxy.rowsInserted, self.proxy.rowsRemoved, self.proxy.modelReset,
                       self.proxy.dataChanged):
            signal.connect(self._refresh_run_scope_banner)
        tbl.addWidget(self.table, 1)

        # ---- the log drawer: its header line (日志 · the task · 显示详细日志 · 打开日志文件夹), the log under it
        self.log = QPlainTextEdit()
        self.log.setObjectName("drawerLog")
        self.log.setReadOnly(True)
        self.log.setFrameShape(QFrame.NoFrame)          # (the drawer's frame is the only one, as in preview A)
        self.log.setMaximumBlockCount(4000)
        self.log.setPlaceholderText(LOG_NONE)
        _Follow(self.log, "_follow_log_focus")
        self.cb_verbose = QCheckBox("显示详细日志")
        self.cb_verbose.toggled.connect(self._show_log)
        drawer = QFrame()
        drawer.setObjectName("logDrawer")
        dv = QVBoxLayout(drawer)
        dv.setContentsMargins(6, 2, 6, 4)
        dv.setSpacing(2)
        head = QWidget()
        hl = QHBoxLayout(head)
        hl.setContentsMargins(0, 0, 0, 0)
        hl.setSpacing(8)
        self.log_toggle = QToolButton()
        self.log_toggle.setObjectName("logToggle")
        self.log_toggle.setAutoRaise(True)
        self.log_toggle.setText(LOG_TITLE)
        self.log_toggle.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self.log_toggle.setCursor(Qt.PointingHandCursor)
        self.log_toggle.clicked.connect(lambda: self._set_log_open(not self._log_open))
        hl.addWidget(self.log_toggle)
        self.log_context = QLabel(LOG_NONE)
        self.log_context.setObjectName("muted")
        self.log_context.setForegroundRole(QPalette.PlaceholderText)
        self.log_context.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        hl.addWidget(self.log_context, 1)
        hl.addWidget(self.cb_verbose)
        folder = QToolButton()
        folder.setAutoRaise(True)
        folder.setText(LOG_FOLDER_TEXT)
        icons.icon_button(folder, "folder_open")
        folder.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        folder.setToolTip(LOG_FOLDER_TIP)
        folder.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(logs_dir()))))
        hl.addWidget(folder)
        self.log_folder_btn = folder
        dv.addWidget(head)
        dv.addWidget(self.log, 1)
        self.log_drawer, self._log_head = drawer, head
        self._log_open = True
        self._log_h = LOG_OPEN_H

        split = QSplitter(Qt.Vertical)
        split.setObjectName("mainSplitter")
        split.addWidget(table_box)
        split.addWidget(drawer)
        split.setChildrenCollapsible(False)
        split.setSizes([480, LOG_OPEN_H])
        self.split = split
        downloads = QWidget()
        downloads.setObjectName("downloadsContent")
        downloads_layout = QVBoxLayout(downloads)
        downloads_layout.setContentsMargins(0, 0, 0, 0)
        downloads_layout.setSpacing(0)
        downloads_layout.addWidget(split, 1)
        self._set_log_open(False, save=False)
        # The page actions only navigate; they never duplicate admission or queue state.
        self.capture_downloads_btn = QPushButton("查看下载")
        self.capture_downloads_btn.setToolTip("查看同一个队列的任务、筛选与日志（Alt+3）")
        self.capture_downloads_btn.clicked.connect(lambda: self.set_workspace("downloads", focus=True))
        self.downloads_capture_btn = QPushButton("新建抓取")
        self.downloads_capture_btn.setToolTip("返回原链接输入框；输入和下载选项均保留（Alt+1）")
        self.downloads_capture_btn.clicked.connect(lambda: self.set_workspace("capture", focus=True))
        self.workspace_shell = WorkspaceShell(
            central, downloads, resource_factory=lambda parent: self._create_resource_search_widget(parent),
            capture_action=self.capture_downloads_btn, download_action=self.downloads_capture_btn,
            resource_has_heading=True,  # the real resource workbench owns its title / primary search action
            music_factory=lambda parent: self._create_collection_widget("music", parent),
            ebook_factory=lambda parent: self._create_collection_widget("ebooks", parent),
            motion_policy=self.motion_policy, frame_clock=self.frame_clock,
        )
        self.workspace_shell.set_focus_target("capture", self.input)
        self.workspace_shell.set_focus_target("downloads", self.table)
        self.workspace_shell.workspace_changed.connect(self._workspace_changed)
        self.workspace_shell.workspace_failed.connect(
            lambda text: self.notify(text, level="error", timeout_ms=12000))
        self.workspace_stack = self.workspace_shell.stack
        self.workspace_nav = self.workspace_shell.nav_buttons
        self.capture_scroll = self.workspace_shell.pages["capture"].scroll
        # Old log-focus callers still address the scroll area containing the actual log.
        self.body_scroll = self.workspace_shell.pages["downloads"].scroll
        # Notices stay outside all three page viewports, above the shared status bar.
        self.notices = NoticeBar()
        shell = QWidget()
        shell_layout = QVBoxLayout(shell)
        shell_layout.setContentsMargins(0, 0, 0, 0)
        shell_layout.setSpacing(0)
        shell_layout.addWidget(self.workspace_shell, 1)
        footer = QWidget()
        footer_layout = QVBoxLayout(footer)
        footer_layout.setContentsMargins(10, 0, 10, 6)
        footer_layout.addWidget(self.notices)
        shell_layout.addWidget(footer)
        self.setCentralWidget(shell)
        # Keep the existing flyout inside its actual central-content ancestor.
        self.options_flyout.setParent(shell)
        self._init_task_animation()

    # ------------------------------------------------------------ v0.26 workspaces
    def set_workspace(self, workspace: str, *, focus: bool = False) -> QWidget:
        """Select a work area, keeping every original widget/model/queue object intact."""
        return self.workspace_shell.set_workspace(workspace, focus=focus)

    def _workspace_changed(self, workspace: str) -> None:
        self.input_shortcut.setEnabled(workspace == "capture")
        flyout = getattr(self, "options_flyout", None)
        if flyout is not None:
            flyout.dismiss()
        self._anim_check()

    # ------------------------------------------------------------ v0.16 the log drawer
    def _set_log_open(self, open_: bool, save: bool = True) -> None:
        """Open the log drawer (the log under its header, the last height it had) or close it to the header line."""
        drawer = getattr(self, "log_drawer", None)
        if drawer is None:
            return
        if open_ and save and getattr(self, "workspace_shell", None) is not None:
            show_workspace = getattr(self, "set_workspace", None)
            if callable(show_workspace):
                show_workspace("downloads")
        if not open_ and self._log_open:
            sizes = self.split.sizes()
            if len(sizes) == 2 and sizes[1] > self._log_head.sizeHint().height() + 40:
                self._log_h = sizes[1]
        self._log_open = bool(open_)
        self.log.setVisible(self._log_open)
        icons.icon_button(self.log_toggle, "chev_down" if self._log_open else "chev_up")
        self.log_toggle.setToolTip(LOG_CLOSE_TIP if self._log_open else LOG_OPEN_TIP)
        m = drawer.contentsMargins()
        closed_h = self._log_head.sizeHint().height() + m.top() + m.bottom() + 2
        if self._log_open:
            drawer.setMinimumHeight(max(closed_h + 60, drawer.minimumSizeHint().height()))
            drawer.setMaximumHeight(16777215)
            total = sum(self.split.sizes()) or (480 + self._log_h)
            h = min(self._log_h, max(closed_h + 60, total - 120))
            self.split.setSizes([max(1, total - h), h])
        else:
            drawer.setMinimumHeight(closed_h)
            drawer.setMaximumHeight(closed_h)
        if save:
            self._ui_dirty()
        catch_up = getattr(self, "_log_catch_up", None)
        if self._log_open and callable(catch_up):
            catch_up()                          # v0.17: what the closed drawer skipped is drawn once
        if self._log_open and save:
            self.log.setFocus(Qt.OtherFocusReason)
            self._follow_log_focus()

    def _follow_log_focus(self):
        if getattr(self, "_log_open", False) and self.log.hasFocus():
            QTimer.singleShot(0, self, self._reveal_focused_log)

    def _reveal_focused_log(self):
        if (getattr(self, "_log_open", False) and self.log.hasFocus()
                and not getattr(self, "_experience_closed", False)):
            scroll = getattr(self, "body_scroll", None)
            if scroll is not None:
                bottom = self.log.mapTo(scroll.widget(), QPoint(0, self.log.height()))
                scroll.ensureVisible(bottom.x(), bottom.y(), 8, 8)

    # ------------------------------------------------------------ v0.17 keys of the task table
    def _table_open_current(self) -> None:
        """Enter: the folder of the current row (as a double click)."""
        idx = self.table.currentIndex()
        if not idx.isValid():
            rows = self.table.selectionModel().selectedRows()
            idx = rows[0] if rows else idx
        if idx.isValid():
            self._open_task_folder(self._task_at(idx))

    def _focus_search(self) -> None:
        self.search.setFocus(Qt.ShortcutFocusReason)
        self.search.selectAll()

    def _table_escape(self) -> None:
        """Esc: clears the filter while one is on (nothing else)."""
        if self.proxy.active or self.search.text():
            self._clear_filter()

    def _place_empty_hint(self) -> None:
        lab = getattr(self, "empty_hint", None)
        if lab is None:
            return
        vp = self.table.viewport()
        w = max(60, min(vp.width() - 40, 520))
        h = max(lab.heightForWidth(w), lab.fontMetrics().lineSpacing() + 4)
        lab.setGeometry((vp.width() - w) // 2, max(8, (vp.height() - h) // 2), w, h)
