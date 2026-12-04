"""MainWindow part: login and platform safety (v0.16, contract C11).

The five hooks below are called by the other parts of the window; each is a documented no-op here and gets its real
behaviour in the login / platform-safety work:

* ``_login_actions(sel)``: the entries put at the top of the task context menu (e.g. 「登录 Instagram 并重试」,
  「在登录管理里完成验证」) - called by ``mw_tasks._context_menu`` (the menu takes ownership of the actions).
* ``_safety_watch(st)``: sees every task change (``mw_tasks._on_task_changed``), e.g. to merge the login notices of
  one platform into one.
* ``_on_platform_state(platform)``: a platform was paused / resumed, or a cooldown / rest began (the scheduler's
  ``on_platform_state``, delivered on the GUI thread by the main window).
* ``_login_saved(platform)``: the login window saved a login for ``platform``.
* ``_safety_startup()``: once after start-up.

v0.16 (G4) behaviour:

* A task that needs the user's login (需要登录, 匿名访问受限, 登录已失效) offers 「登录 <平台> 并重试」 as the first
  entry of its context menu; one that needs a verification (需要验证 / challenge) 「在登录管理里完成验证」 while its
  platform is held (「验证已完成，重试」 once the hold was lifted elsewhere).  The
  tasks of one platform that wait for a login share one persistent notice with the same button (key
  ``login:<platform>``, the one the subscription batches' login alert uses too); results restored from the last run
  are only tracked (no notice).
* After a login was saved (``_login_saved``): 「<平台> 已登录 · 重试 N 个等待登录的任务」 with 「重试 N 个」, which
  retries exactly those tasks.
* An automatic pause (reason ``soft_block``) gets a persistent notice with 「继续本平台」, also for a pause taken over
  from the last run (key ``platform:<platform>``, an important notice); a cooldown gets one until it ends (key
  ``cool:<platform>``, a routine one: it ends by itself) - a soft block's worded from the scheduler's record
  (``Scheduler.soft_blocks``: where it happened), and 「继续本平台」 while it still runs says until when.  A rest
  (Instagram 节奏) gets none: the platform chip's badge shows it.
* 「我使用的平台」: ``_platform_scope`` (what the platform lists show), ``_probe_platforms`` (what the daily probe
  tests: never Instagram) and a one-time hint after an upgrade (``last_seen_version``).
"""
from __future__ import annotations

import logging
import time

from PySide6.QtCore import QTimer
from PySide6.QtGui import QAction

from .. import __version__
from ..core import platforms as PF
from ..core.errors import section_where
from ..core.probe_urls import PLATFORMS as PROBE_PLATFORMS
from ..core.scheduler import DONE, FAILED, NEED_LOGIN, NEED_VERIFY, QUEUED
from ..core.settings import LOGIN_PLATFORMS, cookies_dir

_log = logging.getLogger("cozone.gui")

