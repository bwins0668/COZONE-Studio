"""Scheduler local-gate checks, cooldown/window policies & platform hold mixin."""
from __future__ import annotations

import logging
import math
import re
import sys
import traceback
from typing import Optional

from . import platforms as _registry
from .errors import (
    LOCAL_LABELS,
    NEED_VERIFY_MSG,
    ErrorKind,
)
from .models import LONG_PLATFORMS, TaskSpec
from .sites import RATE_KEY_PREFIX, registrable_domain
from .task_state import (
    GB,
    QUEUED,
    RESERVE_TAG,
    RUNNING,
    TaskState,
    _platform_label,
    gb_text,
)

from .scheduler_helpers import (
    _free_text,
    _secs,
)

_log = logging.getLogger("cozone.scheduler")

RETRY_DELAY = 20.0      # base delay (seconds) of the automatic retry back-off: 20, 60, 180, 600 (cap)
_BACKOFF_MULT = (1, 3, 9, 30)
_BACKOFF_CAP_MULT = 30                  # cap = 30 x RETRY_DELAY = 600 s
RATE_LIMIT_FACTOR = 6                   # rate-limited errors start at 6 x RETRY_DELAY = 120 s
# v0.14: a platform's shortest cooldown after an attempt that ended rate limited, and its retry waits as long (YouTube's
# session limit lasts up to an hour); every other platform keeps retry_delay's back-off
RATE_MIN_COOLDOWN = {"youtube": 3600.0}
# v0.17 (contract C3): ... and those of the platforms added since v0.16 (their registry entry's ``min_cooldown``)
RATE_MIN_COOLDOWN.update({p.key: float(p.min_cooldown) for p in _registry.REGISTRY
                          if p.since >= 17 and p.min_cooldown > 0})
FAILURE_THRESHOLD = 3                   # same-class failures of one platform ...
FAILURE_WINDOW = 10 * 60                # ... within this many seconds -> suspected platform change
UPDATE_COOLDOWN = 6 * 3600              # no automatic extractor update if one was applied this recently
UPDATE_PARK = 2 * 3600                  # victims of a platform change wait at most this long for that update
WAITS_KEEP = 3600                       # a saved throttle (export_waits) older than this is not taken over
# kinds that a retry cannot fix and that must never count as a "platform change"
_FINAL_KINDS = (ErrorKind.PERMANENT, ErrorKind.NEED_LOGIN, ErrorKind.NEED_VERIFY, ErrorKind.UNSUPPORTED)
# adaptive throttle (see the module docstring)
THROTTLE_MAX_LEVEL = 3                  # request interval x2, x4, x8
THROTTLE_RECOVER = 3                    # successful tasks in a row -> one level down
THROTTLE_MIN_SLEEP = 1.0                # seconds; the base when a task's own interval is 0
THROTTLE_DEBOUNCE = 60.0                # rate-limited attempts within this many seconds raise the level once
THROTTLE_GAP = 0.5                      # x RETRY_DELAY = seconds between two starts at level 1 (10 s), doubling
# watchdog (see the module docstring); tests shorten these
WATCHDOG_SECS = 30 * 60.0               # no event for this long -> the worker is killed and retried
WATCHDOG_GRACE = 5 * 60.0               # after the end of a rate-limit wait, before the watchdog may act
WATCHDOG_EVERY = 5.0                    # seconds between two checks
WATCHDOG_RESUME_GAP = 60.0              # no check for this long (the PC slept): deadlines restart, nobody is killed
# 「需要人工验证」 hold (see the module docstring)
VERIFY_GATE = "需要人工验证：右键任务「处理验证」，在窗口里完成验证后自动继续"
VERIFY_NOTICE_TITLE = "需要人工验证"    # on_notice title of a new hold (the GUI adds 「处理验证」 to that notice)
# v0.12 本机等待门 (see the module docstring)
DISK_STRIKES = 3                        # attempts in a row that hit a full disk before saving anything -> FAILED
DISK_RETRY = 3600.0                     # a full disk whose numbers say otherwise is tried again this often
DISK_MARGIN = GB                        # waiting for space ends at 保留空间 + this much free
DISK_WAIT_PREFIX = "等待磁盘空间："
ROOT_WAIT = "下载目录不可用，等待中"
NET_WAIT = "网络不可用，等待恢复"
NET_REPROBE_WAIT = 5.0                  # v0.13: s for the one fresh probe of a task the network gate just released
DISK_FAILED = "磁盘空间不足：连续 {n} 次一开始就写不进去，已停止（腾出空间后右键「重试」）"
# ... when it was the downloader's 保留空间 check that refused the next file each time (RESERVE_TAG: nothing written)
DISK_BIG_FAILED = ("磁盘空间不足：连续 {n} 次下一个文件放不下（下载后会低于保留空间），已停止"
                   "（腾出空间或在设置里调小「保留空间」后右键「重试」）")
# what on_local says (the GUI shows it as the notice text, after its title 磁盘空间不足 / 下载目录不可用 / 网络不可用)
DISK_LOW_NOTICE = ("下载目录所在的磁盘只剩 {free}，低于设置的保留空间 {reserve}：新的下载暂不开始，"
                   "腾出空间（剩余 {need} 以上）后自动继续")
DISK_FULL_NOTICE = "下载时写不进去{free}，任务已回到队列，腾出空间（剩余 {need} 以上）后自动继续"
DISK_BLIND_NOTICE = "下载时写不进去，但这块盘报告的剩余空间不准确：每小时自动再试一次，也可以点「仍然继续」"
# the downloader's 保留空间 check refused the next file (RESERVE_TAG; nothing was written, the numbers are right)
DISK_BIG_NOTICE = ("下载目录所在的磁盘剩余 {free}，下一个文件放不下（保留 {reserve}）：任务已回到队列，"
                   "腾出更多空间后自动继续，每小时也会再试一次；也可以点「仍然继续」")
# ... with less than 保留空间 + 1 GB free (where a drive filling up with videos settles): it waits for 保留空间 + 1 GB
# like the gate, no hourly retry (final review regr2 scheduler-1)
DISK_BAND_NOTICE = ("下载目录所在的磁盘剩余 {free}，下一个文件放不下（保留 {reserve}）：任务已回到队列，"
                    "腾出空间（剩余 {need} 以上）后自动继续；也可以点「仍然继续」")
ROOT_NOTICE = "{path}（移动硬盘或网络盘没有连接？），任务在队列里等待，连上后自动继续"
# v0.14 review ux_docs-1: the same for a drive only BT folders use (not the download dir's): what is short or gone is
# the BT folder there, and the other tasks go on
BT_DISK_LOW_NOTICE = ("BT 保存位置所在的磁盘（{drive}）只剩 {free}，低于设置的保留空间 {reserve}：这个盘上的新下载"
                      "暂不开始，腾出空间（剩余 {need} 以上）后自动继续")
BT_DISK_BIG_NOTICE = ("BT 保存位置所在的磁盘（{drive}）剩余 {free}，下一个文件放不下（保留 {reserve}）："
                      "任务已回到队列，腾出更多空间后自动继续，每小时也会再试一次；也可以点「仍然继续」")
BT_DISK_BAND_NOTICE = ("BT 保存位置所在的磁盘（{drive}）剩余 {free}，下一个文件放不下（保留 {reserve}）：任务已回到"
                       "队列，腾出空间（剩余 {need} 以上）后自动继续；也可以点「仍然继续」")
BT_ROOT_WAIT = "BT 保存位置不可用，等待中"
BT_ROOT_NOTICE = ("BT 保存位置 {path} 不可用（移动硬盘或网络盘没有连接？）：它的种子在队列里等待，连上后自动继续"
                  "（已经开始的种子一直用开始时的保存位置）")
BT_HEAD = "BT 保存位置"                  # (how the GUI tells these notices from the download dir's)
NET_NOTICE = "{what}，任务在队列里等待，恢复后自动继续"
# v0.13: a final failure whose connection itself failed (errors.is_connection_error) - the task line keeps its error
CONN_FAIL_NOTE = "连接失败不算平台改版：不计入「平台多次失败」，不触发内核更新"
# v0.13: a rate limit that cut a listing short (``_rate_limit_wait(cut=True)``, the task line and its log)
RATE_CUT_TEXT = "平台限流：列表被截断，{wait}内不再启动 {platform} 的新任务"
# a worker started before 「仍然继续」 still checked 保留空间 (later ones do not): it starts again without the check
GO_ON_RESTART = "已点「仍然继续」：重新开始，不再检查保留空间"
# ... or with more 保留空间 than is set now (lowered / turned off while it ran): it starts again with the setting now
RESERVE_RESTART = "保留空间已调小或关闭：重新开始，按现在的设置下载"
# 「这个文件需要 1.6 GB」 / 「…需要 500 MB」 in the 保留空间 refusal (engines/base.MediaDownloader._check_room)
_REFUSED_SIZE = re.compile(r"这个文件需要 (\d+(?:\.\d+)?) (GB|MB)")
_MB = 1024 * 1024
# v0.14 long tasks (module docstring); tests shorten the grace
BT_STOP_GRACE = 8.0                     # s a long task's worker gets to save its resume point after a stop request
STOP_NOTES = {"pause": "暂停中…（保存续传点）", "cancel": "取消中…（保存续传点）", "exit": "退出中…（保存续传点）",
              "restart": "重新开始中…（保存续传点）"}
