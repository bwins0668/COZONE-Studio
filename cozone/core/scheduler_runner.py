"""Scheduler worker attempt runner, completion FSM & platform failure handling mixin."""
from __future__ import annotations

import copy
import logging
import os
import re
import sys
import traceback
import weakref
from dataclasses import replace
from typing import Callable, Optional

from . import platforms as _registry
from .errors import (
    LOCAL_LABELS,
    REASON_EVENT,
    ErrorKind,
)
from .events import folder_key
from .models import LONG_PLATFORMS, TaskSpec
from .task_results import ResultOwnerRef
from .task_state import (
    AUTO_UPDATE_NOTE,
    CANCELED,
    CLOCK_TOLERANCE,
    DONE,
    FAILED,
    GB,
    INCOMPLETE_PREFIX,
    INTERRUPTED_NOTE,
    NEED_LOGIN,
    NEED_VERIFY,
    PAUSED,
    PAUSED_NOTE,
    PLATFORM_FAIL_NOTE,
    QUEUED,
    REASONS,
    RESERVE_TAG,
    RUNNING,
    SPEED_WINDOW,
    STATUS_LABELS,
    TaskState,
    _as_int,
    _diagnostic_message,
    _platform_label,
    error_class,
    gb_text,
    is_expired_direct_link_task as is_expired_direct_link_task,
    no_login,
    parse_rate_limit_wait,
    rebind_task_source_url as rebind_task_source_url,
    rebind_task_state_source_url,
    redact_sensitive_text,
    size_text,
    validate_rebind_source_url,
)

