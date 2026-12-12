"""Studio 4.0 Floating Glass Mini Download Pill & Animated Single-Page Keyboard Shortcuts Quick Help Overlay."""
from __future__ import annotations

import weakref

from PySide6.QtCore import QEasingCurve, QPoint, QPointF, QRect, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QDragEnterEvent, QDropEvent, QGuiApplication, QLinearGradient, QPainter, QPen
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..task_model import fmt_bytes
from .motion import AnimatedProgressTracker, animate_property, animate_variant, motion_enabled, spring_curve
from .theme import mono_font, studio_theme
from .widgets import _BackdropScrim, attach_elevation


class _RingGauge(QWidget):
    """32x32 circular progress ring indicator with smooth damped arc interpolation."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._pct: float = 0.0
        self._display_pct: float = 0.0
        self._active: bool = False
        self._paused: bool = False
        self.setFixedSize(32, 32)

    def set_state(self, pct: float, *, active: bool, paused: bool) -> None:
        target = max(0.0, min(100.0, float(pct or 0.0)))
        self._active = bool(active)
        self._paused = bool(paused)
        if abs(target - self._pct) < 0.2:
            self._pct = target
            self._display_pct = target
            self.update()
            return
        self._pct = target
        if motion_enabled(self):
            animate_variant(
                self,
                "ring_pct",
                self._display_pct,
                target,
                lambda v: (setattr(self, "_display_pct", float(v)), self.update()),
                duration=240,
                curve=QEasingCurve.OutCubic,
            )
        else:
            self._display_pct = target
            self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        r = QRectF(3.5, 3.5, self.width() - 7.0, self.height() - 7.0)
        p.setPen(QPen(QColor(studio_theme.token("track")), 3.0))
        p.setBrush(Qt.NoBrush)
        p.drawEllipse(r)

        if self._active or self._display_pct > 0.2:
            col_key = "warn" if self._paused else ("ok" if self._display_pct >= 99.5 else "accent")
            pen = QPen(QColor(studio_theme.token(col_key)), 3.2)
            pen.setCapStyle(Qt.RoundCap)
            p.setPen(pen)
            span = int(-max(10.0, self._display_pct) * 3.6 * 16)
            p.drawArc(r, 90 * 16, span)

        dot_col = QColor(studio_theme.token("warn" if self._paused else ("ok" if self._active else "muted")))
        p.setPen(Qt.NoPen)
        p.setBrush(dot_col)
        p.drawEllipse(QRectF(12.5, 12.5, 7.0, 7.0))
        p.end()


class MiniFloatingPill(QFrame):
    """True rounded-capsule always-on-top floating pill with live ring gauge & glowing drag-to-download target."""

    restore_requested = Signal()
    toggle_pause_requested = Signal()
    text_dropped = Signal(str)
    files_dropped = Signal(object)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent, Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.setObjectName("studioMiniPill")
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAcceptDrops(True)
        self.setFixedSize(348, 56)
        self._drag_offset: QPoint | None = None
        self._drag_hover: bool = False
        self._hover_peek: bool = False
        self._paused: bool = False
        self._music_title: str = ""
        self._music_playing: bool = False
        self._status_ready: bool = False
        self._speed_bps: float = 0.0
        self._running: int = 0
        self._queued: int = 0
        self._tracker = AnimatedProgressTracker(0.26)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 7, 10, 7)
        lay.setSpacing(8)

        self.ring = _RingGauge(self)
        lay.addWidget(self.ring)

        info = QVBoxLayout()
        info.setContentsMargins(0, 0, 0, 0)
        info.setSpacing(1)
        self.speed_lbl = QLabel("空闲", self)
        self.speed_lbl.setFont(mono_font(9.2, bold=True))
        self.sub_lbl = QLabel("拖拽链接至此下载", self)
        self.sub_lbl.setProperty("role", "muted")
        info.addWidget(self.speed_lbl)
        info.addWidget(self.sub_lbl)
        lay.addLayout(info, 1)

        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 0, 0, 0)
        btn_row.setSpacing(4)

        self.pause_btn = QPushButton("", self)
        self.pause_btn.setProperty("tier", "ghost")
        self.pause_btn.setProperty("roundIcon", True)
        self.pause_btn.setFixedSize(28, 28)
        self.pause_btn.setIconSize(QSize(13, 13))
        self.pause_btn.setIcon(studio_theme.icon("pause", "text", 13))
        self.pause_btn.setCursor(Qt.PointingHandCursor)
        self.pause_btn.setToolTip("暂停 / 继续全局队列")
        self.pause_btn.setAccessibleName("暂停或继续队列")
        self.pause_btn.clicked.connect(self.toggle_pause_requested.emit)
        btn_row.addWidget(self.pause_btn)

        self.restore_btn = QPushButton("", self)
        self.restore_btn.setProperty("tier", "ghost")
        self.restore_btn.setProperty("roundIcon", True)
        self.restore_btn.setFixedSize(28, 28)
        self.restore_btn.setIconSize(QSize(13, 13))
        self.restore_btn.setIcon(studio_theme.icon("win_restore", "muted", 13))
        self.restore_btn.setCursor(Qt.PointingHandCursor)
        self.restore_btn.setToolTip("返回主窗口")
        self.restore_btn.setAccessibleName("返回主窗口")
        self.restore_btn.clicked.connect(self.restore_requested.emit)
        btn_row.addWidget(self.restore_btn)

        self._close_btn = QPushButton("", self)
        self._close_btn.setProperty("tier", "ghost")
        self._close_btn.setProperty("roundIcon", True)
        self._close_btn.setFixedSize(28, 28)
        self._close_btn.setIconSize(QSize(13, 13))
        self._close_btn.setIcon(studio_theme.icon("x", "muted", 13))
        self._close_btn.setCursor(Qt.PointingHandCursor)
        self._close_btn.setToolTip("关闭迷你浮条")
        self._close_btn.setAccessibleName("关闭迷你浮条")
        self._close_btn.clicked.connect(self.hide)
        btn_row.addWidget(self._close_btn)
        lay.addLayout(btn_row)
        self._bind_theme()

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
            w = ref()
            if w is None:
                _unbind()
                return
            try:
                _ = w.objectName()
                w._sync_pill_icons()
            except RuntimeError:
                _unbind()

        self._unbind_theme = _unbind
        studio_theme.theme_changed.connect(_on_theme)
        try:
            self.destroyed.connect(_unbind)
        except (AttributeError, RuntimeError, TypeError):
            pass

    def _sync_pill_icons(self, _name: str = "") -> None:
        self._close_btn.setIcon(studio_theme.icon("x", "muted", 13))
        self.restore_btn.setIcon(studio_theme.icon("win_restore", "muted", 13))
        self.pause_btn.setIcon(
            studio_theme.icon("play" if self._paused else "pause", "warn" if self._paused else "text", 13)
        )

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        r = QRectF(1.0, 1.0, self.width() - 2.0, self.height() - 2.0)
        rad = r.height() / 2.0

        # Capsule fill with soft glass sheen
        bg = QColor(studio_theme.token("card"))
        bg.setAlpha(246 if studio_theme.is_dark else 250)
        edge = QColor(studio_theme.token("accent" if self._drag_hover else "border_strong"))
        if self._drag_hover:
            glow = QColor(studio_theme.token("accent_bg"))
            p.setBrush(glow)
            p.setPen(QPen(edge, 1.8))
        else:
            p.setBrush(bg)
            p.setPen(QPen(edge, 1.1))
        p.drawRoundedRect(r, rad, rad)

        if studio_theme.is_dark and not self._drag_hover:
            hi = QLinearGradient(rad, 0.0, r.width() - rad, 0.0)
            hi.setColorAt(0.0, QColor(255, 255, 255, 0))
            hi.setColorAt(0.5, QColor(255, 255, 255, 32))
            hi.setColorAt(1.0, QColor(255, 255, 255, 0))
            p.setPen(QPen(hi, 1.0))
            p.drawLine(QPointF(rad, 1.6), QPointF(r.width() - rad, 1.6))
        p.end()

    def set_now_playing_hint(self, title: str = "", *, playing: bool | None = None) -> None:
        """Explicit music playback state; callers should pass playing=False on pause/stop.

        playing=None keeps legacy call sites working by inferring state from title
        (empty title means stopped), but the state is stored explicitly: a paused track that
        still reports a title is never rendered as 正在播放. Stopping clears the music state.
        """
        clean = str(title or "").strip()
        if playing is None:
            playing = bool(clean)
        self._music_playing = bool(playing)
        self._music_title = clean if self._music_playing else ""
        self._refresh_status()

    def _refresh_status(self) -> None:
        """Single explicit status state machine (download > music playing > idle)."""
        if not self._status_ready:
            return
        if self._paused:
            self.speed_lbl.setText("队列已暂停")
            self.sub_lbl.setText(f"等待 {self._queued} · 点击继续下载")
        elif self._speed_bps > 0:
            self.speed_lbl.setText(f"↓ {fmt_bytes(self._speed_bps)}/s")
            self.sub_lbl.setText(f"{self._running} 进行 · {self._queued} 排队 · {int(self._avg_pct)}%")
        elif self._running > 0:
            self.speed_lbl.setText("解析 / 准备中…")
            self.sub_lbl.setText(f"{self._running} 活跃 · {self._queued} 排队")
        elif self._music_playing and self._music_title:
            if self._hover_peek:
                self.speed_lbl.setText("♪ 正在播放音乐")
                self.sub_lbl.setText(self._music_title[:24])
            else:
                self.speed_lbl.setText(f"♪ {self._music_title[:16]}")
                self.sub_lbl.setText("正在播放")
        else:
            self.speed_lbl.setText("空闲")
            self.sub_lbl.setText("拖拽链接至此下载")

    def update_metrics(self, *, speed_bps: float, running: int, queued: int, avg_pct: float, paused: bool) -> None:
        self._paused = bool(paused)
        self._speed_bps = float(speed_bps or 0.0)
        self._running = int(running or 0)
        self._queued = int(queued or 0)
        self._avg_pct = float(avg_pct or 0.0)
        self._status_ready = True
        smooth_pct = self._tracker.value_for("pill", self._avg_pct, animate=motion_enabled(self))
        self.ring.set_state(smooth_pct, active=self._running > 0, paused=self._paused)
        self._sync_pill_icons()
        self._refresh_status()

    def enterEvent(self, event) -> None:  # noqa: N802
        self._hover_peek = True
        self._refresh_status()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hover_peek = False
        self._refresh_status()
        super().leaveEvent(event)

    def snap_to_screen_edge(self, *, margin: int = 8, threshold: int = 24) -> None:
        scr = QGuiApplication.screenAt(self.frameGeometry().center()) or QGuiApplication.primaryScreen()
        if scr is None:
            return
        avail = scr.availableGeometry()
        x, y = self.x(), self.y()
        if abs(x - avail.left()) <= threshold:
            x = avail.left() + margin
        elif abs((avail.right() + 1) - (x + self.width())) <= threshold:
            x = avail.right() + 1 - self.width() - margin
        if abs(y - avail.top()) <= threshold:
            y = avail.top() + margin
        elif abs((avail.bottom() + 1) - (y + self.height())) <= threshold:
            y = avail.bottom() + 1 - self.height() - margin
        x = max(avail.left() + margin, min(avail.right() + 1 - self.width() - margin, x))
        y = max(avail.top() + margin, min(avail.bottom() + 1 - self.height() - margin, y))
        self.move(x, y)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._drag_offset is not None and (event.buttons() & Qt.LeftButton):
            self.move(event.globalPosition().toPoint() - self._drag_offset)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        was_dragging = self._drag_offset is not None
        self._drag_offset = None
        if was_dragging:
            self.snap_to_screen_edge()
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        self.restore_requested.emit()
        event.accept()

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:  # noqa: N802
        md = event.mimeData()
        if md is not None and (md.hasUrls() or md.hasText()):
            self._drag_hover = True
            self.speed_lbl.setText("松手立即加入下载")
            self.update()
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dragLeaveEvent(self, event) -> None:  # noqa: N802
        self._drag_hover = False
        self.update()
        super().dragLeaveEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:  # noqa: N802
        self._drag_hover = False
        self.update()
        md = event.mimeData()
        if md is not None and md.hasUrls():
            paths = [u.toLocalFile() for u in md.urls() if u.isLocalFile() and u.toLocalFile()]
            if paths:
                self.files_dropped.emit(paths)
                event.acceptProposedAction()
                return
        if md is not None and md.hasText():
            txt = md.text().strip()
            if txt:
                self.text_dropped.emit(txt)
                event.acceptProposedAction()
                return
        super().dropEvent(event)


_WORKSPACE_HELP_CONTEXT: dict[str, tuple[str, str, str]] = {
    "cinema": (
        "当前工作台：影院（Ctrl+Shift+1）",
        "子导航：Ctrl+1 热映片库 · Ctrl+2 在线播放（需先选片） · Ctrl+3 追剧与历史 · Ctrl+4 免登片源",
        "首次操作示例：按 Ctrl+F 输入片名检索，点选影片卡片即可播放或加入追剧单。",
    ),
    "live": (
        "当前工作台：直播（Ctrl+Shift+2）",
        "子导航：Ctrl+1 频道热播 · Ctrl+2 我的收藏 · Ctrl+3 源管理",
        "首次操作示例：左侧选择公开频道或按 Ctrl+3 导入 M3U 播放列表即可观看与录制。",
    ),
    "music": (
        "当前工作台：音乐（Ctrl+Shift+3）",
        "子导航：Ctrl+1 在线音乐 · Ctrl+2 CNHiFi 专区 · Ctrl+3 正在播放 · Ctrl+4 本地与收藏",
        "首次操作示例：按 Ctrl+F 搜索歌曲/歌单链接，或在本地与收藏中添加本地无损曲库目录。",
    ),
    "grab": (
        "当前工作台：采集（Ctrl+Shift+4）",
        "子导航：Ctrl+1 采集 · Ctrl+2 全网搜源 · Ctrl+3 网页嗅探 · Ctrl+4 传输 · Ctrl+5 订阅追更 · Ctrl+6 作品库",
        "首次操作示例：粘贴视频/网盘/磁力链接到采集框（自动识别提取码），点击开始加入传输队列。",
    ),
    "ebook": (
        "当前工作台：电子书（Ctrl+Shift+5）",
        "子导航：Ctrl+1 聚合书城 · Ctrl+2 离线书架 · Ctrl+3 正在阅读 · Ctrl+4 书源与导出",
        "首次操作示例：在离线书架导入 TXT/EPUB/PDF，或在聚合书城搜书缓存后离线阅读与多格式导出。",
    ),
}


class QuickHelpOverlay(QFrame):
    """Animated single-page keyboard shortcuts & workspace-aware quick guide (F1)."""

    def __init__(self, host: QWidget):
        super().__init__(host)
        self.setObjectName("studioModalCard")
        self._host_ref = weakref.ref(host)
        self._prior_focus_ref: weakref.ReferenceType[QWidget] | None = None
        self._scrim = _BackdropScrim(host)
        self._scrim.clicked.connect(self.dismiss)
        attach_elevation(self, blur=32, y_offset=10, alpha=125)

        root = QVBoxLayout(self)
        root.setContentsMargins(22, 16, 22, 16)
        root.setSpacing(10)

        head = QHBoxLayout()
        t = QLabel("快捷键与操作指引", self)
        t.setProperty("role", "title")
        close_b = QPushButton("关闭 (Esc)", self)
        close_b.setProperty("tier", "ghost")
        close_b.setCursor(Qt.PointingHandCursor)
        close_b.clicked.connect(self.dismiss)
        head.addWidget(t, 1)
        head.addWidget(close_b)
        root.addLayout(head)

        ctx_box = QFrame(self)
        ctx_box.setObjectName("studioHelpContextBox")
        ctx_lay = QVBoxLayout(ctx_box)
        ctx_lay.setContentsMargins(12, 8, 12, 8)
        ctx_lay.setSpacing(3)
        self._ws_title_lbl = QLabel("", ctx_box)
        self._ws_title_lbl.setProperty("role", "section")
        self._ws_sub_lbl = QLabel("", ctx_box)
        self._ws_sub_lbl.setProperty("role", "muted")
        self._ws_sub_lbl.setWordWrap(True)
        self._ws_tip_lbl = QLabel("", ctx_box)
        self._ws_tip_lbl.setProperty("role", "subtle")
        self._ws_tip_lbl.setWordWrap(True)
        ctx_lay.addWidget(self._ws_title_lbl)
        ctx_lay.addWidget(self._ws_sub_lbl)
        ctx_lay.addWidget(self._ws_tip_lbl)
        root.addWidget(ctx_box)

        grid = QGridLayout()
        grid.setHorizontalSpacing(18)
        grid.setVerticalSpacing(6)
        grid.setColumnStretch(1, 1)
        shortcuts = [
            ("Ctrl + Shift + 1 ~ 5", "切换五工作台（影院 / 直播 / 音乐 / 采集 / 电子书）"),
            ("Ctrl + 1 ~ 6", "切换当前工作台子导航（与左侧导航栏点击一致）"),
            ("Ctrl + 7", "打开控制中心（全局设置与健康诊断）"),
            ("Ctrl + K", "命令面板（支持 >命令  @任务  #作品  !设置  ?平台）"),
            ("Ctrl + F", "聚焦当前可见子页的搜索或筛选输入框"),
            ("F1 / Esc", "显示或关闭本快捷键帮助 / 关闭浮层、抽屉与大图"),
            ("F / Delete", "在作品库收藏 / 移入回收站"),
            ("双击网盘行", "加入传输队列，单击提取码可复制"),
        ]
        for row, (k, desc) in enumerate(shortcuts):
            kl = QLabel(k, self)
            kl.setFont(mono_font(9.0, bold=True))
            kl.setProperty("role", "section")
            dl = QLabel(desc, self)
            dl.setProperty("role", "muted")
            dl.setWordWrap(True)
            grid.addWidget(kl, row, 0, Qt.AlignTop)
            grid.addWidget(dl, row, 1)
        root.addLayout(grid)

        foot = QLabel("提示：随时按 F1 或在 Ctrl+K 命令面板输入“快捷键”即可查看当前工作台指引。", self)
        foot.setProperty("role", "subtle")
        foot.setWordWrap(True)
        root.addWidget(foot)

        self.refresh_context()
        self.hide()

    def refresh_context(self) -> None:
        host = self._host_ref()
        owner = host
        if owner is not None and not hasattr(owner, "_current_workspace"):
            owner = owner.window()
        ws = str(getattr(owner, "_current_workspace", "cinema") or "cinema")
        title_txt, sub_txt, tip_txt = _WORKSPACE_HELP_CONTEXT.get(ws, _WORKSPACE_HELP_CONTEXT["cinema"])
        self._ws_title_lbl.setText(title_txt)
        self._ws_sub_lbl.setText(sub_txt)
        self._ws_tip_lbl.setText(tip_txt)

    def popup(self) -> None:
        fw = QApplication.focusWidget()
        if fw is not None and fw is not self and not self.isAncestorOf(fw) and fw.isVisible():
            self._prior_focus_ref = weakref.ref(fw)
        self.refresh_context()
        self.place()
        self._scrim.fade_in()
        if motion_enabled(self.parentWidget()):
            end_r = self.geometry()
            start_r = QRect(end_r.x(), max(28, end_r.y() - 14), end_r.width(), end_r.height())
            self.setGeometry(start_r)
            self.show()
            self.raise_()
            animate_property(self, b"geometry", start_r, end_r, duration=195, curve=spring_curve(0.65))
        else:
            self.show()
            self.raise_()

    def toggle(self) -> None:
        if self.isVisible():
            self.dismiss()
        else:
            self.popup()

    def dismiss(self) -> None:
        self._scrim.fade_out()
        if motion_enabled(self) and self.isVisible():
            cur = self.geometry()
            end_r = QRect(cur.x(), max(20, cur.y() - 10), cur.width(), cur.height())
            animate_property(self, b"geometry", cur, end_r, duration=115, curve=QEasingCurve.InCubic, on_finished=self.hide)
        else:
            self.hide()
        ref = self._prior_focus_ref
        self._prior_focus_ref = None
        if ref is not None:
            prev = ref()
            try:
                if prev is not None and prev.isVisible() and prev.isEnabled():
                    prev.setFocus(Qt.OtherFocusReason)
            except RuntimeError:
                pass

    def place(self) -> None:
        p = self.parentWidget()
        if p is None:
            return
        self._scrim.setGeometry(0, 0, p.width(), p.height())
        w = min(660, max(440, p.width() - 72))
        self.adjustSize()
        max_h = max(320, p.height() - 56)
        h = min(max_h, max(320, self.sizeHint().height()))
        y = max(28, (p.height() - h) // 2)
        self.setGeometry((p.width() - w) // 2, y, w, h)