RESTART_NOTE = "已按新的选择重新排队"          # a restarted long task, queued at the front
LONG_DONE = "完成：{files} 个文件，{size}（上传 {up}）"
LONG_LOST = "BT 下载进程意外退出"                # a long worker that went away without done (or stopped unasked)
LONG_LOST_DISK = "BT 下载进程意外退出，下载目录所在的磁盘快满了（剩余 {free}）"
BT_LONG_LOST_DISK = "BT 下载进程意外退出，BT 保存位置所在的磁盘（{drive}）快满了（剩余 {free}）"
LONG_FAIL_NOTE = "BT 下载失败不算平台改版：不计入「平台多次失败」，不触发内核更新"
# v0.16 (C7): why a platform is paused - by the user, or automatically after soft blocks (G2)
PLATFORM_PAUSE_REASONS = ("user", "soft_block")
# v0.16 (C7): what platform_block can say, most important first ('' = a task may start)
PLATFORM_BLOCKS = ("paused", "held", "cooldown", "rest", "window", "full")
# v0.16 (G2): a soft block (module docstring): the cooldown after the 1st / 2nd / 3rd in a row, doubling up to the cap;
# the count that pauses the platform; how long one counts for the next; how long it is kept for 'after_block' pacing
SOFT_BLOCK_WAITS = (30 * 60.0, 60 * 60.0, 120 * 60.0)
SOFT_BLOCK_CAP = 4 * 3600.0
SOFT_BLOCK_PAUSE = 3
SOFT_BLOCK_MEMORY = 24 * 3600.0
SOFT_BLOCK_KEEP = 7 * 86400.0
SOFT_BLOCK_LOG = "{label} 把请求跳回了首页（{where}，第 {n} 次）：{wait}内不再启动 {label} 的新任务"
SOFT_BLOCK_FAILED = "{label} 把请求跳回了首页（{where}；通常是请求太频繁）：不自动重试，{label} 冷却 {wait}"
SOFT_BLOCK_DONE = "（{where}被跳回首页，之后的部分没有读取）"
SOFT_BLOCK_PAUSED = "；连续第 {n} 次，已自动暂停 {label}（点「继续本平台」恢复）"
# v0.16: 「平台多次失败」 at most once per platform in this many seconds
NOTICE_EVERY = 24 * 3600.0
# v0.16: the kernels the automatic update can renew (platforms.kernel_of); the in-house engines are not updated
UPDATABLE_KERNELS = ("gallery-dl", "yt-dlp")
# v0.16: a worker that went away without done (module docstring)
PROCESS_LOST = "下载进程意外退出（退出码 {code}）"
PROCESS_LOST_NOTE = "下载进程意外退出不算平台改版：不计入「平台多次失败」，不触发内核更新"
# v0.16: Instagram's verification hold (a challenge), told once through on_notice
IG_VERIFY_NOTICE = ("Instagram 要求验证这个账号：带登录的 Instagram 任务已暂停，不会自动重试。请在「登录管理」里打开 "
                    "Instagram 完成验证（或右键任务「处理验证」），完成后自动继续")
# v0.16: pacing (module docstring): what the log says
PACE_REST_LOG = "{label} 节奏：休息 {wait}后再开始下一个主页"
PACE_SESSION_LOG = "{label} 已连续下载 {hours} 小时：休息 {wait}"
# v0.17 (contract C7): what ``on_health`` tells - the scheduling loop keeps failing / it works again
HEALTH_STATES = ("loop_error", "ok")
# v0.17 (contract C7 / C9): the keys scheduler_state.json gains (``export_waits``); v0.16 ignores them
WAITS_V017_KEYS = ("rest_until", "pace_session")
REST_WAIT_MAX = 24 * 3600.0             # a saved rest longer than this is not taken over (no pacing rests that long)
LOOP_HEALTH_AFTER = 20                  # failed passes of the loop in a row (about 10 s) before on_health('loop_error')
TICK_STRIKES = 3                        # passes in a row in which looking at one task raised before it fails
TICK_SYSTEMATIC = 3                     # tasks raising in one pass: the pass itself is broken (the loop's error)
COOL_TEXT_PREFIX = "平台限流，等待"         # (cooldown_text)
# v0.18 (contract C6, module docstring): the per-site cooldowns of 「其他网站」
SITE_COOLDOWN_KEY = "site_cooldown"
SITE_STATES = ("cooldown", "running", "")    # site_states()[domain]['state']
SITE_COOL_TEXT = COOL_TEXT_PREFIX + " {secs} 秒（{site}）"    # a queued row of a cooling site
TICK_TASK_FAILED = "调度这个任务时出错（{why}），已停下；详情见 logs\\scheduler.log"





def _sched_mod():
    mod = sys.modules.get(__package__ + ".scheduler")
    if mod is None:
        from . import scheduler as mod
    return mod

