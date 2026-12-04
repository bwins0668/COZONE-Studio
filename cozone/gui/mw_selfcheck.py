"""MainWindow part: what the window tells about its own files and its scheduler loop (v0.17, contract C8).

:class:`SelfCheckMixin` owns five hooks, defined only here (``MainWindow``'s class body and the other mixins never
define them - a second definition earlier in the MRO would hide this one):

* ``_selfcheck_startup()``: first start-up hook (before ``_safety_startup``): what the files said when they were read
  - settings.json restored from its backup or held by another program (``Settings.load_recovered``), a damaged
  login_guard.json;
* ``_on_sched_health(state, text)``: ``Scheduler.on_health`` through ``Bridge.health`` (GUI thread); ``state`` is
  ``'loop_error'`` or ``'ok'``;
* ``_write_failed(what, exc)``: a file could not be written; ``what`` is ``'tasks'`` (tasks.json, ``_save_tasks``) or
  ``'settings'`` (settings.json);
* ``_write_ok(what)``: that file was written again;
* v0.18 (contract C7) ``_waits_unread(source)``: scheduler_state.json could not be used at the start
  (``mw_tasks._load_waits``; ``source`` one of :data:`WAITS_UNREAD_SOURCES`: 'locked' held by another program, 'none'
  damaged without a usable backup).  As delivered it only logs; the scheduler group adds the notice.

What they tell (v0.17):

* settings.json read from its backup: 「设置文件损坏，已从 11-12 04:10 的备份恢复（坏文件另存为 settings.json.bad）」
  (``SETTINGS_FROM_BAK``; a missing file: ``SETTINGS_FROM_BAK_MISSING``); held by another program but read from its
  backup: ``settings.SETTINGS_LOCKED`` (stays, key ``SETTINGS_LOCKED_KEY``).  Damaged without a backup is told by
  ``main_window._report_settings_errors`` (v0.16's line) and held by ``_hold_unread_settings``: nothing more here.
* login_guard.json damaged: ``GUARD_DAMAGED`` stays (key ``verify:instagram``) with 「确认并继续」, which releases the
  holds the damage put (``login_guard.release`` + ``Scheduler.release_verify``); held by another program:
  ``GUARD_LOCKED``.
* settings.json not saved: ``SETTINGS_WRITE_FAILED`` once per run of failures; tasks.json not saved 3 times in a row
  (``durable.WriteHealth``): ``TASKS_WRITE_FAILED`` stays, with 「打开文件夹」, and goes at the next save that works.
* the scheduler loop keeps failing: ``LOOP_FAILED`` stays until it works again.

One more step is complete as delivered, because it must act before anything can start: ``_hold_unread_settings()``,
called by ``MainWindow.__init__`` right before the task list comes back.  When nothing of settings.json could be used
(``Settings.defaults_only()``: damaged without a usable backup, or held by another program without a backup) the
values in memory are the defaults - the download dir too - so the queue is paused whatever started the program, with
a notice that stays (``SETTINGS_RESET`` / ``SETTINGS_UNREAD``, key ``SETTINGS_LOCKED_KEY``).
``mw_tasks._restore_tasks`` and ``mw_bulk._init_bulk`` ask ``_settings_unread()`` and resume nothing.
"""
from __future__ import annotations

import logging
import threading
import time

from ..core import durable as _durable
from ..core import login_guard as _guard
from ..core import settings as _settings

_log = logging.getLogger("cozone.gui")
HEALTH_STATES = ("loop_error", "ok")        # Scheduler.on_health states
WRITE_KINDS = ("tasks", "settings")         # what _write_failed / _write_ok are told about
WAITS_UNREAD_SOURCES = ("locked", "none")   # v0.18: the durable.read_json sources _waits_unread is told about
# the notice about a settings.json that could not be used as it is (an important notice: it stays).  One key for
# every case: held by another program and read from the backup (``settings.SETTINGS_LOCKED``, told by
# ``_selfcheck_startup``); held and not read at all, or damaged without a usable backup (the two below: the settings
# in memory are the defaults and the queue is paused)
SETTINGS_LOCKED_KEY = "local:settings-locked"
SETTINGS_UNREAD = ("设置文件被其他程序占用，也没有可用的备份：本次按默认设置运行（下载目录是 {out}），队列已暂停。关闭占用它的程序后重启，再继续下载")
SETTINGS_RESET = ("设置文件损坏，也没有可用的备份：已恢复全部默认设置（下载目录是 {out}），队列已暂停。"
                  "先到「设置」把下载目录等改回原来的，再点「继续队列」")
