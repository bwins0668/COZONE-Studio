"""Scheduler pure helper functions, wait formatters & thread-safe task collection wrappers."""
from __future__ import annotations

import logging
import math
import os
import re
import subprocess
import sys
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional

from . import platforms as _registry
from .errors import (
    ErrorKind,
)
from .task_state import (
    GB,
    _platform_label,
    gb_text,
)
from .worker_proc import _JobObject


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


def failure_notice(platform) -> bool:
    """v0.17 (contract C7): whether repeated failures of ``platform`` are told as 「平台多次失败」 - its registry
    entry's ``failure_notice`` (False for 「其他网站」: many sites behind one key); True for a key the registry does
    not know."""
    try:
        return bool(getattr(_registry.info(platform), "failure_notice", True))
    except (KeyError, TypeError):
        return True


def soft_block_wait(n: int) -> float:
    """v0.16: the cooldown after the ``n``-th soft block in a row (30 min, 1 h, 2 h, then doubling up to the cap)."""
    n = max(1, int(n or 1))
    if n <= len(_sched_mod().SOFT_BLOCK_WAITS):
        return _sched_mod().SOFT_BLOCK_WAITS[n - 1]
    return min(_sched_mod().SOFT_BLOCK_CAP, _sched_mod().SOFT_BLOCK_WAITS[-1] * 2 ** (n - len(_sched_mod().SOFT_BLOCK_WAITS)))


def exit_code_text(rc) -> str:
    """v0.16: a worker's exit code as the user is told it: a small one as it is, a Windows status as 0xC0000005."""
    if isinstance(rc, bool) or not isinstance(rc, int):
        return "未知"
    if 0 <= rc <= 255:
        return str(rc)
    return f"0x{rc & 0xFFFFFFFF:08X}"


def refused_size(err: str) -> int:
    """The size (bytes) of the file the downloader's 保留空间 check refused, rounded up (its text rounds to 0.1 GB /
    1 MB): room for that much more than 保留空间 lets the file fit.  0 when the text names none."""
    m = _REFUSED_SIZE.search(str(err or ""))
    if not m:
        return 0
    v = float(m.group(1))
    return int((v + 0.05) * GB) if m.group(2) == "GB" else int((v + 0.5) * _MB)


def _free_text(free: int, limit: int) -> str:
    """``gb_text(free)`` of a drive with less than ``limit`` free, rounded down where rounding would make it read like
    that limit (「剩余 3 GB … 空出到 3 GB 以上」 at 2.96 GB, 「只剩 2 GB，低于保留空间 2 GB」 at 1.97 GB)."""
    t = gb_text(free)
    if limit and free < limit and t == gb_text(limit) and free >= GB // 10:
        return f"{math.floor(free / GB * 10 + 1e-6) / 10:g} GB"
    return t


def disk_wait_text(free: Optional[int], reserve: int, retry_at: float = 0.0, big: bool = False,
                   need: int = 0) -> str:
    """The text of a task waiting for disk space: 「等待磁盘空间：剩余 1.2 GB（保留 2 GB）」; with more free than
    保留空间 it names what the wait ends at (``need``): 「…剩余 2.5 GB，空出到 3 GB 以上后继续（保留 2 GB）」.
    A full disk whose numbers cannot be trusted says when it is tried again, and so does a file the 保留空间 check
    refused (``big``) - one refused with less than 保留空间 + 1 GB free names the free space it waits for instead."""
    if retry_at:
        at = _sched_mod().time.strftime("%H:%M", _sched_mod().time.localtime(retry_at))
        if big and free is not None:
            keep = f"（保留 {gb_text(reserve)}）" if reserve else ""
            return f"{DISK_WAIT_PREFIX}剩余 {gb_text(free)}，下一个文件放不下{keep}，{at} 再试一次"
        return f"{DISK_WAIT_PREFIX}写入时磁盘已满，{at} 再试一次（也可右键任务「仍然继续」）"
    tail = f"（保留 {gb_text(reserve)}）" if reserve else ""
    if need and free is not None and free >= reserve:
        head = f"{DISK_WAIT_PREFIX}剩余 {_free_text(free, need)}"
        return f"{head}，{'下一个文件放不下，' if big else ''}空出到 {gb_text(need)} 以上后继续{tail}"
    head = f"{DISK_WAIT_PREFIX}剩余 {_free_text(free, reserve)}" if free is not None else f"{DISK_WAIT_PREFIX}磁盘已满"
    return head + tail