ACTION_LOGIN_RETRY = "登录 {label} 并重试"
ACTION_VERIFY_IN_MANAGER = "在登录管理里完成验证"
ACTION_VERIFIED_RETRY = "验证已完成，重试"
ACTION_RESUME_PLATFORM = "继续本平台"
ACTION_RETRY_N = "重试 {n} 个"
ACTION_MY_PLATFORMS = "去设置"
LOGIN_TIP = "打开 {label} 的登录窗口；保存登录后，自动重试 {label} 等待登录的任务"
VERIFY_TIP = "打开「登录管理」：在 {label} 一行点「处理验证」，完成验证后暂停的任务自动继续"
VERIFIED_TIP = "{label} 的验证已经处理过了（带登录的任务不再暂停）：重新排队所选的需要验证的任务"
VERIFIED_RETRIED = "已重试 {n} 个 {label} 任务（验证已完成）"
LOGIN_KEY = "login:{p}"
PLATFORM_KEY = "platform:{p}"           # the automatic pause (an important notice: core.notify_policy)
COOL_KEY = "cool:{p}"                   # a cooldown: it ends by itself (a routine notice, never in the way)
HINT_KEY = "hint:my-platforms"
LOGIN_NEEDED = "{n} 个 {label} 任务需要登录"
LOGIN_ANON = "{n} 个 {label} 任务需要登录：{label} 在你的网络上不登录就下不了"
LOGIN_EXPIRED = "{n} 个 {label} 任务需要重新登录：{label} 的登录已失效"
LOGIN_SAVED = "{label} 已登录 · 重试 {n} 个等待登录的任务"
RETRIED = "已重试 {n} 个 {label} 任务（带上新的登录）"
PAUSE_SOFT = "{label} 把请求跳回了首页（通常是请求太频繁）。已暂停 {label}，排队的 {n} 个任务不会开始"
PAUSE_SOFT_NONE = "{label} 把请求跳回了首页（通常是请求太频繁）。已暂停 {label}，之后加入的 {label} 任务不会开始"
# (the scheduler's soft-block record says where: 「读取 Reels 时」 / 「读取帖子时」)
COOL_SOFT = "{label} 把请求跳回了首页（{where}；通常是请求太频繁），冷却到 {until}"
COOL_PLAIN = "{label} 暂时限流，冷却到 {until}"
COOL_WAITING = "；排队的 {n} 个任务到时自动开始"
COOL_PAUSED = "；队列处于暂停状态：点「继续队列」后，排队的 {n} 个任务到时自动开始"     # (暂停队列 is on)
COOL_NONE = "；在这之前不会开始新的 {label} 任务"
RESUMED = "已继续 {label}"
RESUMED_N = "已继续 {label}，{n} 个任务重新排队"
RESUMED_QUEUE_PAUSED = "（队列处于暂停状态，点「继续队列」才会开始）"
RESUMED_COOLING = "；还在冷却，{until} 后自动开始"           # (「继续本平台」 while the platform still cools down)
RESUMED_COOLING_PAUSED = "；还在冷却到 {until}，队列处于暂停状态：点「继续队列」后到时自动开始"
RESUMED_COOLING_NONE = "；还在冷却，{until} 之前不会开始新的 {label} 任务"
MY_PLATFORMS_HINT = ("「我使用的平台」：设置、登录管理、Cookie 状态和平台状态里只显示 {names}（按你的任务、订阅、登录和"
                     "已下载内容自动选出），其余 {hidden} 个平台收在「显示全部平台」里；每天的平台探测也只测这几个，"
                     "不会自动探测 Instagram。没选的平台的链接照样能下载")
HINT_RETRY_MS = 60_000              # the bar shows another notice: the hint waits that long (at most HINT_TRIES times)
HINT_TRIES = 3                      # v0.17: told after 3 minutes at most (it lands in the history)
NEW_PLATFORMS_RETRY_MS = 60_000     # low priority: never displace a user's feedback or an unresolved action
NEW_PLATFORMS_DISPLAY_MS = 12_000
NOTICE_DELAY_MS = 150               # task changes come in bursts: the login notices follow once per burst
LOGIN_KINDS = ("login", "anon", "expired")
BLOCKS_SHOWN = ("paused", "held", "cooldown", "rest")      # never hidden from the platform lists


def login_kind(st) -> str:
    """Why the finished task ``st`` waits for the user (display only): 'login' (需要登录), 'anon' (匿名访问受限: no
    login on a platform that walls anonymous visitors off), 'expired' (登录已失效), 'verify' (需要验证), '' (nothing:
    also every unfinished or cancelled task and the platforms without a login)."""
    if st.spec.platform not in LOGIN_PLATFORMS or st.status not in (FAILED, NEED_LOGIN, NEED_VERIFY, DONE):
        return ""
    reason = str(getattr(st, "error_reason", "") or "")
    problem = st.login_problem
    if reason == "challenge" or problem == NEED_VERIFY:
        return "verify"
    if reason == "anon_refused":
        return "anon"
    if reason == "login_expired":
        return "expired"
    return "login" if problem == NEED_LOGIN else ""


def _login_signature(st) -> tuple:
    """One completed result, so a later attempt or a changed protection never inherits a UI suppression."""
    return st.status, st.ended, st.error_kind, st.error_reason, st.message


def _clock_text(t: float, now: float | None = None) -> str:
    try:
        from ..core.task_display import clock_text

        return clock_text(t, now)
    except Exception:  # noqa: BLE001 - a notice text never fails
        return time.strftime("%H:%M", time.localtime(t))