SETTINGS_FROM_BAK = "设置文件损坏，已从 {at} 的备份恢复（坏文件另存为 {aside}）"
SETTINGS_FROM_BAK_MISSING = "设置文件不见了，已从 {at} 的备份恢复"
SETTINGS_BAK_KEY = "local:settings-bak"
SETTINGS_BAK_TIMEOUT_MS = 20000
GUARD_DAMAGED = "验证状态文件损坏，已先暂停 {names} 带登录的任务；确认账号没事后点「确认并继续」"
GUARD_RELEASE = "确认并继续"
GUARD_KEY = "verify:instagram"
GUARD_LOCKED = "验证状态文件被其他程序占用，已暂停备份中需验证平台及 Instagram 的带登录任务，释放文件后自动重读"
GUARD_LOCKED_KEY = "local:guard-locked"
SETTINGS_WRITE_FAILED = "设置没能保存（文件被占用或磁盘已满）：{why}"
SETTINGS_WRITE_KEY = "local:settings-write"
SETTINGS_WRITE_TIMEOUT_MS = 15000
TASKS_WRITE_FAILED = "任务列表无法保存：{why}"
TASKS_WRITE_KEY = "local:tasks-write"
OPEN_FOLDER = "打开文件夹"
WRITE_THRESHOLD = 3                         # tasks.json failures in a row before the notice
LOOP_FAILED = "下载队列调度出错，可能已经停止：{line}（详情见 logs\\scheduler.log）"
LOOP_KEY = "local:scheduler-loop"
HEARTBEAT_KEY = "local:scheduler-stalled"
HEARTBEAT_FAILED = "下载队列调度没有响应，可能已经停止（详情见 logs\\scheduler.log）"
WAITS_KEY = "local:waits-unread"
WAITS_UNREAD = ("调度状态文件暂时读不了：Instagram 先冷却 30 分钟，"
                "免得在不知道上次冷却的情况下连着请求；上次是否暂停队列也未知，正在后台重读")


def _when(t) -> str:
    """「11-12 04:10」 of a time (the backup's), '' without one."""
    try:
        return time.strftime("%m-%d %H:%M", time.localtime(float(t)))
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def _label(p: str) -> str:
    return _guard._label(p)