def is_local_wait_text(msg: str) -> bool:
    """``msg`` is the text of a task waiting for this machine (a restored task may still show one)."""
    m = str(msg or "")
    return m.startswith(DISK_WAIT_PREFIX) or m in (ROOT_WAIT, NET_WAIT, BT_ROOT_WAIT)


def drive_of(path) -> str:
    """「E:」 / 「\\\\server\\share」 of ``path`` (what a BT notice names), the path itself when it has no anchor."""
    try:
        return Path(str(path or "")).anchor.rstrip("\\/") or str(path or "")
    except Exception:  # noqa: BLE001
        return str(path or "")


def net_what(platform: str, target: tuple) -> str:
    """What the network notice names: the proxy that cannot be reached, else the platform."""
    if target and target[0] == "proxy":
        return f"连不上代理 {target[1]}:{target[2]}"
    return f"{_platform_label(platform)}的域名解析失败" if platform else "域名解析失败"


def _dur(secs: float) -> str:
    """'30 分钟' / '2 秒' for the watchdog messages."""
    return f"{secs / 60:g} 分钟" if secs >= 60 else f"{secs:g} 秒"


def _wait_text(secs: float) -> str:
    """「2 分钟」 / 「90 秒」 of a cooldown (minutes only when whole; v0.14: 「1 小时」 for whole hours)."""
    s = max(1, int(round(float(secs))))
    if s >= 3600 and s % 3600 == 0:
        return f"{s // 3600} 小时"
    return f"{s // 60} 分钟" if s >= 60 and s % 60 == 0 else f"{s} 秒"


def stall_message(retry: bool = True) -> str:
    """「下载进程 30 分钟无响应，已结束，稍后自动重试」 (``retry`` False: without the last part)."""
    return f"下载进程 {_sched_mod()._dur(_sched_mod().WATCHDOG_SECS)}无响应，已结束" + ("，稍后自动重试" if retry else "")


def retry_delay(n: int, rate_limited: bool = False) -> float:
    """Seconds to wait before automatic retry number ``n`` (1-based).

    Normal errors: 20, 60, 180, 600, 600 …; rate-limited errors: 120, 360, 600, 600 … (all scaled
    by ``RETRY_DELAY``, which tests shorten)."""
    mult = _BACKOFF_MULT[min(max(1, int(n)), len(_BACKOFF_MULT)) - 1]
    base = _sched_mod().RETRY_DELAY * (_sched_mod().RATE_LIMIT_FACTOR if rate_limited else 1)
    return float(min(base * mult, _sched_mod().RETRY_DELAY * _BACKOFF_CAP_MULT))


def throttle_sleep(sleep, level: int) -> float:
    """The request interval of a task whose platform is at throttle ``level``: its own ``sleep`` (or
    ``THROTTLE_MIN_SLEEP`` when that is 0) x 2 ** level, never more than x 8."""
    try:
        base = float(sleep or 0)
    except (TypeError, ValueError):
        base = 0.0
    base = base if base > 0 else _sched_mod().THROTTLE_MIN_SLEEP
    return base * (2 ** max(0, min(int(level), _sched_mod().THROTTLE_MAX_LEVEL)))


def throttle_gap(level: int) -> float:
    """Minimum seconds between two task starts of a platform at throttle ``level`` (0 = no gap):
    10, 20, 40 s (scaled by ``RETRY_DELAY``, which tests shorten)."""
    level = max(0, min(int(level), _sched_mod().THROTTLE_MAX_LEVEL))
    return 0.0 if level == 0 else _sched_mod().RETRY_DELAY * _sched_mod().THROTTLE_GAP * (2 ** (level - 1))


def _secs(v: float) -> str:
    return f"{v:g}"


def worker_command() -> tuple[list[str], Optional[str]]:
    if getattr(sys, "frozen", False):
        return [sys.executable, "--worker"], None
    root = str(Path(__file__).resolve().parents[2])
    return [sys.executable, "-m", "cozone", "--worker"], root


_CONNECTION_PIPE_ENV = "COZONE_COLLECTION_PIPE"
_CONNECTION_NONCE_ENV = "COZONE_COLLECTION_NONCE"
_CONNECTION_ENV_KEYS = frozenset((_CONNECTION_PIPE_ENV, _CONNECTION_NONCE_ENV))
_CONNECTION_PIPE = re.compile(r"\\\\\.\\pipe\\og-collection-[0-9a-f]{32}")
_CONNECTION_NONCE = re.compile(r"[0-9a-f]{64}")


class _ConnectionWorkerEnvironmentError(RuntimeError):
    """A fixed safe error; provider exceptions and credential values must not be logged."""


