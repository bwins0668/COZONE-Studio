"""MainWindow part 3: system tray, notices routing, hide / show / quit and shutdown.

Split out of ``gui/main_window.py``: the tray icon and its menu, balloon messages, ``notify`` (notice bar +
optional balloon), the scheduler-notice channel, ``show_initial`` for ``--tray``, ``quit_app`` / ``closeEvent``
and the cleanup shared by both (``_shutdown``).

v0.14: with torrents downloading the exit question says
「2 个种子在下载：退出前会保存续传点（最多等 8 秒），下次启动接着下」; once the exit is decided (the question
answered 是, or ``--quit`` / a takeover) ``Scheduler.stop_long('exit')`` asks every BT worker to save its resume
point, and the window waits - processing events but no user input, a wait
cursor and 「正在保存 BT 续传点…」, so it never shows 未响应 - until ``long_alive()`` is 0 or ``EXIT_WAIT_S`` (the
scheduler's ``BT_STOP_GRACE``, 8 s) passed; then ``shutdown()``.  A balloon of a finished torrent opens its folder
(route ``folder:<path>``).
"""
from __future__ import annotations

import logging
import os
import sys
import time
from pathlib import Path

from PySide6.QtCore import QEventLoop, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import QApplication, QMenu, QMessageBox, QSystemTrayIcon

from .. import __version__
from ..core import run_summary as RS
from ..core.models import LONG_PLATFORMS, PLATFORM_LABELS, Platform
from ..core.notify_policy import IMPORTANT_KEY_PREFIXES, NotifyPolicy, important_key  # noqa: F401 (re-export)
from ..core.scheduler import BT_STOP_GRACE, RUNNING, VERIFY_NOTICE_TITLE
from ..core.settings import LOGIN_PLATFORMS
from .app import ui_color
from . import mw_health                     # (module, not names: tests shorten SHUTDOWN_PROBE_WAIT_MS)
from . import mw_subscriptions

TRAY_HIDDEN_HINT = "COZONE 仍在后台运行"
TRAY_START_HINT = "COZONE 已在后台启动：单击或双击托盘图标打开窗口，右键菜单「退出」才会关闭。"
# v0.17: a single click opens the window too; the tray menu also pauses / resumes the queue and shows 需要处理
TRAY_RESTORE_HINT = "：单击或双击托盘图标恢复窗口，右键菜单「退出」才会关闭。"
TRAY_ATTENTION_TEXT = "需要处理（{n}）"
# v0.11: the scheduler's 「需要人工验证」 notice (one per new hold) offers 「处理验证」 for the held platform; a click
# on its balloon does the same (route ``verify:<platform>``)
TRAY_ROUTE_VERIFY = "verify"
ACTION_VERIFY = "处理验证"
# v0.12 (C7): ``notify(key=…)`` names the problem a notice is about ('' = a one-off notice); IMPORTANT_KEY_PREFIXES /
# important_key now live in core.notify_policy (re-exported here): ``local:disk`` / ``local:root`` / ``local:net``
# (本机问题), ``verify:<platform>`` (需要人工验证), ``update:<…>`` (内核有新版本); v0.16: ``platform:<platform>`` (a
# platform paused automatically), ``bulk:held`` / ``bulk:breaker:<platform>`` (bulk batches that wait for the user)
UPDATE_KEY = "update:engines"            # the 「下载内核有新版本」 notice (gui/mw_dialogs._on_update_info)
TRAY_PAUSED_ALL = "所有订阅都已暂停：暂停的订阅不参加「立即更新全部订阅」，在「订阅」窗口右键「恢复」。"
# v0.14 (module docstring)
QUIT_TEXT = "还有任务在下载，确定退出吗？下次启动会重新排队。"
QUIT_BT_TEXT = "{n} 个种子在下载：退出前会保存续传点（最多等 {s} 秒），下次启动接着下"
QUIT_BT_WEB = "其他 {n} 个任务下次启动会重新排队。"
EXIT_SAVING_TEXT = "正在保存 BT 续传点…"
EXIT_WAIT_S = BT_STOP_GRACE              # the window waits at most this long for the BT workers (tests shorten it)
EXIT_POLL_MS = 50
TRAY_ROUTE_FOLDER = "folder"             # a balloon whose click opens a folder (a finished torrent)
TRAY_ROUTE_ATTENTION = "attention"       # v0.17: the run summary's balloon: the window on 需要处理
TRAY_ROUTE_RUN = "run:scope"
# v0.16: an exception nobody caught (gui/app.py's hooks): one notice per kind of error, never a box
INTERNAL_ERROR_TEXT = "程序内部出错了，刚才这一步可能没有完成（已记入日志：{what}）"
INTERNAL_ERROR_KEY = "error:{sig}"
ACTION_COPY_ERROR = "复制错误信息"
ACTION_LOG_FOLDER = "打开日志文件夹"