class SafetyMixin:
    """Login and platform safety hooks of the main window (module docstring)."""

    # ------------------------------------------------------------ state (created on first use)
    def _safety(self) -> dict:
        d = self.__dict__.get("_safety_state")
        if d is None:
            d = self.__dict__["_safety_state"] = {
                "seen": {},          # task id -> (platform, login_kind) of the tasks waiting for the user
                "dirty": {},         # platform -> a task ended this run (notice due) since the last refresh
                "shown": {},         # platform -> (mode, ids, text) of its login notice
                "saved_at": {},      # platform -> when a login was saved while tasks waited
                "platform": {},      # platform -> what its platform notice shows: ('pause', n) / ('cool', until)
                "timers": {},        # platform -> QTimer that looks again when its cooldown ends
                "retry_now": "",     # 「登录 … 并重试」 retries by itself once the window closes
            }
        return d

    # ------------------------------------------------------------ context menu (mw_tasks._context_menu)
    def _login_actions(self, sel) -> list:
        """The first entries of the context menu of the selected tasks ``sel``: 「登录 <平台> 并重试」 when one of them
        waits for a login, 「在登录管理里完成验证」 when one needs a verification (the kind of the first such row comes
        first).  Parentless QActions: the menu takes them."""
        firsts: dict[str, str] = {}
        for t in sel or ():
            try:
                kind = login_kind(t)
            except Exception:  # noqa: BLE001 - a broken row offers nothing
                continue
            group = "verify" if kind == "verify" else ("login" if kind else "")
            if group and group not in firsts:
                firsts[group] = t.spec.platform
        held = set()
        if "verify" in firsts:
            try:
                held = set(self.sched.held_platforms())
            except Exception:  # noqa: BLE001 - a broken guard file: as if held (登录管理 says the rest)
                held = {firsts["verify"]}
        out = []
        for group, p in firsts.items():
            label = PF.label(p)
            if group == "login":
                a = QAction(ACTION_LOGIN_RETRY.format(label=label))
                a.setToolTip(LOGIN_TIP.format(label=label))
                a.triggered.connect(lambda _=False, p=p, sel=list(sel): self._login_retry(p, sel))
            elif p in held:
                a = QAction(ACTION_VERIFY_IN_MANAGER)
                a.setToolTip(VERIFY_TIP.format(label=label))
                a.triggered.connect(lambda _=False: self._open_login_manager())
            else:
                # the hold was lifted already (处理验证 of another task, a new login): 登录管理 has nothing left to do
                a = QAction(ACTION_VERIFIED_RETRY)
                a.setToolTip(VERIFIED_TIP.format(label=label))
                a.triggered.connect(lambda _=False, p=p, sel=list(sel): self._retry_verified(p, sel))
            out.append(a)
        return out

    def _retry_verified(self, platform: str, sel) -> int:
        """「验证已完成，重试」: the selected tasks of ``platform`` that stopped for a verification queue again (the
        current download folder, proxy and login).  Returns how many."""
        n = 0
        for t in sel or ():
            try:
                if t.spec.platform != platform or login_kind(t) != "verify" or t.id not in self.sched.tasks:
                    continue
                self._refresh_spec(t.spec)
                self.sched.retry(t.id)
                n += 1
            except Exception:  # noqa: BLE001 - one task must not stop the others
                _log.exception("重试任务失败")
        if n:
            self.notify(VERIFIED_RETRIED.format(n=n, label=PF.label(platform)), timeout_ms=6000)
        self._update_status()
        return n

    def _login_retry(self, platform: str, sel=None) -> int:
        """「登录 <平台> 并重试」: the platform's login window; once a login was saved there, the tasks of ``platform``
        that wait for a login (and those of ``sel``) are retried.  Returns how many (-1: closed without saving)."""
        if platform not in LOGIN_PLATFORMS:
            return 0
        from .login_dialog import LoginBrowser

        state = self._safety()
        state["retry_now"] = platform
        try:
            dlg = LoginBrowser(platform, self, self.s)
            ok = dlg.exec()
            dlg.deleteLater()
        finally:
            state["retry_now"] = ""
        if not ok:
            return -1
        # (counted now: a task that ended needing a login while the window was open is retried too)
        ids = [t.id for t in self._login_waiting(platform)]
        ids += [t.id for t in sel or () if t.spec.platform == platform and login_kind(t) in LOGIN_KINDS
                and t.id not in ids]
        return self._retry_login_tasks(platform, ids)

    def _retry_login_tasks(self, platform: str, ids) -> int:
        """Retry the tasks ``ids`` of ``platform`` (current download folder, proxy and the new login) - only those
        still finished; the login notice of the platform goes."""
        n = 0
        for i in ids:
            t = self.sched.tasks.get(i)
            if t is None or t.spec.platform != platform or t.status not in (FAILED, NEED_LOGIN, NEED_VERIFY, DONE):
                continue
            try:
                self._refresh_spec(t.spec)
                self.sched.retry(t.id)
                n += 1
            except Exception:  # noqa: BLE001 - one task must not stop the others
                _log.exception("重试任务失败")
        state = self._safety()
        state["saved_at"].pop(platform, None)
        state["shown"].pop(platform, None)
        key = LOGIN_KEY.format(p=platform)
        self.notices.drop(key)
        if n:
            self.notify(RETRIED.format(n=n, label=PF.label(platform)), timeout_ms=6000, key=key, counted=False)
        self._update_status()
        return n

    # ------------------------------------------------------------ every task change (mw_tasks._on_task_changed)
    def _safety_watch(self, st) -> None:
        """Track the tasks that wait for the user's login / verification; their platform's notice follows (once per
        burst of changes).  Cheap when nothing changed for ``st``."""
        try:
            kind = login_kind(st)
            p = st.spec.platform
        except Exception:  # noqa: BLE001
            return
        state = self._safety()
        now_v = (p, kind) if kind else None
        prev = state["seen"].get(st.id)
        if prev == now_v:
            return
        if now_v is None:
            state["seen"].pop(st.id, None)
        else:
            state["seen"][st.id] = now_v
        fresh = False
        if kind in LOGIN_KINDS:
            ended = float(st.ended or 0.0)
            fresh = ended >= float(getattr(self, "_started_at", 0.0) or 0.0) - 1.0
            saved = state["saved_at"].get(p)
            if saved is not None and ended > saved:
                state["saved_at"].pop(p, None)          # it failed after the new login: the login did not help
        for q in {x[0] for x in (prev, now_v) if x}:
            state["dirty"][q] = state["dirty"].get(q, False) or (fresh and q == p)
        timer = self.__dict__.get("_safety_timer")
        if timer is None:
            timer = self.__dict__["_safety_timer"] = QTimer(self)
            timer.setSingleShot(True)
            timer.setInterval(NOTICE_DELAY_MS)
            timer.timeout.connect(self._login_notices_now)
        timer.start()

    def _login_waiting(self, platform: str, kinds=LOGIN_KINDS) -> list:
        """The tasks of ``platform`` that wait for a login now."""
        out = []
        for i, (p, _k) in list(self._safety()["seen"].items()):
            if p != platform:
                continue
            t = self.sched.tasks.get(i)
            if t is not None and login_kind(t) in kinds:
                out.append(t)
        return out

    def _login_notices_now(self) -> None:
        state = self._safety()
        dirty, state["dirty"] = state["dirty"], {}
        for p, fresh in dirty.items():
            try:
                self._login_notice(p, fresh)
            except Exception:  # noqa: BLE001 - a notice must never break the task table
                _log.exception("登录提示更新失败")

    def _subscription_login_reported(self, st) -> None:
        """An automatic batch owns this result's alert and final action; keep tracking it for login/retry."""
        if login_kind(st) in LOGIN_KINDS:
            st._subscription_login_signature = _login_signature(st)

    def _login_notice(self, platform: str, fresh: bool = False) -> None:
        """The one notice of ``platform``'s tasks that wait for a login: 「3 个 Instagram 任务需要登录」 with
        「登录 Instagram 并重试」, or after a login was saved 「… 已登录 · 重试 3 个等待登录的任务」 with 「重试 3 个」.
        None for results restored from the last run unless ``fresh`` (a task ended now) or one is shown already."""
        state = self._safety()
        key = LOGIN_KEY.format(p=platform)
        waiting = sorted(self._login_waiting(platform), key=lambda t: getattr(t, "order", 0))
        shown = state["shown"].get(platform)
        if not waiting:
            if shown is not None:
                state["shown"].pop(platform, None)
                self.notices.drop(key)
            state["saved_at"].pop(platform, None)
            return
        if shown is None and not fresh and platform not in state["saved_at"]:
            return
        if platform not in state["saved_at"] and all(
                getattr(t, "_subscription_login_signature", None) == _login_signature(t) for t in waiting):
            # The same automatic results already have a login alert and an actionable batch report. A delayed
            # coalescer must not replace that report or repeat its balloon. A new manual failure or a saved login
            # still follows the normal notice path; verification notices are outside this login-only path.
            return
        n, label = len(waiting), PF.label(platform)
        ids = tuple(t.id for t in waiting)
        if platform in state["saved_at"]:
            mode = "saved"
            text = LOGIN_SAVED.format(label=label, n=n)
            actions = [(ACTION_RETRY_N.format(n=n), lambda p=platform, ids=ids: self._retry_login_tasks(p, ids))]
        else:
            mode = "need"
            kinds = {login_kind(t) for t in waiting}
            text = (LOGIN_ANON if "anon" in kinds else LOGIN_EXPIRED if kinds == {"expired"} else
                    LOGIN_NEEDED).format(n=n, label=label)
            actions = [(ACTION_LOGIN_RETRY.format(label=label), lambda p=platform: self._login_retry(p))]
        if shown is not None and shown[:3] == (mode, ids, text):
            return
        state["shown"][platform] = (mode, ids, text)
        self.notify(text, level="warn" if mode == "need" else "info", actions=actions, key=key, counted=False,
                    tray=mode == "need" and not self.isVisible())

    # ------------------------------------------------------------ the login window saved a login
    def _login_saved(self, platform: str) -> None:
        """A login of ``platform`` was saved (登录 window, a picked cookies.txt): a verification hold of the platform
        ends, the queued tasks take the login, and the tasks that wait for one are offered 「重试 N 个」 (the 「登录 …
        并重试」 entry retries them by itself)."""
        if platform not in LOGIN_PLATFORMS:
            return
        try:
            self.sched.release_verify(platform)
        except Exception:  # noqa: BLE001
            _log.exception("解除人工验证失败")
        drop_verify = getattr(self, "_drop_verify_notice", None)
        if callable(drop_verify):
            try:
                drop_verify(platform)
            except Exception:  # noqa: BLE001
                pass
        try:
            self._refresh_queued_specs()
        except Exception:  # noqa: BLE001 - the next start refreshes them anyway
            pass
        try:            # the bulk queue: the breaker's holds of the platform end in every batch, its notice goes
            getattr(self, "_bulk_login_saved", lambda p: None)(platform)
        except Exception:  # noqa: BLE001
            _log.exception("批量队列没能处理新的登录")
        state = self._safety()
        if state["retry_now"] == platform:
            return
        if self._login_waiting(platform):           # (none waiting: the login window said 「已保存」 already)
            state["saved_at"][platform] = time.time()
            self._login_notice(platform, fresh=True)

    # ------------------------------------------------------------ platform pause / cooldown (main window, C16)
    def _on_platform_state(self, platform: str) -> None:
        """An automatic pause of ``platform`` gets a persistent notice with 「继续本平台」; a cooldown one until it
        ends; a resumed platform or a cooldown that is over loses it.  A pause by the user gets none (the menu and the
        filter chips show it)."""
        if not PF.is_known(platform):
            return
        try:
            pause = self.sched.paused_platforms().get(platform)
            block, until = self.sched.platform_states(platforms=(platform,)).get(platform, ("", None))
        except Exception:  # noqa: BLE001
            _log.exception("读取平台状态失败")
            return
        state = self._safety()
        key, cool_key = PLATFORM_KEY.format(p=platform), COOL_KEY.format(p=platform)
        shown = state["platform"].get(platform)
        label = PF.label(platform)
        if pause and pause.get("reason") == "soft_block":
            self._run_event("auto_pause", platform, pause.get("since"))      # v0.17: for the run's summary
            self._run_event("soft_block", platform, pause.get("since"))
            n = self._platform_waiting(platform)
            if shown != ("pause", n):
                state["platform"][platform] = ("pause", n)
                self.notices.drop(cool_key)                 # (the pause notice says more)
                self.notify((PAUSE_SOFT if n else PAUSE_SOFT_NONE).format(label=label, n=n), level="warn", key=key,
                            counted=False,
                            actions=[(ACTION_RESUME_PLATFORM, lambda p=platform: self._resume_platform_now(p))],
                            tray=not self.isVisible(), sig=str(pause.get("since") or ""))
            return
        if block == "cooldown" and until:
            # (told when the cooldown starts - for a soft block mid-run, before its task ended: queued ones only; told
            # again when 暂停队列 / 继续队列 changes whether they start by themselves)
            n = self._platform_waiting(platform, queued_only=True)
            waits = bool(n) and self._queue_paused()
            mark = ("cool", int(until), waits)
            if shown != mark:
                if shown is not None and shown[0] == "pause":
                    self.notices.drop(key)                  # (the pause ended elsewhere: the cooldown goes on)
                state["platform"][platform] = mark
                now = self._sched_now()
                rec = self._soft_block_of(platform, until)
                self._run_event("cooldown", platform, int(until))            # v0.17: for the run's summary
                if rec is not None:
                    self._run_event("soft_block", platform, rec.get("at"))
                if rec is not None:
                    text = COOL_SOFT.format(label=label, where=section_where(rec.get("section")),
                                            until=_clock_text(until, now))
                else:
                    text = COOL_PLAIN.format(label=label, until=_clock_text(until, now))
                text += ((COOL_PAUSED if waits else COOL_WAITING).format(n=n) if n
                         else COOL_NONE.format(label=label))
                self.notify(text, level="warn", key=cool_key, counted=False)
                self._platform_recheck(platform, until)
            return
        if shown is not None:           # (a rest gets no notice: the filter chip's badge shows it)
            state["platform"].pop(platform, None)
            self.notices.drop(key)
            self.notices.drop(cool_key)

    def _run_event(self, kind: str, platform: str, mark) -> None:
        note = getattr(self, "_run_note", None)
        if callable(note):
            try:
                note(kind, platform, mark)
            except Exception:  # noqa: BLE001 - a summary detail never breaks a notice
                _log.exception("运行总结的平台事件出错")

    def _platform_waiting(self, platform: str, queued_only: bool = False) -> int:
        """The unfinished tasks of ``platform`` (queued, paused, or running and being paused by the pause) - not the
        bulk queue's rows, which a pause, a cooldown or a rest sends back to 批量管理 (they leave the list);
        ``queued_only``: those that start by themselves once the platform may start again."""
        owns = getattr(self, "_bulk_owns", None)

        def bulk(t) -> bool:
            try:
                return bool(owns(t.id)) if callable(owns) else False
            except Exception:  # noqa: BLE001 - a count for a notice
                return False
        return sum(1 for t in list(self.sched.tasks.values()) if t.spec.platform == platform
                   and (t.status == QUEUED if queued_only else t.unfinished) and not bulk(t))

    def _queue_paused(self) -> bool:
        """「暂停队列」 is on: nothing queued starts by itself (a restored queue waits for 「继续队列」 too)."""
        try:
            return bool(self.sched.paused)
        except Exception:  # noqa: BLE001 - a notice text never fails
            return False

    def _queue_pause_changed(self) -> None:
        """「暂停队列」 / 「继续队列」 (mw_tasks._set_paused): a cooldown's notice says whether its queued tasks start
        by themselves when it ends - told again."""
        for platform, shown in list(self._safety()["platform"].items()):
            if shown and shown[0] == "cool":
                try:
                    self._on_platform_state(platform)
                except Exception:  # noqa: BLE001 - a notice must never break the toolbar
                    _log.exception("冷却提示更新失败")

    def _sched_now(self) -> float:
        """The scheduler's clock (its cooldown / rest ends are on it)."""
        try:
            return float(self.sched.clock())
        except Exception:  # noqa: BLE001
            return time.time()

    def _soft_block_of(self, platform: str, until: float):
        """The scheduler's soft-block record of ``platform`` (``Scheduler.soft_blocks``: n, at, section) when the
        cooldown ending at ``until`` is the one that soft block started (its ladder step); None for any other
        cooldown (a rate limit, a soft block long ago).  The record is written before the cooldown is told, so this
        holds right when the redirect happens, long before its task ends."""
        try:
            rec = self.sched.soft_blocks().get(platform)
            if not rec:
                return None
            from ..core.scheduler import soft_block_wait

            step = soft_block_wait(int(rec.get("n") or 1))
            return rec if abs((float(until) - float(rec.get("at") or 0.0)) - step) < 5.0 else None
        except Exception:  # noqa: BLE001 - a notice text never fails: the plain one
            return None

    def _platform_recheck(self, platform: str, until: float) -> None:
        """Look at ``platform`` again when its cooldown ends (the notice goes then)."""
        timers = self._safety()["timers"]
        t = timers.get(platform)
        if t is None:
            t = timers[platform] = QTimer(self)
            t.setSingleShot(True)
            t.timeout.connect(lambda p=platform: self._on_platform_state(p))
        ms = int(max(0.0, until - self._sched_now()) * 1000) + 1000
        t.start(min(ms, 24 * 3600 * 1000))

    def _resume_platform_now(self, platform: str) -> int:
        """「继续本平台」 of the pause notice: the platform's pause ends and its paused tasks queue again.  A cooldown
        that still runs (a soft block's ladder step) is said, and the notice stays until it ends."""
        n = self.sched.resume_platform(platform)
        state = self._safety()
        state["platform"].pop(platform, None)
        label = PF.label(platform)
        key = PLATFORM_KEY.format(p=platform)
        text = RESUMED_N.format(label=label, n=n) if n else RESUMED.format(label=label)
        try:
            block, until = self.sched.platform_states(platforms=(platform,)).get(platform, ("", None))
        except Exception:  # noqa: BLE001
            block, until = "", None
        if block == "cooldown" and until:
            clock = _clock_text(until, self._sched_now())
            queued = self._platform_waiting(platform, queued_only=True)
            waits = bool(queued) and self._queue_paused()
            text += (RESUMED_COOLING_NONE.format(until=clock, label=label) if not queued else
                     RESUMED_COOLING_PAUSED.format(until=clock) if waits else RESUMED_COOLING.format(until=clock))
            self.notices.drop(key)                                    # (the pause is over)
            state["platform"][platform] = ("cool", int(until), waits)    # (the cooldown's own notice: this one)
            self.notify(text, level="warn", key=COOL_KEY.format(p=platform), counted=False)
            self._platform_recheck(platform, until)
        else:
            if n and self._queue_paused():
                text += RESUMED_QUEUE_PAUSED
            self.notify(text, timeout_ms=6000, key=key, counted=False)
        try:
            self._update_status()
        except Exception:  # noqa: BLE001
            pass
        return n

    # ------------------------------------------------------------ once after start-up (main window, C16)
    def _safety_startup(self) -> None:
        """The automatic pauses taken over from the last run get their notice (``restore_platform_pauses`` tells no
        one); the tasks restored with a login problem are tracked (no notice: the context menu offers the login); an
        unreadable subscriptions.json is told; the 「我使用的平台」 hint once after an upgrade."""
        for t in list(self.sched.tasks.values()):
            self._safety_watch(t)
        for p, v in sorted(self.sched.paused_platforms().items()):
            if isinstance(v, dict) and v.get("reason") == "soft_block":
                self._on_platform_state(p)
        damaged = getattr(self, "_subs_damage_notice", None)     # (subscriptions.json could not be read)
        if callable(damaged):
            damaged()
        self._my_platforms_hint()
        self._new_platforms_hint()

    def _new_platforms_hint(self) -> bool:
        from PySide6.QtCore import QSettings
        from PySide6.QtWidgets import QApplication

        from ..core.settings import app_dir

        try:
            parts = __version__.split(".")
            ver_xy = (int(parts[0]), int(parts[1]))
        except (ValueError, IndexError):
            return False
        media_release = ver_xy >= (0, 27)
        keys = PF.new_in(18)
        timer = getattr(self, "_new_platforms_timer", None)
        if (ver_xy < (0, 18) or (not media_release and not keys) or getattr(self, "_exit_saved", False)
                or getattr(self, "_new_platforms_shown", False)):
            if timer is not None:
                timer.stop()
            return False
        store = QSettings(str(app_dir() / "ui_state.ini"), QSettings.IniFormat)
        acknowledged = (bool(getattr(self.s, "notified_v027", False)) if media_release
                        else store.value("platforms/notified_v018") is not None)
        if acknowledged:
            if timer is not None:
                timer.stop()
            return False

        def later() -> bool:
            retry = getattr(self, "_new_platforms_timer", None)
            if retry is None:
                retry = self._new_platforms_timer = QTimer(self)
                retry.setSingleShot(True)
                retry.timeout.connect(self._new_platforms_hint)
            if not retry.isActive():
                retry.start(NEW_PLATFORMS_RETRY_MS)
            return False

        bar = self.notices
        if (not self.isVisible() or self.isMinimized() or QApplication.activeModalWidget() is not None
                or bar.current or bar.sticky or bar.held_keys or bar.action_labels):
            return later()
        def show_platforms():
            self._platform_matrix_focus = keys[0]
            self._open_settings_tab("platforms")

        if media_release:
            text = "这一版新增：媒体嗅探、音频/字幕/文档识别；平台与内容的支持条件可在支持范围查看。"
            notice_key = "v027:media-workbench"
            actions = [("查看支持范围", self._open_media_capabilities)]
        else:
            names = "、".join(PF.label(key) for key in keys)
            text = f"这一版新增：{names}，粘贴链接就能下，不需要登录"
            notice_key = "v018:new-platforms"
            actions = [("查看平台", show_platforms)]
        self.notify(text, key=notice_key, counted=False, timeout_ms=NEW_PLATFORMS_DISPLAY_MS, actions=actions)
        if not self.isVisible() or not bar.isVisible() or bar.current != text:
            return later()
        self._new_platforms_shown = True        # a failed settings write must not repeat the hint in this window
        if timer is not None:
            timer.stop()
        if media_release:
            self.s.notified_v027 = True
            try:
                self.s.save()
            except OSError:
                # The visible hint is acknowledged for this window. A failed
                # disk save leaves the next launch free to offer it again.
                pass
        else:
            store.setValue("platforms/notified_v018", True)
            store.sync()
        return True

    def _my_platforms_hint(self, tries: int = 0) -> bool:
        """Once after an upgrade (``last_seen_version``): which platforms the lists show now - only when 「自动」 hides
        some.  Waits while the notice bar shows something else.  True when shown."""
        if str(self.s.last_seen_version or "") == __version__ or getattr(self, "_exit_saved", False):
            return False
        visible, _used, _always = self._platform_scope()
        listed = PF.keys(web=True)                      # (the platforms the lists have rows for: no BT)
        shown = [p for p in visible if p in listed]
        hidden = sum(1 for p in listed if p not in visible)
        if PF.my_choice(self.s) != "auto" or hidden <= 0 or not shown:
            self.s.last_seen_version = __version__          # (nothing to tell; saved with the next save)
            return False
        if self.notices.current and tries < HINT_TRIES:
            QTimer.singleShot(HINT_RETRY_MS, self, lambda: self._my_platforms_hint(tries + 1))
            return False
        names = "、".join(PF.label(p) for p in shown)
        self.notify(MY_PLATFORMS_HINT.format(names=names, hidden=hidden), key=HINT_KEY, counted=False,
                    actions=[(ACTION_MY_PLATFORMS, lambda: self._open_settings_tab("my_platforms"))])
        self.s.last_seen_version = __version__
        try:
            self.s.save()
        except Exception:  # noqa: BLE001 - shown again next time at worst
            pass
        return True

    # ------------------------------------------------------------ 「我使用的平台」 (contract C1 / C12)
    def _used_platforms(self) -> frozenset:
        """The platforms in use: tasks, subscriptions, downloaded files (the library), a login file (only looked at,
        never opened) or a browser login chosen in 设置."""
        tasks = list(self.sched.tasks.values())
        subs = list(getattr(self, "subs", None) or [])
        lib = {}
        library = getattr(self, "library", None)
        if library is not None:
            try:
                lib = {p: 1 for p in library.platforms()}
            except Exception:  # noqa: BLE001 - e.g. locked right now: the other sources still count
                lib = {}
        files, browsers = {}, set()
        for p in LOGIN_PLATFORMS:
            c = self.s.cookie_choice(p)
            if c.mode == "file" and c.file:
                files[p] = c.file
            elif c.mode == "browser" and c.browser:
                browsers.add(p)
        used = set(PF.used_platforms(tasks=tasks, subscriptions=subs, library_counts=lib, login_files=cookies_dir()))
        used |= PF.used_platforms(login_files=files)
        return frozenset(used | browsers)

    def _always_platforms(self) -> frozenset:
        """Never hidden: the platforms with tasks (a login problem included) and those paused, held for a
        verification, cooling down or resting."""
        out = {t.spec.platform for t in list(self.sched.tasks.values())}
        try:
            states = self.sched.platform_states()
        except Exception:  # noqa: BLE001
            states = {}
        out |= {p for p, (block, _until) in states.items() if block in BLOCKS_SHOWN}
        return frozenset(p for p in out if PF.is_known(p))

    def _platform_scope(self, choice=None) -> tuple:
        """``(visible, used, always)``: the platforms the platform lists show for the ``my_platforms`` setting (or
        ``choice``, a value being edited in 设置: 'auto' or a list), in registry order (every platform when no web
        platform would be: the lists have no BT row), and the two sets it came from."""
        used, always = self._used_platforms(), self._always_platforms()
        source = self.s if choice is None else {"my_platforms": choice}
        shown = PF.visible(source, used, always=always)
        if not any(PF.is_known(p) and PF.info(p).web for p in shown):
            # (only BT in use: no list has a BT row - as with nothing in use, every platform, never empty lists)
            shown = tuple(p.key for p in PF.REGISTRY)
        return shown, used, always

    def _ig_profiles_summary(self) -> tuple:
        """``(n, hours)``: the Instagram profiles / collections in the task list and how long they ran together (设置's
        「Instagram 节奏」 estimates what the pacing adds to such a round)."""
        from ..core import task_display as TD

        n, secs = 0, 0.0
        now = time.time()
        for t in list(self.sched.tasks.values()):
            if t.spec.platform != "instagram" or not TD.is_listing(t):
                continue
            n += 1
            if t.started:
                secs += max(0.0, (t.ended or now) - t.started)
        return n, secs / 3600.0

    def _probe_platforms(self, scope: str | None = None) -> list:
        """The platforms the daily probe tests for ``scope`` (``Settings.probe_scope()`` by default): 'mine' = the
        ones in use (no fallback to every platform), 'all' = every one, 'off' = none - never one whose
        ``auto_probe`` is off (Instagram: this network is rate-limited there)."""
        scope = self.s.probe_scope() if scope is None else scope
        if scope == "off":
            return []
        if scope == "all":
            base = set(PF.keys())
        else:
            choice = PF.my_choice(self.s)
            base = (set(self._used_platforms()) if choice == "auto" else set(choice)) | set(self._always_platforms())
        return [p for p in PROBE_PLATFORMS if p in base and PF.is_known(p) and PF.info(p).auto_probe]