class _StaleWorkerPreparation(RuntimeError):
    pass


class _StoppedWorkerPreparation(RuntimeError):
    pass


def _connection_worker_intent(spec) -> Optional[dict]:
    media = getattr(getattr(spec, "options", None), "media", None)
    if not isinstance(media, dict) or "connection" not in media:
        return None
    try:
        from .collection_connection import connection_from_spec

        intent = connection_from_spec(spec)
        if not isinstance(intent, dict):
            raise ValueError
        return intent
    except Exception:
        raise _ConnectionWorkerEnvironmentError("来源连接任务无效，请重新连接") from None


def _validated_connection_worker_environment(value) -> dict[str, str]:
    try:
        if not isinstance(value, Mapping) or len(value) != 2 or set(value) != _CONNECTION_ENV_KEYS:
            raise ValueError
        pipe, nonce = value[_CONNECTION_PIPE_ENV], value[_CONNECTION_NONCE_ENV]
        if (not isinstance(pipe, str) or len(pipe) > 128 or _CONNECTION_PIPE.fullmatch(pipe) is None
                or not isinstance(nonce, str) or _CONNECTION_NONCE.fullmatch(nonce) is None):
            raise ValueError
        return {_CONNECTION_PIPE_ENV: pipe, _CONNECTION_NONCE_ENV: nonce}
    except Exception:
        raise _ConnectionWorkerEnvironmentError("来源会话环境无效，请重新连接") from None