def _update_hint() -> str:
    try:
        from .mw_dialogs import UPDATE_HINT   # (late: imported by main_window before this module is used)
    except Exception:  # noqa: BLE001 - a notice must never fail on this
        return "下载内核有新版本"
    return str(UPDATE_HINT or "下载内核有新版本")


def app_icon() -> QIcon:
    """The application icon: whatever the QApplication carries, else assets/cozone.png, else a drawn fallback."""
    icon = QApplication.windowIcon() if QApplication.instance() else QIcon()
    if not icon.isNull():
        return icon
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[2]))
    for name in ("cozone.png", "cozone.ico"):
        f = base / "assets" / name
        if f.exists():
            icon = QIcon(str(f))
            if not icon.isNull():
                return icon
    # never show an empty tray icon: paint a coloured badge with the initial letter
    pm = QPixmap(64, 64)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.setBrush(ui_color("running"))
    p.setPen(Qt.NoPen)
    p.drawRoundedRect(2, 2, 60, 60, 14, 14)
    p.setPen(QColor("white"))
    p.setFont(QFont("Segoe UI", 30, QFont.Bold))
    p.drawText(pm.rect(), Qt.AlignCenter, "O")
    p.end()
    return QIcon(pm)


class TrayMixin:
    """Tray icon / menu, balloon notices and the window's hide-to-tray / quit lifecycle."""

    # ------------------------------------------------------------ notices
    def notify(self, text: str, title: str = "", level: str = "info", timeout_ms: int = 0, tray: bool = False,
               actions=None, route: str | None = None, key: str = "", sig: str = "", counted: bool = True) -> None:
        """Show a notice in the notice bar (kept in its history); ``tray`` also raises a balloon.
        ``timeout_ms == 0`` keeps the notice until the user dismisses it.  v0.11: ``actions`` =
        ``[(label, callback)]`` buttons on the notice; ``route`` = what a click on the balloon opens
        (see ``_balloon_clicked``; only when a balloon is really shown).

        v0.12 ``key``: the problem the notice is about, e.g. ``local:disk`` (G3).  Notices with the same key are one
        entry in the history (「×N」, the latest time); the balloon of a key pops the first time, when ``sig``
        changed, else at most once per day (core.notify_policy; remembered across restarts).  Keys starting with
        ``IMPORTANT_KEY_PREFIXES`` (``local:`` / ``verify:`` / ``update:``; v0.16 also ``platform:`` / ``bulk:held`` /
        ``bulk:breaker:``) are never pushed out of the history by routine notices.  '' = a one-off notice, exactly as
        before.  ``counted=False``: the text carries its own count (no 「×N」)."""
        if not key and str(text or "").startswith(_update_hint()):
            key = UPDATE_KEY                          # (mw_dialogs._on_update_info passes none)
        self.notices.push(text, title=title, level=level, timeout_ms=timeout_ms, actions=actions, key=key,
                          counted=counted)
        # every notice also goes to logs/app.log (it used to stay empty on the GUI side)
        logging.getLogger("cozone.gui").log(logging.WARNING if level in ("warn", "error") else logging.INFO,
                                              "%s%s", f"{title}: " if title else "", text)
        if tray and key:
            try:
                tray = self._notify_policy().should_pop(key, sig)
            except Exception:  # noqa: BLE001 - a broken reminder state never silences a notice
                tray = True
        if tray:
            self._tray_message(title or "COZONE", text)
            if route and self.s.tray_notify:          # set after it: _tray_message resets the route
                self._tray_route = route

    def _notify_policy(self) -> NotifyPolicy:
        """The balloon reminder state (core.notify_policy), loaded once; it follows the window's clock."""
        pol = getattr(self, "_npolicy", None)
        if pol is None:
            pol = self._npolicy = NotifyPolicy.load(clock=lambda: self._now())
        return pol

    def _build_tray(self):
        """System tray icon: 显示主窗口 / 立即更新全部订阅 / 退出 (also the channel for balloon notices)."""
        icon = app_icon()
        if self.windowIcon().isNull():
            self.setWindowIcon(icon)
        self.tray = QSystemTrayIcon(icon, self)
        self.tray.setToolTip(f"COZONE v{__version__}")
        menu = QMenu(self)
        menu.setToolTipsVisible(True)
        self.tray_show_act = menu.addAction("显示主窗口", self._show_from_tray)
        self.tray_pause_act = menu.addAction("暂停队列", lambda: self._toggle_pause())
        self.tray_attention_act = menu.addAction(TRAY_ATTENTION_TEXT.format(n=0), lambda: self._show_attention())
        menu.aboutToShow.connect(self._fill_tray_menu)
        self.tray_update_act = menu.addAction("立即更新全部订阅", self._update_all_from_tray)
        self.tray_health_act = menu.addAction("平台状态…", self._open_health)
        self.tray_maint_act = menu.addAction("维护…", self._open_maintenance)
        menu.addSeparator()
        self.tray_quit_act = menu.addAction("退出", self.quit_app)
        self.tray_menu = menu
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._tray_activated)
        self.tray.messageClicked.connect(self._balloon_clicked)
        if self._tray_available():
            self.tray.show()

    def _fill_tray_menu(self) -> None:
        """v0.17: the queue entry says what a click does now (the toolbar's 暂停队列 / 继续队列); 需要处理（N）."""
        try:
            paused = bool(self.sched.paused)
            n = int(self._attention_count())
        except Exception:  # noqa: BLE001 - a menu text never fails
            paused, n = False, 0
        self.tray_pause_act.setText("继续队列" if paused else "暂停队列")
        self.tray_attention_act.setText(TRAY_ATTENTION_TEXT.format(n=n))
        self.tray_attention_act.setEnabled(n > 0)

    @staticmethod
    def _tray_available() -> bool:
        """Whether hiding to the tray makes sense (no tray → closing must really quit)."""
        try:
            return bool(QSystemTrayIcon.isSystemTrayAvailable())
        except Exception:  # noqa: BLE001
            return False

    def show_initial(self) -> None:
        """First show after start-up: hidden in the tray for ``--tray`` (autostart), else a normal window."""
        if not self.start_hidden:
            self.show()
            return
        app = QApplication.instance()
        if app is not None:
            app.setQuitOnLastWindowClosed(False)     # dialogs opened from the tray must not end the app
        if not self.tray.isVisible():
            self.tray.show()
        if os.name == "nt":
            self.winId()                  # Windows session-end messages need a native top-level window.
        self.hide()
        self._tray_hint_shown = True                  # the balloon below replaces the first-close hint
        # restored tasks (``_restore_tasks``) are told in the same balloon: a second one would replace it, and with it
        # what a click on it does (处理验证 for a platform held for a verification)
        pending, self._pending_restore = getattr(self, "_pending_restore", None), None
        text, route = pending if pending else ("", None)
        self._tray_message("COZONE", f"{text}\n{TRAY_START_HINT}" if text else TRAY_START_HINT)
        if route and self.s.tray_notify:              # set after it: _tray_message resets the route
            self._tray_route = route

    def _on_sched_notice(self, title: str, text: str) -> None:
        """Scheduler notice (e.g. repeated platform failures): notice bar (persistent, in the history) + tray
        balloon, once per event.  Also the channel for tray-restore / missing-download-root notices.
        v0.11: a new 「需要人工验证」 hold gets 「处理验证」 for its platform on the notice and on the balloon."""
        p = self._verify_notice_platform(title, text)
        if not p:
            self.notify(text, title=title, level="warn", tray=True)
            return
        # v0.12: key verify:<platform>; a new hold (another start time) is a new problem and pops at once
        self.notify(text, title=title, level="warn", tray=True,
                    actions=[(ACTION_VERIFY, lambda p=p: self._verify_from_notice(p))],
                    route=f"{TRAY_ROUTE_VERIFY}:{p}", key=f"{TRAY_ROUTE_VERIFY}:{p}", sig=self._hold_sig(p))

    def _hold_sig(self, platform: str) -> str:
        """What tells one 「需要人工验证」 hold of ``platform`` from the next: its start time ('' when unknown)."""
        try:
            since = (self.sched.held_platforms().get(platform) or {}).get("since") or 0.0
            return f"{float(since):.0f}" if since else ""
        except Exception:  # noqa: BLE001 - a broken guard file
            return ""

    def _verify_notice_platform(self, title: str, text: str) -> str:
        """The platform of a 「需要人工验证」 hold notice ('' for any other notice).  The scheduler's text starts
        with the platform's name; failing that, the newest hold."""
        if title != VERIFY_NOTICE_TITLE:
            return ""
        for p in LOGIN_PLATFORMS:
            if text.startswith(PLATFORM_LABELS[Platform(p)] + " "):
                return p
        holds = self.sched.held_platforms()
        return max(holds, key=lambda k: holds[k].get("since") or 0.0) if holds else ""

    # ================================================================ tray
    def _tray_activated(self, reason):
        # v0.17: a single click opens the window too (a double click may open it twice: harmless)
        if reason in (QSystemTrayIcon.DoubleClick, QSystemTrayIcon.Trigger):
            self._show_from_tray()

    def _show_from_tray(self, *a):
        # show() brings a maximized window back maximized (showNormal() used to un-maximize it on every tray
        # restore / balloon click); a minimized one returns to the state it had before
        if self.isMinimized():
            self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized)
        self.show()
        self.raise_()
        self.activateWindow()

    def _update_all_from_tray(self):
        """托盘「立即更新全部订阅」: every subscription that is not paused, queued like an automatic update; the batch
        ends with exactly one result balloon (v0.12: also when nothing new came, see mw_subscriptions)."""
        if not len(self.subs):
            self._tray_message("订阅更新", "还没有订阅：在任务列表里右键主页任务「加入订阅」，或打开工具栏「订阅更新」添加。")
            return
        active = [s for s in self.subs.items if not getattr(s, "paused", False)]
        if not active:
            self._tray_message("订阅更新", TRAY_PAUSED_ALL)
            return
        added, skipped = self.update_subscriptions(active, auto=True, tray=True)
        if not added:
            # why nothing was added (lifecycle-7): the notice bar says it too, but the tray user sees only this
            q = getattr(self, "_last_queue", None) or {}
            if q.get("readonly"):
                self._tray_message("订阅更新", "订阅列表只读：本次没有创建更新任务，解除占用并重新打开后再试。")
                return
            held = q.get("held") or {}
            duplicates = q.get("duplicates", skipped)
            parts = [f"{duplicates} 个已在队列中"] if duplicates else []
            if q.get("preparing"):
                parts.append(f"{q['preparing']} 个正在准备站点或已有检查，尚未加入任务")
            if q.get("not_added"):
                parts.append(f"{q['not_added']} 个未能加入任务，可查看本次更新详情")
            if q.get("backed_off"):
                parts.append(f"{q['backed_off']} 个连续失败的订阅暂缓重试")
            if held:
                parts.append(self._held_text(held).lstrip("，"))
            if q.get("gated"):                       # (v0.13: waiting for the first-login notice's choice)
                parts.append(self._gate_held_text(q["gated"]).lstrip("，"))
            if len(active) < len(self.subs):
                parts.append(f"{len(self.subs) - len(active)} 个已暂停")
            if parts == [f"{duplicates} 个已在队列中"] or not parts:
                self._tray_message("订阅更新", f"{skipped} 个订阅都已在队列中，没有新任务。")
            else:
                self._tray_message("订阅更新", "没有新任务：" + "；".join(parts) + "。")
                if held and self.s.tray_notify:      # a click on the balloon: 处理验证 (set after _tray_message)
                    self._tray_route = f"{TRAY_ROUTE_VERIFY}:{next(iter(held))}"

    def _balloon_clicked(self) -> None:
        """A click on a tray balloon: show the window, and for the 「N 条新作品」 balloon of an automatic
        subscription update (``_tray_route``) also open 已下载内容 on 新内容.  Qt does not say *which* balloon
        was clicked, so the route belongs to the latest one: every balloon resets it (``_tray_message``).
        v0.11: a batch with failed subscriptions opens the 订阅 window on 只看失败, a login alert 登录管理, a
        「需要人工验证」 hold 「处理验证」 for its platform."""
        route, self._tray_route = self._tray_route, None
        run_scope, self._tray_run_scope = getattr(self, "_tray_run_scope", None), None
        self._show_from_tray()
        if route == mw_subscriptions.TRAY_ROUTE_NEW:
            self._open_library_new()
        elif route == mw_subscriptions.TRAY_ROUTE_SUBS_FAILED:
            self._open_subscriptions(only_failed=True)
        elif route == mw_subscriptions.TRAY_ROUTE_LOGIN:
            self._open_login_manager()
        elif route == TRAY_ROUTE_ATTENTION:
            if run_scope is not None:
                scope, kind = run_scope
                self._show_run_scope(scope, kind)
            else:
                self._show_attention()
        elif route == TRAY_ROUTE_RUN and run_scope is not None:
            scope, kind = run_scope
            self._show_run_scope(scope, kind)
        elif route and route.startswith(TRAY_ROUTE_VERIFY + ":"):
            self._verify_from_notice(route.split(":", 1)[1])
        elif route and route.startswith(TRAY_ROUTE_FOLDER + ":"):
            folder = route.split(":", 1)[1]
            if not os.path.isdir(folder):
                folder = os.path.dirname(folder.rstrip("\\/")) or folder
            self._open_folder(folder)

    def _tray_message(self, title: str, text: str, force: bool = False) -> None:
        """Balloon notice; honours the 托盘气泡提示 setting unless ``force``.  A new balloon replaces the previous
        one, so whatever a click on that one would have done is forgotten (``_tray_route``)."""
        self._tray_route = None
        self._tray_run_scope = None
        if not (force or self.s.tray_notify):
            return
        try:
            self.tray.showMessage(title, text, QSystemTrayIcon.Information, 8000)
        except Exception:  # noqa: BLE001 - a notification must never break the UI
            pass

    def quit_app(self, force: bool = False):
        """退出 from the tray menu: really close (same confirmation / cleanup as the window's ×).

        ``force`` (``COZONE.exe --quit`` from a script / scheduled task): no confirmation box - running
        tasks are re-queued for the next start exactly as when the user confirms, and a script cannot click.
        While the confirmation box of an earlier call is open a second call does nothing (no stacked boxes)."""
        if self._quit_box_open:
            return
        self._quitting = True
        self._quit_force = bool(force)
        try:
            if not self.isVisible():
                self._show_from_tray()
            self.close()
        finally:
            self._quitting = False
            self._quit_force = False

    # ------------------------------------------------------------ v0.14 the exit with BT tasks (module docstring)
    def _long_running(self) -> int:
        """Running BT tasks."""
        return sum(1 for t in list(self.sched.tasks.values())
                   if t.status == RUNNING and t.spec.platform in LONG_PLATFORMS)

    def _quit_text(self) -> str:
        """The exit question: v0.13's, or - with torrents downloading - what happens to them."""
        n = self._long_running()
        if not n:
            return QUIT_TEXT
        text = QUIT_BT_TEXT.format(n=n, s=f"{float(EXIT_WAIT_S):g}") + "。"
        web = self.sched.running_count() - n
        if web > 0:
            text += QUIT_BT_WEB.format(n=web)
        return text + "\n确定退出吗？"

    def _save_long_tasks(self) -> float:
        """The exit is decided (``stop_long('exit')`` cannot be undone: nothing starts any more): every BT worker is
        asked to save its resume point, and the window waits until none is left or ``EXIT_WAIT_S`` passed - in an event
        loop without user input, with a wait cursor and 「正在保存 BT 续传点…」 (never 未响应).  Returns the seconds
        waited (0: there was no BT worker)."""
        sched = self.sched
        stop_long, alive = getattr(sched, "stop_long", None), getattr(sched, "long_alive", None)
        if not (callable(stop_long) and callable(alive)):
            return 0.0

        def left() -> int:
            try:
                return int(alive() or 0)
            except Exception:  # noqa: BLE001 - a broken count never holds the exit up
                return 0

        try:
            if not self._long_running() and left() <= 0:
                return 0.0
            stop_long("exit")
        except Exception:  # noqa: BLE001 - the exit goes on (shutdown() ends the workers)
            logging.getLogger("cozone.gui").exception("stop_long('exit')")
            return 0.0
        t0 = time.monotonic()
        limit = max(0.0, float(EXIT_WAIT_S))
        n = left()
        if n <= 0:
            return 0.0
        QApplication.setOverrideCursor(Qt.WaitCursor)
        self._exit_waiting = True
        loop = QEventLoop()
        timer = QTimer()
        timer.setInterval(EXIT_POLL_MS)

        def check() -> None:
            if left() <= 0 or time.monotonic() - t0 >= limit:
                loop.quit()

        timer.timeout.connect(check)
        try:
            # (v0.18: _selfcheck_timer = the self-check's heartbeat timer, when it has one)
            for name in ("_auto_timer", "_health_timer", "_daily_timer", "_status_timer", "_selfcheck_timer"):
                t = getattr(self, name, None)
                if t is not None:
                    t.stop()
            lab = getattr(self, "status_label", None)
            if lab is not None:
                lab.setText(EXIT_SAVING_TEXT)
            logging.getLogger("cozone.gui").info("退出：等待 %d 个 BT 下载进程保存续传点（最多 %g 秒）", n, limit)
            timer.start()
            loop.exec(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)
        finally:
            timer.stop()
            QApplication.restoreOverrideCursor()
            self._exit_waiting = False
        waited = time.monotonic() - t0
        logging.getLogger("cozone.gui").info("退出：等了 %.1f 秒，还有 %d 个 BT 下载进程", waited, left())
        return waited

    # ------------------------------------------------------------ v0.16 the session ends / an uncaught error
    def _session_end(self) -> None:
        """Windows is shutting down, restarting or logging off (``QGuiApplication.commitDataRequest``): the exit path
        may never run, so the task list, the cooldowns / waits, the platform pauses and the bulk checkpoint are saved
        now - quickly, without a question and without waiting for any thread.  Nothing stops: the shutdown may still
        be cancelled."""
        if getattr(self, "_exit_saved", False):
            return
        for step in (lambda: self._save_tasks(force=True), self._save_waits,
                     getattr(self, "_save_platform_pauses", None), getattr(self, "_checkpoint_bulk", None),
                     getattr(getattr(self, "notices", None), "flush", None)):
            if not callable(step):
                continue
            try:
                step()
            except Exception:  # noqa: BLE001 - save what can be saved
                logging.getLogger("cozone.gui").exception("关机前保存失败")
        logging.getLogger("cozone.gui").info("系统要关机 / 重启 / 注销：已保存任务列表、冷却和平台暂停")

    def _internal_error(self, summary: str, details: str = "") -> None:
        """An exception nobody caught (gui/app.py ``install_exception_hooks``, on the GUI thread): one persistent
        notice per kind of error with 「复制错误信息」 (paths of this PC left out) and 「打开日志文件夹」."""
        import hashlib

        sig = hashlib.sha1(str(summary).split(":", 1)[0].encode("utf-8", "replace")
                           + str(details)[-400:].encode("utf-8", "replace")).hexdigest()[:10]
        what = str(summary).split(":", 1)[0][:60] or "未知错误"

        def copy() -> None:
            from PySide6.QtGui import QGuiApplication

            from ..core.diagnostics import scrub_text
            try:
                text = scrub_text(str(details or summary))
            except Exception:  # noqa: BLE001
                text = str(summary)
            QGuiApplication.clipboard().setText(text)

        def folder() -> None:
            from PySide6.QtCore import QUrl
            from PySide6.QtGui import QDesktopServices

            from ..core.settings import logs_dir
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(logs_dir())))

        self.notify(INTERNAL_ERROR_TEXT.format(what=what), level="error", key=INTERNAL_ERROR_KEY.format(sig=sig),
                    actions=[(ACTION_COPY_ERROR, copy), (ACTION_LOG_FOLDER, folder)], counted=True)

    def _shutdown(self):
        """Cleanup shared by the normal close and the tray 退出.  After its save of the task list nothing writes
        tasks.json / the archive again (``_save_tasks``): a late change event of this window must not overwrite what
        the next instance -- an upgrade taking over right now -- has already read or written.  v0.17: every step on
        its own - one that raises is logged and never skips the scheduler's shutdown or the last save of the task
        list."""
        failed = []

        def step(name: str, fn) -> None:
            if not callable(fn):
                return
            try:
                fn()
            except Exception:  # noqa: BLE001 - the exit goes on: save what can be saved
                failed.append(name)
                logging.getLogger("cozone.gui").exception("退出时「%s」出错，继续退出", name)

        def timers() -> None:
            # (v0.18: and the self-check's heartbeat before the scheduler stops - it must not call that a hang)
            for name in ("_save_timer", "_auto_timer", "_health_timer", "_daily_timer", "_selfcheck_timer",
                         "_new_platforms_timer"):
                t = getattr(self, name, None)
                if t is not None:
                    t.stop()

        step("音乐与电子书", getattr(self, "_shutdown_collections", None))
        step("媒体嗅探", getattr(self, "_shutdown_media_capture", None))
        step("资源搜索与代理", getattr(self, "_shutdown_resource_search", None))
        step("界面动效", getattr(self, "_shutdown_motion", None))
        step("本次输入与目录检查", getattr(self, "_close_input_experience", None))
        step("本次队列操作", getattr(self, "_close_queue_control", None))
        step("下载结果检查", getattr(self, "_close_task_results", None))
        step("订阅更新检查", getattr(self, "_close_subscription_updates", None))
        step("停止批量下载", getattr(self, "_stop_bulk", None))
        step("定时器", timers)
        step("平台状态检查", self._stop_health_probe)
        step("调度器", self.sched.shutdown)
        step("批量检查点", getattr(self, "_checkpoint_bulk", None))
        step("任务列表", lambda: self._save_tasks(force=True))
        self._exit_saved = True                          # (the last write of tasks.json by this window)
        step("冷却和等待", self._save_waits)              # cooldowns / throttle / 暂停队列 for the next start
        # v0.16: a platform pause not saved yet (still on its way)
        step("平台暂停", getattr(self, "_save_platform_pauses", None))
        notices = getattr(self, "notices", None)
        step("通知历史", getattr(notices, "flush", None))
        step("已下载内容索引", lambda: self._indexer.stop() if self._indexer is not None else None)
        step("抖音服务", self._stop_dy_service)
        step("托盘图标", lambda: self.tray.hide())
        if failed:
            logging.getLogger("cozone.gui").warning("退出完成，出错的步骤：%s", "、".join(failed))

    def _stop_health_probe(self) -> None:
        t = self._health_thread
        if t is not None and t.isRunning():
            try:
                t.results_ready.disconnect(self._on_health_done)
            except (RuntimeError, TypeError):
                pass
            t.cancel()                                   # kills the probe workers; the thread ends on its own
            if not t.wait(mw_health.SHUTDOWN_PROBE_WAIT_MS):
                # still running (slow taskkill / cleanup): it must outlive this window rather than be
                # destroyed with it (qFatal "QThread: Destroyed while thread is still running")
                mw_health.orphan_thread(t)
                self._health_thread = None

    @staticmethod
    def _stop_dy_service() -> None:
        try:
            from ..engines import dy_service       # background Douyin browser service (optional module)
        except Exception:  # noqa: BLE001
            return
        dy_service.stop_service()

    # ------------------------------------------------------------ v0.17 the summary of a run (core/run_summary.py)
    def _run_tracker(self) -> "RS.RunTracker":
        tr = getattr(self, "_run_tracker_obj", None)
        if tr is None:
            tr = self._run_tracker_obj = RS.RunTracker()
        return tr

    def _run_note(self, kind: str, platform: str, mark="") -> None:
        """A platform event for the running summary (``run_summary.EVENT_KINDS``), once per ``mark``."""
        seen = self.__dict__.setdefault("_run_seen", set())
        k = (str(kind), str(platform), str(mark))
        if k in seen:
            return
        if len(seen) > 500:
            seen.clear()
        seen.add(k)
        self.__dict__.setdefault("_run_events", []).append((str(kind), str(platform)))

    def _run_observe(self, tasks=None, states=None):
        """Once a second (``_update_status``): the run of manual downloads that just ended gets its summary."""
        if getattr(self, "_exit_saved", False):
            return None
        events, self._run_events = list(self.__dict__.get("_run_events") or ()), []
        auto = getattr(self, "_auto_ids", None) or set()
        try:
            summary = self._run_tracker().observe(
                time.time(), list(self.sched.tasks.values()) if tasks is None else tasks, states or {}, events,
                queue_paused=bool(self.sched.paused), skip=lambda i: i in auto)
        except Exception:  # noqa: BLE001 - a summary must never break the status bar
            logging.getLogger("cozone.gui").exception("运行总结出错")
            return None
        if summary is not None:
            self._run_finished(summary)
        return summary

    def _run_finished(self, summary) -> None:
        """One notice (sticky while something needs the user, else RS.SUMMARY_TIMEOUT_MS) and - the window not in
        front, 托盘气泡提示 on - one balloon; a click opens 需要处理 only when it has actionable rows."""
        scope_for = getattr(self._run_tracker(), "scope_for", None)
        scope = scope_for(summary) if callable(scope_for) else None
        text = RS.scoped_text(summary, scope) if scope is not None else summary.text
        actions = []
        if summary.needs:
            callback = (lambda scope=scope: self._show_run_scope(scope, "attention")) if scope is not None else self._show_attention
            actions.append((RS.ACTION_ATTENTION.format(n=summary.needs), callback))
        if scope is not None and scope.waiting_ids:
            actions.append((f"查看本次未完成（{len(scope.waiting_ids)}）",
                            lambda scope=scope: self._show_run_scope(scope, "unfinished")))
        actions.append((RS.ACTION_OPEN_DIR, self._open_out_dir))
        self.notify(text, level="info", timeout_ms=0 if summary.needs or (scope is not None and scope.waiting_ids) else RS.SUMMARY_TIMEOUT_MS,
                    actions=actions, key=RS.SUMMARY_KEY, counted=False)
        front = self.isVisible() and not self.isMinimized() and self.isActiveWindow()
        if not front and self.s.tray_notify:
            body = text.split("：", 1)[1] if "：" in text else text
            title = "本次下载结果" if scope is not None and text.startswith("本次下载结果") else RS.TITLE
            self._tray_message(title, body)
            if scope is not None and (summary.needs or scope.waiting_ids):
                self._tray_route = TRAY_ROUTE_ATTENTION if summary.needs else TRAY_ROUTE_RUN
                self._tray_run_scope = (scope, "attention" if summary.needs else "unfinished")
            else:
                self._tray_route = TRAY_ROUTE_ATTENTION if summary.needs else None

    def _show_run_scope(self, scope, kind: str = "attention") -> None:
        """A historical summary never expands into another run's problems or new owners."""
        show_workspace = getattr(self, "set_workspace", None)
        if callable(show_workspace):
            show_workspace("downloads")
        if kind not in {"attention", "unfinished"}:
            return
        self._show_from_tray()
        self._clear_filter()
        refs = scope.attention_refs if kind == "attention" else scope.waiting_refs
        self.proxy.set_task_scope(refs, mode="unfinished" if kind == "unfinished" else "")
        if kind == "attention":
            self.status_facets.set_selection({"action"})
        self._current_run_scope = (scope, kind)
        self._refresh_run_scope_banner()
        if getattr(self, "_v3_enabled", False):
            page = getattr(self, "_v3_downloads", None)
            if page is not None:
                page._mirror_scope()
                if kind == "attention":
                    page.set_seg("attention")
                page.table.setFocus()
                return
        self.table.setFocus()

    def _refresh_run_scope_banner(self, *_args) -> None:
        current = getattr(self, "_current_run_scope", None)
        box = getattr(self, "run_scope_box", None)
        if box is not None:
            if current is None or getattr(self.proxy, "task_scope", None) is None:
                box.hide()
            else:
                scope, kind = current
                total = len(scope.attention_ids if kind == "attention" else scope.waiting_ids)
                count = self.proxy.rowCount()
                label = "本次需要处理" if kind == "attention" else "本次未完成"
                suffix = f"当前显示 {count} / 原 {total} 项" if count else f"原 {total} 项已处理、移除或不在当前筛选中"
                self.run_scope_label.setText(f"{label} · {suffix}")
                box.show()
        if getattr(self, "_v3_enabled", False):
            page = getattr(self, "_v3_downloads", None)
            if page is not None and hasattr(page, "refresh_scope_banner"):
                page.refresh_scope_banner()

    def _clear_run_scope_banner(self) -> None:
        self._current_run_scope = None
        box = getattr(self, "run_scope_box", None)
        if box is not None:
            box.hide()
        if getattr(self, "_v3_enabled", False):
            page = getattr(self, "_v3_downloads", None)
            if page is not None and hasattr(page, "refresh_scope_banner"):
                page.refresh_scope_banner()

    def _clear_run_scope(self) -> None:
        self._clear_filter()

    def closeEvent(self, e):
        # × with 「最小化到托盘」on: keep running in the background (the tray menu's 退出 really quits)
        if self.s.minimize_to_tray and not self._quitting and self._tray_available():
            app = QApplication.instance()
            if app is not None:
                app.setQuitOnLastWindowClosed(False)
            if not self.tray.isVisible():
                self.tray.show()
            self.hide()
            if not self._tray_hint_shown:
                self._tray_hint_shown = True
                self._tray_message("COZONE", TRAY_HIDDEN_HINT + TRAY_RESTORE_HINT, force=True)
            e.ignore()
            return
        if getattr(self, "_exit_waiting", False):
            e.ignore()                          # (the exit is under way: a second close / --quit waits for it)
            return
        if self.sched.running_count() and not (self._quitting and self._quit_force):
            self._quit_box_open = True
            try:
                r = QMessageBox.question(self, "退出", self._quit_text())
            finally:
                self._quit_box_open = False
            if r != QMessageBox.Yes:
                e.ignore()
                return
        self._save_long_tasks()                 # v0.14: the BT resume points (the exit is decided now)
        self._shutdown()
        e.accept()
        app = QApplication.instance()
        if app is not None and not app.quitOnLastWindowClosed():
            app.quit()      # the window may have been hidden to the tray: nothing else would end the event loop