class SelfCheckMixin:
    """Start-up self check, scheduler loop health and write failures of the window's own files."""

    def _settings_unread(self) -> bool:
        """The settings in memory are only the defaults (``Settings.defaults_only()``: settings.json was damaged without
        a usable backup, or held by another program without one): this run resumes nothing by itself."""
        try:
            return bool(self.s.defaults_only())
        except Exception:  # noqa: BLE001 - a settings object without the check is an ordinary one
            return False

    def _hold_unread_settings(self) -> bool:
        """Before the task list comes back: with settings that are only the defaults (``_settings_unread``) nothing
        may start by itself - the queue is paused, an unattended start and a takeover included, and a notice that
        stays says why (a start hidden in the tray says it in the one balloon of ``show_initial``).  True when the
        queue was held."""
        if not self._settings_unread():
            return False
        locked = bool(getattr(self.s, "read_only", False))
        _log.warning("settings.json %s且没有可用的备份：本次按默认设置运行，队列已暂停",
                     "被其他程序占用" if locked else "损坏")
        self._set_paused(True)
        text = (SETTINGS_UNREAD if locked else SETTINGS_RESET).format(out=self.s.out_dir)
        self.notify(text, level="warn", key=SETTINGS_LOCKED_KEY)
        if getattr(self, "start_hidden", False):
            self._pending_restore = (text, None)
        return True

    def _selfcheck_startup(self) -> None:
        """Once after start-up, before the other start-up hooks: how settings.json and login_guard.json were read."""
        told = 0
        for step in (self._selfcheck_settings, self._selfcheck_guard):
            try:
                told += bool(step())
            except Exception:  # noqa: BLE001 - a self check must never stop the start
                _log.exception("启动自检出错")
        if not told:
            _log.debug("启动自检：没有需要提示的问题")
        from PySide6.QtCore import QObject, QTimer

        if isinstance(self, QObject) and not getattr(self, "_selfcheck_timer", None):
            self._selfcheck_timer = QTimer(self, interval=1000, timeout=self._selfcheck_pulse)
            self._selfcheck_timer.start()

    def _selfcheck_pulse(self) -> None:
        if getattr(self, "_exit_saved", False) or getattr(self.sched, "stopped", False):
            return
        last = getattr(self.sched, "last_pass_at", None)
        if last is not None and time.monotonic() - last > 60:
            if not getattr(self, "_heartbeat_told", False):
                self._heartbeat_told = True
                self.notify(HEARTBEAT_FAILED, level="error", key=HEARTBEAT_KEY)
        elif getattr(self, "_heartbeat_told", False):
            self._heartbeat_told = False
            self.notices.drop(HEARTBEAT_KEY)
        self._selfcheck_waits_retry()

    def _selfcheck_waits_retry(self) -> None:
        pending = getattr(self, "_waits_retry", None)
        if not pending:
            return
        result = pending.pop("result", None)
        if result is not None:
            if result.source in ("main", "bak") and isinstance(result.data, dict):
                self.sched.import_waits(result.data, source=result.source)
                self._saved_waits = result.data
                if result.data.get("paused"):
                    self._set_paused(True)
                self._waits_retry = None
                save = getattr(self, "_save_waits", None)
                if save is not None:
                    save()
                self.notices.drop(WAITS_KEY)
                self.notify("已重新读到上次的调度状态：冷却和等待已接手", timeout_ms=10_000, key=WAITS_KEY)
                return
            if pending["tries"] >= 3:
                self._waits_retry = None
                return
        thread = pending.get("thread")
        if (thread is not None and thread.is_alive()) or time.monotonic() < pending["due"]:
            return
        if pending["tries"] >= 3:
            self._waits_retry = None
            return
        pending["tries"] += 1
        pending["due"] = time.monotonic() + 3.0

        def read():
            pending["result"] = _durable.read_json(_settings.scheduler_state_file(), expect=dict,
                                                   retries=0, max_wait=0)

        pending["thread"] = threading.Thread(target=read, daemon=True, name="waits-recovery")
        pending["thread"].start()

    def _selfcheck_settings(self) -> bool:
        """settings.json came from its backup, or another program holds it (and its backup was read)."""
        r = getattr(self.s, "load_recovered", None)
        if not isinstance(r, dict):
            return False
        if getattr(self.s, "_unpreserved_damage", False):
            self.notify("损坏的设置文件未能另存，本次只读；释放文件后重启，原文件不会被覆盖",
                        level="warn", key=SETTINGS_LOCKED_KEY)
            return True
        source = r.get("source")
        if source == "bak":
            aside = str(r.get("aside") or "")
            at = _when(r.get("at")) or "较早"
            text = (SETTINGS_FROM_BAK.format(at=at, aside=aside) if aside
                    else SETTINGS_FROM_BAK_MISSING.format(at=at))
            self.notify(text, level="warn", timeout_ms=SETTINGS_BAK_TIMEOUT_MS, key=SETTINGS_BAK_KEY)
            return True
        if source == "locked" and r.get("at") is not None:
            # (held without a backup: _hold_unread_settings has told it already)
            self.notify(_settings.SETTINGS_LOCKED, level="warn", key=SETTINGS_LOCKED_KEY)
            return True
        return False

    def _selfcheck_guard(self) -> bool:
        """login_guard.json was damaged (its holds were put on the safe side) or another program holds it."""
        report = _guard.damage_report()
        if report:
            current = _guard.all_held()
            platforms = [p for p in report.get("platforms") or () if p in current]
            added = {p: current[p] for p in report.get("added") or ()
                     if p in current and current[p].get("reason") == _guard.DAMAGED_REASON}
            real = [p for p in platforms if p not in added]
            names = "、".join(_label(p) for p in added)
            text = GUARD_DAMAGED.format(names=names) if added else "验证状态文件损坏，已保留原有的账号验证保持"
            if real:
                text += "；" + "、".join(_label(p) for p in real) + " 原有验证仍需在登录管理处理"
            self.notify(text, level="warn", key=GUARD_KEY, tray=True,
                        actions=[(GUARD_RELEASE, lambda ps=added: self._selfcheck_release(ps))] if added else [])
            return True
        if _guard.is_locked():
            self.notify(GUARD_LOCKED, level="warn", key=GUARD_LOCKED_KEY)
            return True
        return False

    def _selfcheck_release(self, platforms) -> None:
        """「确认并继续」 of the damaged-guard notice: the holds it put go, the waiting tasks start."""
        remaining = []
        real = []
        expected = platforms if isinstance(platforms, dict) else {}
        for p in platforms:
            try:
                _guard.release_damage(p, expected.get(p))
                self.sched.refresh_verify_gates()
                current = _guard.held(p)
                if current is not None and current.get("reason") == _guard.DAMAGED_REASON:
                    remaining.append(p)
                elif current is not None:
                    real.append(p)
            except Exception:  # noqa: BLE001
                _log.exception("解除 %s 的验证保持出错", p)
                remaining.append(p)
        if remaining:
            retry = {p: entry for p in remaining if (entry := _guard.held(p)) is not None
                     and entry.get("reason") == _guard.DAMAGED_REASON}
            self.notify("临时账号保护尚未解除，文件被占用或验证状态已变化；请检查后再次确认",
                        level="warn", key=GUARD_KEY,
                        actions=[(GUARD_RELEASE, lambda ps=retry: self._selfcheck_release(ps))])
            return
        real = sorted(set(real) | {p for p, entry in _guard.all_held().items()
                                   if entry.get("reason") != _guard.DAMAGED_REASON})
        if real:
            names = "、".join(_label(p) for p in real)
            self.notify(f"{names} 当前有真实的账号验证保持，已保留；请在登录管理完成验证", level="warn", key=GUARD_KEY)
            return
        self.notices.drop(GUARD_KEY)
        _log.info("验证状态文件损坏后的暂停已由用户确认解除：%s", "、".join(platforms))

    def _on_sched_health(self, state: str, text: str) -> None:
        """``Bridge.health`` (GUI thread): the scheduler loop keeps failing (``'loop_error'``, ``text`` = its last
        error line) or runs again (``'ok'``)."""
        if state == "ok":
            _log.info("下载队列调度恢复正常")
            if hasattr(self, "notices"):
                self.notices.drop(LOOP_KEY)
            return
        _log.warning("下载队列调度出错（%s）：%s", state, text)
        line = " ".join(str(text or "").split())[:200] or "未知错误"
        if hasattr(self, "notify"):
            self.notify(LOOP_FAILED.format(line=line), level="error", key=LOOP_KEY)

    def _waits_unread(self, source: str) -> None:
        """v0.18 (contract C7): ``mw_tasks._load_waits`` could not use scheduler_state.json at the start - ``source``
        'locked' (another program holds it: left as it is) or 'none' (damaged and set aside, no usable backup), so the
        cooldowns and waits of the last run are unknown.  As delivered: logged only."""
        _log.warning("调度状态文件 scheduler_state.json 读不出（%s）：上次的冷却和等待没有接手", source)
        self._waits_retry = {"tries": 0, "due": time.monotonic(), "thread": None}
        if hasattr(self, "notify"):
            conservative = bool(getattr(self.sched, "_unread_wait_until", 0.0))
            text = WAITS_UNREAD if conservative else "调度状态文件被占用：先使用可用备份，正在后台重读原文件"
            self.notify(text, level="warn", key=WAITS_KEY,
                        actions=[("立即继续", self._selfcheck_waits_continue)] if conservative else [])

    def _selfcheck_waits_continue(self) -> None:
        self._waits_retry = None
        self.sched.release_unread_waits()
        self.notices.drop(WAITS_KEY)

    def _selfcheck_health(self) -> _durable.WriteHealth:
        h = getattr(self, "_write_health", None)
        if h is None:
            h = self._write_health = _durable.WriteHealth(WRITE_THRESHOLD)
        return h

    def _write_failed(self, what: str, exc: BaseException | None) -> None:
        """Writing ``what`` (:data:`WRITE_KINDS`) failed with ``exc``; the caller goes on and tries again later.
        settings: told once per run of failures; tasks: told (to stay) at the third failure in a row."""
        _log.warning("写入 %s 失败：%s", what, exc)
        health = self._selfcheck_health()
        told = health.record(what, False, exc)
        if not hasattr(self, "notify"):
            return
        if what == "settings":
            if health.failures(what) != 1:
                return
            if str(exc or "") == _settings.SETTINGS_LOCKED:
                self.notify(_settings.SETTINGS_LOCKED, level="warn", key=SETTINGS_LOCKED_KEY)
            else:
                self.notify(SETTINGS_WRITE_FAILED.format(why=_durable.describe(exc)), level="warn",
                            timeout_ms=SETTINGS_WRITE_TIMEOUT_MS, key=SETTINGS_WRITE_KEY)
        elif what == "tasks" and told is not None:
            self.notify(TASKS_WRITE_FAILED.format(why=told), level="error", key=TASKS_WRITE_KEY,
                        actions=[(OPEN_FOLDER, self._selfcheck_open_app_dir)])

    def _write_ok(self, what: str) -> None:
        """``what`` (:data:`WRITE_KINDS`) was written: a notice about its failures goes."""
        _log.debug("写入 %s 成功", what)
        health = self._selfcheck_health()
        was = health.failures(what)
        back = health.record(what, True)
        if not hasattr(self, "notices"):
            return
        if what == "tasks" and back == "ok":
            self.notices.drop(TASKS_WRITE_KEY)
            _log.info("任务列表又能保存了")
        elif what == "settings" and was:
            self.notices.drop(SETTINGS_WRITE_KEY)

    def _selfcheck_open_app_dir(self) -> None:
        """「打开文件夹」: the folder of tasks.json / settings.json in Explorer."""
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices

        QDesktopServices.openUrl(QUrl.fromLocalFile(str(_settings.app_dir())))