def spawn_worker(job: Optional["_JobObject"] = None, *, worker_env=None) -> subprocess.Popen:
    """Start one ``--worker`` process (stdin open, stdout = merged event stream) and put it into
    ``job`` when given.  The caller sends the TaskSpec with :func:`feed_spec` and reads events with
    :func:`iter_events`; shared by the task scheduler and the platform health probe (core/health.py)."""
    cmd, cwd = _sched_mod().worker_command()
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1", PYTHONDONTWRITEBYTECODE="1")
    from .bandwidth_budget import ENV_KEY
    env.pop(ENV_KEY, None)                 # independent health/CLI runs never inherit a stale lease
    for key in _CONNECTION_ENV_KEYS:
        env.pop(key, None)                 # a normal worker/probe never inherits a parent session
    if worker_env is not None and ENV_KEY in worker_env:
        env[ENV_KEY] = worker_env[ENV_KEY]
    if worker_env is not None and any(key in worker_env for key in _CONNECTION_ENV_KEYS):
        if set(worker_env) - (_CONNECTION_ENV_KEYS | {ENV_KEY}):
            raise _ConnectionWorkerEnvironmentError("来源会话环境无效，请重新连接")
        env.update(_validated_connection_worker_environment(
            {key: worker_env[key] for key in _CONNECTION_ENV_KEYS if key in worker_env}))
    flags = getattr(_sched_mod().subprocess, "CREATE_NO_WINDOW", 0) | getattr(_sched_mod().subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    proc = _sched_mod().subprocess.Popen(cmd, cwd=cwd, env=env, stdin=_sched_mod().subprocess.PIPE, stdout=_sched_mod().subprocess.PIPE,
                            stderr=_sched_mod().subprocess.STDOUT, creationflags=flags)
    if job is not None:
        try:
            job.assign(proc)
        except Exception as error:
            # Preserve ownership even when assignment fails after Popen returned a live child.
            error.started_worker = proc
            raise
    return proc


def _scheduler_log(where: str, text: str) -> None:
    """Append one entry to logs/scheduler.log (the scheduler thread has no task to log into)."""
    try:
        _sched_mod()._log.error("%s: %s", where, text.rstrip().splitlines()[-1][:300] if text.strip() else "")
        f = _sched_mod().logs_dir() / "scheduler.log"
        if f.exists() and f.stat().st_size > 1_000_000:
            f.unlink()
        with f.open("a", encoding="utf-8", errors="replace") as fh:
            fh.write(f"{_sched_mod().time.strftime('%Y-%m-%d %H:%M:%S')} [{where}]\n{text.rstrip()}\n\n")
    except Exception:  # noqa: BLE001
        pass


class _AfterLock:
    """``with _AfterLock() as later, self._lock:`` -- ``later.call(fn, *args)`` runs ``fn`` once the lock is released
    (also after an early ``return`` inside the block): file I/O decided under the lock happens outside it (A4)."""

    def __init__(self):
        self._calls: list = []

    def call(self, fn, *args) -> None:
        self._calls.append((fn, args))

    def __enter__(self) -> "_AfterLock":
        return self

    def __exit__(self, *exc) -> bool:
        for fn, args in self._calls:
            try:
                fn(*args)
            except Exception:  # noqa: BLE001 - bookkeeping must never break the scheduler
                _sched_mod()._scheduler_log("after_lock", traceback.format_exc())
        return False


_MISSING_TASK = object()


def _safe_url_key(url) -> str:
    """``_url_key`` that never raises: a link the router cannot parse (``http://[x``: ValueError) keys as its own
    text, as an unknown link does.  The task index computes keys inside the table's own writes (restore / add /
    refresh), so a raising key would leave a task half inserted."""
    try:
        return _sched_mod()._url_key(url)
    except Exception:  # noqa: BLE001
        return str(url or "").strip().rstrip("/").lower()


def _safe_collection_key(spec) -> Optional[str]:
    """Index valid collection intent without changing or admitting malformed payloads.

    Most tasks have no collection metadata, so their indexing does not import the
    collection pipeline. Invalid saved data remains intact for worker admission
    to reject; it must not leave an insertion half indexed or crash restoration.
    """
    media = getattr(getattr(spec, "options", None), "media", None)
    if not isinstance(media, dict) or not ({"connection", "collection"} & media.keys()):
        return None
    try:
        if "connection" in media:
            from .collection_connection import connection_from_spec, connection_identity

            intent = connection_from_spec(spec)
            key = connection_identity(intent)
            return key if isinstance(key, str) and len(key) <= 128 else None
        from .collection_intent import collection_identity

        key = collection_identity(spec)
        return key if isinstance(key, str) and len(key) <= 128 else None
    except Exception:  # noqa: BLE001 - an index is not a replacement for strict worker admission
        return None


def _rests(st) -> bool:
    """v0.16: what a platform's rest (pacing) holds back - its listings (a profile, a collection, a share link that
    resolved to one).  A single work still starts: a pasted post is not paced."""
    return (getattr(st, "resolved_kind", "") or st.spec.kind) in ("profile", "collection")


class _TaskMap(dict):
    """The scheduler's dict-compatible task table; structural edits keep its URL index in step."""

    def __init__(self, owner):
        super().__init__()
        self._owner = owner

    def __iter__(self):
        with self._owner._lock:
            return iter(tuple(super().keys()))

    def keys(self):
        with self._owner._lock:
            return tuple(super().keys())

    def values(self):
        with self._owner._lock:
            return tuple(super().values())

    def items(self):
        with self._owner._lock:
            return tuple(super().items())

    def copy(self):
        with self._owner._lock:
            return dict(super().items())

    def __setitem__(self, key, value):
        owner = self._owner
        with owner._lock:
            super().__setitem__(key, value)
            if owner._tasks is self:
                owner._index_task_locked(key, value)

    def __delitem__(self, key):
        owner = self._owner
        with owner._lock:
            super().__delitem__(key)
            if owner._tasks is self:
                owner._unindex_task_locked(key)

    def pop(self, key, default=_MISSING_TASK):
        owner = self._owner
        with owner._lock:
            if key not in self:
                if default is _MISSING_TASK:
                    raise KeyError(key)
                return default
            value = super().pop(key)
            if owner._tasks is self:
                owner._unindex_task_locked(key)
            return value

    def popitem(self):
        owner = self._owner
        with owner._lock:
            key, value = super().popitem()
            if owner._tasks is self:
                owner._unindex_task_locked(key)
            return key, value

    def clear(self):
        owner = self._owner
        with owner._lock:
            super().clear()
            if owner._tasks is self:
                owner._task_url_keys.clear()
                owner._tasks_by_url.clear()
                owner._task_collection_keys.clear()
                owner._tasks_by_collection.clear()
                owner._task_positions.clear()

    def update(self, *args, **kwargs):
        values = dict(*args, **kwargs)
        with self._owner._lock:
            for key, value in values.items():
                self[key] = value

    def setdefault(self, key, default=None):
        with self._owner._lock:
            if key in self:
                return self[key]
            self[key] = default
            return default

    def __ior__(self, other):
        self.update(other)
        return self


@dataclass(frozen=True)
class TaskAdmission:
    """One locked admission observation; not a handle or a lease on future queue ownership."""

    created: bool
    task_id: str
    url: str


@dataclass(frozen=True)
class DoneReadmission:
    """A completed-row admission result: requeued, an existing owner, or a stale candidate."""

    outcome: str
    task_id: str = ""
    url: str = ""