class _SchedulerGatesMixin:
    """Local gates (disk/root/network), cooldown windows, waits export/import & verify holds."""

    # ------------------------------------------------------------ policy (window / cooldown)
    def window_text(self, now: Optional[float] = None) -> str:
        """'等待下载时段 02:00–07:00' while the download window is enabled and closed, else ''."""
        try:
            w = self.get_window()
        except Exception:  # noqa: BLE001
            w = None
        if not w:
            return ""
        start, end = w
        t = _sched_mod().time.localtime(self.clock() if now is None else now)
        if _sched_mod().in_window(start, end, t.tm_hour * 60 + t.tm_min):
            return ""
        return f"等待下载时段 {start}–{end}"

    def cooldown_text(self, platform: str, now: Optional[float] = None) -> str:
        """'平台限流，等待 N 秒' while ``platform`` is cooling down, else ''."""
        until = self._cool_until(platform)
        now = self.clock() if now is None else now
        if until <= now:
            return ""
        secs = int(until - now + 0.999)
        if platform.startswith(RATE_KEY_PREFIX):
            return SITE_COOL_TEXT.format(secs=secs, site=self._rate_label(platform))
        return f"平台限流，等待 {secs} 秒"

    # ------------------------------------------------------------ adaptive throttle (module docstring)
    def throttled_sleep(self, spec: TaskSpec) -> Optional[float]:
        """The raised request interval for a task about to start, or None while its platform is not throttled."""
        level = self.throttle.get(self._rate_key(spec), 0)
        if level <= 0:
            return None
        return _sched_mod().throttle_sleep(getattr(spec.options, "sleep", 0), level)

    def _throttle_holds(self, platform: str, running: int) -> bool:
        """True when a throttled ``platform`` must not start another task now: one of its tasks is still
        running, or its last start was less than ``throttle_gap`` seconds ago (called under the lock)."""
        level = self.throttle.get(platform, 0)
        if level <= 0:
            return False
        if running > 0:
            return True
        last = self._last_start.get(platform)
        return last is not None and _sched_mod().time.monotonic() - last < _sched_mod().throttle_gap(level)

    def _throttle_raise(self, st: TaskState) -> None:
        """An attempt of ``st``'s platform ended rate-limited (called under the lock)."""
        p = self._rate_key(st.spec)
        now = self.clock()
        self._throttle_ok[p] = 0
        level = self.throttle.get(p, 0)
        last = self._throttle_raised.get(p)
        if level >= _sched_mod().THROTTLE_MAX_LEVEL or (last is not None and level > 0 and now - last < _sched_mod().THROTTLE_DEBOUNCE):
            return                                   # at the cap, or the same burst of rate limits
        self.throttle[p] = level + 1
        self._throttle_raised[p] = now
        msg = (f"{self._rate_label(p)} 最近被限流，请求间隔临时调为 "
               f"{_secs(_sched_mod().throttle_sleep(st.spec.options.sleep, level + 1))} 秒")
        self._log(st, "warn", msg)
        _log.warning("%s（第 %d 级，同时只运行 1 个任务，间隔 %.0f 秒启动）", msg, level + 1, _sched_mod().throttle_gap(level + 1))

    def _throttle_success(self, st: TaskState) -> None:
        """A clean success of ``st``'s platform; ``THROTTLE_RECOVER`` in a row step one level down (under the lock)."""
        p = self._rate_key(st.spec)
        level = self.throttle.get(p, 0)
        if level <= 0:
            return
        n = self._throttle_ok.get(p, 0) + 1
        if n < _sched_mod().THROTTLE_RECOVER:
            self._throttle_ok[p] = n
            return
        self._throttle_ok[p] = 0
        if level - 1 > 0:
            self.throttle[p] = level - 1
            _log.info("%s 已连续 %d 个任务正常，请求间隔调回 %s 秒", _platform_label(p), n,
                      _secs(_sched_mod().throttle_sleep(st.spec.options.sleep, level - 1)))
        else:
            self.throttle.pop(p, None)
            self._throttle_raised.pop(p, None)
            _log.info("%s 已连续 %d 个任务正常，请求间隔恢复为设置值", _platform_label(p), n)

    # ------------------------------------------------------------ waits that outlive the process (v0.11)
    def export_waits(self) -> dict:
        """What the queue is waiting for, in wall-clock time (scheduler_state.json, written at exit): platform
        cooldowns still running, the adaptive throttle and 暂停队列.  The next instance -- an upgrade taking over
        right now -- loads it (``import_waits``) instead of restarting a platform this one was cooling down after a
        412 / 429; task waits (``TaskState.not_before``) are saved with the tasks.

        v0.17 (contract C7 / C9) adds two more keys, ``WAITS_V017_KEYS`` (v0.16 ignores them):
        ``"rest_until"``: {platform: clock() time its rest ends} - only rests that are not over; ``import_waits`` takes
        one over like a cooldown, never longer than what was left of it when it was saved.  ``"pace_session"``:
        {platform: {"since": clock() of the first attempt of the listings in a row, "last_end": clock() of the end of
        the last one}} - only sessions whose ``last_end`` is within ``SOFT_BLOCK_KEEP``."""
        now = self.clock()
        with self._lock:
            self._prune_sites(now)
            out = {"saved": now, "paused": bool(self.paused),
                    "cooldown_until": {p: float(t) for p, t in self.cooldown_until.items() if t > now},
                    "throttle": {p: int(n) for p, n in self.throttle.items() if n > 0},
                    "throttle_raised": {p: float(t) for p, t in self._throttle_raised.items() if p in self.throttle},
                    # v0.16: the recent soft blocks (the ladder goes on, 'after_block' pacing; v0.15 ignores it)
                    "soft_block": {p: dict(v) for p, v in self._soft_blocks.items()
                                   if 0.0 <= now - float(v["at"]) < _sched_mod().SOFT_BLOCK_KEEP},
                    # v0.17: the pacing's rests and sessions (an Instagram run goes on as it was after a restart)
                    "rest_until": {p: float(t) for p, t in self.rest_until.items() if t > now},
                    "pace_session": self._export_sessions(now)}
            if self.site_cooldown:
                out[_sched_mod().SITE_COOLDOWN_KEY] = dict(self.site_cooldown)
            return out

    def _export_sessions(self, now: float) -> dict:
        """The pacing sessions for ``export_waits`` (under the lock): ``{"since", "last_end"}``, recent ones only.  A
        session that starts after a long rest (``since`` after ``last``) is saved with ``last_end = since``."""
        out = {}
        for p, v in self._pace_session.items():
            try:
                since, last = float(v["since"]), float(v["last"])
            except (KeyError, TypeError, ValueError):
                continue
            if not (math.isfinite(since) and math.isfinite(last)):
                continue
            last = max(last, since)
            if 0.0 <= now - last < _sched_mod().SOFT_BLOCK_KEEP or last > now:
                out[str(p)] = {"since": since, "last_end": last}
        return out

    def import_waits(self, d: dict, *, source: str = "main") -> None:
        """Take over ``export_waits`` of the previous instance: cooldowns that have not run out yet (never longer than
        what was left of them at exit: the clock may have been set back since), and the throttle levels when that
        state is recent (``WAITS_KEEP``).  暂停队列 is the GUI's call.  Never raises.  v0.17: ``WAITS_V017_KEYS`` -
        rests are taken over like cooldowns, pacing sessions when they are recent (see ``export_waits``); a key this
        version does not know is ignored, as ever.  v0.18: ``source`` - where ``d`` came from, one of
        ``durable.SOURCES`` ('main' the file, 'bak' its backup, 'locked' / 'none' / 'missing' nothing usable of the
        file itself); as delivered every source is taken over as before."""
        grown: list[str] = []                    # v0.16: platforms whose cooldown started / grew (on_platform_state)
        try:
            now = self.clock()
            if source in ("locked", "none") and not d:
                with self._lock:
                    self._unread_wait_until = max(self._cool_until("instagram"), now + _sched_mod().SOFT_BLOCK_WAITS[0])
                    self.cooldown_until["instagram"] = self._unread_wait_until
                self._platform_changed("instagram")
                return
            if source in ("main", "bak"):
                self.release_unread_waits()
            try:
                saved = float(d.get("saved") or 0.0)
            except (TypeError, ValueError):
                saved = 0.0
            if not math.isfinite(saved):
                saved = 0.0
            with self._lock:
                sc = d.get(_sched_mod().SITE_COOLDOWN_KEY)
                for site, t in sc.items() if isinstance(sc, dict) else ():
                    if (not isinstance(site, str) or not site
                            or site.startswith(RATE_KEY_PREFIX) or "/" in site or any(c.isspace() for c in site)
                            or registrable_domain(site) != site or isinstance(t, bool)):
                        continue
                    try:
                        t = float(t)
                    except (TypeError, ValueError):
                        continue
                    left = min(t - saved, _sched_mod().RATE_WAIT_MAX) if saved > 0 else _sched_mod().RATE_WAIT_MAX
                    until = min(t, now + left)
                    if math.isfinite(until) and until > now:
                        self._set_cool_until(RATE_KEY_PREFIX + site, until)
                for p, t in dict(d.get("cooldown_until") or {}).items():
                    if str(p).startswith(RATE_KEY_PREFIX):
                        continue
                    t = float(t)
                    maximum = 86400.0 if str(p) == "tumblr" else _sched_mod().RATE_WAIT_MAX
                    left = min(t - saved, maximum) if saved > 0 else maximum
                    until = min(t, now + left)
                    if until > now:
                        if until > self.cooldown_until.get(str(p), 0.0) and str(p) not in grown:
                            grown.append(str(p))
                        self.cooldown_until[str(p)] = max(self.cooldown_until.get(str(p), 0.0), until)
                if 0.0 <= now - saved <= _sched_mod().WAITS_KEEP:
                    raised = dict(d.get("throttle_raised") or {})
                    for p, n in dict(d.get("throttle") or {}).items():
                        level = max(0, min(_sched_mod().THROTTLE_MAX_LEVEL, int(n)))
                        if level > self.throttle.get(str(p), 0):
                            self.throttle[str(p)] = level
                            if p in raised:
                                self._throttle_raised[str(p)] = float(raised[p])
                self._import_soft_blocks(d.get("soft_block"), now)
                grown += [p for p in self._import_rests(d.get("rest_until"), saved, now) if p not in grown]
                self._import_sessions(d.get("pace_session"), now)
        except Exception:  # noqa: BLE001 - a broken state file just starts without it
            _sched_mod()._scheduler_log("import_waits", traceback.format_exc())
        for p in grown:
            self._platform_changed(p)

    def release_unread_waits(self) -> None:
        """Release only this start's conservative wait, never a later real rate-limit cooldown."""
        with self._lock:
            old, self._unread_wait_until = self._unread_wait_until, 0.0
            if old and self.cooldown_until.get("instagram") == old:
                self.cooldown_until.pop("instagram", None)
        if old:
            self._platform_changed("instagram")
            self._wake.set()

    def _import_rests(self, d, saved: float, now: float) -> list:
        """v0.17: the rests ``export_waits`` saved (under the lock), like the cooldowns: never longer than what was
        left of them when they were saved, never shortening one running here.  Returns the platforms whose rest
        started or grew."""
        out: list = []
        if not isinstance(d, dict):
            return out
        for p, t in d.items():
            if not _registry.is_known(p) or isinstance(t, bool):
                continue
            try:
                t = float(t)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(t):
                continue
            left = min(t - saved, _sched_mod().REST_WAIT_MAX) if saved > 0 else _sched_mod().REST_WAIT_MAX
            until = min(t, now + left)
            if until > now and until > self.rest_until.get(str(p), 0.0):
                self.rest_until[str(p)] = until
                out.append(str(p))
        return out

    def _import_sessions(self, d, now: float) -> None:
        """v0.17: the pacing sessions ``export_waits`` saved (under the lock): known platforms, ended within
        ``SOFT_BLOCK_KEEP``; one running here already is kept."""
        if not isinstance(d, dict):
            return
        for p, v in d.items():
            if not _registry.is_known(p) or not isinstance(v, dict) or str(p) in self._pace_session:
                continue
            try:
                since, last = float(v.get("since")), float(v.get("last_end"))
            except (TypeError, ValueError):
                continue
            if not (math.isfinite(since) and math.isfinite(last)) or since > last:
                continue
            if not (0.0 <= now - last < _sched_mod().SOFT_BLOCK_KEEP or last > now):
                continue
            self._pace_session[str(p)] = {"since": since, "last": last}

    def _import_soft_blocks(self, d, now: float) -> None:
        """v0.16: the soft blocks ``export_waits`` saved (under the lock): known platforms, recent ones only; the later
        record of a platform wins."""
        if not isinstance(d, dict):
            return
        for p, v in d.items():
            if not _registry.is_known(p) or not isinstance(v, dict):
                continue
            try:
                n, at = int(v.get("n")), float(v.get("at"))
            except (TypeError, ValueError):
                continue
            if n < 1 or not math.isfinite(at) or not 0.0 <= now - at < _sched_mod().SOFT_BLOCK_KEEP:
                continue
            old = self._soft_blocks.get(p)
            if old is None or at > float(old["at"]):
                self._soft_blocks[p] = {"n": n, "at": at, "section": str(v.get("section") or "")}

    def cool_restored(self, states) -> list[str]:
        """A takeover of an older instance that saved no ``export_waits``: restored queued tasks that were waiting out
        a rate limit (their error kind / message says so) put their platform on one rate-limit cooldown before any
        task of it starts again.  Returns those platforms."""
        now, out, grown = self.clock(), [], []
        with self._lock:
            for st in states:
                msg = st.message or ""
                if st.status != QUEUED or not (st.error_kind == ErrorKind.RATE_LIMITED.value
                                               or "平台限流" in msg or "限流等待" in msg):
                    continue
                p = self._rate_key(st.spec)
                until = now + _sched_mod().retry_delay(1, rate_limited=True)
                if until > self._cool_until(p) and p not in grown:
                    grown.append(p)
                self._set_cool_until(p, until)
                if p not in out:
                    out.append(p)
        for p in grown:                         # v0.16: on_platform_state, outside the lock
            self._platform_changed(p)
        return out

    def cool_down(self, platform: str, seconds: float, why: str = "") -> bool:
        """v0.14 review (youtube-7): put ``platform`` on a rate-limit cooldown of ``seconds`` from now, never shorter
        than one already running (the platform probe a platform with a shortest cooldown rate-limited: the next queued
        task would ask again at once).  True when it was extended (logged with ``why``)."""
        until = self.clock() + max(0.0, float(seconds))
        with self._lock:
            if until <= self._cool_until(platform):
                return False
            self._set_cool_until(platform, until)
        _log.warning("%s：%s内不再启动 %s 的新任务", why or "平台限流", _sched_mod()._wait_text(seconds), _platform_label(platform))
        self._platform_changed(platform)        # v0.16 (C7)
        self._wake.set()
        return True

    def gate_text(self) -> str:
        """Summary for the status bar: closed window (with the number of waiting tasks), platform cooldowns,
        platforms held for a human verification and (v0.12) tasks waiting for this machine."""
        now = self.clock()
        parts = []
        w = self.window_text(now)
        if w:
            n = sum(1 for t in self.tasks.values() if t.status == QUEUED)
            if n:
                parts.append(f"{w}（{n} 个任务）")
        for p, until in sorted(self.cooldown_until.items()):
            if until > now:
                parts.append(f"{_platform_label(p)} 限流中，{int(until - now + 0.999)} 秒后恢复")
        for site, until in sorted(self.site_cooldown.items()):
            if until > now:
                parts.append(f"{site} 限流中，{int(until - now + 0.999)} 秒后恢复")
        for p in sorted(self.held_platforms()):
            parts.append(f"{_platform_label(p)} 需要人工验证（带登录的任务已暂停）")
        return " · ".join(parts + self._local_gate_parts())

    # ------------------------------------------------------------ v0.12 本机等待门 (module docstring)
    def _local_gate_parts(self) -> list[str]:
        """The status-bar parts of the tasks waiting for this machine (no I/O)."""
        with self._lock:
            waiting = [(t.local_wait, t.spec.platform, _sched_mod().root_key(t.spec.out_dir)) for t in self.tasks.values()
                       if t.status == QUEUED and t.local_wait]
            bt_roots = sum(1 for t in self.tasks.values()
                           if t.status == QUEUED and t.local_wait == "root" and t.message == BT_ROOT_WAIT)
            disk = {k: str(h.get("text") or "") for k, h in self._disk_holds.items()}
        parts = []
        n = sum(1 for w, _, _ in waiting if w == "root") - bt_roots
        if n:
            parts.append(f"{ROOT_WAIT}（{n} 个任务）")
        if bt_roots:                            # (v0.14 review ux_docs-1)
            parts.append(f"{BT_ROOT_WAIT}（{bt_roots} 个任务）")
        for rk, text in sorted(disk.items()):
            n = sum(1 for w, _, k in waiting if w == "disk" and k == rk)
            if n and text:
                parts.append(f"{text}，{n} 个任务等待")
        nets = [p for w, p, _ in waiting if w == "net"]
        if nets:
            labels = "、".join(sorted({_platform_label(p) for p in nets}))
            parts.append(f"{labels} {NET_WAIT}（{len(nets)} 个任务）")
        return parts

    def _bt_path(self, rk: str) -> str:
        """Under the lock (v0.14 review ux_docs-1): the BT folder on drive ``rk`` when only BT tasks use that drive and
        it is not the download dir's (``get_out_dir``) - its waits and notices say 「BT 保存位置」 then, and the tasks
        of the other drives go on; '' otherwise (also with the BT folder below the download dir, the default)."""
        try:
            out = str(self.get_out_dir() or "")
        except Exception:  # noqa: BLE001 - a GUI callback: as without one
            out = ""
        if not out or _sched_mod().root_key(out) == rk:
            return ""
        specs = [t.spec for t in self.tasks.values()
                 if t.status in (QUEUED, RUNNING) and _sched_mod().root_key(t.spec.out_dir) == rk]
        if not specs or any(sp.platform not in LONG_PLATFORMS for sp in specs):
            return ""
        return str(specs[0].out_dir)

    def local_bt_path(self, what: str) -> str:
        """The BT folder of the last problem of kind ``what`` told for a drive only BT folders use ('' = the download
        dir's): the GUI's notice buttons open / change that folder (v0.14 review ux_docs-1)."""
        with self._lock:
            return self._bt_told.get(what, "")

    def _reserve(self) -> int:
        """The 保留空间 in bytes (0 = no check; never raises).  Called outside the lock (a GUI callback)."""
        try:
            gb = float(self.get_reserve_gb() or 0.0)
        except Exception:  # noqa: BLE001
            return 0
        return int(gb * GB) if math.isfinite(gb) and gb > 0 else 0

    def _announce_root(self, rk: str, path: str, reports: list) -> bool:
        """Under the lock: the drive ``rk`` of ``path`` is gone - told once (``_announce``); v0.14 review ux_docs-1:
        as the BT folder when only BT folders use that drive.  True for a BT folder."""
        bt = self._bt_path(rk)
        if bt:
            if ("root", rk) not in self._announced:
                self._bt_told["root"] = bt
            self._announce(("root", rk), "root", BT_ROOT_NOTICE.format(path=path), reports)
            return True
        if ("root", rk) not in self._announced:
            self._bt_told.pop("root", None)
        self._announce(("root", rk), "root", ROOT_NOTICE.format(path=path), reports)
        return False

    def _announce(self, key: tuple, what: str, text: str, reports: list) -> None:
        """Under the lock: ``(what, text)`` goes to ``reports`` (on_local after the lock) unless this problem was
        announced already (until it is over: space / drive / network back, or 「仍然继续」)."""
        if key not in self._announced:
            self._announced.add(key)
            self._told.add(what)
            # an end of this kind not delivered yet (a gate nobody waits at any more was dropped in this pass: 下载目录
            # moved to another drive that is short as well) is no news: the new problem's notice replaces the old one
            # (it came after it and dropped it, final review regr3 diskmodel-4)
            self._overs = [o for o in self._overs if o[0] != what]
            reports.append((what, text))

    def _settle_told(self, how: str) -> None:
        """Under the lock: a kind of problem told through ``on_local`` with no gate closed and nothing announced any
        more is over -- ``on_local_over(what, how)`` after the lock (``_report_overs``)."""
        holds = {"root": self._root_holds, "disk": self._disk_holds, "net": self._net_holds}
        for what in sorted(self._told):
            if not holds.get(what) and not any(k[0] == what for k in self._announced):
                self._told.discard(what)
                self._overs.append((what, how))

    def _report_overs(self) -> None:
        """Outside the lock: tell the problems ``_settle_told`` found over (exception-safe)."""
        with self._lock:
            overs, self._overs = self._overs, []
        for what, how in overs:
            _log.info("本机问题（%s）已结束（%s）", LOCAL_LABELS.get(what, what),
                      "恢复了" if how == "back" else "没有任务在等")
            try:
                self.on_local_over(what, how)
            except Exception:  # noqa: BLE001 - a hook must never break the scheduler
                _sched_mod()._scheduler_log("on_local_over", traceback.format_exc())

    @staticmethod
    def _disk_open(h: dict, got: Optional[tuple], reserve: int, now: float) -> str:
        """Why the disk gate ``h`` opens now ('' = it stays closed): ``space`` -- enough free space again (保留空间 +
        ``DISK_MARGIN``; a hold whose numbers contradicted the failure needs that much more than it saw then; a
        保留空间 hold also when the check was turned off, when 保留空间 was lowered below the free space since it closed
        (the user's call) or the numbers cannot be read any more) -- or ``retry``: the hourly retry of a full disk
        whose numbers cannot be trusted or read (the problem is not over)."""
        if got is None:
            space = not h.get("full")
        elif h.get("blind"):
            space = h.get("free") is not None and got[0] >= h["free"] + _sched_mod().DISK_MARGIN
        elif not h.get("full") and reserve <= 0:
            space = True
        else:
            space = got[0] >= _sched_mod().Scheduler._disk_need(h, reserve)
        if space:
            return "space"
        if h.get("full") and h.get("retry_at") and now >= h["retry_at"] and (h.get("blind") or got is None):
            return "retry"
        return ""

    @staticmethod
    def _disk_need(h: dict, reserve: int) -> int:
        """The free space (bytes) a disk gate of known numbers waits for: 保留空间 + ``DISK_MARGIN``, or just 保留空间
        when it was lowered since a 保留空间 hold closed; 0 for a hold whose numbers contradicted the failure (tried
        again hourly).  A band hold (``_band_hold``) waits until every file it holds fits (``_band_need``)."""
        if h.get("blind"):
            return 0
        if h.get("big"):
            return max([_sched_mod().Scheduler._band_need(h, t, reserve) for t in h.get("tasks") or ()]
                       or [_sched_mod().Scheduler._band_need(h, None, reserve)])
        if not h.get("full") and reserve < int(h.get("reserve", reserve)):
            return reserve
        return reserve + _sched_mod().DISK_MARGIN

    @staticmethod
    def _band_hold(h: Optional[dict]) -> bool:
        """``h`` holds tasks whose file the 保留空间 check refused just above 保留空间 (``_band_refusal``; others may
        join it): each waits for room for its own file, never hourly."""
        return bool(h) and bool(h.get("big")) and not h.get("blind")

    @staticmethod
    def _band_need(h: dict, tid, reserve: int) -> int:
        """The free space (bytes) task ``tid`` of a band hold waits for: room for the file the 保留空间 check refused
        (``need``: its size), and at least 保留空间 + ``DISK_MARGIN`` like the gate - a file bigger than 1 GB would only
        be refused again there (final review regr3 diskmodel-1) - unless 保留空间 was lowered since the hold closed:
        then room for the file is enough (the user's call, regr3 scheduler-4).  Rounded up to 0.1 GB: the text names
        exactly the free space the wait ends at."""
        fits = reserve + int((h.get("need") or {}).get(tid, 0))
        fits = int(math.ceil(fits * 10 / GB - 1e-9) * GB / 10)
        if reserve < int(h.get("reserve", reserve)):
            return fits
        return max(fits, reserve + _sched_mod().DISK_MARGIN)

    @staticmethod
    def _disk_form(h: dict) -> str:
        """What kind of wait the disk gate ``h`` is (its notice text): low (below 保留空间, the whole drive), full (a
        write failed, the whole drive, for room), blind (a write failed although the numbers say otherwise: hourly),
        big (a file too big for 保留空间: that task, hourly) or band (that task, for room)."""
        if not h.get("full"):
            return "low"
        if h.get("big"):
            return "big" if h.get("blind") else "band"
        return "blind" if h.get("blind") else "full"

    def _tell_disk(self, rk: str, h: dict, free: Optional[int], reserve: int, reports: list) -> None:
        """Under the lock: drive ``rk``'s disk announcement says what its hold ``h`` waits for.  The first hold of a
        shortage is told (``on_local``: a balloon).  A later hold of the same shortage in another form, or waiting for
        another amount of room, is told again without a balloon (``on_local_text``: the notice takes the new text -
        one file did not fit, now the whole drive waits; a bigger file joined the wait; 保留空间 changed); a wait the
        program used to end by itself hourly (a file too big for 保留空间, a drive whose numbers cannot be trusted)
        turning into one for room the user has to make is told with a balloon - at most two per shortage (final review
        regr3 scheduler-2 / -3, ui-3, diskmodel-9 / -10; regr2 scheduler-5)."""
        key = ("disk", rk)
        form, need = self._disk_form(h), self._disk_need(h, reserve)
        bt = self._bt_path(rk)                  # (v0.14 review ux_docs-1: a drive only BT folders use)
        drive = _sched_mod().drive_of(bt)
        if form == "low":
            text = (BT_DISK_LOW_NOTICE if bt else DISK_LOW_NOTICE).format(
                drive=drive, free=_free_text(free or 0, reserve), reserve=gb_text(reserve), need=gb_text(need))
        elif form == "band":
            text = (BT_DISK_BAND_NOTICE if bt else DISK_BAND_NOTICE).format(
                drive=drive, free=_free_text(free or 0, need), reserve=gb_text(reserve), need=gb_text(need))
        elif form == "big":
            text = (BT_DISK_BIG_NOTICE if bt else DISK_BIG_NOTICE).format(drive=drive, free=gb_text(free or 0),
                                                                          reserve=gb_text(reserve))
        elif form == "blind":
            text = DISK_BLIND_NOTICE
        else:
            text = DISK_FULL_NOTICE.format(free=f"（剩余 {_free_text(free or 0, need)}）", need=gb_text(need))
        if bt:
            self._bt_told["disk"] = bt
        elif key not in self._announced:
            self._bt_told.pop("disk", None)
        told = self._disk_told.get(rk) if key in self._announced else None
        if told is None:
            self._announce(key, "disk", text, reports)
            self._disk_told[rk] = [form, need, 1]
        elif (form, need) != (told[0], told[1]):
            loud = told[0] in ("big", "blind") and form not in ("big", "blind") and told[2] < 2
            told[:] = [form, need, told[2] + loud]
            reports.append(("disk", text) if loud else ("disk", text, False))

    @staticmethod
    def _big_refusal(err: str, free: Optional[int], reserve: int) -> bool:
        """The downloader's 保留空间 check refused the next file (``RESERVE_TAG``: nothing was written) while the drive
        still has 保留空间 free: only that file does not fit - a wait of that task alone (``_park``).  (It used to need
        保留空间 + ``DISK_MARGIN`` free: every refused file under 1 GB held the whole drive as 「写不进去」, final
        review scheduler-2.)  Below 保留空间 the whole drive waits, as at the gate."""
        return free is not None and free >= reserve and RESERVE_TAG in str(err or "")

    @staticmethod
    def _band_refusal(err: str, free: Optional[int], reserve: int) -> bool:
        """A ``_big_refusal`` with less than 保留空间 + ``DISK_MARGIN`` free: where a drive filling up with videos
        settles (every file under 1 GB is refused there).  That task waits alone for 保留空间 + 1 GB, like the gate -
        no hourly retry, and the refusal is no strike (final review regr2 scheduler-1: retried hourly, such tasks
        re-listed whole profiles and ended FAILED within two hours instead of waiting)."""
        return _sched_mod().Scheduler._big_refusal(err, free, reserve) and free < reserve + _sched_mod().DISK_MARGIN

    def _disk_hold_of(self, st: TaskState, rk: str) -> Optional[dict]:
        """Under the lock: the disk gate that holds ``st`` on its drive ``rk`` (a file too big for 保留空间 holds only
        the tasks it refused, ``tasks``), None when none does."""
        h = self._disk_holds.get(rk)
        if h is None or (h.get("big") and st.id not in h.get("tasks", ())):
            return None
        return h

    def _disk_waiters(self, rk: str, but: Optional[TaskState] = None) -> bool:
        """Under the lock: a task of drive ``rk`` other than ``but`` still waits for disk space, or runs after it
        did."""
        return any(t is not but and t.disk_waited == rk and t.status in (QUEUED, RUNNING)
                   and _sched_mod().root_key(t.spec.out_dir) == rk for t in self.tasks.values())

    def _disk_hitters(self, rk: str, but: Optional[TaskState] = None) -> bool:
        """Under the lock: a task of drive ``rk`` other than ``but`` whose own attempt hit the full disk (``disk_hit``)
        is queued or running again - the hourly retry of its hold has not answered yet."""
        return any(t is not but and t.disk_hit == rk and t.status in (QUEUED, RUNNING)
                   and _sched_mod().root_key(t.spec.out_dir) == rk for t in self.tasks.values())

    def _shortage_over(self, rk: str) -> None:
        """Under the lock: the disk shortage of drive ``rk`` is over (space back, files written again): a later full
        disk is a new problem, and nobody waits for this one any more (``disk_waited`` / ``disk_hit``)."""
        self._retire_disk_shortage(rk)

    def _retire_disk_shortage(self, rk: str) -> None:
        """Under the lock: forget one ended episode. An idle retirement does not assert recovered disk space."""
        self._announced.discard(("disk", rk))
        for t in self.tasks.values():
            if t.disk_waited == rk:
                t.disk_waited = ""
            if t.disk_hit == rk:
                t.disk_hit = ""

    def _local_gates(self, now: float) -> tuple[dict, list, list]:
        """Outside the lock: probe (cached; ``PROBE_WAIT`` at most) the drive, its free space and the network for the
        queued tasks, open / close the gates and mark the waiting tasks.  Returns ``({task id: gate text},
        [(what, text)] problems to announce, [tasks whose text changed])``."""
        self._refresh_local_waits()
        self._drop_unused_gates()
        with self._lock:
            from .bt_policy import bt_disabled_reason

            queued = [st for st in self.tasks.values() if st.status == QUEUED and st.not_before <= now
                      and not bt_disabled_reason(st.spec)]
            if not queued:
                return {}, [], []
            dirs: dict[str, str] = {}
            nets: dict[tuple, None] = {}
            for st in queued:
                dirs.setdefault(_sched_mod().root_key(st.spec.out_dir), st.spec.out_dir)
                nk = self._net_target(st.spec)
                if nk in self._net_holds:
                    nets.setdefault(nk, None)
            disk_held = set(self._disk_holds)
        reserve = self._reserve()
        roots = {rk: self._probes.get(("root", rk), lambda d=d: _sched_mod().root_available(d), _sched_mod().PROBE_WAIT)
                 for rk, d in dirs.items()}
        disks = {rk: self._probes.get(("disk", rk), lambda d=d: _sched_mod().free_space(d), _sched_mod().PROBE_WAIT)
                 for rk, d in dirs.items() if roots[rk] is not False and (reserve or rk in disk_held)}
        probes = {nk: self._probes.get(("net", nk), lambda t=nk: _sched_mod().net_reachable(t), _sched_mod().PROBE_WAIT) for nk in nets}
        reports: list = []
        changed: list[TaskState] = []
        gates: dict[str, str] = {}
        with self._lock:
            for rk, ok in roots.items():
                if ok is False:
                    self._root_holds.setdefault(rk, now)
                    self._announce_root(rk, dirs[rk], reports)
                elif ok and rk in self._root_holds:
                    del self._root_holds[rk]
                    self._announced.discard(("root", rk))
                    _log.info("下载目录可用了：%s", dirs[rk])
            free_of: dict[str, Optional[int]] = {}
            for rk, got in disks.items():
                h = self._disk_holds.get(rk)
                if (h and h.get('big') and h.get('blind') and got is not None
                        and reserve < int(h.get('reserve', reserve))
                        and h.get('tasks') and all(t in h.get('need', {}) for t in h['tasks'])):
                    # The reserve check, rather than an actual write, refused these known file sizes. Once the
                    # user lowers the reserve, decide per file from the new numbers instead of waiting an hour.
                    # Unknown sizes, unreadable disks and real ENOSPC holds retain their original protection.
                    h['blind'] = False
                if self._band_hold(h) and got is not None and h.get("tasks"):
                    # each task of a band hold waits for room for its own file: those whose file fits now go on, the
                    # hold stays for the bigger ones (released at 保留空间 + 1 GB they were refused again - a listing
                    # each, final review regr3 diskmodel-1)
                    fit = {t for t in h["tasks"] if got[0] >= self._band_need(h, t, reserve)}
                    if fit and fit != set(h["tasks"]):
                        h["tasks"] = set(h["tasks"]) - fit
                        _log.info("磁盘空间：%s 剩余 %s，%d 个任务的下一个文件放得下了，继续", dirs[rk],
                                  gb_text(got[0]), len(fit))
                why = self._disk_open(h, got, reserve, now) if h is not None else ""
                if why:
                    del self._disk_holds[rk]
                    if why == "space":                          # (an hourly retry: the problem is not over yet)
                        self._shortage_over(rk)
                    _log.info("磁盘空间等待结束（%s）：%s（%s）", "空间够了" if why == "space" else "每小时再试一次",
                              dirs[rk], gb_text(got[0]) if got else "剩余空间未知")
                    h = None                    # (an hourly retry below 保留空间: the whole drive waits instead, below)
                if (h is None or h.get("big")) and reserve and rk not in self._disk_go and got is not None \
                        and got[0] < reserve:
                    # below 保留空间: no task of the drive starts (also not those a file too big for it was not of);
                    # told (``_tell_disk``) - with a balloon after a wait that was tried hourly (also when the hourly
                    # retry lifted that hold, whose announcement is still there: final review regr2 scheduler-5), in
                    # place after one refused just above 保留空间 (the same room to make: regr3 scheduler-3)
                    h = self._disk_holds[rk] = {"since": now, "free": got[0], "full": False, "blind": False,
                                                "retry_at": 0.0, "reserve": reserve}
                    self._tell_disk(rk, h, got[0], reserve, reports)
                    _log.warning("磁盘空间不足：%s 只剩 %s（保留 %s），新任务暂不开始", dirs[rk], gb_text(got[0]),
                                 gb_text(reserve))
                if rk in self._disk_holds:
                    h = self._disk_holds[rk]
                    free = free_of[rk] = got[0] if got is not None else h.get("free")
                    h["text"] = _sched_mod().disk_wait_text(free, reserve, h["retry_at"] if h.get("blind") else 0.0,
                                               bool(h.get("big")), self._disk_need(h, reserve))
                    if ("disk", rk) in self._announced:
                        # (the notice names the room to wait for: 保留空间 changed, a task of a band hold left it)
                        self._tell_disk(rk, h, free, reserve, reports)
                elif rk in self._disk_go and got is not None and \
                        got[0] >= max(reserve, self._disk_go_free.get(rk, 0)) + _sched_mod().DISK_MARGIN:
                    self._disk_go.discard(rk)                     # the space came back: the next shortage counts
                    self._disk_go_free.pop(rk, None)
            released: set = set()
            for nk, ok in probes.items():
                if ok and nk in self._net_holds:
                    del self._net_holds[nk]
                    self._announced.discard(("net", nk))
                    released.add(nk)
                    _log.info("网络恢复了（%s），等待的任务继续", nk[1] if len(nk) > 1 else "")
            for st in queued:
                if st.status != QUEUED:
                    continue                                    # (started / paused / cancelled meanwhile)
                rk = _sched_mod().root_key(st.spec.out_dir)
                nk = self._net_target(st.spec)
                h = self._disk_hold_of(st, rk) if rk not in self._root_holds else None
                if rk in self._root_holds:
                    what, text = "root", (BT_ROOT_WAIT if self._bt_path(rk) else ROOT_WAIT)
                elif h is not None:
                    what, text = "disk", h.get("text") or _sched_mod().disk_wait_text(None, reserve)
                    if self._band_hold(h) and free_of.get(rk) is not None:     # (the room for its own file)
                        text = _sched_mod().disk_wait_text(free_of[rk], reserve, 0.0, True, self._band_need(h, st.id, reserve))
                elif nk in self._net_holds:
                    what, text = "net", NET_WAIT
                else:
                    what, text = "", ""
                if what:
                    gates[st.id] = text
                    if what == "disk":
                        st.disk_waited = rk         # (it waits for space: its drive's announcement stays meanwhile)
                    if st.local_wait != what or st.message != text:
                        st.local_wait, st.message = what, text
                        changed.append(st)
                elif st.local_wait or _sched_mod().is_local_wait_text(st.message):
                    if st.local_wait == "net" or nk in released:
                        st.net_probed = True                    # its next network error is an ordinary failure
                    st.local_wait = ""
                    if _sched_mod().is_local_wait_text(st.message):
                        st.message = ""
                    changed.append(st)
            self._settle_told("back")
        return gates, reports, changed

    def _refresh_local_waits(self) -> None:
        """Outside the lock: a task waiting at a gate of this machine takes the download folder and the route
        configured now (``refresh_spec``, at most once per probe TTL each).  The system proxy may have been switched
        off or on meanwhile (Clash quit): a task must never keep waiting for a proxy the settings no longer use (v0.11
        read it again before each retry); and 下载目录 may have been changed while the task ran, which then stopped at
        the old drive (gone, or full): it must not wait for that drive for good -- moved away, it leaves that gate,
        and the gate nobody waits at any more goes (``_drop_unused_gates``)."""
        if self.refresh_spec is None:
            return
        mono = _sched_mod().time.monotonic()
        with self._lock:
            waiting = [st for st in self.tasks.values() if st.status == QUEUED and st.local_wait]
            last = {st.id: self._wait_refreshed.get(st.id) for st in waiting}
            due = [st for st in waiting if last[st.id] is None or mono - last[st.id] >= self._probes.ttl]
            for st in due:
                last[st.id] = mono
            self._wait_refreshed = last                         # (only the tasks waiting now)
        for st in due:
            self._refresh(st)

    def _drop_unused_gates(self) -> None:
        """A gate nobody waits at any more -- every task it held was cancelled, deleted or paused, and no task of that
        drive / route is running -- goes, with its announcement: a later problem there is a new one and is announced
        again (it used to park silently).  A queued or running task of that drive / route keeps both, so the same
        problem meeting it is never announced twice (also after the hourly retry of a full disk: that hold is gone while
        its tasks run, its announcement is not)."""
        with self._lock:
            if not (self._root_holds or self._disk_holds or self._net_holds or self._announced):
                return
            specs = [t.spec for t in self.tasks.values() if t.status in (QUEUED, RUNNING)]
            used = {"root": {_sched_mod().root_key(sp.out_dir) for sp in specs}}
            used["disk"] = used["root"]
            used["net"] = {self._net_target(sp) for sp in specs}
            dropped = []
            for what, holds in (("root", self._root_holds), ("disk", self._disk_holds), ("net", self._net_holds)):
                for key in [k for k in holds if k not in used[what]]:
                    del holds[key]
                    dropped.append((what, key))
                    if what == "net":
                        self._probes.forget(("net", key))        # (a stale "down" must not hold a later task)
                    elif what == 'disk':
                        self._retire_disk_shortage(key)
            for what, key in tuple(self._announced):
                if key not in used.get(what, ()):
                    if what == 'disk':
                        self._retire_disk_shortage(key)
                    else:
                        self._announced.discard((what, key))
            # a file too big for 保留空间 holds only the tasks it refused: none of them waits any more -> it goes, and
            # with it the announcement unless another task of the drive waits for space
            # (a task moved to another 下载目录 waits there, not here: final review regr3)
            queued = {t.id: _sched_mod().root_key(t.spec.out_dir) for t in self.tasks.values() if t.status == QUEUED}
            for rk, h in list(self._disk_holds.items()):
                if h.get("big"):
                    h["tasks"] = {t for t in h.get("tasks", ()) if queued.get(t) == rk}
                    if not h["tasks"]:
                        del self._disk_holds[rk]
                        dropped.append(("disk", rk))
                        if not self._disk_waiters(rk):
                            self._retire_disk_shortage(rk)
            # a shortage told with no gate of its drive closed (the hourly retry lifted it) and nobody waiting for space
            # or running after it did any more (paused, cancelled, removed, or ended with nothing new): over, so a
            # later one is told again (final review scheduler-3)
            for what, key in tuple(self._announced):
                if what == 'disk' and key not in self._disk_holds and not self._disk_waiters(key):
                    self._retire_disk_shortage(key)
            self._settle_told("idle")
        for what, key in dropped:
            _log.info("本机问题（%s，%s）已没有任务在等：撤销这个等待，之后再出问题会重新通知",
                      LOCAL_LABELS.get(what, what), key if isinstance(key, str) else ":".join(str(x) for x in key))

    def _held_here(self, st: TaskState) -> bool:
        """Under the lock: a gate of this machine is closed for ``st`` right now -- also for a task added while
        ``_local_gates`` probed (outside the lock), which gets its gate text in the next pass."""
        rk = _sched_mod().root_key(st.spec.out_dir)
        return (rk in self._root_holds or self._disk_hold_of(st, rk) is not None
                or self._net_target(st.spec) in self._net_holds)

    def _net_down(self, st: TaskState, errors: list, kind: Optional[ErrorKind], need_login: bool,
                  completed: bool, local: str = "") -> bool:
        """Outside the lock: does this attempt end TRANSIENT (a task the network gate did not just release) while the
        network is down?  Browser-signed listings (抖音 through the hidden signer, 小红书 logged in) report a
        dropped network only as 「HTTP 0」 / 「请求超时」 / a page that never loads, so the probe of the task's
        network gate decides, as for the gate: its answer (cached; a new probe gets ``PROBE_WAIT`` at most, else the
        last answer stands, whatever its age -- a slow name server on a dead network says "down" only after seconds,
        often longer than the cache's TTL before the next failure), or -- with no answer at all -- a closed gate of
        that target (another task waits for the network).  Passed or unknown -> False (an ordinary TRANSIENT
        failure).  The cache is not forgotten first (a TRANSIENT error is no sign of a dead network, and a fresh probe
        would mostly answer too late); ``_park`` forgets it once the task waits, so the gate looks again at once.
        A task the gate released (``net_probed``) is asked the same way, also for a network error (``local`` net): a
        network that keeps dropping parks it again every time; while the release's "up" is still fresh the probe
        passes and its failure is an ordinary one (a CDN host that never resolves cannot loop between the gate and a
        start).  v0.13: for such a task whose error is a network / connection one the release's answer is forgotten
        first and one fresh probe decides (``NET_REPROBE_WAIT`` at most): a network that dropped again right after the
        release sends it back to the gate instead of using an automatic retry; a probe that passes still makes it an
        ordinary failure.  Never raises."""
        if st.canceled or (st.pausing and not completed) or self._stop:
            return False
        reprobe = False
        if not (st.stalled and not completed):                  # (the watchdog's kill is TRANSIENT whatever was said)
            if not errors or need_login:
                return False
            err = errors[-1]
            what = local or _sched_mod().local_kind(err)
            k = kind if kind is not None else _sched_mod().classify_message(err)
            if what or k == ErrorKind.LOCAL:
                if not (st.net_probed and what == "net"):
                    return False                                # (it waits for this machine anyway, or is retried)
            elif k != ErrorKind.TRANSIENT:
                return False
            reprobe = st.net_probed and (what == "net" or _sched_mod().is_connection_error(err))
        nk = self._net_target(st.spec)
        if not nk:
            return False
        try:
            if reprobe:
                self._probes.forget(("net", nk))
            got = self._probes.get(("net", nk), lambda t=nk: _sched_mod().net_reachable(t),
                                   NET_REPROBE_WAIT if reprobe else _sched_mod().PROBE_WAIT)
        except Exception:  # noqa: BLE001 - (no probe thread …) the attempt must still end: unknown
            _sched_mod()._scheduler_log("net_down", traceback.format_exc())
            got = None
        if got is not None:
            return got is False
        with self._lock:                # (a task that parked meanwhile forgot the answer: its gate tells)
            return nk in self._net_holds

    def _park(self, st: TaskState, wait: str, err: str, room: Optional[tuple], reserve: int, reports: list) -> str:
        """Under the lock: close the ``wait`` gate (disk / root / net) ``st`` stopped at (announced once per problem,
        see ``reports``) and return the text the waiting task shows."""
        now = self.clock()
        rk = _sched_mod().root_key(st.spec.out_dir)
        if wait == "root":
            self._root_holds.setdefault(rk, now)
            self._probes.put(("root", rk), False)
            return BT_ROOT_WAIT if self._announce_root(rk, st.spec.out_dir, reports) else ROOT_WAIT
        if wait == "net":
            nk = self._net_target(st.spec)
            self._net_holds.setdefault(nk, now)
            self._probes.forget(("net", nk))                    # look again before anything of it starts
            self._announce(("net", nk), "net", NET_NOTICE.format(what=_sched_mod().net_what(st.spec.platform, nk)), reports)
            return NET_WAIT
        # disk: the free space right after the failed write decides how the wait ends
        free = room[0] if room else None
        h = self._disk_holds.get(rk)
        big = self._big_refusal(err, free, reserve)
        band = self._band_refusal(err, free, reserve)
        tell = False
        if band and h is not None and not h.get("big"):
            # refused with less than 保留空间 + 1 GB free while the whole drive waits already (保留空间 / a full disk):
            # that hold holds this task as well - never replaced by one of this task alone, which let every task
            # waiting at it start at once (final review regr2 scheduler-2)
            pass
        elif not big and free is not None and free < reserve and RESERVE_TAG in str(err or ""):
            # the downloader's 保留空间 check refused the next file below 保留空间 (nothing was written, the numbers are
            # right): the whole drive waits for 保留空间, as at the gate - with that text, never 「写不进去」 (final
            # review scheduler-2); a hold the drive has already holds this task as well
            if h is None or h.get("big"):
                h = self._disk_holds[rk] = {"since": now, "free": free, "full": False, "blind": False,
                                            "retry_at": 0.0, "reserve": reserve}
                tell = True                                     # (one file did not fit, now the whole drive)
        elif h is None or not h.get("full") or (h.get("big") and not big):
            # ... with 保留空间 still free (``big``) only that file does not fit: it waits alone - every other file is
            # checked against 保留空间 anyway, so the other tasks of the drive go on (final review lifecycle-5) - and is
            # tried again hourly like a drive whose numbers contradict the failure (more room than now, or an hour
            # later), unless the drive is down to less than 保留空间 + 1 GB (``band``): then it waits for room for its
            # file, like the gate, never hourly
            blind = (big and not band) or free is None or free >= reserve + _sched_mod().DISK_MARGIN
            h = self._disk_holds[rk] = {"since": now, "free": free, "full": True, "blind": blind, "big": big,
                                        "retry_at": now + _sched_mod().DISK_RETRY, "reserve": reserve, "tasks": set(), "need": {}}
            tell = True                                         # (told, or told anew in its new form: ``_tell_disk``)
        if h.get("big"):
            h["tasks"].add(st.id)
            known_size = _sched_mod().refused_size(err)
            if known_size > 0:
                h.setdefault('need', {})[st.id] = known_size
            if self._band_hold(h):
                # room for the file it was refused for (final review regr3 diskmodel-1), remembered with the task: the
                # tasks this band held before that are queued again, not started yet, wait here at once instead of
                # each listing its profile again to be refused again (regr3 scheduler-1; also after a restart)
                size = max(1, _sched_mod().refused_size(err))
                h.setdefault("need", {})[st.id] = st.band_need = size
                for t in self.tasks.values():
                    if (t is not st and t.band_need and t.status == QUEUED and t.id not in h["tasks"]
                            and _sched_mod().root_key(t.spec.out_dir) == rk):
                        h["tasks"].add(t.id)
                        h["need"][t.id] = t.band_need
                tell = True                                     # (the room the notice names may be more now)
        elif st.band_need and RESERVE_TAG in str(err or ""):
            st.band_need = max(1, _sched_mod().refused_size(err))            # (refused once more: the size of the file it is at now)
        if tell:
            self._tell_disk(rk, h, free, reserve, reports)
        st.disk_waited = st.disk_hit = rk
        self._disk_go.discard(rk)                               # 「仍然继续」 is over: the disk is full for real
        self._disk_go_free.pop(rk, None)
        h["text"] = _sched_mod().disk_wait_text(h.get("free"), reserve, h["retry_at"] if h.get("blind") else 0.0,
                                   bool(h.get("big")), self._disk_need(h, reserve))
        if self._band_hold(h):
            return _sched_mod().disk_wait_text(h.get("free"), reserve, 0.0, True, self._band_need(h, st.id, reserve))
        return h["text"]

    def _drop_big(self, st: TaskState, rk: str) -> None:
        """Under the lock: ``st`` stopped waiting for room for its file too big for 保留空间 (its third refusal): no
        hold outlives it, and the drive's announcement ends unless another hold or a task waiting for space is left."""
        h = self._disk_holds.get(rk)
        if h is not None and h.get("big"):
            h["tasks"].discard(st.id)
            if not h["tasks"]:
                del self._disk_holds[rk]
        if rk not in self._disk_holds and not self._disk_waiters(rk, st):
            self._announced.discard(("disk", rk))
            self._settle_told("idle")

    def go_on_disk(self) -> int:
        """「仍然继续」 of the 磁盘空间不足 notice: every disk gate opens now and the 保留空间 check is off for those
        drives (also in the workers they start) until a disk is really full again or the space came back (保留空间 +
        ``DISK_MARGIN``, and 1 GB more than the lifted hold had seen: a file too big for the reserve was refused with
        that much free).  Returns how many waiting tasks may start again.  It also covers a shortage whose refused task
        runs its hourly retry right now (no hold, nothing queued: its next refusal restarts it without the check, final
        review regr3 diskmodel-2)."""
        with self._lock:
            keys = set(self._disk_holds) | {_sched_mod().root_key(t.spec.out_dir) for t in self.tasks.values() if t.status == QUEUED}
            short = {k[1] for k in self._announced if k[0] == "disk"}
            short |= {t.disk_hit for t in self.tasks.values()
                      if t.status == RUNNING and t.disk_hit and t.disk_hit == _sched_mod().root_key(t.spec.out_dir)}
            keys |= short
            for k, h in self._disk_holds.items():
                if h.get("free") is not None:
                    self._disk_go_free[k] = int(h["free"])
            # ("came back": more than the drive has now) - only where space is short: a drive that just has queued
            # tasks (下载目录 changed to it) leaves 「仍然继续」 at the next pass once it has 保留空间 + 1 GB free, as
            # before - seeded with all its free space it kept the check off for good (final review regr4 scheduler-2)
            for k in short - set(self._disk_holds):
                got = self._probes.peek(("disk", k))
                if got and k not in self._disk_go_free:
                    self._disk_go_free[k] = int(got[0])
            self._disk_holds.clear()
            self._disk_go |= keys
            for k in keys:
                self._shortage_over(k)
            self._told.discard("disk")                          # (the GUI's 「仍然继续」 handles its notice itself)
            freed = []
            for st in self.tasks.values():
                st.band_need = 0
                if st.status == QUEUED and st.local_wait == "disk":
                    st.local_wait = ""
                    if _sched_mod().is_local_wait_text(st.message):
                        st.message = ""
                    freed.append(st)
        _log.info("「仍然继续」：不再等待磁盘空间（%d 个任务）", len(freed))
        for st in freed:
            self.on_change(st)
        self._wake.set()
        return len(freed)

    # ------------------------------------------------------------ 「需要人工验证」 holds (module docstring)
    def held_platforms(self) -> dict:
        """``{platform: {"since", "reason", "url"}}`` of every held platform (login_guard.json + a hold being
        written right now).  Never raises."""
        try:
            out = _sched_mod()._guard.all_held()
        except Exception:  # noqa: BLE001 - a broken guard file must never stop the queue
            out = {}
        for p in list(self._holding):
            out.setdefault(p, {"since": 0.0, "reason": "", "url": ""})
        with self._lock:
            self._wait_hold_cache = frozenset(out) | frozenset(self._holding)
            self._wait_hold_checked_at = _sched_mod().time.time()
        return out

    def release_verify(self, platform: str) -> bool:
        """The user solved the verification (「处理验证」): lift the hold and start the waiting tasks.  Returns
        True when the platform was held."""
        with self._lock:
            self._holding.discard(platform)
        try:
            was = _sched_mod()._guard.release(platform)
        except Exception:  # noqa: BLE001
            was = False
        if was:
            _log.info("%s 的人工验证已处理，带登录的任务继续", _platform_label(platform))
        self.refresh_verify_gates()
        return was

    def refresh_verify_gates(self) -> None:
        """Refresh notes after a conditional external release, without ever lifting another/new hold."""
        held = set(self.held_platforms())
        with self._lock:
            # the waiting tasks lose the note at once (a paused or full queue would keep showing it, lifecycle-8)
            stale = self._clear_stale_gates(held | self._holding)
        for st in stale:
            self.on_change(st)
        self._wake.set()

    def _clear_stale_gates(self, held: set) -> list[TaskState]:
        """Queued tasks still showing ``VERIFY_GATE`` although nothing holds them any more (their platform was
        released, or they no longer carry a login): the note goes.  Called under the lock; returns those tasks."""
        out = []
        for st in self.tasks.values():
            if st.status == QUEUED and st.message == VERIFY_GATE and not (
                    st.spec.platform in held and _sched_mod()._guard.carries_login(st.spec)):
                st.message = ""
                out.append(st)
        return out

    def _hold_platform(self, st: TaskState, err: str) -> None:
        """An attempt of ``st`` ended with need_verify: hold its platform (see the module docstring)."""
        p = st.spec.platform
        try:
            new = _sched_mod()._guard.hold(p, err or NEED_VERIFY_MSG, st.spec.url)
        except Exception:  # noqa: BLE001 - login_guard logs its own write failures; anything else is a bug
            _sched_mod()._scheduler_log("hold", traceback.format_exc())
            new = False
        finally:
            with self._lock:
                self._holding.discard(p)
        label = _platform_label(p)
        if p == "instagram":                    # v0.16: Instagram's account verification (a challenge)
            self._log(st, "warn", f"{label} 要求验证这个账号：带登录的 {label} 任务已暂停，不会自动重试；"
                                  "在「登录管理」里完成验证（或右键任务「处理验证」）后继续")
        else:
            self._log(st, "warn", f"{label} 要求人工验证：带登录的 {label} 任务已暂停，"
                                  "右键任务「处理验证」完成验证后继续")
        if new:
            try:
                self.on_notice(VERIFY_NOTICE_TITLE, IG_VERIFY_NOTICE if p == "instagram" else
                               f"{label} 要求人工验证（滑块 / 验证码 / 登录被拒）：带登录的 {label} "
                               "任务已暂停。右键该任务「处理验证」，在窗口里完成验证后自动继续")
            except Exception:  # noqa: BLE001
                pass