from .scheduler_helpers import (
    _AfterLock,
    _ConnectionWorkerEnvironmentError,
    _StaleWorkerPreparation,
    _StoppedWorkerPreparation,
    _connection_worker_intent,
    _rests,
    _secs,
    _validated_connection_worker_environment,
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

class _SchedulerRunnerMixin:
    """Worker execution lifecycle, outcome resolution, throttling & platform auto-update mixin."""

    def _monotonic(self) -> float:
        fn = getattr(self, "monotonic_clock", None)
        if callable(fn):
            return float(fn())
        return float(_sched_mod().time.monotonic())

    def _log(self, st: TaskState, level: str, msg: str) -> None:
        st.logs.append((_sched_mod().time.strftime("%H:%M:%S"), level, _diagnostic_message(st.spec, msg)))
        if len(st.logs) > 3000:
            del st.logs[:1000]

    def _track_bytes(self, st: TaskState, ev: dict) -> None:
        name, done = ev.get("name", ""), int(ev.get("done") or 0)
        prev = st._file_bytes.get(name, 0)
        if done < prev:          # same file name started over (retry / fallback)
            prev = 0
        st.bytes_done += done - prev
        st._file_bytes[name] = done
        st._tracked = True       # v0.14 review core-4: the sizes of everything downloading now (display_progress)
        try:
            total = int(ev.get("total") or 0)
        except (TypeError, ValueError):
            total = 0
        if total > 0:
            st._file_totals[name] = total
        now = self._monotonic() if self is not None else float(_sched_mod().time.monotonic())
        st.last_bytes_at = now
        st._hist.append((now, st.bytes_done))
        while len(st._hist) > 2 and now - st._hist[0][0] > SPEED_WINDOW + CLOCK_TOLERANCE:
            st._hist.pop(0)
        t0, b0 = st._hist[0]
        dt = now - t0
        st.speed = (st.bytes_done - b0) / dt if dt > 0.0 and dt + CLOCK_TOLERANCE >= 0.2 else st.speed

    def _track_transfer(self, st: TaskState, ev: dict) -> None:
        """v0.14 (contract C2): a ``transfer`` event: the ``xfer_*`` fields (never the message), the torrent's folder as
        the task folder, ``bytes_done`` by the increments of the attempt's ``got`` only (a counter that went back never
        counts the same bytes twice), the saved snapshot at a new state."""
        state = str(ev.get("state") or "")
        new_state = state != st.xfer_state or not st.xfer

        def count(k: str) -> int:
            return max(0, _as_int(ev.get(k), 0))

        st.xfer_name = str(ev.get("name") or st.xfer_name)
        st.xfer_state = state
        st.xfer_done, st.xfer_total, st.xfer_uploaded = count("done"), count("total"), count("uploaded")
        st.xfer_down, st.xfer_up = float(count("down")), float(count("up"))
        st.xfer_peers, st.xfer_seeds, st.xfer_files = count("peers"), count("seeds"), count("files")
        eta = ev.get("eta")
        st.xfer_eta = max(0, _as_int(eta, 0)) if eta is not None else None
        st.xfer_hint = str(ev.get("hint") or "")
        got = count("got")
        if got > st.xfer_got:
            st.bytes_done += got - st.xfer_got
            st.xfer_got = got
        st.xfer_at = self._monotonic()
        folder = str(ev.get("folder") or "")
        if folder:
            st.folder = folder
        if new_state:
            st.xfer = st.xfer_snapshot()

    @staticmethod
    def _end_transfer(st: TaskState) -> None:
        """v0.14: a long task's attempt is over (or the program exits): its snapshot as it is now, no live rates."""
        if st.xfer_at or st.xfer_state:
            st.xfer = st.xfer_snapshot()
        st.xfer_down = st.xfer_up = 0.0
        st.xfer_peers = st.xfer_seeds = 0
        st.xfer_eta, st.xfer_hint, st.xfer_at = None, "", 0.0

    def _run(self, st: TaskState) -> None:
        with self._lock:
            run = self._control_run_locked(st)
        try:
            self._run_attempt(st)
        except Exception as error:  # startup notification/root checks precede the event reader's try block
            _sched_mod()._scheduler_log("attempt startup", traceback.format_exc())
            self._stop_failed_run(run)
            with self._lock:
                current = (self.tasks.get(st.id) is st and getattr(st, "_control_run_record", None) is run
                           and run["spec"] is st.spec and run["epoch"] == getattr(st, "_attempt_epoch", 0))
                finished = run.get("finished")
                if not current:
                    run["finished"] = True
                    self._release_control_process_locked(run)
            if current and not finished:
                self._finish_guard(st, [_diagnostic_message(st.spec, f"内部启动错误：{error}")], False, kind=ErrorKind.TRANSIENT)

    def _stop_failed_run(self, run: dict) -> None:
        """An event reader that failed cannot leave its original media process unowned."""
        proc = run.get("proc")
        if proc is None:
            return
        try:
            alive = proc.poll() is None
        except Exception:
            alive = True
        if alive:
            self._force_control_process(run, proc)
        self._observe_control_exit(run, proc)

    def capture_connection_owner_guard(self, spec: TaskSpec) -> Callable[[], bool]:
        """Bind a RAM-only connection grant to this exact live attempt.

        The connection manager calls this with the detached spec passed to its
        environment provider. This never creates a run or authorizes a source;
        a missing, changed or stopped owner produces a permanently false guard.
        """
        with self._lock:
            try:
                st = self.tasks.get(spec.id)
                run = getattr(st, "_control_run_record", None)
                if st is None or run is None or _connection_worker_intent(spec) is None:
                    return lambda: False
                binding = ResultOwnerRef.capture(st)
                expected = copy.deepcopy(spec.to_dict())
                if (not self._connection_attempt_current_locked(st, run, binding)
                        or st.spec.to_dict() != expected or run.get("finished") or run.get("exited")
                        or st.canceled or st.pausing or st.stopping or self._stop or self._exiting):
                    return lambda: False
            except Exception:
                return lambda: False
        owner_ref = weakref.ref(self)
        valid = True

        def current() -> bool:
            nonlocal valid
            owner = owner_ref()
            if owner is None:
                return False
            with owner._lock:
                if not valid:
                    return False
                try:
                    valid = bool(owner._connection_attempt_current_locked(st, run, binding)
                                 and st.spec.to_dict() == expected and not run.get("finished")
                                 and not run.get("exited") and not (st.canceled or st.pausing or st.stopping
                                                                  or owner._stop or owner._exiting))
                except Exception:
                    valid = False
                return valid

        return current

    def _prepare_connection_worker(self, st: TaskState, run: dict, binding: ResultOwnerRef):
        """Export an attempt-bound opaque environment outside the scheduler lock.

        This is not an authorization source: the connection manager owns grants
        and the worker/broker revalidates them. Nothing returned is persisted in
        a task, run record, command line or diagnostic.
        """
        try:
            with self._lock:
                intent = _connection_worker_intent(st.spec)
                if intent is None:
                    return None, None
                if not self._connection_attempt_current_locked(st, run, binding):
                    raise _StaleWorkerPreparation
                if st.canceled or st.pausing or self._stop:
                    raise _StoppedWorkerPreparation
                outgoing = copy.deepcopy(st.spec)
                expected = outgoing.to_dict()
                provider = self.connection_worker_environment
            if not callable(provider):
                raise _ConnectionWorkerEnvironmentError("来源会话未连接，请重新连接")
            try:
                provided = provider(outgoing)
            except Exception:
                raise _ConnectionWorkerEnvironmentError("来源会话未连接，请重新连接") from None
            environment = _validated_connection_worker_environment(provided)
            with self._lock:
                if not self._connection_attempt_current_locked(st, run, binding):
                    raise _StaleWorkerPreparation
                if st.canceled or st.pausing or self._stop:
                    raise _StoppedWorkerPreparation
                if (outgoing.to_dict() != expected or st.spec.to_dict() != expected
                        or _connection_worker_intent(st.spec) != intent):
                    raise _ConnectionWorkerEnvironmentError("来源连接任务已变化，请重新选择")
            return environment, outgoing
        except (_StaleWorkerPreparation, _StoppedWorkerPreparation):
            raise
        except Exception as error:
            with self._lock:
                if not self._connection_attempt_current_locked(st, run, binding):
                    raise _StaleWorkerPreparation from None
                if st.canceled or st.pausing or self._stop:
                    raise _StoppedWorkerPreparation from None
            if isinstance(error, _ConnectionWorkerEnvironmentError):
                raise
            raise _ConnectionWorkerEnvironmentError("来源会话未连接，请重新连接") from None

    def _connection_attempt_current_locked(self, st: TaskState, run: dict, binding: ResultOwnerRef) -> bool:
        return (isinstance(run, dict) and run.get("spec") is st.spec
                and run.get("epoch") == binding.scope[2]
                and isinstance(run.get("token"), str) and re.fullmatch(r"[0-9a-f]{32}", run["token"]) is not None
                and self.tasks.get(binding.task_id) is st
                and self._task_positions.get(binding.task_id) == binding.scope[1]
                and binding.matches(st) and st._control_run_record is run and st.status == RUNNING)

    def _connection_spec_current_locked(self, st, run, binding, outgoing) -> bool:
        if not self._connection_attempt_current_locked(st, run, binding):
            return False
        try:
            return st.spec.to_dict() == outgoing.to_dict()
        except Exception:
            return False

    def _discard_unfed_connection_worker(self, st: TaskState, run: dict, proc) -> None:
        """An obsolete child owns no spec: stop/reap it without touching its replacement row."""
        try:
            self._force_control_process(run, proc)
            code = proc.wait(timeout=5)
            with self._lock:
                run["exited"], run["code"] = True, code
        except Exception:
            # The original Job/budget retains a process whose exit is not yet
            # confirmed. Never invent a reaped flag or print capability values.
            _sched_mod()._scheduler_log("connection startup", "连接任务已变化，等待旧工作进程退出")
        finally:
            _sched_mod().close_control(proc)
            for name in ("stdout", "stderr"):
                stream = getattr(proc, name, None)
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass
            with self._lock:
                if st.proc is proc:
                    st.proc = None
                run["finished"] = True
                self._release_control_process_locked(run)

    def rebind_task_source_url(self, task_id: str, new_url: str, *, requeue: bool = True) -> TaskState:
        """Validate *new_url* (public HTTP/HTTPS only; reject BT/magnet & SSRF), rebind *task_id* in-place,
        preserve existing output path & ``.part`` partial data, and re-queue for Range resume."""
        clean_url = validate_rebind_source_url(new_url)
        st = self.tasks.get(task_id)
        if st is None:
            raise KeyError(f"未找到任务: {task_id}")
        if self._retire_bt(st):
            self.on_change(st)
            raise ValueError(st.message or "BT 任务不支持直链重绑")
        if st.spec.platform == "bt" or str(st.spec.url or "").lstrip().lower().startswith("magnet:"):
            raise ValueError("BT / 磁力任务不支持直链源地址重绑")
        if st.status == DONE:
            raise ValueError("已完成任务无需刷新直链源地址")
        if st.status == RUNNING:
            self.pause(task_id)

        with self._lock:
            if self.tasks.get(task_id) is not st:
                raise KeyError(f"未找到任务: {task_id}")
            if st.status == DONE:
                raise ValueError("已完成任务无需刷新直链源地址")
            active_owner = self.find_active(clean_url)
            if active_owner is not None and active_owner is not st:
                raise ValueError("该直链地址已在当前活跃队列中")

            prev_bytes_done = int(getattr(st, "bytes_done", 0) or 0)
            prev_cur_done = int(getattr(st, "cur_done", 0) or 0)
            prev_cur_total = getattr(st, "cur_total", None)

            rebind_task_state_source_url(st, clean_url)

            kept_out_dir = str(st.spec.out_dir or "")
            kept_folder = str(st.folder or "")
            kept_cur_name = str(st.cur_name or "")
            kept_part_bytes = int(getattr(st, "_rebind_part_bytes", 0) or 0)
            kept_cookies_none = (
                st.spec.platform == "sites"
                and isinstance(getattr(st.spec.options, "media", None), dict)
                and "candidate" in st.spec.options.media
            )

            if requeue and st.status != QUEUED:
                self._global_pause_ids.discard(task_id)
                if st.spec.platform in self._platform_pauses:
                    self._platform_single_allow.add(task_id)
                st.disk_waited = st.disk_hit = ""
                st.band_need = 0
                self._requeue(st, keep_logs=True, note="已刷新直链源地址，保留分片断点续传")
                st.spec.out_dir = kept_out_dir
                st.folder = kept_folder
                st.cur_name = kept_cur_name
                st.cur_done = max(prev_cur_done, kept_part_bytes)
                st.cur_total = prev_cur_total
                st.bytes_done = max(prev_bytes_done, kept_part_bytes)
                st.message = "已刷新直链源地址，继续断点续传"
            else:
                self._log(st, "info", "已刷新直链源地址，保留已下载分片")
            self._index_task_locked(st.id, st)

        if requeue:
            self._refresh(st)
            with self._lock:
                if self.tasks.get(task_id) is st:
                    if kept_out_dir:
                        st.spec.out_dir = kept_out_dir
                    if kept_cookies_none:
                        st.spec.cookies = None
                    self._index_task_locked(st.id, st)
        self.on_change(st)
        if requeue:
            self._wake.set()
        return st

    def _run_attempt(self, st: TaskState) -> None:
        pinned_out_dir = str(getattr(st, "_rebind_pinned_out_dir", "") or "")
        if pinned_out_dir:
            with self._lock:
                st.spec.out_dir = pinned_out_dir
        if self._retire_bt(st):
            with self._lock:
                record = getattr(st, "_control_run_record", None)
                if record is not None and record.get("spec") is st.spec:
                    record["finished"], record["final"] = True, "bt_removed"
                    self._release_control_process_locked(record)
            self.on_change(st)
            return
        with self._lock:
            control_run = self._control_run_locked(st)
            result_binding = ResultOwnerRef.capture(st)
        need_login = False
        need_verify = False
        errors: list[str] = []
        kind: Optional[ErrorKind] = None
        local = ""                   # "local" of the last error event (v0.12: disk / root / net)
        incomplete = False
        completed = False            # the worker sent ``done``: it finished on its own, no kill cut it short
        last_err_log = ""
        # v0.14: a long task (its stdin stays open for control lines; its worker may stop on request: ``done`` with
        # ``stopped``), a platform without a login (no NEED_LOGIN / NEED_VERIFY), the worker ran to its end
        long = st.spec.platform in LONG_PLATFORMS
        nologin = no_login(st.spec.platform)
        ran = False
        rc = None                    # v0.16: the worker's exit code
        begun = float(self.clock())  # v0.16: when this attempt began (the pacing's session)
        reason = ""                  # v0.16: the worker's ``reason`` event (errors.tell_reason)
        soft, soft_n = "", 0         # v0.16: the section a soft block cut, and how many in a row
        st.xfer_got = 0
        st.listing_settled = False              # v0.16 (C9): this attempt's listing has not ended yet
        self.on_change(st)
        if not _sched_mod().root_available(st.spec.out_dir):
            # the drive / share is gone (unplugged disk, network share): no worker; v0.12: the task waits for it
            msg = f"下载目录不可用：{st.spec.out_dir}"
            self._log(st, "error", msg)
            self._finish_guard(st, [msg], False, kind=ErrorKind.LOCAL, local="root", root_ok=False)
            return
        if st.canceled or st.pausing or self._stop:
            self._finish_guard(st, [], False)
            return
        try:
            connection_env, outgoing_connection_spec = self._prepare_connection_worker(st, control_run, result_binding)
        except _StaleWorkerPreparation:
            with self._lock:
                control_run["finished"] = True
                self._release_control_process_locked(control_run)
            return
        except _StoppedWorkerPreparation:
            self._finish_guard(st, [], False)
            return
        except _ConnectionWorkerEnvironmentError as error:
            msg = str(error)  # Only this fixed safe exception crosses the provider boundary.
            self._log(st, "error", msg)
            self._finish_guard(st, [msg], False, kind=ErrorKind.PERMANENT, root_ok=True)
            return
        proc = None
        try:
            control_run["budget_spawn_started"] = True
            lease = control_run.get("budget_lease")
            worker_env = None
            if lease is not None and lease.share_bps is not None:
                from .bandwidth_budget import ENV_KEY

                budget = lease.worker_env()
                worker_env = {ENV_KEY: budget[ENV_KEY]} if ENV_KEY in budget else {}
            if connection_env is not None:
                worker_env = dict(worker_env or {}, **connection_env)
            # Keep the original one-argument call in the default path for old drivers/probes.
            proc = _sched_mod().spawn_worker(self._job, worker_env=worker_env) if worker_env is not None else _sched_mod().spawn_worker(self._job)
            control_run["budget_spawn_resolved"] = True
            with self._lock:
                control_run["proc"] = proc
                stale_connection = (connection_env is not None and not self._connection_spec_current_locked(
                    st, control_run, result_binding, outgoing_connection_spec))
                stopped_connection = (connection_env is not None and not stale_connection
                                      and (st.canceled or st.pausing or self._stop))
                if not (stale_connection or stopped_connection):
                    st.proc = proc
                kill_now = st.canceled or st.pausing or self._stop   # cancel() / pause() / shutdown() during Popen
                completing = st.id in self._completing               # (this attempt is a 「补齐不完整」)
                self._completing.discard(st.id)
            if stale_connection or stopped_connection:
                self._discard_unfed_connection_worker(st, control_run, proc)
                with self._lock:
                    current = self._connection_attempt_current_locked(st, control_run, result_binding)
                if current:
                    if stopped_connection:
                        self._finish_guard(st, [], False)
                    else:
                        self._finish_guard(st, ["来源连接任务已变化，请重新选择"], False,
                                           kind=ErrorKind.PERMANENT, root_ok=True)
                return
            if kill_now:
                self._force_control_process(control_run, proc)
            spec = outgoing_connection_spec if outgoing_connection_spec is not None else st.spec
            if st.interrupted and int(getattr(spec.options, "stop_on_existing", 0) or 0) > 0:
                # the previous attempt was cut short: an incremental stop would now halt at the first files
                # it downloaded and never come back for the older posts -> full scan this once
                why = "补齐" if completing else "上次运行被中断"
                self._log(st, "info", f"{why}：本次忽略「只补新内容」做一次完整扫描")
                # (``rescan``: the scheduler's one full scan, not the user's choice - the B站 图文 stay incremental)
                spec = replace(spec, options=replace(spec.options, stop_on_existing=0, rescan=True))
            slow = self.throttled_sleep(spec)
            if slow is not None:
                # the platform was rate-limited recently: this attempt waits longer between its requests
                self._log(st, "info", f"{_platform_label(spec.platform)} 最近被限流，本任务请求间隔临时调为 "
                                      f"{_secs(slow)} 秒")
                spec = replace(spec, options=replace(spec.options, sleep=slow))
            if getattr(spec.options, "min_free_mb", 0) and _sched_mod().root_key(spec.out_dir) in self._disk_go:
                # v0.12 「仍然继续」: this attempt writes until the disk is really full (no 保留空间 check)
                self._log(st, "info", "已点「仍然继续」：本次不检查保留空间")
                spec = replace(spec, options=replace(spec.options, min_free_mb=0))
            # Freeze the actual outgoing option values: later changes to the live TaskSpec must not turn a probe
            # event into a download result (or suppress a real result). Keep the original State/Spec owner binding.
            spec = replace(spec, options=replace(spec.options))
            attempt_dry_run = bool(spec.options.dry_run)
            if long:
                with self._ctl_lock:
                    _sched_mod().feed_spec(proc, spec)       # (a stop request never goes out before the spec)
                    st.ctl_proc = proc
                with self._lock:                # stop_long('exit') while it was starting: it stops at once
                    late = self._exiting and not st.canceled and not st.pausing and \
                        self._stop_long_task(st, "exit")
                if late:
                    self._stop_worker(st, proc, "exit")
            else:
                if connection_env is not None:
                    with self._lock:
                        stale_connection = not self._connection_spec_current_locked(
                            st, control_run, result_binding, outgoing_connection_spec)
                        stopped_connection = not stale_connection and (st.canceled or st.pausing or self._stop)
                    if stale_connection or stopped_connection:
                        self._discard_unfed_connection_worker(st, control_run, proc)
                        with self._lock:
                            current = self._connection_attempt_current_locked(st, control_run, result_binding)
                        if current:
                            if stopped_connection:
                                self._finish_guard(st, [], False)
                            else:
                                self._finish_guard(st, ["来源连接任务已变化，请重新选择"], False,
                                                   kind=ErrorKind.PERMANENT, root_ok=True)
                        return
                _sched_mod().feed_spec(proc, spec)
            last_push = 0.0
            st.last_event_at = self._monotonic()
            for ev in _sched_mod().iter_events(proc):
                st.last_event_at = self._monotonic()      # any output, even a blank line, keeps the watchdog away
                t = ev.get("t")
                dirty = True
                if t == "bandwidth_wait":
                    from .download_policy import local_bandwidth_wait
                    value = local_bandwidth_wait(ev)
                    with self._lock:
                        current = (self.tasks.get(st.id) is st and st.status == RUNNING
                                   and st._control_run_record is control_run and control_run["proc"] is proc
                                   and control_run["spec"] is st.spec
                                   and control_run["epoch"] == getattr(st, "_attempt_epoch", 0)
                                   and not (st.canceled or st.pausing or st.stopping or self._stop))
                        if current and value is not None:
                            st.bandwidth_wait = value
                    dirty = current and value is not None
                elif t == "log":
                    msg = ev.get("msg", "")
                    if not msg.strip():
                        continue
                    lvl = ev.get("level", "info")
                    safe_msg = _diagnostic_message(st.spec, msg)
                    self._log(st, lvl, safe_msg)
                    if lvl == "error":
                        last_err_log = safe_msg.splitlines()[-1][:300]
                    if lvl in ("info", "warn") and not st.stopping:     # (v0.14: a stopping task keeps its note)
                        st.message = safe_msg.splitlines()[0][:200]
                    wait = parse_rate_limit_wait(msg, platform=st.spec.platform) if lvl in ("info", "warn") else None
                    if wait is not None:          # gallery-dl waits out a 429 inside the worker (soak F7)
                        self._rate_limit_wait(st, wait)
                elif t == "rate_limited":
                    # an engine announces a rate-limit wait it handles itself: cool the platform down, no failure
                    # (v0.13 ``cut``: Emitter.rate_cut, a listing the rate limit cut short)
                    try:
                        wait = float(ev.get("wait") or 0.0)
                    except (TypeError, ValueError):
                        wait = 0.0
                    self._rate_limit_wait(st, wait, str(ev.get("msg") or ""), cut=bool(ev.get("cut")))
                elif t == "total":
                    st.total = max(st.total, int(ev.get("n", 0)))
                elif t == "route":
                    # v0.12: what a share short link resolved to (a cut-short profile run marks its folders)
                    st.resolved_kind = str(ev.get("kind") or "")
                elif t == "file":
                    s = ev.get("status")
                    if not attempt_dry_run and not ev.get("dry_run"):
                        explanation = ev.get('skip_explanation') if s == 'skip' else None
                        self._record_task_result(st, control_run, result_binding, kind="file", status=s,
                                                 path=ev.get("path"), message=(explanation if isinstance(explanation, str)
                                                     and explanation else ev.get("msg") or ""))
                    side = ev.get("listing") is False   # v0.13: a side file (Emitter.side): no folder of a listing
                    if s == "ok":
                        st.ok += 1
                        if side:
                            st.side_ok += 1
                    elif s == "skip":
                        st.skip += 1
                    else:
                        st.fail += 1
                        why = "失败（本机问题）" if ev.get("local") else "失败"
                        self._log(st, "warn", f"{why}: {ev.get('path')} {ev.get('msg', '')}")
                    path = ev.get("path") or ""
                    # dry-run (probe) events describe files that were never written: they must not
                    # become the task folder and never reach the library index
                    if path and os.path.isabs(path) and not ev.get("dry_run"):
                        folder = os.path.dirname(path)
                        if not long:                # (v0.14: a long task's folder is its transfer's, the torrent's)
                            st.folder = folder
                        if s == "ok" and not side:
                            st.saved_folders[folder] = None         # a cut-short attempt marks it (_mark_cut_short)
                        if s in ("ok", "skip") and self.on_file is not None:
                            try:
                                self.on_file(st, s, path)
                            except Exception:  # noqa: BLE001 - an index hook must never break a task
                                pass
                    st._file_bytes.pop(os.path.basename(path), None)
                    st.end_streams(os.path.basename(path))       # (v0.14 review core-4)
                    st.total = max(st.total, st.finished)
                    if not st.stopping:
                        st.message = os.path.basename(path)
                elif t == "settled":
                    # v0.13 (Emitter.settled): that folder's listing ended complete with all its downloads: no
                    # interruption of this attempt marks it any more, its ``n`` saved files leave no gap (cut_short)
                    key = folder_key(ev.get("folder")) if ev.get("folder") else ""
                    if key:
                        for f in [f for f in st.saved_folders if folder_key(f) == key]:
                            st.saved_folders.pop(f, None)
                        st.settled_ok += max(0, _as_int(ev.get("n"), 0))
                        st.listing_settled = True       # v0.16 (C9): the bar may show a ratio now
                elif t == "bytes":
                    st.cur_name, st.cur_done, st.cur_total = ev.get("name", ""), ev.get("done", 0), ev.get("total")
                    self._track_bytes(st, ev)
                    dirty = self._monotonic() - last_push + CLOCK_TOLERANCE >= 0.3
                elif t == "transfer":
                    self._track_transfer(st, ev)        # v0.14 (C2): at most about once a second
                    if long and not attempt_dry_run and ev.get("folder"):
                        self._record_task_result(st, control_run, result_binding, kind="folder", status="reported",
                                                 path=ev["folder"], message="")
                elif t == "error":
                    kind = _sched_mod().kind_from_event(ev)
                    if kind in (ErrorKind.NEED_LOGIN, ErrorKind.NEED_VERIFY, ErrorKind.LOCAL):
                        control_run["protected_wait_error"] = True
                    local = str(ev.get("local") or "")
                    _coll = (getattr(getattr(st.spec, "options", None), "media", None) or {}).get("collection")
                    _is_zlib_task = isinstance(_coll, dict) and _coll.get("provider_id") == "zlibrary"
                    if nologin and not _is_zlib_task:
                        # v0.14: YouTube / BT never ask for a login or a verification: a dead end, not retried
                        if kind in (ErrorKind.NEED_LOGIN, ErrorKind.NEED_VERIFY):
                            kind = ErrorKind.PERMANENT
                    else:
                        need_login = need_login or bool(ev.get("need_login")) or kind == ErrorKind.NEED_LOGIN
                        need_verify = need_verify or bool(ev.get("need_verify")) or kind == ErrorKind.NEED_VERIFY
                    errors.append(ev.get("msg", ""))
                    self._log(st, "error", ev.get("msg", ""))
                elif t == "done":
                    incomplete = incomplete or bool(ev.get("incomplete"))
                    with self._lock:
                        if control_run["proc"] is proc:
                            control_run["stopped"] = bool(ev.get("stopped")) or control_run["stopped"]
                            control_run["completed"] = not bool(ev.get("stopped"))
                    if not ev.get("stopped"):
                        completed = True            # (v0.14 ``stopped``: on the scheduler's request, not completed)
                elif t == REASON_EVENT:
                    # v0.16: why this attempt ends (a REASONS code); a soft block cools the platform down at once
                    code = str(ev.get("code") or "")
                    if code in REASONS and code:
                        reason = code
                        if code == "soft_block" and not soft and not long:
                            soft = str(ev.get("section") or "") or "主页"
                            soft_n = self._soft_block(st, soft)
                if dirty:
                    last_push = self._monotonic()
                    self.on_change(st)
            rc = proc.wait()
            with self._lock:
                if control_run["proc"] is proc:
                    control_run["exited"], control_run["code"] = True, rc
            ran = True
            if long:
                _sched_mod().close_control(proc)
        except Exception as e:  # noqa: BLE001
            control_run["budget_spawn_resolved"] = True
            orphan = getattr(e, "started_worker", None)
            if orphan is not None:
                proc = orphan
                with self._lock:
                    control_run["proc"] = orphan
                    st.proc = orphan
            self._stop_failed_run(control_run)
            errors.append(_diagnostic_message(st.spec, f"无法启动下载进程: {e}"))
            kind = ErrorKind.TRANSIENT
            self._log(st, "error", errors[-1])
        finally:
            if proc is not None:
                _sched_mod().close_control(proc)
                for _stream_name in ("stdout", "stderr"):
                    _stream = getattr(proc, _stream_name, None)
                    _close_fn = getattr(_stream, "close", None)
                    if callable(_close_fn):
                        try:
                            _close_fn()
                        except Exception:  # noqa: BLE001
                            pass
        if need_verify and kind != ErrorKind.NEED_LOGIN:
            kind = ErrorKind.NEED_VERIFY        # a verification demand is never retried (unless NEED_LOGIN came last)
        # v0.14: a long task's worker that went away without ``done`` - or stopped although nobody asked - is lost;
        # v0.16: every task's (a crash, killed by someone else), never after the user's own kill or the watchdog's
        lost = ran and not completed and not (st.canceled or st.pausing or st.stalled or st.stopping or self._stop)
        self._finish_guard(st, errors, need_login, last_err_log, kind=kind, incomplete=incomplete, completed=completed,
                     local=local, lost=lost, reason=reason, soft=soft, soft_n=soft_n, exit_code=rc, begun=begun)

    def _record_task_result(self, st, run, binding, **event) -> None:
        with self._lock:
            if self.tasks.get(st.id) is not st or not binding.matches(st):
                return
            if "message" in event:
                event["message"] = _diagnostic_message(st.spec, event["message"])
            st.result_history = st.result_history.append_event(**event, attempt=run["token"], at=_sched_mod().time.time())

    def _finish_guard(self, st: TaskState, *args, **kwargs) -> None:
        """Always release an attempt's slot, including errors in bookkeeping and owner callbacks."""
        with self._lock:
            control_run = getattr(st, "_control_run_record", None)
        try:
            self._finish(st, *args, **kwargs)
        except Exception:  # noqa: BLE001 - finishing must not strand the row in RUNNING
            err = _diagnostic_message(st.spec, traceback.format_exc())
            _sched_mod()._scheduler_log(f"finish {st.id}", err)
            line = (err.strip().splitlines() or ["未知错误"])[-1][:240]
            with self._lock:
                proc, st.proc = st.proc, None
                st.pausing = st.stalled = False
                st.stopping, st.ctl_proc = "", None
                st.speed, st.ended = 0.0, _sched_mod().time.time()
                st.error_kind = ErrorKind.TRANSIENT.value
                st.message = f"内部错误：{line}（详情见 logs\\scheduler.log）"
                n = self._finish_errors[st.id] = self._finish_errors.get(st.id, 0) + 1
                st.status = CANCELED if st.canceled else FAILED
                if (not self._stop and not st.canceled and n == 1
                        and self._find_collection_locked(st.spec, exclude=st) is None):
                    st.status, st.retries = QUEUED, st.retries + 1
                    st.not_before = self.clock() + _sched_mod().retry_delay(1)
                    st.message += "；稍后自动重试一次"
                self._log(st, "error", st.message)
            if proc is not None:
                try:
                    if proc.poll() is None:
                        if control_run is not None:
                            self._force_control_process(control_run, proc)
                        else:
                            _sched_mod()._kill_tree(proc)
                except Exception:  # noqa: BLE001
                    _sched_mod()._scheduler_log("finish cleanup", _diagnostic_message(st.spec, traceback.format_exc()))
                if control_run is not None:
                    self._observe_control_exit(control_run, proc)
            try:
                self.on_change(st)
            except Exception:  # noqa: BLE001
                _sched_mod()._scheduler_log("finish on_change", _diagnostic_message(st.spec, traceback.format_exc()))
        finally:
            if control_run is not None:
                with self._lock:
                    same_attempt = (control_run["epoch"] == getattr(st, "_attempt_epoch", 0)
                                    and control_run["spec"] is st.spec)
                    control_run["finished"] = st.status != RUNNING or not same_attempt
                    if same_attempt and st.status != RUNNING:
                        control_run["final"] = st.status
                    self._release_control_process_locked(control_run)
                    if same_attempt:
                        st.bandwidth_wait = None
            until = self._yield_until.pop(st.id, None)
            if until is not None and st.status == PAUSED and not st.canceled and not self._stop:
                with self._lock:
                    st.status, st.not_before = QUEUED, until
                    st.message = self.cooldown_text(self._rate_key(st.spec))
                try:
                    self.on_change(st)
                except Exception:  # noqa: BLE001
                    _sched_mod()._scheduler_log("yield on_change", _diagnostic_message(st.spec, traceback.format_exc()))
            self._wake.set()

    def _rate_limit_wait(self, st: TaskState, wait: float, msg: str = "", cut: bool = False) -> None:
        """A worker is waiting out a rate limit by itself (gallery-dl "Waiting for N minutes (rate limit)", or
        an engine's ``rate_limited`` event): the task stays RUNNING, but its platform is put on the same
        cooldown as a RATE_LIMITED failure so no further task of that platform starts and runs into the same
        429 meanwhile (soak F7).  The task shows "限流等待至 HH:MM" until the worker goes on.  v0.13 ``cut`` (the
        event's ``cut``, ``Emitter.rate_cut``): the rate limit cut a listing short; the same cooldown, throttle and
        watchdog grace, but nothing waits in the worker: the log says 「平台限流：列表被截断，2 分钟内不再启动 X 的新
        任务」 (the task line too, until the worker's next line - the task ends 完成 / 不完整 as usual)."""
        maximum = 86400.0 if st.spec.platform == "tumblr" else _sched_mod().RATE_WAIT_MAX
        wait = max(1.0, min(maximum, float(wait or 0.0)))
        platform = st.spec.platform
        p = self._rate_key(st.spec)
        if platform in LONG_PLATFORMS:
            # v0.14: a long task never cools down or throttles its platform (its engine waits by itself)
            self._log(st, "warn", f"限流等待 {wait:.0f} 秒" + (f"（{msg[:80]}）" if msg else ""))
            return
        now = self.clock()
        until = now + wait
        with self._lock:
            extended = self._set_cool_until(p, until)
            self._throttle_raise(st)
        if extended:
            self._platform_changed(platform)    # the site chip belongs to the sites platform
        clock = _sched_mod().time.strftime("%H:%M:%S", _sched_mod().time.localtime(_sched_mod().time.time() + wait))
        if cut:
            st.message = RATE_CUT_TEXT.format(wait=_sched_mod()._wait_text(wait), platform=self._rate_label(p))
            if extended:
                self._log(st, "warn", st.message)
                _log.warning("%s 限流：任务 %s 的列表被截断，平台冷却至 %s", self._rate_label(p), st.id, clock)
            return
        run = getattr(st, "_control_run_record", None) or {}
        if ((platform == "sites" or self._download_policy.yield_long_waits) and wait + CLOCK_TOLERANCE >= 300
                and not run.get("protected_wait_error")
                and st.proc is not None and not (st.canceled or st.pausing or st.stopping or self._stop)):
            with self._lock:
                self._yield_until[st.id] = max(until, self.site_cooldown.get(self._rate_label(p), 0.0)
                                                      if platform == "sites" else self.cooldown_until.get(p, 0.0))
                st.pausing = True
            self._log(st, "warn", f"{self._rate_label(p)} 限流 {_sched_mod()._wait_text(wait)}：先让出名额，{clock} 后接着下")
            _sched_mod()._kill_tree(st.proc)
            return
        st.message = f"限流等待至 {clock}" + (f"（{msg[:80]}）" if msg else "")
        if extended:
            self._log(st, "warn", f"平台限流：下载进程等待 {wait:.0f} 秒（至 {clock}），期间不再启动 "
                                  f"{self._rate_label(p)} 的新任务")
            _log.warning("%s 限流：任务 %s 等待 %.0f 秒，平台冷却至 %s", self._rate_label(p), st.id, wait, clock)

    def _finish(self, st: TaskState, errors: list[str], need_login: bool, last_err_log: str = "",
                kind: Optional[ErrorKind] = None, incomplete: bool = False, completed: bool = False,
                local: str = "", root_ok: Optional[bool] = None, lost: bool = False, reason: str = "",
                soft: str = "", soft_n: int = 0, exit_code: Optional[int] = None,
                begun: Optional[float] = None) -> None:
        """Outcome of one attempt: final status, automatic retry (with back-off / rate-limit cooldown),
        platform-level failure handling and the per-task log file.  Separate from ``_run`` so the
        policy can be exercised without spawning worker processes.

        ``kind`` is the ErrorKind of the last ``error`` event (None -> keyword fallback on the message);
        ``incomplete`` comes from the ``done`` event; ``completed`` says the worker sent ``done`` (it
        finished on its own, so a 暂停 that arrived too late is ignored and the real outcome is kept).
        After ``shutdown()`` nothing is touched: the task was already re-queued for the next start.
        v0.12: ``local`` = the ``"local"`` of that error event (disk / root / net; '' -> read from the message),
        ``root_ok`` = the download drive was looked at already (``_run``).  A TRANSIENT / RATE_LIMITED error whose text
        is a full disk / a network that is down counts as LOCAL (``errors.refine_kind``).  A LOCAL attempt with a known
        cause -- and any failed attempt on a missing download drive -- *waits* at its gate (module docstring): QUEUED,
        no retry used, never FAILED (except ``DISK_STRIKES`` full disks in a row before anything was saved); one
        without a cause is retried like TRANSIENT.  None of them is a platform failure (no cooldown, no throttle, no
        automatic update).  A TRANSIENT attempt while the network is down (``_net_down``: its gate's probe, looked at
        before the lock) counts as LOCAL "net" as well; the hidden browser's crash never reaches ``_platform_failure``.

        Everything is decided under one lock hold, so ``pause()`` either lands before (the task ends PAUSED)
        or after (it sees a finished task and is a no-op) -- never in between (A2).  File system checks and writes
        stay outside that hold (A4): the download root (after a full disk also its free space) is looked at before it,
        the folder marker of a cut-short attempt is written right after it (``later``).

        v0.14 (contract C3, the module docstring's long tasks): ``lost`` = a long task's worker went away without
        ``done`` (or stopped unasked); a long task stopped for ``restart`` / ``exit`` is queued again (at the front /
        as interrupted); payload of the attempt (``xfer_got``) counts as written; a completed one is DONE with
        ``LONG_DONE``; its failures never cool, throttle or count as a platform failure.  A platform without a login
        (``no_login``) never ends NEED_LOGIN / NEED_VERIFY: PERMANENT.

        v0.16 (G2, the module docstring): ``reason`` = the worker's ``reason`` event; ``soft`` = the section a soft
        block cut ('' = none; ``_run`` cooled the platform down already), ``soft_n`` = how many in a row; ``lost``
        for every task, ``exit_code`` = its worker's, ``begun`` = clock() when the attempt began.  ``error_reason`` is
        set here (after ``_requeue`` on a retry), the rest of an Instagram listing (pacing) starts after the lock."""
        errors = [_diagnostic_message(st.spec, error) for error in errors]
        last_err_log = _diagnostic_message(st.spec, last_err_log)
        long = st.spec.platform in LONG_PLATFORMS
        if no_login(st.spec.platform):
            need_login = False
            if kind in (ErrorKind.NEED_LOGIN, ErrorKind.NEED_VERIFY):
                kind = ErrorKind.PERMANENT
        reason_ev = reason if reason in REASONS else ""     # v0.16: the worker's reason event
        # v0.16: the platform's pacing (a GUI callback: outside the lock), for a listing only
        pace_cfg = self.pacing_for(st.spec.platform) if _rests(st) and not long else None
        if lost and long:
            # the worker of a long task went away without done (a crash, or killed by someone else): a drive with less
            # than 保留空间 + 1 GB free is this machine's full disk (a native library's write fault), else it is retried
            room_now = _sched_mod().free_space(st.spec.out_dir)
            if room_now is not None and room_now[0] < self._reserve() + _sched_mod().DISK_MARGIN:
                with self._lock:                # (v0.14 review ux_docs-1: a drive only BT folders use says so)
                    bt = self._bt_path(_sched_mod().root_key(st.spec.out_dir))
                lost_text = (BT_LONG_LOST_DISK.format(drive=_sched_mod().drive_of(bt), free=gb_text(room_now[0])) if bt
                             else LONG_LOST_DISK.format(free=gb_text(room_now[0])))
                errors, kind, local = list(errors) + [lost_text], ErrorKind.LOCAL, "disk"
            else:
                errors, kind, local = list(errors) + [LONG_LOST], ErrorKind.TRANSIENT, ""
            self._log(st, "error", errors[-1])
        # a long task's payload this attempt counts as written as well (its files appear only once it is complete)
        wrote = st.ok > 0 or (long and st.xfer_got > 0)
        err = errors[-1] if errors else ""
        rk = _sched_mod().root_key(st.spec.out_dir)
        # the drive / share of the download folder (a dead network share can block for its whole timeout); also for
        # an attempt the watchdog killed (``stalled`` is set before the kill, its error only inside the lock): a
        # worker that hung on a vanished drive / share must not be retried as if the platform were at fault
        if root_ok is None:
            root_ok = not (errors or st.stalled) or _sched_mod().root_available(st.spec.out_dir)
            if errors or st.stalled:
                self._probes.put(("root", rk), bool(root_ok))
        # v0.12: after a full disk, the room left right now decides how the wait ends (outside the lock)
        disk = bool(errors) and root_ok and (local or _sched_mod().local_kind(err)) == "disk"
        room = _sched_mod().free_space(st.spec.out_dir) if disk else None
        if disk:
            self._probes.put(("disk", rk), room)
        reserve = self._reserve() if disk else 0
        # ... after an attempt that wrote files while its drive's shortage is told, whether 保留空间 is free again: a
        # DONE ends a shortage only then (final review regr3 diskmodel-8: 「磁盘空间够了」 below 保留空间)
        low = False
        if not disk and wrote:
            with self._lock:
                told = ("disk", rk) in self._announced
            r = self._reserve() if told else 0
            if r:
                got = _sched_mod().free_space(st.spec.out_dir)
                low = got is not None and got[0] < r
        # ... and after a TRANSIENT attempt (or a network error of a task the gate released), whether the network is
        # there at all (``_net_down``, cached; v0.14: not for a lost long worker, which is retried)
        net_down = bool(root_ok) and not lost and self._net_down(st, errors, kind, need_login, completed, local)
        reports: list = []
        retried = False
        with _AfterLock() as later, self._lock:
            if self._stop:
                return
            paused = st.pausing and not st.canceled and not completed
            # killed by the watchdog (_watchdog); a worker that finished on its own in that very moment is not
            stalled = st.stalled and not st.canceled and not paused and not completed
            why = st.stopping                   # v0.14: the stop a long task's worker was asked for ('' = none)
            st.pausing = st.stalled = False
            st.stopping, st.ctl_proc = "", None
            st.ended = _sched_mod().time.time()
            st.cur_name, st.cur_done, st.cur_total = "", 0, None
            st.speed = 0.0
            st.proc = None            # the Popen (and its pipe handles) is not needed once the attempt is over
            st.local_wait = ""        # (an attempt that ended waits nowhere until decided below)
            if long:
                self._end_transfer(st)
            if why in ("restart", "exit") and not (paused or st.canceled or stalled or completed):
                # v0.14: a long task stopped to start again with a new selection (at the front of the queue), or for
                # the exit (interrupted, as shutdown() leaves a running task: the next start goes on from its resume
                # point; nothing starts before that)
                if why == "restart":
                    self._requeue(st, keep_logs=True, note="按新的选择重新开始")
                    st.order = min((t.order or 0) for t in self.tasks.values()) - 1
                    st.message = RESTART_NOTE
                else:
                    st.status, st.message = QUEUED, INTERRUPTED_NOTE
                    gap, was = st.ok == 0 or st.cut_short, st.interrupted
                    st.mark_interrupted()
                    if not gap:
                        st.interrupted = was
                    self._log(st, "info", "已保存续传点：下次启动时接着下载")
                _log.info("任务 %s %s", st.id, _diagnostic_message(st.spec, st.message))
                self.on_change(st)
                self._wake.set()
                return
            if paused:
                # the user paused a running task: the worker was killed on purpose.  Not an outcome: no retry,
                # no platform bookkeeping, no log file; counters / logs / .part files stay for 继续.
                yield_until = self._yield_until.pop(st.id, None)
                st.status = QUEUED if yield_until is not None else PAUSED
                controlled = getattr(st, "_control_run_record", None)
                pause_note = ("已暂停" if controlled is not None and controlled.get("controlled_pause")
                              and controlled["epoch"] == getattr(st, "_attempt_epoch", 0)
                              and controlled["spec"] is st.spec else PAUSED_NOTE)
                st.message = self.cooldown_text(self._rate_key(st.spec)) if yield_until is not None else pause_note
                if yield_until is not None:
                    st.not_before = yield_until
                self._log(st, "info", st.message)
                if st.cut_short:
                    # new files were saved before the kill: 继续 must scan everything once, or the incremental
                    # stop would halt at those files and never fetch the older posts (A1)
                    st.mark_interrupted(reset_counters=False)
                    self._log(st, "info", "本次运行被中断：继续后将忽略「只补新内容」做一次完整扫描")
                    later.call(self._mark_cut_short, st, list(st.saved_folders))   # (the task may be deleted)
                _log.info("任务 %s 已暂停（新下载 %d）", st.id, st.ok)
                self.on_change(st)
                self._wake.set()
                return
            if stalled:
                # the worker went silent and the watchdog killed it: a TRANSIENT failure, whatever it said before
                kind, err = ErrorKind.TRANSIENT, _sched_mod().stall_message()
                errors = errors + [err]
                incomplete = False
            # v0.16: a web task's worker went away without done (a crash): the same, whatever it saved before
            lost_web = lost and not long and not paused and not st.canceled and not stalled
            if lost_web:
                kind, err = ErrorKind.TRANSIENT, PROCESS_LOST.format(code=_sched_mod().exit_code_text(exit_code))
                errors = errors + [err]
                incomplete = False
                reason_ev = "process_lost"
                self._log(st, "error", err)
            if kind is None and errors:
                kind = ErrorKind.NEED_LOGIN if need_login else _sched_mod().classify_message(err)
                if kind in (ErrorKind.NEED_LOGIN, ErrorKind.NEED_VERIFY) and no_login(st.spec.platform):
                    kind = ErrorKind.PERMANENT      # v0.14: YouTube / BT never ask for a login
            # A genuine account challenge survives a concurrent missing drive/full disk. Establish the hold before
            # local gates can requeue and return, so restoring the drive cannot restart the challenged account.
            hold = kind == ErrorKind.NEED_VERIFY and bool(errors) and not st.canceled and not self._stop
            if hold:
                self._holding.add(st.spec.platform)
                later.call(self._hold_platform, st, err)
            if errors and not stalled and kind in (ErrorKind.TRANSIENT, ErrorKind.RATE_LIMITED) and _sched_mod().local_kind(err):
                kind = ErrorKind.LOCAL          # v0.12 (errors.refine_kind): a full disk / a network that is down
            if net_down and kind == ErrorKind.TRANSIENT and errors and not st.canceled:
                # v0.12: the network probe failed right after this TRANSIENT attempt (「HTTP 0」, 「请求超时」 …):
                # this machine's network, not the platform -- the task waits at the network gate
                kind, local = ErrorKind.LOCAL, "net"
                why = _sched_mod().net_what(st.spec.platform, self._net_target(st.spec))
                self._log(st, "warn", f"失败时网络不可用（{why}）：按本机问题处理，不算平台失败")
            wait = ""                           # v0.12: the gate (disk / root / net) this attempt parks the task at
            if errors and not st.canceled and not root_ok:
                # the worker tripped over a missing drive (WinError 3 …): whatever the text says, a retry cannot help
                # and it is not the platform's fault; v0.12: the task waits for the drive instead of failing
                wait, err = "root", f"下载目录不可用：{st.spec.out_dir}"
                if errors[-1] != err:
                    self._log(st, "error", err)
            elif kind == ErrorKind.LOCAL and errors and not st.canceled:
                what = local or _sched_mod().local_kind(err)
                if what == "net" and st.net_probed and not net_down:
                    # released from the network gate after its probe passed, the probe still passes and the task still
                    # cannot connect: an ordinary failure (a network down again waits again, ``_net_down``)
                    kind = ErrorKind.TRANSIENT
                    self._log(st, "warn", "网络探测正常，但任务仍然连不上：按普通失败处理")
                elif what in ("disk", "root", "net"):
                    wait = what
                else:
                    self._log(st, "warn", "本机问题：不算平台失败，不触发内核更新")
            st.net_probed = False
            if wrote:
                # it saved files in this attempt, maybe the one a band wait held it for: a band refusal now records
                # the file it is at (``_park``), and no later band wait of its drive holds it for room it no longer
                # needs (final review regr4 scheduler-3)
                st.band_need = 0
            final_disk = False
            restart = ""
            if wait == "disk" and RESERVE_TAG in str(err or ""):
                # the 保留空间 check of a worker that started before 「仍然继续」 (later ones run without it): that
                # stays on, the task starts again at once without the check (final review regr3 diskmodel-3 /
                # scheduler-5); a check with more 保留空间 than is set now (lowered or turned off while it ran) is
                # stale: the setting now decides (regr3 diskmodel-7).  No wait, no strike, no retry used
                if rk in self._disk_go:
                    restart = GO_ON_RESTART
                elif reserve < int(getattr(st.spec.options, "min_free_mb", 0) or 0) * _MB:
                    restart = RESERVE_RESTART
                if restart:
                    wait = ""
            if wait == "disk":
                # the same task hit a full disk before saving anything DISK_STRIKES times in a row: it stops.  A file
                # refused with less than 保留空间 + 1 GB free is no strike: it waits for that much room, it is never
                # tried again before (final review regr2 scheduler-1)
                if not self._band_refusal(err, room[0] if room else None, reserve):
                    st.disk_strikes = st.disk_strikes + 1 if not wrote else 0
                elif wrote:
                    st.disk_strikes = 0
                if st.disk_strikes >= _sched_mod().DISK_STRIKES:
                    final_disk, wait, st.disk_strikes = True, "", 0
                    if self._big_refusal(err, room[0] if room else None, reserve):
                        self._drop_big(st, rk)          # (that file was this task's alone: nothing else waits for it)
                    else:
                        self._park(st, "disk", err, room, reserve, reports)     # (the other tasks still wait for space)
            if kind == ErrorKind.INCOMPLETE:
                incomplete = True
            st.error_kind = kind.value if (kind is not None and errors) else ""
            st.incomplete = False
            if restart:
                cut = st.cut_short
                self._requeue(st, keep_logs=True, note=restart)
                if cut:
                    st.interrupted = True                           # (the worker marked its folders, LOCAL_CUT_REASON)
                st.message = restart
                self._log(st, "info", f"{restart}（{err[:200]}）")
                retried = True
            elif wait:
                # v0.12: wait at the gate -- QUEUED, no retry used, not a failure; the worker marked the author folders
                # it saved files in (LOCAL_CUT_REASON), the next attempt ignores 「只补新内容」 once as well
                cut, folders = st.cut_short, list(st.saved_folders)
                self._requeue(st, keep_logs=True, note=f"本机问题（{LOCAL_LABELS[wait]}），等待后继续")
                if cut:
                    st.interrupted = True
                    if stalled:                                     # (a killed worker marked nothing itself)
                        later.call(self._mark_cut_short, st, folders)
                st.error_kind = ErrorKind.LOCAL.value
                st.local_wait = wait
                st.message = self._park(st, wait, err, room, reserve, reports)
                self._log(st, "warn", f"本机问题（{LOCAL_LABELS[wait]}）：{st.message}；不算失败，不用掉自动重试次数")
                retried = True
            else:
                if st.canceled:
                    st.status, st.message = CANCELED, "已取消"
                    if st.cut_short and not completed:
                        st.mark_interrupted(reset_counters=False)      # 重试 later must scan everything (A1)
                        self._log(st, "info", "本次运行被中断：重试时将忽略「只补新内容」做一次完整扫描")
                        # ... and so must the next subscription update, which is a new task (downloads-1)
                        later.call(self._mark_cut_short, st, list(st.saved_folders))
                elif final_disk:
                    told = DISK_BIG_FAILED if RESERVE_TAG in str(err or "") else DISK_FAILED
                    st.status, st.message = FAILED, told.format(n=_sched_mod().DISK_STRIKES)
                    st.error_kind = ErrorKind.LOCAL.value
                    self._log(st, "error", f"{st.message}（{err[:200]}）")
                elif stalled or lost_web:
                    # always retried (files saved before the hang / the crash or not); the next attempt scans everything
                    st.status, st.message = FAILED, err
                    st.mark_interrupted(reset_counters=False)
                    self._log(st, "info", "本次运行被中断：下次运行将忽略「只补新内容」做一次完整扫描")
                    if st.cut_short:                                    # (also once the retries are used up)
                        later.call(self._mark_cut_short, st, list(st.saved_folders))
                elif kind == ErrorKind.NEED_VERIFY and st.ok + st.skip == 0:
                    st.status = NEED_VERIFY
                    st.message = err or "需要验证"
                elif (need_login or kind == ErrorKind.NEED_LOGIN) and st.ok + st.skip == 0:
                    st.status = NEED_LOGIN
                    st.message = err or "需要登录"
                elif long and completed and not errors and (st.xfer or st.ok + st.skip):
                    # v0.14: a long task that completed (its files appear only at the end): the numbers of its transfer
                    st.status, st.message = DONE, self._long_done_text(st)
                    st.interrupted = False
                elif errors and st.ok + st.skip == 0:
                    st.status, st.message = FAILED, err
                elif st.ok + st.skip == 0 and st.fail == 0:
                    st.status = FAILED
                    st.message = "没有找到可下载的内容" + (f"：{last_err_log}" if last_err_log else "")
                else:
                    st.status = DONE
                    st.message = f"完成：新下载 {st.ok}，已存在 {st.skip}" + (f"，失败 {st.fail}" if st.fail else "")
                    if errors:
                        st.message += f"（{err[:80]}）"
                    if incomplete:
                        st.incomplete = True
                        st.message = INCOMPLETE_PREFIX + st.message
                    elif st.interrupted:
                        st.interrupted = False          # the full re-scan completed: incremental mode may resume
                if st.status == DONE:
                    st.disk_strikes = 0
                    if wrote and rk not in self._disk_holds and not self._disk_hitters(rk, st) and not low:
                        # this attempt wrote files on the drive and no gate of it is closed (e.g. the hourly retry of a
                        # full disk worked, or another task wrote files after the waiting one left): the shortage is
                        # over, a later full disk is a new problem.  A DONE with nothing new proves nothing - one that
                        # ran during the hourly retry while the refused task fails again (final review lifecycle-3 /
                        # scheduler-3: the end used to need a task that waited itself) - and neither does any other
                        # task's while one whose own attempt hit the full disk is queued or running again: its retry
                        # has not answered yet (final review regr2 scheduler-3 / ui-3: 「磁盘空间够了」, then the
                        # same refusal popped a new balloon every hour), nor one that left less than 保留空间 (``low``)
                        self._shortage_over(rk)
                        self._settle_told("back")
                    if not errors:
                        self._notified.discard(st.spec.platform)  # v0.12: 「平台多次失败」 may be said again
                if soft:
                    # v0.16: a soft block (``_run`` cooled the platform down along the ladder): what the task line says
                    label, where = _platform_label(st.spec.platform), _sched_mod().section_where(soft)
                    if st.status == FAILED:
                        st.message = SOFT_BLOCK_FAILED.format(label=label, where=where,
                                                              wait=_sched_mod()._wait_text(_sched_mod().soft_block_wait(soft_n)))
                        if soft_n >= _sched_mod().SOFT_BLOCK_PAUSE:
                            st.message += SOFT_BLOCK_PAUSED.format(n=soft_n, label=label)
                    elif st.status == DONE:
                        st.message += SOFT_BLOCK_DONE.format(where=where)
                why_code = self._reason_of(st, kind, reason_ev, soft, errors)
                st.error_reason = why_code

                # adaptive throttle: a rate-limited attempt slows the platform down, clean successes speed it up again
                # (v0.14: never for a long task; v0.16: a soft block raised it in ``_soft_block`` already)
                if errors and kind == ErrorKind.RATE_LIMITED and not st.canceled and not long and not soft:
                    self._throttle_raise(st)
                elif st.status == DONE and not errors and not incomplete:
                    self._throttle_success(st)

                # automatic retry: only TRANSIENT / RATE_LIMITED failures (and INCOMPLETE ones that got nothing); a
                # LOCAL one without a known cause like TRANSIENT (no cooldown: below only RATE_LIMITED cools a platform)
                max_retry = int(self.auto_retry() or 0)
                # (v0.16: a soft block is never retried and has its own cooldown)
                retryable = st.status == FAILED and not final_disk and not soft and kind in (
                    ErrorKind.TRANSIENT, ErrorKind.RATE_LIMITED, ErrorKind.INCOMPLETE, ErrorKind.LOCAL)
                rate_limited = st.status == FAILED and kind == ErrorKind.RATE_LIMITED and not long and not soft
                # v0.14: a platform with a shortest cooldown (RATE_MIN_COOLDOWN) cools down at least that long, says it
                # in hours / minutes, and its retry waits until the cooldown is over
                floor = _sched_mod().RATE_MIN_COOLDOWN.get(self._rate_key(st.spec),
                                              _sched_mod().RATE_MIN_COOLDOWN.get(st.spec.platform, 0.0)) if rate_limited else 0.0
                if rate_limited:
                    # the platform is throttling: pause its other queued tasks for the same back-off period
                    delay = _sched_mod().retry_delay(st.retries + 1, rate_limited=True)
                    p = self._rate_key(st.spec)
                    if floor:
                        delay = max(delay, floor)
                    until = self.clock() + delay
                    if self._set_cool_until(p, until):
                        later.call(self._platform_changed, st.spec.platform)
                    if floor:
                        self._log(st, "warn", f"平台限流：{_sched_mod()._wait_text(delay)}内不再启动 {self._rate_label(p)} 的新任务")
                    else:
                        self._log(st, "warn", f"平台限流：{delay:.0f} 秒内不再启动 {self._rate_label(p)} 的新任务")
                    _log.warning("%s 限流：%.0f 秒内不再启动新任务（任务 %s）", self._rate_label(p), delay, st.id)
                if retryable and st.retries < max_retry:
                    st.retries += 1
                    delay = _sched_mod().retry_delay(st.retries, rate_limited)
                    if floor:
                        delay = max(delay, floor, self._cool_until(self._rate_key(st.spec)) - self.clock())
                    reason = err.splitlines()[0][:80] if err else ""
                    self._requeue(st, keep_logs=True)
                    st.not_before = self.clock() + delay
                    st.error_reason = why_code              # (v0.16: _requeue cleared it)
                    if stalled:
                        st.message = f"{err}（{delay:.0f} 秒后，{st.retries}/{max_retry}）"
                    elif floor:
                        st.message = f"平台限流，{_sched_mod()._wait_text(delay)}后自动重试（{st.retries}/{max_retry}）：{reason}"
                    else:
                        head = "平台限流，" if rate_limited else ("本机问题，" if kind == ErrorKind.LOCAL else "失败，")
                        st.message = head + f"{delay:.0f} 秒后自动重试（{st.retries}/{max_retry}）：{reason}"
                    retried = True
                elif stalled and st.status == FAILED and kind == ErrorKind.TRANSIENT:
                    st.message = _sched_mod().stall_message(retry=False)
                if not retried:
                    st.disk_waited = st.disk_hit = ""           # (the run is over: its wait for space with it)
                    st.band_need = 0
                if soft and soft_n >= _sched_mod().SOFT_BLOCK_PAUSE and not self._stop:
                    # v0.16: soft blocks in a row pause the platform (after the lock: it pauses tasks, tells on_change)
                    later.call(self._pause_soft_blocked, st.spec.platform)
                # v0.16: pacing - a listing that ran rests the platform's next listings a while (``rest``, after it)
                pause_s, pace_why = (self._pace_rest(st, pace_cfg, float(self.clock()), begun)
                                     if pace_cfg and not st.canceled and not final_disk else (0.0, ""))
                if pause_s > 0:
                    label = _platform_label(st.spec.platform)
                    self._log(st, "info", (PACE_SESSION_LOG.format(label=label, hours=f"{pace_cfg.get('session_h'):g}",
                                                                   wait=_sched_mod()._wait_text(pause_s))
                                           if pace_why.startswith("连续") else
                                           PACE_REST_LOG.format(label=label, wait=_sched_mod()._wait_text(pause_s))))
                    later.call(self.rest, st.spec.platform, pause_s, pace_why)
        for r in reports:
            self._report_local(st, *r)
        self._report_overs()
        if retried:
            _log.info("任务 %s %s", st.id,
                      ("等待：" if st.local_wait else "失败，") + _diagnostic_message(st.spec, st.message)[:200])
            self.on_change(st)
            self._wake.set()
            return

        # final failure of a TRANSIENT error: several tasks of one platform failing the same way within a
        # short time look like a platform change -> update the extractors and retry once.  Dead links
        # (PERMANENT), login walls, unsupported features, rate limits and this machine's problems (LOCAL) never count,
        # nor does the hidden browser's crash (v0.12: retried like TRANSIENT, but an update cannot help it)
        if st.status == FAILED and kind == ErrorKind.TRANSIENT:
            if long:
                self._log(st, "info", LONG_FAIL_NOTE)   # v0.14: a dead torrent / a crash is no platform change
            elif _sched_mod().is_browser_crash(err):
                self._log(st, "info", "内置浏览器意外退出不算平台改版：不计入「平台多次失败」，不触发内核更新")
            elif _sched_mod().is_connection_error(err):
                # v0.13: a dropped / refused / timed-out connection (Wi-Fi gone, wake from sleep) is no platform change
                self._log(st, "info", CONN_FAIL_NOTE)
            elif st.error_reason == "process_lost":
                self._log(st, "info", PROCESS_LOST_NOTE)    # v0.16: a crashed worker is no platform change
            elif self._platform_failure(st, err):
                return

        try:
            _sched_mod()._write_log(st)
        except OSError as exc:
            _log.warning("写入任务 %s 日志失败（已忽略）：%s", st.id, redact_sensitive_text(str(exc)))
        _log.log(logging.INFO if st.status in (DONE, CANCELED) else logging.WARNING, "任务 %s %s：%s（%s）",
                 st.id, STATUS_LABELS.get(st.status, st.status),
                 _diagnostic_message(st.spec, st.message)[:200], _platform_label(st.spec.platform))
        self.on_change(st)
        self._wake.set()

    def _reason_of(self, st: TaskState, kind: Optional[ErrorKind], told: str, soft: str, errors: list) -> str:
        """v0.16: the ``error_reason`` of the attempt that ends now (its status is decided; under the lock): a soft
        block, a lost worker, the worker's own ``reason`` event when the outcome fits it; for Instagram also a
        verification (challenge) and a login problem of a task that carries a login (login_expired)."""
        if soft:
            return "soft_block"
        if told == "process_lost":
            return told
        if st.spec.platform != "instagram":
            return ""
        problem = st.login_problem
        logged_in = _sched_mod()._guard.carries_login(st.spec)
        if told == "anon_refused" and problem == NEED_LOGIN and not logged_in:
            return told
        if problem == NEED_VERIFY or (kind == ErrorKind.NEED_VERIFY and errors):
            return "challenge"
        if problem == NEED_LOGIN and logged_in:
            return "login_expired"
        return told if told == "private" else ""

    def _pause_soft_blocked(self, platform: str) -> None:
        """v0.16: ``SOFT_BLOCK_PAUSE`` soft blocks in a row: the platform pauses (after ``_finish``'s lock)."""
        if not self._stop:
            self.pause_platform(platform, reason="soft_block")

    @staticmethod
    def _long_done_text(st: TaskState) -> str:
        """v0.14 (contract C3 ⑦): the DONE text of a long task from its snapshot (``TaskState.xfer``):
        「完成：12 个文件，23.4 GB（上传 180 MB）」; without one (no transfer was ever reported) the usual text."""
        x = st.xfer or {}
        if x.get("total") or x.get("done") or x.get("files"):
            files = int(x.get("files") or 0) or st.ok + st.skip
            size = int(x.get("total") or 0) or int(x.get("done") or 0)
            return LONG_DONE.format(files=files, size=size_text(size), up=size_text(x.get("uploaded") or 0))
        return f"完成：新下载 {st.ok}，已存在 {st.skip}" + (f"，失败 {st.fail}" if st.fail else "")

    def _report_local(self, st: Optional[TaskState], what: str, text: str, new: bool = True) -> None:
        """v0.12: announce this machine's problem ``what`` (disk / root / net) once (``_announce``): ``on_local``,
        outside the lock and exception-safe; ``new`` False: the problem told already says ``text`` now
        (``on_local_text``, ``_tell_disk``)."""
        safe_text = _diagnostic_message(st.spec, text) if st is not None else redact_sensitive_text(text)
        _log.warning("本机问题（%s）%s%s：%s", LOCAL_LABELS.get(what, what),
                     f"，任务 {st.id}" if st is not None else "", "" if new else "（通知改为）", (safe_text or "")[:200])
        try:
            (self.on_local if new else self.on_local_text)(what, text)
        except Exception:  # noqa: BLE001 - a hook must never break the scheduler
            _sched_mod()._scheduler_log("on_local", traceback.format_exc())

    # ------------------------------------------------------------ platform-level failures
    def _platform_failure(self, st: TaskState, err: str) -> bool:
        """Record a final retryable failure.  Returns True when the task was handed to the
        automatic-update path (it will be re-queued; the caller must not finalise it).  v0.17 (contract C7): nothing is
        recorded or told for a platform without ``failure_notice`` (「其他网站」)."""
        p, cls, now = st.spec.platform, error_class(err), self.clock()
        if not _sched_mod().failure_notice(p):
            return False
        notify = False
        with self._lock:
            if st.auto_updated:          # failed again after the update -> give up with a clear note
                if PLATFORM_FAIL_NOTE not in st.message:
                    st.message = f"{st.message[:120]}；{PLATFORM_FAIL_NOTE}" if st.message else PLATFORM_FAIL_NOTE
                self._log(st, "error", PLATFORM_FAIL_NOTE)
                notify = self._may_notify(p, now)
            else:
                hist = [h for h in self._failures.get(p, []) if now - h[0] <= _sched_mod().FAILURE_WINDOW + CLOCK_TOLERANCE]
                hist.append((now, cls, st.id))
                self._failures[p] = hist[-100:]
                same_ids = {tid for _, c, tid in hist if c == cls}
                victims = [t for t in (self.tasks.get(i) for i in same_ids)
                           if t is not None and t.status == FAILED and not t.auto_updated]
                if len(same_ids) >= _sched_mod().FAILURE_THRESHOLD and st in victims:
                    if self._may_auto_update(now, p):
                        self._updating = True
                        for v in victims:
                            v.auto_updated = True
                        self._start_task_thread((v.id for v in victims), self._auto_update_and_requeue,
                                                (p, victims), name="og-auto-update")
                        return True
                    # cannot update (disabled / updated recently): just tell the user once
                    for v in victims:
                        if PLATFORM_FAIL_NOTE not in v.message:
                            v.message = f"{v.message[:120]}；{PLATFORM_FAIL_NOTE}" if v.message else PLATFORM_FAIL_NOTE
                            self._log(v, "error", PLATFORM_FAIL_NOTE)
                        if v is not st:
                            self.on_change(v)
                    notify = self._may_notify(p, now)
        if notify:
            _log.warning("%s 的多个任务连续失败：%s", _platform_label(p), PLATFORM_FAIL_NOTE)
            try:
                self.on_notice("平台多次失败", f"{_platform_label(p)} 的多个任务连续失败，{PLATFORM_FAIL_NOTE}")
            except Exception:  # noqa: BLE001
                pass
        return False

    def _may_notify(self, platform: str, now: float) -> bool:
        """v0.16: 「平台多次失败」 for ``platform`` may be said now - at most once per ``NOTICE_EVERY`` (a success in
        between no longer re-arms it at once; a clock set back does).  Records it (under the lock)."""
        last = self._notified_at.get(platform)
        if last is not None and -CLOCK_TOLERANCE <= now - last < _sched_mod().NOTICE_EVERY - CLOCK_TOLERANCE:
            return False
        self._notified_at[platform] = now
        self._notified.add(platform)
        return True

    def _may_auto_update(self, now: float, platform: str = "") -> bool:
        """An automatic extractor update may start for ``platform``: v0.16 only one whose kernel can be updated
        (gallery-dl / yt-dlp, ``platforms.kernel_of``), not within ``UPDATE_COOLDOWN`` of the last automatic one for
        that kernel nor of any installed update (``last_update_time``: an update renews both kernels).  v0.18: only a
        platform whose descriptor says ``auto_update`` (the ten of v0.16) - a newer one's failures never update the
        kernels Instagram uses (they are still told as 「平台多次失败」)."""
        try:
            if not (_registry.is_known(platform) and _registry.info(platform).auto_update):
                return False
            kernel = _registry.kernel_of(platform)
            if kernel not in self.updatable_kernels:
                return False
            if not self.check_updates() or self._updating:
                return False
            if now - self._last_auto_update.get(kernel, 0.0) + CLOCK_TOLERANCE < _sched_mod().UPDATE_COOLDOWN:
                return False
            return now - float(self.last_update_time() or 0.0) + CLOCK_TOLERANCE >= _sched_mod().UPDATE_COOLDOWN
        except Exception:  # noqa: BLE001
            return False

    def _auto_update_and_requeue(self, platform: str, victims: list[TaskState]) -> None:
        # while the update runs the victims wait as queued tasks that cannot start yet: an unfinished state, so the
        # owner neither records them as failed subscriptions nor closes an automatic batch with them (lifecycle-5)
        with self._lock:
            for v in victims:
                if v.id in self.tasks and v.status == FAILED:
                    if self._find_collection_locked(v.spec, exclude=v) is not None:
                        continue
                    v.status, v.message = QUEUED, AUTO_UPDATE_NOTE
                    v.not_before = self.clock() + _sched_mod().UPDATE_PARK
                self._log(v, "warn", "疑似平台改版：自动更新内核后重试")
        for v in victims:
            self.on_change(v)
        _log.warning("%s 疑似改版：%d 个任务同样失败，自动更新内核", _platform_label(platform), len(victims))
        summary = ""
        try:
            fn = self.apply_updates or _sched_mod()._default_apply_updates
            res = fn() or {}
            parts = []
            for pkg, r in res.items():
                if isinstance(r, dict) and r.get("status") == "updated":
                    parts.append(f"{pkg.replace('_', '-')} {r.get('version', '')}".strip())
            if parts:
                summary = "已更新 " + "，".join(parts)
            elif res.get("error"):
                # nothing installed: e.g. BUSY (another update running) or a download failure
                summary = f"未更新（{str(res['error'])[:100]}）"
            else:
                summary = "内核已是最新"
        except Exception as e:  # noqa: BLE001
            summary = f"更新失败：{type(e).__name__}: {e}"
        _log.info("自动更新内核结束：%s，重新排队 %s 的 %d 个任务", summary, _platform_label(platform), len(victims))
        if summary.startswith("已更新"):
            try:
                self.on_engines_updated(summary)
            except Exception:  # noqa: BLE001 - a hook must never break the scheduler
                _sched_mod()._scheduler_log("on_engines_updated", traceback.format_exc())
        self._last_auto_update[_registry.kernel_of(platform)] = self.clock()
        with self._lock:
            self._updating = False
            for v in victims:
                if v.id not in self.tasks or v.status != QUEUED or v.message != AUTO_UPDATE_NOTE:
                    continue                    # the user paused / cancelled / removed it meanwhile
                v.retries += 1
                self._requeue(v, keep_logs=True)
                v.not_before = 0.0
                v.auto_updated = True
                self._log(v, "info", f"自动更新内核：{summary}，重新排队")
                v.message = (summary if summary.startswith("内核") else f"内核{summary}") + "，重新排队"
        for v in victims:
            self.on_change(v)
        self._wake.set()

