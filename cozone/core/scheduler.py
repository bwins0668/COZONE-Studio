"""Task queue that runs each task in its own worker process.

Concurrency is limited globally (Settings.max_tasks) and per platform
(Settings.limits[platform]). GUI-agnostic: state changes are reported through
the ``on_change(task)`` callback, which may be called from any thread.

Extras: per-task transfer speed, automatic retry of failed tasks, a log file
per finished task (%APPDATA%\\COZONE\\logs) and (de)serialisation of task
states so the GUI can keep the list across restarts.

Unattended-operation policy (all optional, configured through plain attributes
after construction so the constructor stays small):

* ``get_window()`` -> ``("HH:MM", "HH:MM")`` or None: when set, queued tasks
  only *start* inside that time-of-day range (may cross midnight); running
  tasks are never interrupted.  Gated tasks keep status QUEUED and show
  "等待下载时段 …" in ``message``.
* every ``error`` event carries an ``ErrorKind`` (``core.errors``; a keyword fallback classifies
  events from old workers): PERMANENT / NEED_LOGIN / NEED_VERIFY / UNSUPPORTED are never retried and never
  count as a "platform change" (a ``need_verify`` error anywhere in an attempt ends it as NEED_VERIFY unless
  a later error says NEED_LOGIN); TRANSIENT errors back off exponentially (``retry_delay``); RATE_LIMITED
  errors use a longer base and put the whole platform on a cooldown (``cooldown_until[platform]``),
  during which no new task of that platform starts ("平台限流，等待 N 秒"; v0.14: at least ``RATE_MIN_COOLDOWN`` -
  YouTube's hour - with the retry waiting as long); a ``done`` event with
  ``incomplete: true`` finishes the task as DONE with the message prefixed "不完整：" and
  ``TaskState.incomplete`` set.
* platform failure detection: >= ``FAILURE_THRESHOLD`` tasks of one platform
  failing within ``FAILURE_WINDOW`` seconds with the same (normalised) TRANSIENT error
  trigger one background ``apply_updates()`` of the extractor libraries (when
  ``check_updates()`` is on and none was applied in the last 6 h), after which
  those tasks are re-queued once (meanwhile they wait as queued tasks that cannot start yet,
  ``AUTO_UPDATE_NOTE``, so nobody counts them as finished).  A second failure marks them with a note and
  calls ``on_notice(title, text)`` once per platform.  v0.13: a final failure whose connection itself failed
  (``errors.is_connection_error``: dropped / reset / refused / timed out, a name lookup, 「HTTP 0」 / 「请求超时」) is
  retried and ends as before but never counts (``CONN_FAIL_NOTE``): a Wi-Fi drop is no platform change.
* ``clock()`` replaces ``time.time`` for all of the above (tests inject it).

Reliability: ``shutdown()`` re-queues the tasks that were RUNNING (so a restored tasks.json starts
them again), one loop iteration never kills the scheduler thread (exceptions go to
``logs/scheduler.log``), ``cancel()`` during ``Popen`` still kills the worker, and workers are put
into a Windows Job Object that kills them when the GUI process dies.

Task control (v0.7): ``pause()`` / ``resume()`` park a single task as PAUSED (a running worker is killed
like a cancel, but the task keeps its logs and ``.part`` files and is never auto-retried; PAUSED tasks are
not started, not counted against limits and survive restarts as PAUSED); ``TaskState.priority`` (manual 0
before automatic subscription updates 10) and ``TaskState.order`` (FIFO number, edited by
``move_to_front`` / ``move_to_back``) decide which QUEUED task starts next; the global ``set_paused``
(继续队列) never touches individually paused tasks.

Interrupted attempts (v0.7.1): *every* kill of a RUNNING task that had already saved new files -- exit /
crash, 暂停, 取消 (+ later 重试), 暂停本平台 -- sets ``TaskState.interrupted`` so the next attempt ignores
"只补新内容" once; otherwise the incremental stop would halt at the files the cut-short run saved and never
come back for the older posts.  A worker that finished on its own (``done`` event) is never turned into a
pause.  v0.11: the author folders such a profile / collection attempt saved new files in get the incomplete marker
as well (``engines.common.mark_cut_short``), so a *new* task for them -- the next subscription update -- also scans
everything once, not only 重试 / 继续 of the killed one.  v0.13: side files (``Emitter.side``) and the new files of a
listing that settled (``Emitter.settled``) do not count (``TaskState.cut_short``): no kill marks a folder for them, and
only a hang (the watchdog) or a crash still marks the task.  Rate limits waited out *inside* a worker (gallery-dl's
"Waiting for N minutes … (rate limit)" log line, or a ``{"t": "rate_limited", "wait": seconds, "msg": …}`` event
from an engine) put the platform on
the same cooldown as a RATE_LIMITED failure without failing the task.  Meaningful events (start / stop,
task outcomes, cooldowns, automatic updates) go to the ``cozone.scheduler`` logger -> logs/app.log.

Human verification (v0.11): an attempt that ends with ``need_verify`` (a logged-in run hit a slider / captcha /
a refused login, even after saving some files) holds its platform in ``core/login_guard.py``: from then on no
task of that platform that sends login cookies starts (「需要人工验证…」 on the queued task, also after a
restart) until ``release_verify(platform)`` (the GUI's 「处理验证」); anonymous tasks run as usual.  A new hold
is announced once through ``on_notice``.

Watchdog (v0.11): a RUNNING task whose worker sent no event for ``WATCHDOG_SECS`` (30 min) is killed (process
tree), marked interrupted (the next attempt scans everything) and retried like a TRANSIENT failure, which frees
its platform slot.  While the platform waits out a rate limit the deadline moves to the end of that wait plus
``WATCHDOG_GRACE``.  The check runs in the scheduler thread even while the queue is paused.  A check that comes
``WATCHDOG_RESUME_GAP`` or more after the previous one means the scheduler thread itself was frozen (the PC slept or
hibernated -- the monotonic clock counts that time): every deadline restarts instead of killing every worker on
wake.

This machine's problems (v0.12 本机等待门, written like the gates above): a full disk, a missing download drive and a
network that is down make tasks *wait* as QUEUED tasks (``TaskState.local_wait`` = disk / root / net, the gate text in
``message``, ``error_kind`` "local"); waiting never uses up an automatic retry, never ends a task as failed, never
counts toward the platform-failure detection, never triggers the automatic extractor update and never cools or
throttles a platform.  Everything the gates look at -- the drive (``root_available``), its free space
(``free_space``) and the network (``net_reachable``: a name lookup of the platform's host, or a TCP connection to the
user's own proxy, never an HTTP request) -- is probed outside the lock and cached (``task_state.ProbeCache``, at most
once per ``PROBE_TTL`` per target; the scheduler thread waits ``PROBE_WAIT`` at most, "unknown" never holds a task
back).

* disk: ``get_reserve_gb()`` (the settings' 保留空间, 0 = no check): no task starts while the drive has less free
  space (「等待磁盘空间：剩余 1.2 GB（保留 2 GB）」; with more free than that the text names what the wait ends at); an
  attempt that ends with a full disk (``local`` disk) waits as well.  The wait ends at 保留空间 + 1 GB free (at 保留空间
  when it was lowered since); a drive whose numbers contradict the failure (or cannot be read) is tried again once
  per ``DISK_RETRY``.  A file the downloader's 保留空间 check refused (``RESERVE_TAG``: its texts say the file is too
  big, not that the disk filled up) waits the same way, but alone while 保留空间 is still free: the other tasks of
  the drive go on (below 保留空间 the whole drive waits, as at the gate); with less than 保留空间 + 1 GB free it waits
  for room for that file (its size from the refusal's text, at least 保留空间 + 1 GB unless 保留空间 was lowered since),
  never hourly, and is no strike (a drive whose 保留空间 / full-disk wait holds every task keeps it); each task of
  such a band wait goes on when its own file fits, and one it held is held again by the next band refusal of its drive
  while it is queued (``TaskState.band_need``, saved) instead of listing its profile to be refused once more.
  「仍然继续」 (``go_on_disk``) lifts the wait and the check now (a refusal from a worker started before it restarts at
  once without the check, as does one checked with more 保留空间 than is set now).  The only final kind=local: the
  same task hit a full disk before saving anything ``DISK_STRIKES`` times in a row (FAILED, 「磁盘空间不足…」).  The end
  of a shortage is a 'space' opening of its gate, or a DONE that wrote files on the drive while no gate of it is closed,
  保留空间 is free and no task whose own attempt hit the full disk is queued or running again (a DONE with nothing new
  ends nothing); one nobody waits for any more, with no gate of its drive closed, is over as well ("idle").  A shortage
  is told once (``_tell_disk``); when its wait changes its form or the room it waits for, the notice follows
  (``on_local_text``, no balloon), and a wait tried hourly that turns into one for room is told anew (at most twice).
* root: a missing download drive / share (before a start, or under a failed attempt) -> 「下载目录不可用，等待中」
  until it is back.
* net: an attempt that ends with a network that is down waits (「网络不可用，等待恢复」, with every queued task of the
  same probe target) until the probe answers.  A TRANSIENT attempt whose network probe says "down" right after it (a
  new answer, else the last one, as for the gate) -- or, with no answer at all, whose gate is closed already -- waits
  as well: browser-signed listings (抖音 through the hidden signer, 小红书 logged in) report a dropped network only as
  「HTTP 0」 / 「请求超时」 / a page that never loads.  A probe that passes, or no answer at all: TRANSIENT as before.
  A task the gate released asks the probe the same way, also for a network error: a network that keeps dropping
  parks it again; while the release's "up" answer is fresh (``PROBE_TTL``) its failure is an ordinary TRANSIENT one,
  so a host that never resolves while the probe passes cannot loop between the gate and a start.  v0.13: for a
  network / connection error of such a task that answer is forgotten and one fresh probe decides
  (``NET_REPROBE_WAIT``): a network that dropped again right after the release parks it again, no retry used.
* a waiting task (any gate) takes the download folder and the route configured now before the probes
  (``refresh_spec``, once per probe TTL: the system proxy may have been switched off, 下载目录 changed meanwhile).
``on_local(what, text)`` announces each problem once (outside the lock; ``on_local_text`` gives a told one's new
text); a LOCAL error without a known cause is retried like a TRANSIENT one (never a platform failure).  「平台多次失败」
is said again once the platform had a success.
A gate nobody waits at any more (its tasks were cancelled, deleted or paused, and no task of that drive / route runs)
is dropped with its announcement, so a later problem there is announced again.  Once no gate of a kind that was told
is closed and nothing of it is announced any more, ``on_local_over(what, how)`` says so ("back": space / drive /
network back, "idle": nobody waits for it): the GUI drops its notice.  The hidden browser's crash
(``BROWSER_CRASHED``) is retried like a TRANSIENT error but never counts toward 「平台多次失败」 / the automatic update.

Adaptive throttle (v0.9, in memory only): every attempt of a platform that ends RATE_LIMITED (412 / 429 /
-352 …, also a rate-limit wait announced by a worker) raises that platform's throttle level by one (at most
``THROTTLE_MAX_LEVEL``; several tasks rate-limited within ``THROTTLE_DEBOUNCE`` seconds count once).  While a
platform is throttled its next tasks get ``TaskOptions.sleep`` x 2 / x 4 / x 8 (of the configured value, or of
``THROTTLE_MIN_SLEEP`` when that is 0), run one at a time and start at least ``throttle_gap(level)`` seconds
apart (monotonic time).  ``THROTTLE_RECOVER`` successful tasks in a row step one level back down.  Each change
is logged once (「哔哩哔哩 最近被限流，请求间隔临时调为 4 秒」).  It composes with the cooldown above (which
decides *whether* a task may start at all), the per-platform limits (the smaller limit wins) and the GUI's
subscription back-off; the task's stored spec is never changed (only the copy sent to the worker).

Long tasks (v0.14 contract C3: ``models.LONG_PLATFORMS``, BT; nothing here changes for any other task):

* slots: they are neither counted in nor held back by ``max_tasks``, only by ``limits[platform]`` (``limits['bt']``,
  同时下载的种子数).  Once the web tasks reach ``max_tasks`` the later web tasks are not looked at in that pass (their
  message stays, as before); long tasks still are.
* their worker reads control lines on its stdin (``worker_proc.feed_spec`` leaves it open).  暂停 / 取消 / 暂停本平台
  (``pause`` / ``cancel`` / ``control``), ``restart`` and ``stop_long`` send ``{"op": "stop", "why": ...}`` and give the
  worker ``BT_STOP_GRACE`` seconds - in a helper thread, never under the lock - to save its resume point and send
  ``done`` with ``"stopped": true``; then its tree is killed.  Meanwhile the task line shows ``STOP_NOTES``.  The
  watchdog still kills a silent worker at once (``transfer`` events are its heartbeat).  ``stop_long('exit')`` (the
  window's exit, before ``shutdown``): every running long task stops and comes back QUEUED as interrupted, nothing
  starts any more; ``long_alive()`` says how many workers still run; ``shutdown()`` never waits for them.
  ``restart(task_id, bt_patch)``: new ``options.bt`` entries (the file selection), also in the torrent's state file; a
  running task stops as above and is queued at the front, any other only keeps the patch.
* outcomes: payload this attempt (a ``transfer`` with ``got`` > 0) counts as having written something (the full-disk
  strikes, ``band_need``); a completed one is DONE with 「完成：N 个文件，X GB（上传 Y）」 from its last transfer; a
  worker that went away without ``done`` (or stopped unasked) waits as a full disk while its drive has less than
  保留空间 + 1 GB free, else it is a TRANSIENT 「BT 下载进程意外退出」, retried as usual.  None of their failures
  enters 「平台多次失败」 / the automatic extractor update, none cools or throttles the platform.
* ``transfer`` events (any task that sends them): ``TaskState.xfer_*``, never the message; the task folder is the
  torrent's folder (a long task's file events never change it); ``bytes_done`` grows by ``got``'s increments only;
  ``total_speed()`` counts their download rates, ``total_up_speed()`` their upload rates.
* the platforms without a login (YouTube, BT: ``task_state.no_login``): an error event or the keyword fallback never
  makes NEED_LOGIN / NEED_VERIFY of their tasks: PERMANENT.

v0.16 (G2, the Instagram account's safety):

* ``TaskState.error_reason`` (``REASONS``) is decided in ``_finish``: a ``reason`` event of the worker
  (``errors.tell_reason``: 'soft_block' with the section that was cut, 'anon_refused'), else 'challenge' (an Instagram
  NEED_VERIFY), 'login_expired' (an Instagram login problem of a task that carries a login) or 'process_lost'.
* soft block (Instagram sent the logged-in run back to its home page, the 'soft_block' event): the platform cools down
  at once along ``SOFT_BLOCK_WAITS`` (30 min, 1 h, 2 h, at most ``SOFT_BLOCK_CAP``; a soft block counts for the next
  one ``SOFT_BLOCK_MEMORY`` long, also after a restart: ``export_waits``); the ``SOFT_BLOCK_PAUSE``-th in a row pauses
  the platform (``pause_platform(reason='soft_block')``).  Never retried, never a platform failure, no extractor update.
* the automatic extractor update only for the platforms whose kernel can be updated (``platforms.kernel_of``:
  gallery-dl / yt-dlp), its 6-hour cooldown per kernel; 「平台多次失败」 at most once per platform per ``NOTICE_EVERY``.
* a worker that went away without ``done`` - every platform, not the user's own 取消 / 暂停 / exit, not the watchdog's
  kill - is a TRANSIENT failure 「下载进程意外退出（退出码 …）」 retried as usual, marked interrupted (its author
  folders too), never a platform failure; never DONE because it saved files before.
* pacing (``pacing_for``, Instagram's ``ig_pacing`` in the GUI): after every attempt of a listing a rest of
  ``rest_s`` seconds (random), after ``session_h`` hours of the platform's listings in a row ``session_rest_min``
  minutes (``rest``: a rest holds back the platform's listings only); mode 'after_block' only within
  ``after_block_h`` hours of the last soft block, 'off' never.

v0.17 (contract C7; each one off or unused by default):

* ``retry(task_id, hold='', *, full_scan=False, options=None, priority=None)``: ``full_scan`` makes the next attempt
  the one full scan of an interrupted run (``TaskState.interrupted``) without touching the task's own options;
  ``options`` / ``priority`` replace the row's options and priority tier in the same locked step.
* ``on_health(state, text)``: the scheduling loop's health for the owner, ``state`` one of ``HEALTH_STATES``
  ('loop_error': the loop keeps failing, ``text`` says how; 'ok': it works again).  A no-op by default.
* 「平台多次失败」 only for platforms whose registry entry has ``failure_notice`` (``failure_notice``; an unknown key
  counts as True): the failures of 「其他网站」 - many sites behind one key - are never one platform's change.
* ``RATE_MIN_COOLDOWN`` also holds the platforms added since v0.16 that have a ``min_cooldown``.
* scheduler_state.json may carry ``WAITS_V017_KEYS`` (see ``export_waits``); v0.16 ignores them.

v0.18 (contract C6), the seams of the per-site cooldowns of 「其他网站」 (the scheduler group fills them in):

* ``SITE_COOLDOWN_KEY``: a top-level key of scheduler_state.json, ``{registrable domain: wall-clock end}`` - only
  cooldowns that still run, and the key only when there is one.  ``cooldown_until`` never holds a ``'sites:'`` key
  (v0.16 / v0.17 take every key of it over).
* ``import_waits(d, *, source='main')``: ``source`` is where ``d`` came from (``durable.SOURCES``); as delivered
  every source is taken over as before.
* ``site_states(now=None)``: ``{domain: {'state': 'cooldown' | 'running' | '', 'until': wall clock, 'queued': n}}``
  (as delivered ``{}``).
* ``SITE_COOL_TEXT``: the gate text of a queued row whose site cools down - it starts with ``COOL_TEXT_PREFIX``, so
  the window's wait texts and the stale-text clean-up treat it like a platform's.
"""
from __future__ import annotations

import copy
import logging
import math
import random
import re
import subprocess as subprocess
import threading
import time
import traceback
import uuid
from collections import OrderedDict
from dataclasses import replace
from typing import Callable, Mapping, Optional

from . import login_guard as _guard  # noqa: F401
from . import platforms as _registry
from .sites import RATE_KEY_PREFIX, rate_key
from .errors import (
    LOCAL_LABELS as LOCAL_LABELS,
    NEED_VERIFY_MSG as NEED_VERIFY_MSG,
    REASON_EVENT as REASON_EVENT,
    ErrorKind as ErrorKind,
    classify_message as classify_message,
    is_browser_crash as is_browser_crash,
    is_connection_error as is_connection_error,
    kind_from_event as kind_from_event,
    local_kind as local_kind,
    section_where as section_where,
)
from .events import STOP_LABELS, STOP_OP
from .models import BT_KEPT, LONG_PLATFORMS, TaskOptions, TaskSpec
from .settings import logs_dir as logs_dir
from .task_control import (ControlItem, ControlPlan, ControlResult, ControlSnapshot, StopProgress,
                           TaskControlRef, task_identity)
from .task_results import MAX_SNAPSHOT_RESULT_BYTES, ResultRelocation
# task state, statuses and pure helpers live in task_state.py; worker-process plumbing in worker_proc.py.
# Everything is re-exported here (tests and the GUI import / monkeypatch these names on this module, and
# Scheduler looks them up through this module's namespace so such patches take effect).
from .task_state import (AUTO_UPDATE_LOST_NOTE, AUTO_UPDATE_NOTE, CANCELED, DONE, FAILED,  # noqa: F401
                         FINISHED_STATUSES, GB, INCOMPLETE_PREFIX, INTERRUPTED_NOTE, NEED_LOGIN, NEED_VERIFY, PAUSED,
                         PAUSED_NOTE, PAUSED_QUEUED_NOTE,
                         PLATFORM_FAIL_NOTE, PRIORITY_AUTO, PRIORITY_BULK, PRIORITY_NORMAL, PROBE_WAIT, QUEUED,
                         RATE_WAIT_MAX, REASON_LABELS, REASONS,
                         RESERVE_TAG, RUNNING, SPEED_WINDOW, STATUS_LABELS, XFER_SPEED_WINDOW, ProbeCache, TaskState,
                         _as_int, _diagnostic_message, _diagnostic_url, _platform_label, priority_tier,
                         _url_key, _write_log, error_class, free_space, gb_text, in_window, is_rate_limited,
                         net_reachable, net_target, no_login, parse_hhmm, parse_rate_limit_wait, prune_logs,
                         root_available, root_key, size_text)
from .worker_proc import (_JobObject, _kill_tree, close_control, feed_spec, iter_events, kill_tree,  # noqa: F401
                          send_control)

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



from .scheduler_gates import _SchedulerGatesMixin  # noqa: E402
from .scheduler_helpers import (  # noqa: E402, F401
    _AfterLock as _AfterLock,
    _CONNECTION_ENV_KEYS as _CONNECTION_ENV_KEYS,
    _CONNECTION_NONCE as _CONNECTION_NONCE,
    _CONNECTION_NONCE_ENV as _CONNECTION_NONCE_ENV,
    _CONNECTION_PIPE as _CONNECTION_PIPE,
    _CONNECTION_PIPE_ENV as _CONNECTION_PIPE_ENV,
    _ConnectionWorkerEnvironmentError as _ConnectionWorkerEnvironmentError,
    _MISSING_TASK as _MISSING_TASK,
    _StaleWorkerPreparation as _StaleWorkerPreparation,
    _StoppedWorkerPreparation as _StoppedWorkerPreparation,
    _TaskMap as _TaskMap,
    _connection_worker_intent as _connection_worker_intent,
    _dur as _dur,
    _free_text as _free_text,
    _rests as _rests,
    _safe_collection_key as _safe_collection_key,
    _safe_url_key as _safe_url_key,
    _scheduler_log as _scheduler_log,
    _secs as _secs,
    _validated_connection_worker_environment as _validated_connection_worker_environment,
    _wait_text as _wait_text,
    disk_wait_text as disk_wait_text,
    DoneReadmission as DoneReadmission,
    drive_of as drive_of,
    exit_code_text as exit_code_text,
    failure_notice as failure_notice,
    is_local_wait_text as is_local_wait_text,
    net_what as net_what,
    refused_size as refused_size,
    retry_delay as retry_delay,
    soft_block_wait as soft_block_wait,
    spawn_worker as spawn_worker,
    stall_message as stall_message,
    TaskAdmission as TaskAdmission,
    throttle_gap as throttle_gap,
    throttle_sleep as throttle_sleep,
    worker_command as worker_command,
)
import os as os  # noqa: E402, F401
import sys as sys  # noqa: E402, F401
import weakref as weakref  # noqa: E402, F401
from dataclasses import dataclass as dataclass  # noqa: E402, F401
from pathlib import Path as Path  # noqa: E402, F401

from .scheduler_runner import _SchedulerRunnerMixin  # noqa: E402
from .task_results import ResultOwnerRef as ResultOwnerRef  # noqa: E402, F401
from .events import folder_key as folder_key  # noqa: E402, F401
from .sites import registrable_domain as registrable_domain  # noqa: E402, F401


class Scheduler(_SchedulerGatesMixin, _SchedulerRunnerMixin):
    def __init__(self, get_limits: Callable[[], tuple[int, dict]],
                 on_change: Callable[[TaskState], None],
                 auto_retry: Callable[[], int] = lambda: 0,
                 on_file: Optional[Callable[[TaskState, str, str], None]] = None):
        self.get_limits = get_limits
        self.on_change = on_change
        self.auto_retry = auto_retry
        self.on_file = on_file           # (task, "ok"|"skip", absolute path) per saved file, e.g. the library index
        # Trusted, non-blocking export only; this hook does not acquire browser cookies or modify the live spec.
        self.connection_worker_environment: Optional[Callable[[TaskSpec], Optional[Mapping[str, str]]]] = None
        self._lock = threading.RLock()
        self._task_url_keys: dict[str, str] = {}
        self._tasks_by_url: dict[str, dict[str, None]] = {}
        self._task_collection_keys: dict[str, str] = {}
        self._tasks_by_collection: dict[str, dict[str, None]] = {}
        self._task_positions: dict[str, int] = {}
        self._task_position_seq = 0
        self._tasks = _TaskMap(self)
        self.order: list[str] = []
        # A terminal on_change runs before its worker thread returns.  Keep all task-owning threads visible until
        # they actually exit, including BT stop helpers and automatic updates; a bounded-window owner may then forget.
        self._task_threads: dict[str, set] = {}
        self._refreshing: dict[str, int] = {}
        self._readmitting: dict[str, tuple[TaskState, object]] = {}
        self._controls: OrderedDict[str, dict] = OrderedDict()
        self.control_retry_policy = lambda state, command_kind: ("", "")
        self._wake = threading.Event()
        self._stop = False
        self.paused = False
        self._completing: set[str] = set()      # v0.17: ids that retry(full_scan=True) re-queued (「补齐不完整」)
        # ---- unattended-operation policy hooks (see module docstring); all optional
        self.clock: Callable[[], float] = time.time
        self.get_window: Callable[[], Optional[tuple[str, str]]] = lambda: None
        self.cooldown_until: dict[str, float] = {}           # platform -> unix time until which no new task starts
        self.site_cooldown: dict[str, float] = {}            # bare domain; never mixed with old platform waits
        self._yield_until: dict[str, float] = {}
        from .download_policy import DownloadPolicy
        self._download_policy = DownloadPolicy()
        self.get_download_policy = lambda: {}  # pure settings snapshot, no filesystem/GUI callbacks
        self._finish_errors: dict[str, int] = {}
        self._worker_threads: dict[str, object] = {}
        self._orphaned_since: dict[str, float] = {}
        self.last_pass_at = time.monotonic()
        self._unread_wait_until = 0.0
        self.check_updates: Callable[[], bool] = lambda: False
        self.apply_updates: Optional[Callable[[], dict]] = None      # None -> core.updater.apply_updates
        self.last_update_time: Callable[[], float] = _updater_last_installed
        self.on_notice: Callable[[str, str], None] = lambda title, text: None
        # v0.12: the automatic update after 平台多次失败 installed a version (its summary): the owner's 「有新版本」
        # badge / notice no longer apply (outside the lock, from the update's thread)
        self.on_engines_updated: Callable[[str], None] = lambda summary: None
        # v0.12: this machine's problems (module docstring): what ("disk" / "root" / "net") and the text to show; the
        # free space to keep on the download drive in GB (0 = no check)
        self.on_local: Callable[[str, str], None] = lambda what, text: None
        # ... and when the last problem of that kind that was told is over: ``how`` "back" (space / drive / network
        # back) or "idle" (nobody waits for it any more), so the GUI drops its notice
        self.on_local_over: Callable[[str, str], None] = lambda what, how: None
        # ... and when a problem told already says something else now (the same disk shortage in another form: one file
        # did not fit -> the whole drive waits, another amount of room to wait for): the GUI's notice takes the new
        # text, without a new balloon (``_tell_disk``)
        self.on_local_text: Callable[[str, str], None] = lambda what, text: None
        self._told: set[str] = set()                         # kinds told through on_local, not over yet
        self._overs: list[tuple[str, str]] = []              # (what, how) for on_local_over, after the lock
        self.get_reserve_gb: Callable[[], float] = lambda: 0.0
        # v0.14 review ux_docs-1: the download dir (a drive only BT folders use is 「BT 保存位置」 in the waits and
        # notices, ``_bt_path``); the BT folder of the last announced problem per kind (the GUI's 「打开 BT 保存位置」)
        self.get_out_dir: Callable[[], str] = lambda: ""
        self._bt_told: dict[str, str] = {}
        # v0.12 本机等待门: probe results (outside the lock), the closed gates per key (disk / root: ``root_key`` of
        # the download folder, net: ``net_target``), the problems already announced and the drives 「仍然继续」 lifted
        # the 保留空间 check for (until a disk is really full again or the space came back)
        self._probes = ProbeCache()
        self._disk_holds: dict[str, dict] = {}
        self._root_holds: dict[str, float] = {}
        self._net_holds: dict[tuple, float] = {}
        self._announced: set = set()
        self._disk_go: set[str] = set()
        # ... and the free space the lifted hold had seen: "came back" means more than that (a file too big for the
        # 保留空间 was refused although the drive had 保留空间 + 1 GB free -- that must not end 「仍然继续」 at once)
        self._disk_go_free: dict[str, int] = {}
        # ... and what each drive's disk announcement (while it is there) says: [form of the hold it told, the free
        # space it names, balloons in this shortage] (``_tell_disk``; final review regr2 scheduler-5, regr3
        # scheduler-2 / -3)
        self._disk_told: dict[str, list] = {}
        self._wait_refreshed: dict[str, float] = {}         # task id -> monotonic time its folder / route was read
        self._failures: dict[str, list[tuple[float, str, str]]] = {}  # platform -> [(time, class, task id)]
        self._last_auto_update: dict[str, float] = {}        # v0.16: kernel -> clock() of its last automatic update
        self.updatable_kernels: tuple = UPDATABLE_KERNELS    # v0.16: the kernels an automatic update may renew
        self._updating = False
        self._notified: set[str] = set()                     # platforms the "多次失败" notice was shown for
        self._notified_at: dict[str, float] = {}             # v0.16: ... and when (at most once per NOTICE_EVERY)
        # called (under the lock) right before a task starts: the GUI refreshes out_dir / proxy / cookies
        # from the current settings so restored and retried tasks don't use stale values
        self.refresh_spec: Optional[Callable[[TaskSpec], None]] = None
        self.loop_errors = 0                                 # exceptions swallowed by _loop (logs/scheduler.log)
        self._seq = 0                                        # last FIFO number handed out (TaskState.order)
        # adaptive throttle (module docstring): platform -> level 0..THROTTLE_MAX_LEVEL, successful tasks in a
        # row since the last change, clock() of the last raise; monotonic time of each platform's last start
        self.throttle: dict[str, int] = {}
        self._throttle_ok: dict[str, int] = {}
        self._throttle_raised: dict[str, float] = {}
        self._last_start: dict[str, float] = {}
        # v0.11: platforms whose 「需要人工验证」 hold is being written (closes the gap until login_guard has it)
        self._holding: set[str] = set()
        self._wait_hold_cache = None                  # v0.19: last observed guard, never read by GUI snapshot
        self._wait_hold_checked_at = None
        self._last_watch = 0.0                               # monotonic time of the last watchdog pass
        # v0.14 long tasks: stop_long('exit') ran (nothing starts any more), and the order of control writes (a stop
        # line never goes before the worker's spec)
        self._exiting = False
        self._ctl_lock = threading.Lock()
        # v0.16 (contract C7 / C9; every hook is off by default): platform pauses that also hold back tasks added
        # later ({platform: {"reason", "since"}}), platform rests (clock() time; G2's pacing sets them), the hook told
        # outside the lock when a platform's state changes (pause / resume, a cooldown starts or grows, a rest
        # starts), and the pacing of a platform (None = none)
        self._platform_pauses: dict[str, dict] = {}
        self._platform_single_allow: set[str] = set()
        self._global_pause_mode: str = ""
        self._global_pause_ids: set[str] = set()
        self.rest_until: dict[str, float] = {}
        self.on_platform_state: Callable[[str], None] = lambda platform: None
        self.get_pacing: Callable[[str], Optional[dict]] = lambda platform: None
        # v0.17 (contract C7): the scheduling loop's health for the owner - (state, text), state one of HEALTH_STATES;
        # told from the scheduler thread, never under the lock.  A no-op until the owner sets it
        self.on_health: Callable[[str, str], None] = lambda state, text: None
        self._tick_strikes: dict[str, int] = {}   # v0.17: passes in a row in which looking at a task raised
        # v0.16 (G2): the soft blocks per platform ({"n": in a row, "at": clock(), "section"}) and the pacing's session
        # per platform ({"since", "last"}: clock() of the first and the last attempt of its listings in a row)
        self._soft_blocks: dict[str, dict] = {}
        self._pace_session: dict[str, dict] = {}
        self._job = _JobObject()
        _log.info("调度器已启动")
        self._loop_thread = threading.Thread(target=self._loop, daemon=True, name="scheduler")
        self._loop_thread.start()

    # --------------------------------------------------------------- public
    @property
    def tasks(self) -> dict[str, TaskState]:
        return self._tasks

    @tasks.setter
    def tasks(self, values) -> None:
        """Replacing the public table (also by test doubles) takes over its entries and rebuilds the index once."""
        if values is self._tasks:
            return
        copied = values.copy() if isinstance(values, _TaskMap) else dict(values)
        with self._lock:
            self._tasks = _TaskMap(self)
            self._task_url_keys.clear()
            self._tasks_by_url.clear()
            self._task_collection_keys.clear()
            self._tasks_by_collection.clear()
            self._task_positions.clear()
            self._tasks.update(copied)

    def _drop_task_key_locked(self, task_id: str) -> None:
        key = self._task_url_keys.pop(task_id, None)
        if key is not None:
            bucket = self._tasks_by_url.get(key)
            if bucket is not None:
                bucket.pop(task_id, None)
                if not bucket:
                    self._tasks_by_url.pop(key, None)
        collection = self._task_collection_keys.pop(task_id, None)
        if collection is not None:
            bucket = self._tasks_by_collection.get(collection)
            if bucket is not None:
                bucket.pop(task_id, None)
                if not bucket:
                    self._tasks_by_collection.pop(collection, None)

    def _unindex_task_locked(self, task_id: str) -> None:
        self._drop_task_key_locked(task_id)
        self._task_positions.pop(task_id, None)

    def _index_task_locked(self, task_id: str, st: TaskState) -> None:
        self._drop_task_key_locked(task_id)
        if task_id not in self._task_positions:
            self._task_position_seq += 1
            self._task_positions[task_id] = self._task_position_seq
        # Some older test doubles use the task table for non-TaskState entries; they have no URL to index.
        if st is None or not hasattr(getattr(st, "spec", None), "url"):
            return
        if getattr(st, "_control_owner_identity", None) != id(st):
            st._control_owner_identity, st._control_owner_token = id(st), uuid.uuid4().hex
        st._control_membership = self._task_positions[task_id]
        key = _safe_url_key(st.spec.url)
        self._task_url_keys[task_id] = key
        bucket = self._tasks_by_url.setdefault(key, {})
        last = next(reversed(bucket), None)
        bucket[task_id] = None
        if last is not None and self._task_positions[task_id] < self._task_positions[last]:
            self._tasks_by_url[key] = dict.fromkeys(sorted(bucket, key=self._task_positions.__getitem__))
        collection = _safe_collection_key(st.spec)
        if collection is not None:
            self._task_collection_keys[task_id] = collection
            bucket = self._tasks_by_collection.setdefault(collection, {})
            last = next(reversed(bucket), None)
            bucket[task_id] = None
            if last is not None and self._task_positions[task_id] < self._task_positions[last]:
                self._tasks_by_collection[collection] = dict.fromkeys(
                    sorted(bucket, key=self._task_positions.__getitem__))

    def reindex_task(self, task_id: str) -> bool:
        """Call after changing a loaded spec's URL or collection identity. Task ids remain immutable."""
        with self._lock:
            st = self.tasks.get(task_id)
            if st is None:
                self._unindex_task_locked(task_id)
                return False
            self._index_task_locked(task_id, st)
            return True

    def add(self, spec: TaskSpec, priority: int = PRIORITY_NORMAL) -> TaskState:
        from .bt_policy import require_download_supported

        require_download_supported(spec)
        return self.restore(TaskState(spec, priority=int(priority)))

    def try_add(self, spec: TaskSpec, priority: int = PRIORITY_NORMAL, *,
                intent_id: Optional[str] = None) -> Optional[TaskState]:
        """Atomically admit only when no unfinished task owns its URL or valid collection identity."""
        _observation, created = self._admit_task(spec, priority, intent_id=intent_id)
        return created

    def admit(self, spec: TaskSpec, priority: int = PRIORITY_NORMAL, *,
              intent_id: Optional[str] = None) -> TaskAdmission:
        """Return the created/existing owner's id and URL from the same locked admission decision.

        An existing owner is untouched and emits neither a callback nor a wakeup.  The immutable URL lets an
        editor distinguish its page from another page sharing a runtime key without a second racy lookup.
        """
        observation, _created = self._admit_task(spec, priority, intent_id=intent_id)
        return observation

    def _admit_task(self, spec: TaskSpec, priority: int, *,
                    intent_id: Optional[str]) -> tuple[TaskAdmission, Optional[TaskState]]:
        from .bt_policy import require_download_supported

        require_download_supported(spec)
        st = TaskState(spec, priority=int(priority))
        with self._lock:
            active = self.find_active_spec(spec)
            if active is not None:
                return TaskAdmission(False, active.id, active.spec.url), None
            if intent_id is not None:
                st._input_intent_id = intent_id
            self._restore_locked(st)
            observation = TaskAdmission(True, st.id, st.spec.url)
        self.on_change(st)
        self._wake.set()
        return observation, st

    def _restore_locked(self, st: TaskState) -> None:
        if st.status not in FINISHED_STATUSES:
            self._retire_bt(st)
        existed = st.id in self.tasks
        self.tasks[st.id] = st
        if not existed:
            self.order.append(st.id)
        if st.order is None:
            self._seq += 1
            st.order = self._seq
        else:
            self._seq = max(self._seq, st.order)

    def _retire_bt(self, st: TaskState) -> bool:
        from .bt_policy import bt_disabled_reason

        reason = bt_disabled_reason(st.spec)
        if not reason:
            return False
        with self._lock:
            st.message = reason
            if st.status not in (DONE, CANCELED):
                st.status = FAILED
                st.error_kind, st.error_reason = ErrorKind.PERMANENT.value, "bt_removed"
                st.not_before, st.local_wait = 0.0, ""
                st.pausing, st.stopping = False, ""
        return True

    def restore(self, st: TaskState) -> TaskState:
        """Insert a task in whatever state it is (used for new tasks and for restoring saved ones).  A task
        without a FIFO number (new, or from an older tasks.json) gets the next one."""
        with self._lock:
            self._restore_locked(st)
        self.on_change(st)
        self._wake.set()
        return st

    def try_restore(self, st: TaskState) -> Optional[TaskState]:
        """Atomically check active URL/collection ownership and insert; callbacks run outside the lock.
        A rejected task remains untouched, including its FIFO number; add/restore retain their permissive behavior.
        """
        with self._lock:
            if self.find_active_spec(st.spec) is not None:
                return None
            self._restore_locked(st)
        self.on_change(st)
        self._wake.set()
        return st

    def find_active(self, url: str) -> Optional[TaskState]:
        """A queued / running / paused task for the same link, if any (prevents duplicate downloads)."""
        key = _safe_url_key(url)
        with self._lock:
            for task_id in tuple(self._tasks_by_url.get(key, ())):
                st = self.tasks.get(task_id)
                if st is None:
                    self._unindex_task_locked(task_id)
                    continue
                if _safe_url_key(st.spec.url) != key:
                    self._index_task_locked(task_id, st)  # an unannounced URL edit must never make the old key match
                    continue
                if st.unfinished:
                    return st
        return None

    def _find_collection_locked(self, spec, *, exclude: Optional[TaskState] = None) -> Optional[TaskState]:
        key = _safe_collection_key(spec)
        if key is None:
            return None
        for task_id in tuple(self._tasks_by_collection.get(key, ())):
            st = self.tasks.get(task_id)
            if st is None:
                self._unindex_task_locked(task_id)
                continue
            if _safe_collection_key(st.spec) != key:
                self._index_task_locked(task_id, st)
                continue
            if st is not exclude and st.unfinished:
                return st
        return None

    def find_active_spec(self, spec: TaskSpec) -> Optional[TaskState]:
        """Observe the current URL or stable collection owner under the same admission lock."""
        with self._lock:
            if _safe_collection_key(spec) is not None:
                return self._find_collection_locked(spec)
            return self.find_active(spec.url)

    def forget(self, task_id: str, *, dormant: bool = False) -> Optional[TaskState]:
        """Unload a saved task without canceling it or emitting on_change. Returns it only when safe to unload.
        Normally only terminal tasks qualify; dormant=True also allows PAUSED / NEED_LOGIN / NEED_VERIFY. Queued
        and running tasks never qualify. A terminal callback can precede the worker thread's exit: poll again later.
        """
        with self._lock:
            st = self.tasks.get(task_id)
            allowed = FINISHED_STATUSES + ((PAUSED, NEED_LOGIN, NEED_VERIFY) if dormant else ())
            if (st is None or st.status not in allowed or st.proc is not None or st.ctl_proc is not None
                    or st.stopping or st.pausing or self._refreshing.get(task_id)):
                return None
            self._prune_task_threads_locked()
            if self._task_threads.get(task_id):
                return None
            self.tasks.pop(task_id)
            self.order[:] = [tid for tid in self.order if tid != task_id]
            self._wait_refreshed.pop(task_id, None)
            return st

    def cancel(self, task_id: str, *, expected: Optional[TaskState] = None,
               intent_id: Optional[str] = None) -> bool:
        """Cancel the current task, optionally only the receipt's identical object.

        Identity and marking share the scheduler mutex; process control stays outside it.
        Old callers omit expected and retain the existing cancellation behavior.
        """
        graceful = None
        with self._lock:
            st = self.tasks.get(task_id)
            if st is None or (expected is not None and st is not expected):
                return False
            if intent_id is not None and getattr(st, "_input_intent_id", None) != intent_id:
                return False
            if expected is not None and st.status in FINISHED_STATUSES:
                return False
            st.canceled = True
            st.pausing = False
            self._platform_single_allow.discard(task_id)
            self._global_pause_ids.discard(task_id)
            if st.status in (QUEUED, PAUSED):
                st.status = CANCELED
                st.message = "已取消"
                st.local_wait = ""            # (it waits for nothing any more)
                st.ended = time.time()        # a cancelled task is "finished" for archiving by age
            elif st.status == RUNNING:
                st.message = "取消中…"
                graceful = self._stop_long_task(st, "cancel")    # v0.14: a long task saves its resume point first
            proc = st.proc           # None while _run is still inside Popen: _run kills it itself then
            run = self._control_run_locked(st) if proc is not None else None
        if graceful:
            self._stop_worker(st, proc, "cancel")
        elif graceful is None and proc is not None and proc.poll() is None:
            self._force_control_process(run, proc)
        self.on_change(st)
        return True

    def retry(self, task_id: str, hold: str = "", *, full_scan: bool = False,
              options: Optional[TaskOptions] = None, priority: Optional[int] = None,
              intent_id: Optional[str] = None) -> None:
        """重试 a finished task: QUEUED again, a fresh attempt.  ``hold`` (v0.13 regression check, the window's
        「重试失败」 while a first-login choice waits): re-queued and paused with that note in one locked step - never
        startable in between; 继续 starts it.

        v0.17 (contract C7), in that same locked step: ``full_scan`` - the next attempt ignores 「只补新内容」 once
        (``TaskState.interrupted``: ``_run``'s one full scan of an interrupted run); the task's own options are never
        changed, and a run that ends complete makes it incremental again.  ``options`` / ``priority`` (when not None)
        - the row runs with a copy of these ``TaskOptions`` and in this priority tier from now on (a link pasted again
        for a row that finished).  A queued or running task is left as it is, whatever is passed."""
        st = self.tasks.get(task_id)
        if st is not None and self._retire_bt(st):
            self.on_change(st)
            return
        if not st or st.status in (RUNNING, QUEUED):
            return
        if options is not None and not isinstance(options, TaskOptions):
            raise TypeError(f"options must be a TaskOptions, not {type(options).__name__}")
        tier = None if priority is None else int(priority)
        with self._lock:
            if self.tasks.get(task_id) is not st or st.status in (RUNNING, QUEUED):
                return
            proposed = st.spec
            if options is not None:
                proposed = copy.copy(st.spec)
                proposed.options = options
            if self._find_collection_locked(proposed, exclude=st) is not None:
                return
            self._requeue(st, keep_logs=False)
            if options is not None:
                st.spec.options = copy.deepcopy(options)
            self._index_task_locked(st.id, st)
            if tier is not None:
                st.priority = tier
            if full_scan:
                st.interrupted = True
                self._completing.add(st.id)
            if hold:
                st.status, st.message, st.ended = PAUSED, str(hold), time.time()
            if intent_id is not None:
                st._input_intent_id = intent_id
        self._refresh(st)             # may stat cookie files on slow storage: never under the lock (A4)
        self.on_change(st)
        self._wake.set()

    def readmit_done(self, expected: TaskState, *, expected_url: str, options: TaskOptions,
                     priority: int = PRIORITY_NORMAL, intent_id: str) -> DoneReadmission:
        """Reuse one completed row only if no active task won its URL in the meantime.

        The requeue, intent and FIFO change are atomic. An admission hold prevents a worker from starting until
        the detached owner refresh is committed. Changed identity, intent or attempt discards that refresh; the
        original TaskState and TaskSpec identities survive a successful readmission. Legacy retry stays permissive.
        """
        from .bt_policy import require_download_supported

        require_download_supported(expected.spec)
        if not isinstance(options, TaskOptions):
            raise TypeError(f"options must be a TaskOptions, not {type(options).__name__}")
        if not isinstance(intent_id, str) or not intent_id:
            raise ValueError("readmission requires an explicit intent")
        tier = int(priority)
        copied_options = copy.deepcopy(options)
        stale = DoneReadmission("stale")
        with self._lock:
            if self._stop or self._exiting:
                return stale
            proposed = copy.copy(expected.spec)
            proposed.url, proposed.options = expected_url, copied_options
            active = self.find_active_spec(proposed)
            if active is not None:
                return DoneReadmission("existing", active.id, active.spec.url)
            task_id = expected.id
            if (self.tasks.get(task_id) is not expected or expected.status != DONE
                    or expected.spec.url != expected_url):
                return stale
            original_spec = expected.spec
            membership = self._task_positions[task_id]
            detached = copy.deepcopy(original_spec)
            detached.options = copied_options
            reservation = object()
            self._readmitting[task_id] = (expected, reservation)
            self._refreshing[task_id] = self._refreshing.get(task_id, 0) + 1
            try:
                self._requeue(expected, keep_logs=False)
                expected.spec.options = copy.deepcopy(copied_options)
                self._index_task_locked(task_id, expected)
                expected.priority = tier
                expected._input_intent_id = intent_id
                epoch = expected._attempt_epoch
                self._seq += 1
                expected.order = self._seq
                self.order[:] = [tid for tid in self.order if tid != task_id] + [task_id]
            except BaseException:
                self._release_readmission_locked(task_id, expected, reservation)
                raise

        def current(*, queued: bool) -> bool:
            # Called only under self._lock; the epoch detects cancel -> ordinary retry preserving the same token.
            return (not self._stop and not self._exiting and self.tasks.get(task_id) is expected
                    and expected.spec is original_spec and original_spec.id == task_id
                    and original_spec.url == expected_url
                    and self._task_positions.get(task_id) == membership
                    and getattr(expected, "_input_intent_id", None) == intent_id
                    and getattr(expected, "_attempt_epoch", 0) == epoch and not expected.canceled
                    and (not queued or (expected.status == QUEUED
                         and self._readmitting.get(task_id) == (expected, reservation))))

        released = False
        invalid_identity = False
        try:
            with self._lock:
                if not current(queued=True):
                    return stale
            try:
                if self.refresh_spec is not None:
                    self.refresh_spec(detached)
            except Exception:  # noqa: BLE001 - the same refresh error policy as retry, without mutating live spec
                _scheduler_log("refresh_spec", traceback.format_exc())
            with self._lock:
                if not current(queued=True):
                    return stale
                # A malformed refresh is an owner-hook error, not a lost live admission. Discard its entire result.
                invalid_identity = (detached.id != task_id or detached.url != expected_url
                                    or _safe_collection_key(detached) != _safe_collection_key(original_spec))
                if not invalid_identity:
                    for name in TaskSpec.__dataclass_fields__:
                        setattr(original_spec, name, getattr(detached, name))
                self._index_task_locked(task_id, expected)
                # This observation is committed history, even if another operation wins immediately afterwards.
                observation = DoneReadmission("requeued", task_id, original_spec.url)
                self._release_readmission_locked(task_id, expected, reservation)
                released = True
        finally:
            if not released:
                with self._lock:
                    self._release_readmission_locked(task_id, expected, reservation)
        if invalid_identity:
            _scheduler_log("refresh_spec", "readmit_done: discarded refreshed task identity; prepared live task kept")
        with self._lock:
            if not current(queued=False):
                return observation
        self.on_change(expected)
        with self._lock:
            if not current(queued=False):
                return observation
        self._wake.set()
        return observation

    def _release_readmission_locked(self, task_id: str, expected: TaskState, reservation: object) -> None:
        if self._readmitting.get(task_id) == (expected, reservation):
            self._readmitting.pop(task_id, None)
        remaining = self._refreshing.get(task_id, 0) - 1
        if remaining > 0:
            self._refreshing[task_id] = remaining
        else:
            self._refreshing.pop(task_id, None)

    def _readmission_held_locked(self, st: TaskState) -> bool:
        reservation = self._readmitting.get(st.id)
        return reservation is not None and reservation[0] is st

    # ------------------------------------------------------------ fixed-scope runtime controls (v0.20)
    def capture_control_refs(self, task_ids) -> tuple[TaskControlRef, ...]:
        """Capture only these resident IDs. No guard, settings, filesystem or worker access."""
        with self._lock:
            return tuple(self._control_ref_locked(self.tasks[tid]) for tid in dict.fromkeys(task_ids)
                         if tid in self.tasks)

    def _control_ref_locked(self, st: TaskState) -> TaskControlRef:
        owner, epoch = task_identity(st)
        return TaskControlRef(st.id, owner, self._task_positions[st.id], epoch,
                              getattr(st, "_input_intent_id", None), st.status, st.spec.url, st.spec.platform)

    def prepare_control(self, action: str, refs, *, operation_id: str = "", hold: str = "",
                        full_scan: bool = False, command_kind: str = "selected") -> ControlPlan:
        """Register a bounded, memory-only plan. Applying it is an explicit background action."""
        if action not in ("pause", "resume", "retry") or command_kind not in ("selected", "failed"):
            raise ValueError("invalid task control action or command kind")
        refs = tuple(refs)
        if any(not isinstance(ref, TaskControlRef) for ref in refs):
            raise ValueError("control refs must be TaskControlRef values")
        if len({ref.task_id for ref in refs}) != len(refs):
            raise ValueError("duplicate control task IDs")
        plan = ControlPlan(operation_id or uuid.uuid4().hex, action, refs, str(hold), bool(full_scan), command_kind)
        with self._lock:
            if self._stop or self._exiting:
                raise RuntimeError("scheduler is closing")
            previous = self._controls.get(plan.operation_id)
            if previous is not None:
                if previous["plan"] != plan:
                    raise ValueError("operation ID already belongs to another plan")
                return previous["plan"]
            # Never evict applying controls or a stop whose real worker is still unresolved.
            while len(self._controls) >= 64:
                old = next((key for key, entry in self._controls.items()
                            if entry["state"] in ("complete", "stopped")
                            and all(run.get("finished") and (run.get("proc") is None or run.get("exited"))
                                    for _, run in entry["stops"])), None)
                if old is None:
                    raise RuntimeError("task control registry is busy")
                self._controls.pop(old)
            bindings = {}
            for ref in refs:
                st = self.tasks.get(ref.task_id)
                if st is not None and self._control_ref_locked(st) == ref:
                    bindings[ref.task_id] = (st, st.spec)
            self._controls[plan.operation_id] = dict(plan=plan, bindings=bindings, state="prepared",
                                                    result=None, items=[], stops=[], stop=False)
        return plan

    def stop_control_remaining(self, operation_id: str) -> bool:
        with self._lock:
            entry = self._controls.get(operation_id)
            if entry is None or entry["state"] not in ("prepared", "applying"):
                return False
            entry["stop"] = True
            if entry["state"] == "prepared":
                plan = entry["plan"]
                entry["items"] = [ControlItem(ref, "skipped", "operation_stopped") for ref in plan.refs]
                entry["result"] = ControlResult(plan.operation_id, plan.action, tuple(entry["items"]), "stopped")
                entry["state"] = "stopped"
            return True

    def _control_current_locked(self, entry: dict, ref: TaskControlRef) -> Optional[TaskState]:
        bound = entry["bindings"].get(ref.task_id)
        st = self.tasks.get(ref.task_id)
        if (bound is None or st is not bound[0] or st.spec is not bound[1]
                or self._control_ref_locked(st) != ref):
            return None
        return st

    def _control_run_locked(self, st: TaskState) -> dict:
        record = getattr(st, "_control_run_record", None)
        if (record is None or record["epoch"] != getattr(st, "_attempt_epoch", 0)
                or record["spec"] is not st.spec or record.get("finished")):
            record = dict(token=uuid.uuid4().hex, epoch=getattr(st, "_attempt_epoch", 0), spec=st.spec,
                          proc=st.proc, sent=False, stopped=False, exited=False, code=None,
                          force=False, finished=False, final="", completed=False)
            st._control_run_record = record
        return record

    def _control_notify(self, st: TaskState) -> None:
        try:
            self.on_change(st)
        except Exception:  # noqa: BLE001 - an accepted action stays accepted after a callback error
            _scheduler_log("control on_change", traceback.format_exc())

    def _release_control_process_locked(self, evidence: dict) -> None:
        # History needs the exit facts, not the Popen and its native/pipe handles. Keep it until both the
        # event reader has finished (including its last done event) and a thread has confirmed the exit.
        self._download_policy.release(evidence)
        if evidence["finished"] and evidence["exited"]:
            evidence["proc"] = None

    def _force_control_process(self, evidence: dict, proc) -> bool:
        """Claim one forced signal for this exact attempt/process; exit is observed separately."""
        with self._lock:
            if evidence.get("proc") is not proc or evidence["force"]:
                return False
            evidence["force"] = True
        _kill_tree(proc)
        return True

    def _observe_control_exit(self, evidence: dict, proc) -> None:
        """Worker/helper thread only: preserve a confirmed exit even when stdout/spec processing failed."""
        if proc is None:
            return
        try:
            code = proc.poll()
        except Exception:  # no observation is preferable to inventing a successful stop
            return
        if code is not None:
            with self._lock:
                if evidence.get("proc") is proc:
                    evidence["exited"], evidence["code"] = True, code
                    self._release_control_process_locked(evidence)

    def _control_requeue_blocked_locked(self, st: TaskState, *, spec: Optional[TaskSpec] = None) -> str:
        """Admission and old worker cleanup are checked again at the actual requeue commit."""
        proposed = st.spec if spec is None else spec
        if _safe_collection_key(proposed) is not None:
            if self._find_collection_locked(proposed, exclude=st) is not None:
                return "owner_conflict"
        else:
            key = _safe_url_key(proposed.url)
            for task_id in tuple(self._tasks_by_url.get(key, ())):
                other = self.tasks.get(task_id)
                if other is None:
                    self._unindex_task_locked(task_id)
                elif _safe_url_key(other.spec.url) != key:
                    self._index_task_locked(task_id, other)
                elif other is not st and other.unfinished:
                    return "owner_conflict"
        self._prune_task_threads_locked()
        run = getattr(st, "_control_run_record", None)
        if (self._task_threads.get(st.id) or st.proc is not None or st.ctl_proc is not None
                or run is not None and run.get("proc") is not None and not run.get("exited")):
            return "worker_finishing"
        if self._refreshing.get(st.id) or self._readmission_held_locked(st):
            return "preparation_in_progress"
        return ""

    def apply_control(self, plan: ControlPlan) -> ControlResult:
        """Apply a fixed plan once. Preparation I/O, stop requests and notifications are outside the mutex."""
        with self._lock:
            entry = self._controls.get(plan.operation_id)
            if entry is None or entry["plan"] != plan:
                raise ValueError("unknown or expired task control plan")
            if entry["result"] is not None:
                return entry["result"]
            if entry["state"] != "prepared":
                return ControlResult(plan.operation_id, plan.action, tuple(entry["items"]), "applying")
            entry["state"] = "applying"
        for ref in plan.refs:
            try:
                item = self._apply_control_item(entry, ref)
            except Exception:  # noqa: BLE001 - one rejected preparation must not lose other fixed targets
                _scheduler_log("control prepare", traceback.format_exc())
                item = ControlItem(ref, "failed", "preparation_failed")
            with self._lock:
                # An item already recorded at its locked commit is immutable history, even if later work failed.
                if not any(old.ref == ref for old in entry["items"]):
                    entry["items"].append(item)
        with self._lock:
            state = "stopped" if entry["stop"] else "complete"
            entry["state"] = state
            entry["result"] = ControlResult(plan.operation_id, plan.action, tuple(entry["items"]), state)
            return entry["result"]

    def _apply_control_item(self, entry: dict, ref: TaskControlRef) -> ControlItem:
        plan = entry["plan"]
        with self._lock:
            if entry["stop"] or self._stop or self._exiting:
                return ControlItem(ref, "skipped", "operation_stopped")
            st = self._control_current_locked(entry, ref)
            if st is None:
                return ControlItem(ref, "stale", "task_changed")
            if plan.action in ("resume", "retry") and self._retire_bt(st):
                return ControlItem(ref, "skipped", "bt_removed", st.status,
                                   self._control_ref_locked(st), st.message)
            eligible = {FAILED, NEED_LOGIN, NEED_VERIFY} if plan.command_kind == "failed" else {
                FAILED, NEED_LOGIN, NEED_VERIFY, CANCELED, PAUSED, DONE}
            if ((plan.action == "pause" and st.status not in (QUEUED, RUNNING))
                    or (plan.action == "resume" and st.status != PAUSED)
                    or (plan.action == "retry" and st.status not in eligible)):
                return ControlItem(ref, "skipped", "not_applicable", st.status)
            if st.pausing or st.canceled and plan.action == "pause" or st.stopping:
                return ControlItem(ref, "skipped", "already_stopping", st.status)
            if plan.action == "pause":
                self._yield_until.pop(st.id, None)
                if st.status == QUEUED:
                    st.status, st.message, st.ended, st.local_wait = PAUSED, PAUSED_QUEUED_NOTE, time.time(), ""
                    accepted = ControlItem(ref, "applied", "paused", PAUSED, self._control_ref_locked(st))
                    proc, graceful = None, False
                else:
                    st.pausing, st.message = True, "暂停中…"
                    run = self._control_run_locked(st)
                    run["controlled_pause"] = True
                    entry["stops"].append((ref, run))
                    graceful = self._stop_long_task(st, "pause")
                    proc = st.proc
                    accepted = ControlItem(ref, "requested", "stop_requested", RUNNING)
                entry["items"].append(accepted)
            else:
                blocked = self._control_requeue_blocked_locked(st)
                if blocked:
                    return ControlItem(ref, "skipped", blocked, st.status)
                detached = copy.deepcopy(st.spec)
                original_spec = st.spec
                policy_state = copy.copy(st)
                for name in TaskState.__dataclass_fields__:
                    setattr(policy_state, name, None if name in ("proc", "ctl_proc") else
                            copy.deepcopy(getattr(st, name)))
                policy_state._control_run_record = None
        if plan.action == "pause":
            # Everything below follows a committed acceptance. Failures are progress, not a rewritten result.
            try:
                if graceful:
                    self._stop_worker(st, proc, "pause")
                elif graceful is None and proc is not None and proc.poll() is None:
                    self._force_control_process(run, proc)
            except Exception:  # noqa: BLE001
                _scheduler_log("control stop", traceback.format_exc())
            self._control_notify(st)
            return accepted
        item_hold = ""
        if plan.action == "retry":
            skip, item_hold = self.control_retry_policy(policy_state, plan.command_kind)
            if skip:
                with self._lock:
                    if self._control_current_locked(entry, ref) is not st:
                        return ControlItem(ref, "stale", "task_changed")
                return ControlItem(ref, "skipped", str(skip), ref.status)
        if self.refresh_spec is not None:
            self.refresh_spec(detached)
        from .bt_policy import BT_REMOVED_MESSAGE, bt_disabled_reason

        if bt_disabled_reason(detached):
            return ControlItem(ref, "skipped", "bt_removed", ref.status, message=BT_REMOVED_MESSAGE)
        if detached.id != ref.task_id or detached.url != ref.url:
            return ControlItem(ref, "failed", "invalid_refreshed_identity")
        if plan.action == "retry" and self.refresh_spec is not None:
            # Settings/login choices can change while credential preparation does I/O. Recheck against
            # the last attempt's detached state, so fresh cookies do not erase its anonymous provenance.
            skip, item_hold = self.control_retry_policy(policy_state, plan.command_kind)
            if skip:
                with self._lock:
                    if self._control_current_locked(entry, ref) is not st:
                        return ControlItem(ref, "stale", "task_changed")
                return ControlItem(ref, "skipped", str(skip), ref.status)
        with self._lock:
            if entry["stop"] or self._stop or self._exiting:
                return ControlItem(ref, "skipped", "operation_stopped")
            if self._control_current_locked(entry, ref) is not st:
                return ControlItem(ref, "stale", "task_changed")
            blocked = self._control_requeue_blocked_locked(st, spec=detached)
            if blocked:
                return ControlItem(ref, "skipped", blocked, st.status)
            # Commit refreshed fields and transition together, retaining State and Spec identities.
            for name in TaskSpec.__dataclass_fields__:
                setattr(original_spec, name, getattr(detached, name))
            self._requeue(st, keep_logs=plan.action == "resume", note="继续" if plan.action == "resume" else "自动重试")
            if plan.full_scan:
                st.interrupted = True
                self._completing.add(st.id)
            if item_hold or plan.hold:
                st.status, st.message, st.ended = PAUSED, str(item_hold or plan.hold), time.time()
            self._index_task_locked(st.id, st)
            accepted = ControlItem(ref, "applied", "requeued", st.status, self._control_ref_locked(st),
                                   str(st.message or "")[:500])
            entry["items"].append(accepted)
        self._control_notify(st)
        self._wake.set()
        return accepted

    def poll_control(self, operation_id: str) -> Optional[ControlSnapshot]:
        """Read evidence already recorded by the worker. Never poll a process or touch a guard file here."""
        with self._lock:
            entry = self._controls.get(operation_id)
            if entry is None:
                return None
            progress = []
            for ref, run in entry["stops"]:
                st = entry["bindings"][ref.task_id][0]
                superseded = (self.tasks.get(ref.task_id) is not st or st.spec is not run["spec"]
                              or self._task_positions.get(ref.task_id) != ref.membership
                              or getattr(st, "_attempt_epoch", 0) != ref.attempt_epoch
                              or getattr(st, "_input_intent_id", None) != ref.intent_id)
                settled = bool(run["finished"] and run["final"] and (run["proc"] is None or run["exited"]))
                phase = "settled" if settled else "superseded" if superseded else (
                    "stopping" if run["sent"] or run["force"] else "requested")
                reason = "process_exit_unconfirmed" if run["finished"] and run["proc"] is not None and not run["exited"] else (
                    "finished_before_stop" if settled and run["completed"] else (
                    "task_changed" if superseded and not run["final"] else (
                        "stopped_before_spawn" if run["finished"] and run["proc"] is None and not run["exited"] else "")))
                progress.append(StopProgress(ref, run["token"], "pause", control_sent=run["sent"],
                                             stopped_event=run["stopped"], process_exited=run["exited"],
                                             exit_code=run["code"], force_attempted=run["force"],
                                             final_status=run["final"], phase=phase, reason=reason))
            result = entry["result"]
            if result is None and entry["state"] == "applying":
                result = ControlResult(entry["plan"].operation_id, entry["plan"].action,
                                       tuple(entry["items"]), "applying")
            return ControlSnapshot(entry["plan"], result, tuple(progress), entry["state"], entry["stop"])

    def peek_control_wait_snapshot(self, operation_id: str):
        """Only accepted owners' current memory waits, checked and captured under one lock."""
        with self._lock:
            entry = self._controls.get(operation_id)
            ids = []
            if entry is not None:
                for item in entry["items"]:
                    if item.outcome not in ("applied", "requested"):
                        continue
                    expected = item.current_ref or item.ref
                    bound = entry["bindings"].get(expected.task_id)
                    state = self.tasks.get(expected.task_id)
                    if bound is None or state is not bound[0] or state.spec is not bound[1]:
                        continue
                    actual = self._control_ref_locked(state)
                    # Status naturally changes after an acceptance; owner/attempt/intent cannot.
                    if replace(actual, status=expected.status) == expected:
                        ids.append(expected.task_id)
            return self.peek_wait_snapshot(ids)

    # ------------------------------------------------------------ pause / resume of single tasks
    @staticmethod
    def is_task_pausable(st: Optional[TaskState], *, yielding: bool = False) -> bool:
        if st is None or st.status not in (RUNNING, QUEUED):
            return False
        if getattr(st, "can_pause", True) is False:
            return False
        opts = getattr(getattr(st, "spec", None), "options", None)
        media = getattr(opts, "media", None) if opts is not None else None
        if isinstance(media, dict) and bool(media.get("non_pausable")):
            return False
        if st.status == RUNNING and (st.canceled or st.stopping or (st.pausing and not yielding)):
            return False
        return True

    def pause(self, task_id: str) -> bool:
        """暂停 one task.  QUEUED -> PAUSED at once; RUNNING -> the worker tree is killed (like cancel) but the
        task ends PAUSED with its ``.part`` files and logs intact, so 继续 picks up where it stopped.  PAUSED
        tasks are never started and do not count against any limit.  Returns False for other statuses."""
        st = self.tasks.get(task_id)
        if not st:
            return False
        graceful = None
        with self._lock:
            if self.tasks.get(task_id) is not st:
                return False
            if not self.is_task_pausable(st, yielding=(task_id in self._yield_until)):
                return False
            self._platform_single_allow.discard(task_id)
            self._yield_until.pop(task_id, None)       # an explicit user pause overrides automatic site yielding
            if st.status == QUEUED:
                st.status, st.message = PAUSED, PAUSED_QUEUED_NOTE
                st.ended = time.time()
                st.local_wait = ""            # (继续 puts it back in the queue, where the gates look again)
                proc = None
            elif st.status == RUNNING and not st.canceled:
                st.pausing = True
                st.message = "暂停中…"
                graceful = self._stop_long_task(st, "pause")     # v0.14: a long task saves its resume point first
                proc = st.proc       # None while _run is still inside Popen: _run kills it itself then
            else:
                return False
            run = self._control_run_locked(st) if proc is not None else None
        if graceful:
            self._stop_worker(st, proc, "pause")
        elif graceful is None and proc is not None and proc.poll() is None:
            self._force_control_process(run, proc)
        self.on_change(st)
        return True

    def resume(self, task_id: str) -> bool:
        """继续 a PAUSED task: back to QUEUED (retries / logs kept, counters reset for the new attempt, spec
        refreshed like a retry).  The global 继续队列 does not call this: it only lifts ``paused``."""
        st = self.tasks.get(task_id)
        if st is not None and self._retire_bt(st):
            self.on_change(st)
            return False
        if not st or st.status != PAUSED:
            return False
        with self._lock:
            if self.tasks.get(task_id) is not st or st.status != PAUSED:
                return False
            if self._find_collection_locked(st.spec, exclude=st) is not None:
                return False
            self._global_pause_ids.discard(task_id)
            if st.spec.platform in self._platform_pauses:
                self._platform_single_allow.add(task_id)
            # a new episode: the wait it had before 暂停 was dropped meanwhile (it must keep no shortage announced, nor
            # keep another task's DONE from ending one: final review regr3 diskmodel-5)
            st.disk_waited = st.disk_hit = ""
            st.band_need = 0
            self._requeue(st, keep_logs=True, note="继续")
        self._refresh(st)
        self.on_change(st)
        self._wake.set()
        return True

    def unpark(self, task_id: str) -> None:
        """(v0.13 regression check) A task the automatic extractor update parked (``AUTO_UPDATE_NOTE``) that the window
        holds instead (the first-login gate pauses it): the update's end no longer re-queues it, so it is an ordinary
        task again - its own automatic retries, and a new update may be tried when it fails the same way (as a park lost
        at an exit, ``TaskState.from_dict``)."""
        st = self.tasks.get(task_id)
        if st is not None:
            with self._lock:
                st.auto_updated, st.retries = False, 0

    def platform_pause_affected_count(self, platform: str) -> int:
        p = str(platform or "")
        with self._lock:
            return sum(1 for t in self.tasks.values() if t.spec.platform == p and self.is_task_pausable(t))

    def platform_resume_affected_count(self, platform: str) -> int:
        p = str(platform or "")
        with self._lock:
            is_plat_paused = p in self._platform_pauses
            return sum(
                1
                for t in self.tasks.values()
                if t.spec.platform == p
                and (
                    t.status == PAUSED
                    or (is_plat_paused and t.status == QUEUED and t.id not in self._platform_single_allow)
                )
            )

    def pause_platform_detail(self, platform: str, *, reason: str = "user") -> dict:
        p = str(platform or "")
        why = reason if reason in PLATFORM_PAUSE_REASONS else "user"
        with self._lock:
            if p:
                old = self._platform_pauses.get(p)
                self._platform_pauses[p] = {"reason": why, "since": old["since"] if old else float(self.clock())}
                for t in self.tasks.values():
                    if t.spec.platform == p:
                        self._platform_single_allow.discard(t.id)
            candidates = [(t.id, t.status, str(t.cur_name or t.spec.url or t.id)) for t in self.tasks.values() if t.spec.platform == p and t.active]
        paused_running = 0
        paused_queued = 0
        unpausable_ids: list[str] = []
        unpausable_names: list[str] = []
        for tid, prev_status, label in candidates:
            if self.pause(tid):
                if prev_status == RUNNING:
                    paused_running += 1
                else:
                    paused_queued += 1
            elif prev_status == RUNNING:
                unpausable_ids.append(tid)
                unpausable_names.append(label)
        n = paused_running + paused_queued
        if p:
            _log.info(
                "已暂停平台 %s（%s，%d 个任务）",
                _platform_label(p),
                "多次被跳回首页，自动暂停" if why == "soft_block" else "手动暂停",
                n,
            )
            self._platform_changed(p)
        return {
            "platform": p,
            "affected": n,
            "paused_running": paused_running,
            "paused_queued": paused_queued,
            "unpausable_count": len(unpausable_ids),
            "unpausable_ids": tuple(unpausable_ids),
            "unpausable_names": tuple(unpausable_names),
        }

    def pause_platform(self, platform: str, *, reason: str = "user") -> int:
        """暂停本平台: pause every queued / running task of ``platform`` (a running one keeps its resume point);
        returns how many.  v0.16 (C7): the platform stays paused - tasks of it added later stay queued and never start
        - until ``resume_platform``.  ``reason``: "user" or "soft_block" (an automatic pause); a pause that is on
        already keeps its start time.  ``on_platform_state`` is told."""
        return int(self.pause_platform_detail(platform, reason=reason)["affected"])

    def resume_platform_detail(self, platform: str) -> dict:
        p = str(platform or "")
        with self._lock:
            was = self._platform_pauses.pop(p, None) is not None
            queued_held_ids = [
                t.id
                for t in self.tasks.values()
                if t.spec.platform == p and t.status == QUEUED and was and t.id not in self._platform_single_allow
            ]
            ids = [t.id for t in self.tasks.values() if t.spec.platform == p and t.status == PAUSED]
            for t in self.tasks.values():
                if t.spec.platform == p:
                    self._platform_single_allow.discard(t.id)
                    self._global_pause_ids.discard(t.id)
        n = sum(1 for i in ids if self.resume(i))
        if was:
            _log.info("已继续平台 %s（%d 个任务）", _platform_label(p), n + len(queued_held_ids))
            self._platform_changed(p)
            self._wake.set()
        return {
            "platform": p,
            "was_paused": was,
            "resumed_paused": n,
            "released_queued": len(queued_held_ids),
            "affected": n + len(queued_held_ids),
        }

    def resume_platform(self, platform: str) -> int:
        """继续本平台: resume every paused task of ``platform``; returns how many.  v0.16 (C7): also ends the platform's
        pause (its queued tasks may start again; ``on_platform_state`` is told when it was paused)."""
        return int(self.resume_platform_detail(platform)["resumed_paused"])

    # ------------------------------------------------------------ v0.16 platform state (contract C7)
    def paused_platforms(self) -> dict:
        """``{platform: {"reason", "since"}}`` of the paused platforms (a copy; the ``paused_platforms`` setting)."""
        with self._lock:
            return {p: dict(v) for p, v in self._platform_pauses.items()}

    def restore_platform_pauses(self, d) -> list[str]:
        """Take over saved pauses (``paused_platforms()`` of an earlier run): known platforms only, a bad reason ->
        "user", a bad time -> now.  Adds to the pauses on now; no task is touched and no hook is called (the caller
        shows them).  Returns the platforms taken over."""
        out: list[str] = []
        if not isinstance(d, dict):
            return out
        now = float(self.clock())
        with self._lock:
            for p, v in d.items():
                if not _registry.is_known(p):
                    continue
                v = v if isinstance(v, dict) else {}
                why = v.get("reason") if v.get("reason") in PLATFORM_PAUSE_REASONS else "user"
                since = v.get("since")
                since = float(since) if isinstance(since, (int, float)) and not isinstance(since, bool) \
                    and math.isfinite(since) and since > 0 else now
                if p not in self._platform_pauses:
                    self._platform_pauses[p] = {"reason": why, "since": since}
                    out.append(p)
        return out

    def rest(self, platform: str, seconds: float, why: str = "") -> bool:
        """``platform`` rests ``seconds`` from now (G2's pacing): its queued listings (profiles, collections) do not
        start meanwhile and get no text - a single work still starts (``platform_block`` says 'rest' for the
        platform).  Never shortens a rest.  True when it started or grew (then
        ``on_platform_state`` is told)."""
        p = str(platform or "")
        try:
            secs = max(0.0, float(seconds or 0.0))
        except (TypeError, ValueError):
            secs = 0.0
        until = float(self.clock()) + secs
        with self._lock:
            if not p or not secs or until <= self.rest_until.get(p, 0.0):
                return False
            self.rest_until[p] = until
        _log.info("%s 休息 %s%s", _platform_label(p), _wait_text(secs), f"（{why}）" if why else "")
        self._platform_changed(p)
        self._wake.set()
        return True

    def _window_opens(self, now: float) -> Optional[float]:
        """When the download window opens next (the start minute after ``now``, local time); None without one."""
        try:
            w = self.get_window()
        except Exception:  # noqa: BLE001
            w = None
        if not w:
            return None
        t = time.localtime(now)
        delta = (parse_hhmm(w[0]) - (t.tm_hour * 60 + t.tm_min)) % 1440 or 1440
        return float(now - t.tm_sec - (now % 1.0) + delta * 60)

    def _block_locked(self, p: str, now: float, held: set, window: bool, limits: dict, running: dict) -> str:
        if p in self._platform_pauses:
            return "paused"
        if p in held or p in self._holding:
            return "held"
        if self.cooldown_until.get(p, 0.0) > now:
            return "cooldown"
        if self.rest_until.get(p, 0.0) > now:
            return "rest"
        if window:
            return "window"
        if running.get(p, 0) >= _as_int(limits.get(p, 2), 2):
            return "full"
        return ""

    def platform_states(self, now: Optional[float] = None, platforms=None) -> dict:
        """``{platform: (block, until)}`` of the blocked ones among ``platforms`` (default: every registry platform),
        ``platform_block`` / ``platform_until`` for all of them at once (one stat of login_guard.json): the facet
        badges, the bulk claim, the queued rows' texts and 「我使用的平台」 ask this once per refresh."""
        now = float(self.clock() if now is None else now)
        held = set(self.held_platforms())
        window = bool(self.window_text(now))
        try:
            _max, limits = self.get_limits()
        except Exception:  # noqa: BLE001 - a GUI callback: as without limits
            limits = {}
        limits = limits if isinstance(limits, dict) else {}
        out: dict = {}
        wanted = [str(p) for p in (_registry.keys() if platforms is None else platforms)]
        with self._lock:
            running: dict = {}
            for t in self.tasks.values():
                if t.status == RUNNING:
                    running[t.spec.platform] = running.get(t.spec.platform, 0) + 1
            for p in wanted:
                block = self._block_locked(p, now, held, window, limits, running)
                if block:
                    until = (self.cooldown_until.get(p) if block == "cooldown" else
                             self.rest_until.get(p) if block == "rest" else None)
                    out[p] = (block, until)
        if window:
            opens = self._window_opens(now)
            out = {p: (b, opens if b == "window" else u) for p, (b, u) in out.items()}
        return out

    def site_states(self, now: Optional[float] = None) -> dict[str, dict]:
        """v0.18 (contract C6): the 「其他网站」 sites that cool down or have tasks, ``{registrable domain: {'state':
        'cooldown' | 'running' | '' (SITE_STATES), 'until': wall-clock end of the cooldown or None, 'queued': n}}``
        - the chips' tooltip and badge and the queued rows' texts.  As delivered no site is tracked: ``{}``."""
        now = float(self.clock() if now is None else now)
        with self._lock:
            self._prune_sites(now)
            out = {site: {"state": "cooldown", "until": until, "queued": 0}
                   for site, until in self.site_cooldown.items()}
            for st in self.tasks.values():
                if st.spec.platform != "sites" or st.status not in (QUEUED, RUNNING, PAUSED):
                    continue
                site = self._rate_key(st.spec)[len(RATE_KEY_PREFIX):]
                if not site:
                    continue
                row = out.setdefault(site, {"state": "", "until": None, "queued": 0})
                if st.status == QUEUED:
                    row["queued"] += 1
                elif st.status == RUNNING and row["state"] != "cooldown":
                    row["state"] = "running"
            return out

    @staticmethod
    def _rate_key(spec: TaskSpec) -> str:
        return rate_key(spec.platform, spec.url)

    @staticmethod
    def _net_target(spec: TaskSpec) -> tuple:
        target = net_target(spec.platform, spec.proxy or "")
        if spec.platform == "sites" and not target:
            from urllib.parse import urlsplit
            try:
                host = urlsplit(spec.url).hostname
            except ValueError:
                host = None
            return ("dns", host) if host else ()
        return target

    @staticmethod
    def _rate_label(key: str) -> str:
        return key[len(RATE_KEY_PREFIX):] if key.startswith(RATE_KEY_PREFIX) else _platform_label(key)

    def _cool_until(self, key: str) -> float:
        if key.startswith(RATE_KEY_PREFIX):
            return self.site_cooldown.get(key[len(RATE_KEY_PREFIX):], 0.0)
        return self.cooldown_until.get(key, 0.0)

    def _set_cool_until(self, key: str, until: float) -> bool:
        if until <= self._cool_until(key):
            return False
        if key.startswith(RATE_KEY_PREFIX):
            site = key[len(RATE_KEY_PREFIX):]
            if not site:
                return False
            self.site_cooldown[site] = until
            self._prune_sites(self.clock())
        else:
            self.cooldown_until[key] = until
        return True

    def _prune_sites(self, now: float) -> None:
        for site in [s for s, until in self.site_cooldown.items() if until <= now]:
            self.site_cooldown.pop(site, None)
        # Keep the longest live waits when a single session meets hundreds of different sites.
        for site in sorted(self.site_cooldown, key=self.site_cooldown.get)[:-500]:
            self.site_cooldown.pop(site, None)
        live = {RATE_KEY_PREFIX + s for s in self.site_cooldown}
        live.update(self._rate_key(t.spec) for t in self.tasks.values() if t.unfinished)
        recent = sorted((key for key, raised in self._throttle_raised.items()
                         if key.startswith(RATE_KEY_PREFIX) and 0 <= now - raised <= WAITS_KEEP),
                        key=self._throttle_raised.get, reverse=True)[:500]
        live.update(recent)
        for book in (self.throttle, self._throttle_ok, self._throttle_raised, self._last_start):
            stale = [k for k in book if k.startswith(RATE_KEY_PREFIX) and k not in live]
            for key in stale:
                book.pop(key, None)

    def platform_block(self, platform: str, now: Optional[float] = None) -> str:
        """Why no new task of ``platform`` starts now: 'paused' (``pause_platform``), 'held' (a verification hold of
        login_guard), 'cooldown' (rate limit), 'rest' (``rest``), 'window' (outside the download window), 'full' (its
        tasks fill its limit), '' (it may start one).  In that order."""
        return self.platform_states(now, (platform,)).get(str(platform), ("", None))[0]

    def platform_until(self, platform: str, now: Optional[float] = None) -> Optional[float]:
        """When ``platform_block`` ends by itself (wall clock): a cooldown's / rest's end, the download window's
        opening; None for the rest (a pause, a hold, a full platform) and when nothing blocks it."""
        return self.platform_states(now, (platform,)).get(str(platform), ("", None))[1]

    def _platform_changed(self, platform: str) -> None:
        """``on_platform_state(platform)``, outside the lock; a hook that raises is logged, never breaks a caller."""
        try:
            self.on_platform_state(platform)
        except Exception:  # noqa: BLE001
            _scheduler_log("on_platform_state", traceback.format_exc())

    # ------------------------------------------------------------ v0.16 public methods for the bulk queue (C9)
    def task_snapshot(self, task_id: str) -> tuple[str, Optional[dict], bool]:
        """``(status, to_dict(), pausing)`` of one task in one locked step; ``("", None, False)`` when it is not
        loaded."""
        with self._lock:
            st = self.tasks.get(task_id)
            if st is None:
                return "", None, False
            return st.status, st.to_dict(), bool(st.pausing)

    def unfinished_url_keys(self) -> set[str]:
        """The link keys (``task_state._url_key``, as ``find_active`` compares them) of every queued / running / paused
        task, in one locked step."""
        with self._lock:
            out = set()
            for tid, st in self.tasks.items():
                if st is not None and getattr(st, "unfinished", False):
                    key = self._task_url_keys.get(tid)
                    out.add(key if key is not None else _safe_url_key(st.spec.url))
            return out

    def unload_queued(self, ids) -> list[tuple[str, dict]]:
        """Unload, in one locked step, those of ``ids`` that are still QUEUED with no worker, no task thread and no
        spec refresh under way (a task the scheduler is starting right now stays): each leaves the table and the
        display order, without ``on_change``.  Returns ``(task_id, snapshot)`` pairs; the snapshot (``to_dict()``)
        has ``"clean": True`` - nothing of it runs now, so it is queued again as it is: no 「上次中断」, no full scan.
        (``forget`` refuses QUEUED tasks; pausing them first would make the next claim scan everything.)"""
        out: list[tuple[str, dict]] = []
        with self._lock:
            self._prune_task_threads_locked()
            gone: set = set()
            for tid in ids:
                st = self.tasks.get(tid)
                if (tid in gone or st is None or st.status != QUEUED or st.proc is not None or st.ctl_proc is not None
                        or st.pausing or st.stopping or st.canceled or self._refreshing.get(tid)
                        or self._task_threads.get(tid)):
                    continue
                snap = st.to_dict()
                snap["clean"] = True
                self.tasks.pop(tid)
                self._wait_refreshed.pop(tid, None)
                gone.add(tid)
                out.append((tid, snap))
            if gone:
                self.order[:] = [i for i in self.order if i not in gone]
        return out

    def pacing_for(self, platform: str) -> Optional[dict]:
        """The pacing of ``platform`` (the ``get_pacing`` hook; G2): None = no pacing, also when the hook raises or
        returns something that is no dict."""
        try:
            v = self.get_pacing(platform)
        except Exception:  # noqa: BLE001
            _scheduler_log("get_pacing", traceback.format_exc())
            return None
        return v if isinstance(v, dict) else None

    # ------------------------------------------------------------ v0.16 soft blocks and pacing (G2, module docstring)
    def soft_blocks(self) -> dict:
        """``{platform: {"n", "at", "section"}}`` of the platforms a soft block hit (a copy): ``n`` in a row (the
        cooldown ladder), ``at`` the clock() of the last one, ``section`` what it cut (「Reels」 ...)."""
        with self._lock:
            return {p: dict(v) for p, v in self._soft_blocks.items()}

    def _soft_block(self, st: TaskState, section: str) -> int:
        """The worker of ``st`` says its platform sent the run back to the home page (a soft block): the platform
        cools down at once along the ladder (``soft_block_wait``; ``cool_down`` tells on_platform_state) and its
        throttle goes up.  Returns how many in a row (``_finish`` pauses the platform from ``SOFT_BLOCK_PAUSE`` on).
        Called from ``_run``, outside the lock."""
        p = st.spec.platform
        now = float(self.clock())
        with self._lock:
            rec = self._soft_blocks.get(p)
            n = int(rec["n"]) + 1 if rec and 0.0 <= now - float(rec["at"]) < SOFT_BLOCK_MEMORY else 1
            self._soft_blocks[p] = {"n": n, "at": now, "section": str(section or "")}
            self._throttle_raise(st)
        wait = soft_block_wait(n)
        label = _platform_label(p)
        where = section_where(section)
        self._log(st, "warn", SOFT_BLOCK_LOG.format(label=label, where=where, n=n, wait=_wait_text(wait)))
        self.cool_down(p, wait, f"{label} 把请求跳回了首页（{where}，第 {n} 次）")
        return n

    def _pace_rest(self, st: TaskState, cfg: Optional[dict], now: float,
                   begun: Optional[float] = None) -> tuple[float, str]:
        """The rest after an attempt of ``st`` (a listing that ran) under the pacing ``cfg`` (``pacing_for``):
        (seconds, why); (0, '') for none.  Keeps the platform's session (called under the lock): it starts with the
        first listing's start (``begun``, clock() when the attempt began; None = ``now``) and goes on while each
        listing starts soon after the previous one ended - however long the listings themselves run."""
        if not cfg or not _rests(st):
            return 0.0, ""
        p = st.spec.platform
        mode = cfg.get("mode")
        try:
            lo, hi = (float(x) for x in (cfg.get("rest_s") or (0, 0)))
            session_h = float(cfg.get("session_h") or 0.0)
            session_rest = float(cfg.get("session_rest_min") or 0.0) * 60.0
            block_h = float(cfg.get("after_block_h") or 0.0)
        except (TypeError, ValueError):
            return 0.0, ""
        if mode == "after_block":
            rec = self._soft_blocks.get(p)
            if not rec or not 0.0 <= now - float(rec["at"]) < block_h * 3600.0:
                return 0.0, ""
        elif mode != "on":
            return 0.0, ""
        secs = random.uniform(min(lo, hi), max(lo, hi)) if max(lo, hi) > 0 else 0.0
        why = "主页之间休息" if secs else ""
        start = now if begun is None else min(now, float(begun))
        sess = self._pace_session.get(p)
        if sess is None or start - float(sess["last"]) > max(session_rest, 60.0) + max(lo, hi):
            sess = {"since": start, "last": now}         # (a pause longer than the session rest: a new session)
        sess["last"] = now
        if session_h > 0 and session_rest > 0 and now - float(sess["since"]) >= session_h * 3600.0:
            if session_rest > secs:
                secs = session_rest
                why = f"连续下载 {session_h:g} 小时，休息 {_dur(session_rest)}"
            sess = {"since": now + secs, "last": now + secs}
        self._pace_session[p] = sess
        return secs, why

    # ------------------------------------------------------------ v0.14 long tasks (module docstring)
    def control(self, task_id: str, op: str) -> bool:
        """暂停 / 取消 of one task through the stop protocol (contract C3 ④): ``op`` "pause" (= ``pause``; 暂停本平台
        is ``pause_platform``, which pauses each task the same way) or "cancel" (= ``cancel``; True when the task was
        not finished yet).  A RUNNING long task's worker gets ``{"op": "stop", "why": op}`` and ``BT_STOP_GRACE``
        seconds, the task line shows ``STOP_NOTES[op]`` meanwhile; every other task is handled as before.  Any other
        ``op``: False (the exit is ``stop_long``, a new file selection ``restart``)."""
        st = self.tasks.get(task_id)
        if st is None:
            return False
        if op == "pause":
            return self.pause(task_id)
        if op == "cancel":
            if st.status in FINISHED_STATUSES:
                return False
            self.cancel(task_id)
            return True
        return False

    def stop_long(self, why: str = "exit") -> int:
        """Ask every RUNNING long task's worker to stop (contract C3 ⑤; ``why`` "exit", "pause" or "cancel", as
        ``control``) and return how many stop requests went out (a stop under way already is not sent again).  "exit"
        (the window quits: it waits for ``long_alive()`` to reach 0, at most ``BT_STOP_GRACE``, then calls
        ``shutdown()``): from now on no task starts, and each of these tasks comes back QUEUED as interrupted once its
        worker has saved its resume point.  Never waits itself."""
        if why not in ("exit", "pause", "cancel"):
            return 0
        sent: list = []
        touched: list = []
        with self._lock:
            if why == "exit":
                self._exiting = True
            for st in self.tasks.values():
                if st.spec.platform not in LONG_PLATFORMS or st.status != RUNNING or st.canceled:
                    continue
                if why == "cancel":
                    st.canceled, st.pausing, st.message = True, False, "取消中…"
                elif st.pausing:
                    continue                    # (a pause under way: it ends PAUSED)
                elif why == "pause":
                    st.pausing, st.message = True, "暂停中…"
                touched.append(st)
                if self._stop_long_task(st, why):     # (no worker yet: _run kills it, or stops it for the exit)
                    sent.append((st, st.proc))
        for st, proc in sent:
            self._stop_worker(st, proc, why)
        for st in touched:
            self.on_change(st)
        return len(sent)

    def long_alive(self) -> int:
        """How many long tasks' worker processes are still running (the window's exit waits for 0)."""
        with self._lock:
            procs = [t.proc for t in self.tasks.values() if t.spec.platform in LONG_PLATFORMS and t.proc is not None]
        alive = 0
        for proc in procs:
            try:
                alive += proc.poll() is None
            except Exception:  # noqa: BLE001
                pass
        return alive

    @property
    def exiting(self) -> bool:
        """``stop_long('exit')`` ran: no task starts any more (``shutdown()`` follows)."""
        return self._exiting

    def restart(self, task_id: str, bt_patch: dict) -> bool:
        """New ``options.bt`` entries for a long task (contract C3 ⑥): ``bt_patch`` holds ``models.BT_KEPT`` keys - the
        file selection ``{"files": [0, 3]}`` (indices into ``TorrentInfo.files``; None = every file), other keys are
        ignored.  They go into ``spec.options.bt`` and the torrent's state file (``torrent_meta.save_state``).  A
        RUNNING task is stopped through the stop protocol (``why`` restart: its resume point is saved) and queued at the
        front to start again with them; any other only keeps the patch (继续 / 重试 start with it).  False when the
        task is no long task or the patch has none of those keys."""
        import copy

        st = self.tasks.get(task_id)
        patch = {k: copy.deepcopy(v) for k, v in dict(bt_patch or {}).items() if k in BT_KEPT} \
            if isinstance(bt_patch, dict) else {}
        if st is not None and self._retire_bt(st):
            self.on_change(st)
            return False
        if st is None or st.spec.platform not in LONG_PLATFORMS or not patch:
            return False
        with self._lock:
            opts = st.spec.options
            opts.bt = {**(opts.bt if isinstance(opts.bt, dict) else {}), **patch}
            stop = None
            if st.status == RUNNING and not (st.canceled or st.pausing):
                stop = self._stop_long_task(st, "restart")
            proc = st.proc
        try:
            from . import torrent_meta as _tm

            ident = _tm.magnet_ident(st.spec.url)
            keep = {k: v for k, v in patch.items() if k in _tm.STATE_FIELDS}
            if ident and keep:
                _tm.save_state(ident, **keep)
        except Exception:  # noqa: BLE001 - the task keeps the patch in its spec either way
            _scheduler_log("restart", traceback.format_exc())
        self._log(st, "info", "已保存新的下载选择" + ("：保存续传点后重新开始" if stop else ""))
        if stop:
            self._stop_worker(st, proc, "restart")
        self.on_change(st)
        return True

    def _stop_long_task(self, st: TaskState, why: str) -> Optional[bool]:
        """Under the lock: ``st`` is a RUNNING long task with a worker - it is stopping for ``why`` now (the task line
        shows ``STOP_NOTES[why]``).  True: send the stop request (``_stop_worker``, after the lock); False: one went out
        already (the newest reason decides the outcome); None: no long task's worker (the caller does as before)."""
        if st.spec.platform not in LONG_PLATFORMS or st.status != RUNNING or st.proc is None:
            return None
        first = not st.stopping
        st.stopping = why
        st.message = STOP_NOTES.get(why, st.message)
        return first

    def _stop_worker(self, st: TaskState, proc, why: str) -> None:
        """Outside the lock: the stop request ``{"op": "stop", "why": why}`` to a long task's worker and
        ``BT_STOP_GRACE`` seconds for it to save its resume point and leave, in a helper thread; then - or at once when
        the line cannot go out (its spec is not written yet, its stdin is gone) - its process tree is killed."""
        with self._lock:
            evidence = self._control_run_locked(st)
            bound = evidence["proc"] is proc

        def run() -> None:
            with self._ctl_lock:
                sent = st.ctl_proc is proc and send_control(proc, {"op": STOP_OP, "why": why})
            if bound:
                with self._lock:
                    evidence["sent"] = bool(sent) or evidence["sent"]
            if sent:
                self._log(st, "info", f"已请求停止（{STOP_LABELS.get(why, why)}）：等待保存续传点，最多 "
                                      f"{_secs(BT_STOP_GRACE)} 秒")
                try:
                    code = proc.wait(timeout=BT_STOP_GRACE)
                    if bound:
                        with self._lock:
                            evidence["exited"], evidence["code"] = True, code
                            self._release_control_process_locked(evidence)
                    return
                except subprocess.TimeoutExpired:
                    self._log(st, "warn", f"下载进程 {_secs(BT_STOP_GRACE)} 秒内没有停下，已强制结束")
                except Exception:  # noqa: BLE001
                    _scheduler_log("stop_worker", traceback.format_exc())
            try:
                if proc.poll() is None:
                    if bound:
                        self._force_control_process(evidence, proc)
                    else:
                        _kill_tree(proc)
            except Exception:  # noqa: BLE001
                _scheduler_log("stop_worker", traceback.format_exc())
            if bound:
                self._observe_control_exit(evidence, proc)

        self._start_task_thread((st.id,), run, name="og-stop")

    # ------------------------------------------------------------ ordering
    def move_to_front(self, task_ids: list[str]) -> list[str]:
        """置顶: the given queued tasks start next, in the order given.  They get the smallest FIFO numbers
        and normal priority (an automatic task the user pushes to the front is a manual wish now), and in
        ``order`` (the display list) they move right before the first unfinished task.  Returns the moved ids."""
        with self._lock:
            sel = [self.tasks[i] for i in task_ids if i in self.tasks and self.tasks[i].status == QUEUED]
            if not sel:
                return []
            lo = min((t.order or 0) for t in self.tasks.values())
            for k, st in enumerate(sel):
                st.order = lo - len(sel) + k
                st.priority = PRIORITY_NORMAL
            moved = {t.id for t in sel}
            rest = [i for i in self.order if i not in moved]
            first = next((k for k, i in enumerate(rest) if i in self.tasks and self.tasks[i].status == QUEUED),
                         len(rest))
            self.order = rest[:first] + [t.id for t in sel] + rest[first:]
        for st in sel:
            self.on_change(st)
        self._wake.set()
        return [t.id for t in sel]

    def move_to_back(self, task_ids: list[str]) -> list[str]:
        """移到队尾: the given queued tasks start after every other task of their priority; in the display
        list they go to the end.  Returns the moved ids."""
        with self._lock:
            sel = [self.tasks[i] for i in task_ids if i in self.tasks and self.tasks[i].status == QUEUED]
            if not sel:
                return []
            for st in sel:
                self._seq += 1
                st.order = self._seq
            moved = {t.id for t in sel}
            self.order = [i for i in self.order if i not in moved] + [t.id for t in sel]
        for st in sel:
            self.on_change(st)
        self._wake.set()
        return [t.id for t in sel]

    def queue_order(self) -> list[TaskState]:
        """The QUEUED tasks in the order the scheduler would start them (priority, then FIFO number)."""
        with self._lock:
            pos = {tid: k for k, tid in enumerate(self.order)}
            queued = [t for t in self.tasks.values() if t.status == QUEUED]
            return sorted(queued, key=lambda t: (t.priority, t.order or 0, pos.get(t.id, 0)))

    def budget_state(self) -> dict:
        with self._lock:
            return self._download_policy.state()

    def poke(self) -> None:
        """Re-evaluate the queue now (settings changed …)."""
        self._wake.set()

    def remove(self, task_id: str) -> None:
        st = self.tasks.get(task_id)
        if st is not None and st.unfinished:      # a finished task has nothing to kill and must not "change"
            self.cancel(task_id)
        with self._lock:
            self._platform_single_allow.discard(task_id)
            self._global_pause_ids.discard(task_id)
            self.tasks.pop(task_id, None)
            if task_id in self.order:
                self.order.remove(task_id)

    def withdraw_queued(self, expected: Mapping[str, TaskState], *,
                        intent_id: Optional[str] = None) -> tuple[str, ...]:
        """Withdraw only identical, never-started QUEUED objects. No cancel/worker/file operation.

        The receipt owner supplies ONLY its newly added objects, never requeued old records.
        A start, replacement or refresh race refuses that item; return exactly what was removed.
        """
        removed = []
        with self._lock:
            for task_id, original in tuple(expected.items()):
                st = self.tasks.get(task_id)
                if st is None or st is not original or st.status != QUEUED or st.started or st.ended \
                        or st.proc is not None or st.ctl_proc is not None or st.pausing or st.stopping or st.canceled \
                        or self._refreshing.get(task_id) or self._task_threads.get(task_id) \
                        or task_id in self._worker_threads \
                        or (intent_id is not None and getattr(st, "_input_intent_id", None) != intent_id):
                    continue
                del self.tasks[task_id]
                self._wait_refreshed.pop(task_id, None)
                self._tick_strikes.pop(task_id, None)
                if task_id in self.order:
                    self.order.remove(task_id)
                removed.append(task_id)
        return tuple(removed)

    def peek_wait_snapshot(self, task_ids=None):
        """Copy memory only. Never calls platform_states/gate_text/held_platforms or owner hooks."""
        from .local_wait_view import LocalWaitSnapshot, WaitTask

        wanted = None if task_ids is None else frozenset(task_ids)
        with self._lock:
            cached = getattr(self, "_wait_hold_cache", None)
            held = set(cached or ()) | self._holding
            tasks = tuple(WaitTask(
                st.id, str(st.spec.platform), str(st.spec.out_dir), st.status,
                str(st.local_wait or ""), str(st.message or ""), _guard.carries_login(st.spec),
                st.message == VERIFY_GATE or st.status == NEED_VERIFY,
                (st.resolved_kind or st.spec.kind) in {"profile", "collection"},
                self._rate_key(st.spec)[len(RATE_KEY_PREFIX):] if st.spec.platform == "sites" else "",
                float(st.not_before or 0)) for st in self.tasks.values()
                if wanted is None or st.id in wanted)
            return LocalWaitSnapshot(
                time.time(), tasks, bool(self.paused), tuple(self._platform_pauses),
                tuple(self.cooldown_until.items()), tuple(self.site_cooldown.items()),
                tuple(self.rest_until.items()), tuple(sorted(held)), cached is not None,
                getattr(self, "_wait_hold_checked_at", None))

    def request_local_recheck(self, task_ids=None) -> tuple[str, ...]:
        """Expire root/disk cache only for waiting queued tasks; no probe, network wake, or gate release.

        The next ordinary scheduler pass rechecks under the existing gates. This request
        does not claim recovery or bypass a paused queue; explicit preview uses its own helper.
        """
        wanted = None if task_ids is None else frozenset(task_ids)
        with self._lock:
            selected = [(st.id, root_key(st.spec.out_dir)) for st in self.tasks.values()
                        if st.status == QUEUED and st.local_wait in {"root", "disk"}
                        and (wanted is None or st.id in wanted)]
        for root in {root for _, root in selected}:
            self._probes.forget(("root", root))
            self._probes.forget(("disk", root))
        return tuple(task_id for task_id, _ in selected)

    def set_paused(self, paused: bool) -> None:
        with self._lock:
            self.paused = bool(paused)
            if self.paused and not self._global_pause_mode:
                self._global_pause_mode = "queue_only"
            elif not self.paused:
                self._global_pause_mode = ""
        self._wake.set()

    def pause_queue_dispatch(self) -> dict:
        """Pause queue dispatch only: running tasks keep running; queued tasks stay queued and do not start."""
        with self._lock:
            self.paused = True
            self._global_pause_mode = "queue_only"
            running_n = sum(1 for t in self.tasks.values() if t.status == RUNNING)
            queued_n = sum(
                1
                for t in self.tasks.values()
                if t.status == QUEUED
                and (t.spec.platform not in self._platform_pauses or t.id in self._platform_single_allow)
            )
        self._wake.set()
        return {
            "mode": "queue_only",
            "paused": True,
            "affected": queued_n,
            "queued_held": queued_n,
            "running_continuing": running_n,
        }

    def resume_queue_dispatch(self) -> dict:
        """Lift queue dispatch pause without waking individually paused tasks."""
        with self._lock:
            queued_n = sum(
                1
                for t in self.tasks.values()
                if t.status == QUEUED
                and (t.spec.platform not in self._platform_pauses or t.id in self._platform_single_allow)
            )
            self.paused = False
            self._global_pause_mode = ""
        self._wake.set()
        return {
            "mode": "queue_only",
            "paused": False,
            "affected": queued_n,
            "released_queued": queued_n,
        }

    def pause_all(self) -> dict:
        """Pause queue dispatch AND pause every pausable running/queued task; report non-pausable running tasks."""
        with self._lock:
            self.paused = True
            self._global_pause_mode = "all"
            candidates = [
                (t.id, t.status, str(t.cur_name or t.spec.url or t.id))
                for t in self.tasks.values()
                if t.status in (RUNNING, QUEUED)
            ]
        paused_running = 0
        paused_queued = 0
        unpausable_ids: list[str] = []
        unpausable_names: list[str] = []
        newly_paused_ids: list[str] = []
        for tid, prev_status, label in candidates:
            if self.pause(tid):
                newly_paused_ids.append(tid)
                if prev_status == RUNNING:
                    paused_running += 1
                else:
                    paused_queued += 1
            elif prev_status == RUNNING:
                unpausable_ids.append(tid)
                unpausable_names.append(label)
        if newly_paused_ids:
            with self._lock:
                self._global_pause_ids.update(newly_paused_ids)
        self._wake.set()
        return {
            "mode": "all",
            "paused": True,
            "affected": paused_running + paused_queued,
            "paused_running": paused_running,
            "paused_queued": paused_queued,
            "unpausable_count": len(unpausable_ids),
            "unpausable_ids": tuple(unpausable_ids),
            "unpausable_names": tuple(unpausable_names),
        }

    def resume_all(self) -> dict:
        """Lift global pause and resume tasks paused by global pause (respecting active per-platform pauses)."""
        with self._lock:
            released_queued = sum(
                1
                for t in self.tasks.values()
                if t.status == QUEUED
                and (t.spec.platform not in self._platform_pauses or t.id in self._platform_single_allow)
            )
            self.paused = False
            self._global_pause_mode = ""
            if self._global_pause_ids:
                target_ids = [
                    tid
                    for tid in list(self._global_pause_ids)
                    if tid in self.tasks
                    and self.tasks[tid].status == PAUSED
                    and self.tasks[tid].spec.platform not in self._platform_pauses
                ]
            else:
                target_ids = [
                    t.id
                    for t in self.tasks.values()
                    if t.status == PAUSED and t.spec.platform not in self._platform_pauses
                ]
            self._global_pause_ids.clear()
        resumed_paused = sum(1 for tid in target_ids if self.resume(tid))
        self._wake.set()
        return {
            "mode": "all",
            "paused": False,
            "affected": resumed_paused + released_queued,
            "resumed_paused": resumed_paused,
            "released_queued": released_queued,
        }

    def global_resume_affected_count(self) -> int:
        with self._lock:
            queued_n = sum(
                1
                for t in self.tasks.values()
                if t.status == QUEUED
                and (t.spec.platform not in self._platform_pauses or t.id in self._platform_single_allow)
            )
            if self._global_pause_mode == "queue_only" and not self._global_pause_ids:
                return queued_n
            if self._global_pause_ids:
                paused_n = sum(
                    1
                    for tid in self._global_pause_ids
                    if tid in self.tasks
                    and self.tasks[tid].status == PAUSED
                    and self.tasks[tid].spec.platform not in self._platform_pauses
                )
            else:
                paused_n = sum(
                    1
                    for t in self.tasks.values()
                    if t.status == PAUSED and t.spec.platform not in self._platform_pauses
                )
            return paused_n + queued_n

    @staticmethod
    def format_queue_pause_message(info: Mapping[str, object]) -> str:
        qh = _as_int(info.get("queued_held", 0), 0)
        rc = _as_int(info.get("running_continuing", 0), 0)
        if rc > 0:
            return f"已暂停排队调度：{qh} 项排队暂缓启动，{rc} 项运行中继续传输"
        return f"已暂停排队调度（{qh} 项排队等待中）"

    @staticmethod
    def format_queue_resume_message(info: Mapping[str, object]) -> str:
        rel = _as_int(info.get("affected", 0), 0)
        return f"已继续排队调度（影响 {rel} 项排队任务）"

    @staticmethod
    def format_pause_all_message(info: Mapping[str, object]) -> str:
        aff = _as_int(info.get("affected", 0), 0)
        pr = _as_int(info.get("paused_running", 0), 0)
        pq = _as_int(info.get("paused_queued", 0), 0)
        un_cnt = _as_int(info.get("unpausable_count", 0), 0)
        raw_names = info.get("unpausable_names")
        un_names = tuple(raw_names) if isinstance(raw_names, (list, tuple)) else ()
        if un_cnt > 0:
            preview = "、".join(str(x) for x in un_names[:2])
            if len(un_names) > 2:
                preview += " 等"
            tail = f"：{preview}" if preview else ""
            return f"已暂停 {aff} 项（运行中 {pr}、排队 {pq}）；另有 {un_cnt} 项运行中无法暂停{tail}"
        if aff > 0:
            return f"已全部暂停（影响 {aff} 项：运行中 {pr}、排队 {pq}）"
        return "已暂停排队调度（当前无运行或排队任务）"

    @staticmethod
    def format_resume_all_message(info: Mapping[str, object]) -> str:
        aff = _as_int(info.get("affected", 0), 0)
        return f"已恢复下载（影响 {aff} 项任务）"

    def running_count(self) -> int:
        return sum(1 for t in self.tasks.values() if t.status == RUNNING)

    @property
    def stopped(self) -> bool:
        """``shutdown()`` ran: nothing starts any more (and the window writes no task list after its exit save)."""
        return self._stop

    def running_platforms(self) -> set[str]:
        """Platforms with a RUNNING task right now (thread-safe; the health probe waits for them)."""
        with self._lock:
            return {t.spec.platform for t in self.tasks.values() if t.status == RUNNING}

    def total_speed(self) -> float:
        """Bytes / s of every running task (v0.14: a torrent's download rate as well, ``TaskState.current_speed``)."""
        return sum(t.current_speed() for t in list(self.tasks.values()))

    def total_up_speed(self) -> float:
        """v0.14: the upload rates of the running long tasks (bytes / s, ``TaskState.current_up_speed``)."""
        return sum(t.current_up_speed() for t in list(self.tasks.values()))


    def prepare_result_relocation(self, old: str, new: str):
        """Freeze exact records before a folder operation; caller commits only when that operation succeeded."""
        with self._lock:
            plan = ResultRelocation.capture(self.tasks.values(), old, new)

        def commit():
            changed = []
            with self._lock:
                count = plan.apply(self.tasks, changed_states=changed)
            for state in changed:
                try:
                    self.on_change(state)
                except Exception:  # noqa: BLE001 - filesystem/index already committed; keep other notifications alive
                    _scheduler_log('result_relocation_notify', traceback.format_exc())
            return count
        return commit

    def snapshot(self) -> list[dict]:
        with self._lock:
            states = [self.tasks[i] for i in self.order if i in self.tasks]
            data = [st.to_dict(include_results=False) for st in states]
            # Result history is optional evidence, not an unbounded addition to every periodic GUI save.
            # Preserve display order and live histories; prefer recent regular tasks over bulk-resident rows.
            ranked = sorted((i for i, st in enumerate(states) if st.result_history.records
                             or st.result_history.omitted or st.result_history.unavailable), key=lambda i: (
                {"manual": 0, "auto": 1, "bulk": 2}[priority_tier(states[i].priority)],
                -states[i].result_history.records[-1].at if states[i].result_history.records else 0, -i))
            remaining = MAX_SNAPSHOT_RESULT_BYTES
            for index in ranked:
                if remaining < 128:
                    break  # leave at most a tiny unused tail, rather than traverse histories with no useful room
                history = states[index].result_history
                if not (history.records or history.omitted or history.unavailable):
                    continue
                value, size = history.bounded_persistence(remaining)
                if value is not None:
                    data[index]["result_history"] = value
                    remaining -= size
            return data

    def shutdown(self) -> None:
        """Stop the loop, kill the workers and re-queue the tasks that were running, so a
        ``snapshot()`` taken afterwards (tasks.json) starts them again next time.  ``_finish`` of a
        killed worker sees ``_stop`` and leaves the state alone; ``on_change`` becomes a no-op so
        nothing is emitted into a GUI that is being torn down."""
        procs = []
        requeued = 0
        # the folder markers of cut-short tasks are written once the lock is released *and* every worker is gone
        # (``later`` runs when the outer block ends): a slow share never delays the kill, and no worker that is still
        # alive can rewrite a marker that was just written
        with _AfterLock() as later:
            with self._lock:
                self._stop = True
                self._controls.clear()
                self.on_change = lambda st: None
                for st in list(self.tasks.values()):
                    if st.status == RUNNING:
                        if st.cut_short:            # its author folders keep the marker too (downloads-1)
                            later.call(self._mark_cut_short, st, list(st.saved_folders))
                        if st.canceled:             # the user cancelled it right before quitting
                            st.status, st.message = CANCELED, "已取消"
                            if st.cut_short:        # a later 重试 must scan everything (A1)
                                st.mark_interrupted(reset_counters=False)
                        elif st.pausing:            # ... or paused it: stays parked after the restart
                            st.status, st.message, st.pausing = PAUSED, PAUSED_NOTE, False
                            if st.cut_short:
                                st.mark_interrupted(reset_counters=False)
                        else:
                            st.status, st.message = QUEUED, INTERRUPTED_NOTE
                            if st.ok > 0:
                                st.band_need = 0    # (as in _finish: no band wait for a file it may have saved)
                            # v0.13: new files that are all side files or of settled listings leave no gap: as after
                            # 暂停 / 取消, the restart keeps the flag it had (no full scan for them)
                            gap, was = st.ok == 0 or st.cut_short, st.interrupted
                            st.mark_interrupted()
                            if not gap:
                                st.interrupted = was
                            requeued += 1
                        st.cur_name, st.cur_done, st.cur_total = "", 0, None
                        st.speed = 0.0
                        if st.stopping or st.xfer_at:
                            self._end_transfer(st)  # v0.14: the saved snapshot of a long task as it is now
                            st.stopping = ""
                    if st.proc is not None and st.proc.poll() is None:
                        procs.append(st.proc)
            for proc in procs:
                _kill_tree(proc)
        self._wake.set()
        loop_t = getattr(self, "_loop_thread", None)
        is_alive_fn = getattr(loop_t, "is_alive", None)
        join_fn = getattr(loop_t, "join", None)
        if (
            loop_t is not None
            and loop_t is not threading.current_thread()
            and callable(is_alive_fn)
            and callable(join_fn)
            and is_alive_fn()
        ):
            join_fn(timeout=2.0)
        close_job = getattr(getattr(self, "_job", None), "close", None)
        if callable(close_job):
            close_job()
        _log.info("调度器已停止：结束 %d 个下载进程，%d 个任务重新排队", len(procs), requeued)

    # --------------------------------------------------------------- internals
    def _prune_task_threads_locked(self) -> None:
        for task_id, threads in list(self._task_threads.items()):
            # The deterministic scheduler models use Thread doubles which never spawn a thread and have no
            # is_alive method. Keep their existing target/start behavior; there is no real worker to wait for.
            alive = {thread for thread in threads if getattr(thread, "is_alive", lambda: False)()}
            if alive:
                self._task_threads[task_id] = alive
            else:
                self._task_threads.pop(task_id, None)

    def _start_task_thread(self, task_ids, target, args=(), name=None):
        task_ids = tuple(task_ids)
        thread = threading.Thread(target=target, args=args, daemon=True, name=name)
        with self._lock:
            self._prune_task_threads_locked()
            for task_id in task_ids:
                self._task_threads.setdefault(task_id, set()).add(thread)
            try:
                thread.start()
            except Exception:
                for task_id in task_ids:
                    threads = self._task_threads.get(task_id)
                    if threads is not None:
                        threads.discard(thread)
                        if not threads:
                            self._task_threads.pop(task_id, None)
                raise
        return thread

    def _mark_cut_short(self, st: TaskState, folders: list) -> None:
        """A profile / collection attempt that had saved new files was killed (取消 / 暂停 / watchdog / exit): its
        author folders get the incomplete marker (``engines.common.mark_cut_short``), so the next run of *any*
        task for them -- the next subscription update is a new task -- ignores 「只补新内容」 once, not only 重试 /
        继续 of this one (``TaskState.interrupted``).  Never under the lock: the folder may be on a slow share.  The
        attempt's 「日期范围」 bounds its gap (a later run that scans that range completely closes it); a 「最多 N 条」
        does not (new works push the gap down the listing), so such a marker waits for a run without limits.
        v0.12: a share short link counts as what its worker resolved it to (``TaskState.resolved_kind``)."""
        if (st.resolved_kind or st.spec.kind) not in ("profile", "collection") or not folders:
            return
        try:
            from ..engines.common import mark_cut_short
        except Exception:  # noqa: BLE001 - the engines package is optional for the scheduler's own tests
            return
        marked = 0
        for folder in folders:
            try:
                marked += bool(mark_cut_short(folder, options=st.spec.options))
            except Exception:  # noqa: BLE001
                _scheduler_log("mark_cut_short", traceback.format_exc())
        if marked:
            self._log(st, "info", "作者文件夹已记下「未完整」：之后重试或订阅更新都会完整扫描一次补齐")

    def _refresh(self, st: TaskState) -> None:
        """Let the owner update the spec (out_dir / proxy / cookies) before a (re)start."""
        if self._retire_bt(st):
            return
        task_id = st.id
        with self._lock:
            if self.tasks.get(task_id) is not st or self._readmission_held_locked(st):
                return
            self._refreshing[task_id] = self._refreshing.get(task_id, 0) + 1
            original_spec = st.spec
            collection_key = _safe_collection_key(original_spec)
            epoch = getattr(st, "_attempt_epoch", 0)
            membership = self._task_positions.get(task_id)
        prepared = None
        discarded_collection = False
        try:
            # Ordinary refresh keeps its historical in-place behavior. Collection
            # identity is reserved while an owner performs slow preparation. A
            # failed detached copy must also release the preparation reservation.
            prepared = copy.deepcopy(original_spec) if collection_key is not None else original_spec
            if self.refresh_spec is not None:
                self.refresh_spec(prepared)
        except Exception:  # noqa: BLE001
            _scheduler_log("refresh_spec", traceback.format_exc())
        finally:
            with self._lock:
                self._retire_bt(st)
                if self.tasks.get(task_id) is st:
                    if (prepared is not None and collection_key is not None and st.spec is original_spec
                            and getattr(st, "_attempt_epoch", 0) == epoch
                            and self._task_positions.get(task_id) == membership):
                        if prepared.id == task_id and _safe_collection_key(prepared) == collection_key:
                            for name in TaskSpec.__dataclass_fields__:
                                setattr(original_spec, name, getattr(prepared, name))
                        else:
                            discarded_collection = True
                    self._index_task_locked(task_id, st)
                remaining = self._refreshing[task_id] - 1
                if remaining:
                    self._refreshing[task_id] = remaining
                else:
                    self._refreshing.pop(task_id, None)
        if discarded_collection:
            _scheduler_log("refresh_spec", "discarded changed collection identity; prepared live task kept")

    def _requeue(self, st: TaskState, keep_logs: bool, note: str = "自动重试") -> None:
        if self._retire_bt(st):
            return
        st._attempt_epoch = getattr(st, "_attempt_epoch", 0) + 1  # runtime only: invalidate a prior detached refresh
        st.status, st.canceled, st.pausing, st.message = QUEUED, False, False, ""
        st.ok_before = st.ok_before + st.ok if keep_logs else 0     # (the same run goes on: its new files still count)
        st.total = st.ok = st.skip = st.fail = 0
        st.side_ok = st.settled_ok = 0
        st.saved_folders.clear()
        st.cur_name, st.cur_done, st.cur_total = "", 0, None
        st._file_bytes.clear()
        st.reset_streams()                      # (v0.14 review core-4)
        st._hist.clear()
        st.speed = 0.0
        st.xfer_got, st.stopping = 0, ""        # v0.14: a new attempt of a long task (its snapshot stays)
        st.incomplete = False
        st.error_kind = ""
        st.error_reason, st.listing_settled = "", False     # v0.16 (C9): a new attempt
        st.not_before = 0.0                 # (an automatic retry sets its delay right after)
        st.local_wait = ""                  # (a wait for this machine sets it again right after)
        if keep_logs:
            st.logs.append((time.strftime("%H:%M:%S"), "info", f"---------- {note} ----------"))
        else:
            st.logs.clear()
            st.retries = 0
            st.auto_updated = False
            st.disk_strikes = 0
            st.net_probed = False
            st.disk_waited = st.disk_hit = ""
            st.band_need = 0

    def _loop(self) -> None:
        last_err = ""
        fails, told = 0, False                      # v0.17: failed passes in a row; on_health('loop_error') said
        while not self._stop:
            self._wake.wait(0.5)
            self._wake.clear()
            if self._stop:
                continue
            try:
                self._watchdog()                    # also while the queue is paused: running tasks go on
                if not self.paused:
                    self._tick(respect_queue_pause=True)
                else:
                    self._drop_unused_gates()       # (a pass of _tick does it first thing)
                    self._report_overs()
            except Exception:  # noqa: BLE001 - one bad iteration must never kill the scheduler thread
                self.loop_errors += 1
                err = traceback.format_exc()
                if err != last_err:                 # the same failure every 0.5 s is logged once
                    last_err = err
                    _scheduler_log("loop", err)
                fails += 1
                if fails >= LOOP_HEALTH_AFTER and not told:
                    told = True
                    self._health("loop_error", (err.strip().splitlines() or [""])[-1][:300])
                continue
            fails = 0
            self.last_pass_at = time.monotonic()
            if told:
                told = False
                last_err = ""
                self._health("ok", "")

    def _health(self, state: str, text: str) -> None:
        """``on_health(state, text)``; a hook that raises is logged, never breaks the loop."""
        try:
            self.on_health(state, text)
        except Exception:  # noqa: BLE001
            _scheduler_log("on_health", traceback.format_exc())

    def _watchdog(self) -> list[TaskState]:
        """Kill the worker of every RUNNING task that sent no event for ``WATCHDOG_SECS`` (module docstring);
        ``_finish`` then retries it as a TRANSIENT failure.  Returns the tasks it killed."""
        now_m = time.monotonic()
        self._sweep_finished_threads(now_m)
        every = min(WATCHDOG_EVERY, WATCHDOG_SECS / 4)
        if now_m - self._last_watch < every:
            return []
        gap = now_m - self._last_watch if self._last_watch > 0 else 0.0
        self._last_watch = now_m
        if gap > max(WATCHDOG_RESUME_GAP, 4 * every):
            # this thread itself did not run for that long: the PC was asleep / hibernating (the monotonic clock,
            # GetTickCount64, keeps counting through a suspend).  The workers were frozen too, not silent: their
            # deadlines start again now instead of killing every task that was downloading on wake (lifecycle-1)
            with self._lock:
                for st in self.tasks.values():
                    if st.status == RUNNING:
                        st.last_event_at = now_m
            _log.info("调度线程 %.0f 秒没有运行（电脑可能睡眠过），重新计算下载进程的无响应时间", gap)
            return []
        victims: list[tuple[TaskState, object]] = []
        with self._lock:
            now = self.clock()
            for st in self.tasks.values():
                if st.status != RUNNING or st.proc is None or st.canceled or st.pausing or st.stalled or st.stopping:
                    continue                        # (v0.14: a long task that is stopping has its own deadline)
                if now_m - (st.last_event_at or now_m) < WATCHDOG_SECS:
                    continue
                until = self._cool_until(self._rate_key(st.spec))
                if until and now < until + WATCHDOG_GRACE:
                    continue                        # waiting out a rate limit: give it the wait + the grace
                st.stalled = True
                st.message = "下载进程无响应，正在结束…"
                victims.append((st, st.proc))
        try:
            retries = int(self.auto_retry() or 0)
        except Exception:  # noqa: BLE001
            retries = 0
        for st, proc in victims:
            self._log(st, "error", f"下载进程 {_dur(WATCHDOG_SECS)}没有任何输出，结束进程"
                                   + ("（稍后自动重试）" if st.retries < retries else ""))
            _log.warning("任务 %s（%s）%s 无响应，结束下载进程", st.id, _platform_label(st.spec.platform),
                         _dur(WATCHDOG_SECS))
            try:
                if proc.poll() is None:
                    _kill_tree(proc)
            except Exception:  # noqa: BLE001
                _scheduler_log("watchdog", traceback.format_exc())
            self.on_change(st)
        return [st for st, _ in victims]

    def _sweep_finished_threads(self, now: float) -> None:
        """A task whose actual worker thread died cannot retain a running slot forever."""
        lost = []
        with self._lock:
            for task_id, thread in list(self._worker_threads.items()):
                st = self.tasks.get(task_id)
                if st is None or st.status != RUNNING:
                    self._worker_threads.pop(task_id, None)
                    self._orphaned_since.pop(task_id, None)
                    continue
                alive = getattr(thread, "is_alive", None)
                if alive is None or alive():
                    self._orphaned_since.pop(task_id, None)
                    continue
                since = self._orphaned_since.setdefault(task_id, now)
                if now - since >= 10.0:
                    self._worker_threads.pop(task_id, None)
                    self._orphaned_since.pop(task_id, None)
                    lost.append(st)
        for st in lost:
            proc = st.proc
            if proc is not None:
                try:
                    if proc.poll() is None:
                        _kill_tree(proc)
                except Exception:  # noqa: BLE001
                    _scheduler_log("orphan kill", traceback.format_exc())
            self._finish_guard(st, [], False, lost=True)

    def _tick(self, *, respect_queue_pause: bool = False) -> None:
        """One pass; legacy direct drivers bypass queue pause, the production loop opts into its commit gate."""
        with self._lock:
            retired = [st for st in self.tasks.values() if st.status == QUEUED and self._retire_bt(st)]
            self._prune_task_threads_locked()
            self._prune_sites(self.clock())
            has_queued = any(st.status == QUEUED for st in self.tasks.values())
            has_local_state = bool(
                self._disk_holds or self._root_holds or self._net_holds or self._told or self._overs
            )
        for st in retired:
            self.on_change(st)
        if not has_queued:
            if has_local_state:
                self._drop_unused_gates()
                self._report_overs()
            return
        max_tasks, limits = self.get_limits()
        max_tasks = _as_int(max_tasks, 6)
        if not isinstance(limits, dict):
            limits = {}
        policy = self.get_download_policy()
        with self._lock:
            self._download_policy.prune()
            self._download_policy.refresh(policy, max_tasks, limits)
        now = self.clock()
        window = self.window_text(now)           # '' when tasks may start now
        holds = self.held_platforms()            # outside the lock: one stat of login_guard.json
        # v0.12: the drive / free space / network gates, probed outside the lock (cached)
        local, reports, gated = self._local_gates(now)
        for r in reports:
            self._report_local(None, *r)
        self._report_overs()
        chosen: list[TaskState] = []
        with self._lock:
            # + a hold _finish set after the snapshot above (it is written to the file only later)
            held = set(holds) | self._holding
            running = [t for t in self.tasks.values() if t.status == RUNNING]
            per = {}
            for t in running:
                per[t.spec.platform] = per.get(t.spec.platform, 0) + 1
                if t.spec.platform == "sites":
                    key = self._rate_key(t.spec)
                    per[key] = per.get(key, 0) + 1
            # v0.14: long tasks (BT) are neither counted in nor held back by max_tasks, only by limits[platform]
            web = sum(1 for t in running if t.spec.platform not in LONG_PLATFORMS)
            # a hold was lifted (or the task lost its login): the 「需要人工验证」 note is stale on every waiting task,
            # also those the limits below never reach this pass (a full queue)
            gated += self._clear_stale_gates(held)
            # candidates by priority (manual before automatic), then FIFO number (置顶 / 移到队尾 edit it);
            # PAUSED tasks are not QUEUED, so they are neither started nor counted anywhere
            errs = 0
            candidates = self.queue_order()
            if self._download_policy.fair_enabled:
                candidates = self._download_policy.fair.ordered(candidates, lambda task: self._rate_key(task.spec))
            for st in candidates:
                if self._stop or self._exiting:
                    break
                try:
                    pick = self._tick_one(st, now, window, held, local, per, limits, web, max_tasks, gated)
                except Exception:  # noqa: BLE001 - v0.17: one task's trouble stops that task, not the pass
                    errs += 1
                    if errs >= TICK_SYSTEMATIC:
                        raise                   # (several tasks at once: the pass itself is broken - the loop's)
                    if self._tick_failed(st, traceback.format_exc()):
                        gated.append(st)
                    continue
                self._tick_strikes.pop(st.id, None)
                if pick:
                    chosen.append(st)
                    per[st.spec.platform] = per.get(st.spec.platform, 0) + 1
                    if st.spec.platform == "sites":
                        key = self._rate_key(st.spec)
                        per[key] = per.get(key, 0) + 1
                    web += st.spec.platform not in LONG_PLATFORMS
        for st in gated:
            self.on_change(st)
        if not chosen:
            return
        # refresh_spec stats cookie files (network share / OneDrive placeholder …): outside the lock so the
        # GUI's snapshot() and the health probe's can_start() never wait on slow I/O (A4).  Only this
        # thread starts tasks, so the limits computed above still hold; a task the user paused / cancelled /
        # removed meanwhile is simply not started.
        drive = {st.id: root_key(st.spec.out_dir) for st in chosen}
        for st in chosen:
            self._refresh(st)
        holds = self.held_platforms()            # again: a hold may have been written during the refresh
        late: list[TaskState] = []
        late_policy = self.get_download_policy()
        late_limits = self.get_limits() if late_policy else (max_tasks, limits)
        with self._lock:
            # Settings may change while cookie/root refresh blocks. Observe before committing any Popen slot.
            self._download_policy.prune()
            self._download_policy.refresh(late_policy, _as_int(late_limits[0], 6),
                                          late_limits[1] if isinstance(late_limits[1], dict) else {})
            held = set(holds) | self._holding
            for st in chosen:
                if (self._stop or self._exiting or respect_queue_pause and self.paused
                        or st.status != QUEUED or self.tasks.get(st.id) is not st
                        or self._readmission_held_locked(st)):
                    continue
                if self._retire_bt(st):
                    late.append(st)
                    continue
                if (st.spec.platform in self._platform_pauses and st.id not in self._platform_single_allow) or (
                        self.rest_until.get(st.spec.platform, 0.0) > now and _rests(st)):
                    continue                    # v0.16: paused / resting during the refresh: it stays queued
                if root_key(st.spec.out_dir) != drive[st.id]:
                    # the refresh moved it to the 下载目录 set meanwhile (「仍然继续」 released it before any pass did):
                    # the next pass's gates judge that drive first (final review regr3 diskmodel-6)
                    continue
                if st.spec.platform in held and _guard.carries_login(st.spec):
                    # the refresh just gave it login cookies while its platform is held
                    if st.message != VERIFY_GATE:
                        st.message = VERIFY_GATE
                        late.append(st)
                    continue
                # Reserve only after all old gates/identity/refresh checks. Includes delayed Popen.
                st._control_run_record = None
                run = self._control_run_locked(st)
                lease = self._download_policy.reserve(st, run)
                if lease is None:
                    continue
                st.status = RUNNING
                st.bandwidth_wait = None
                st.started = time.time()
                st.last_event_at, st.stalled = time.monotonic(), False
                st.local_wait = ""
                self._last_start[self._rate_key(st.spec)] = time.monotonic()
                _log.info("开始任务 %s %s（%s）", st.id, _platform_label(st.spec.platform),
                          _diagnostic_url(st.spec)[:120])
                try:
                    self._worker_threads[st.id] = self._start_task_thread((st.id,), self._run, (st,))
                except Exception:
                    run["finished"] = True
                    self._download_policy.release(run)
                    st.status = QUEUED
                    raise
                if self._download_policy.fair_enabled:
                    self._download_policy.fair.started(st.priority, self._rate_key(st.spec))
        for st in late:
            self.on_change(st)

    def _tick_one(self, st: TaskState, now: float, window: str, held: set, local, per: dict, limits: dict,
                  web: int, max_tasks: int, gated: list) -> bool:
        """One candidate of a ``_tick`` pass (under the lock): True when it may start now; a note that changed puts
        it on ``gated``."""
        if self._retire_bt(st):
            gated.append(st)
            return False
        long = st.spec.platform in LONG_PLATFORMS
        if not long and web >= max_tasks:
            return False                    # (a web task past the cap is not looked at in this pass, as before)
        if st.status != QUEUED or st.not_before > now or self._readmission_held_locked(st):
            return False
        if st.id in local or self._held_here(st):   # waits for this machine (text set by _local_gates)
            return False
        p = st.spec.platform
        rate = self._rate_key(st.spec)
        if (p in self._platform_pauses and st.id not in self._platform_single_allow) or (
            self.rest_until.get(p, 0.0) > now and _rests(st)
        ):
            # v0.16: a paused platform / a resting one's listings: no text - v0.17: and no stale cooldown text
            if st.message.startswith(COOL_TEXT_PREFIX):
                st.message = ""
                gated.append(st)
            return False
        gate = window or self.cooldown_text(rate, now) or (
            VERIFY_GATE if p in held and _guard.carries_login(st.spec) else "")
        if gate:                          # window closed / platform cooling down / held for a verification
            if st.message != gate:
                st.message = gate
                gated.append(st)
            return False
        if st.message == VERIFY_GATE:     # the hold was lifted: the note is stale now
            st.message = ""
            gated.append(st)
        if per.get(p, 0) >= _as_int(limits.get(p, 2), 2):
            return False
        if p == "sites" and per.get(rate, 0) >= 1:
            return False
        if p == "sites":
            known = set(self.site_cooldown)
            known.update(k[len(RATE_KEY_PREFIX):] for k, n in per.items() if k.startswith(RATE_KEY_PREFIX) and n)
            if self._rate_label(rate) not in known and len(known) >= 500:
                text = "等待网站名额：已有 500 个网站在运行或冷却，稍后继续"
                if st.message != text:
                    st.message = text
                    gated.append(st)
                return False
            if st.message.startswith("等待网站名额："):
                st.message = ""
                gated.append(st)
        if self._throttle_holds(rate, per.get(rate, 0)):
            return False
        return True

    def _tick_failed(self, st: TaskState, err: str) -> bool:
        """v0.17: looking at ``st`` in a ``_tick`` pass raised (under the lock): the error goes to logs/scheduler.log
        and the other tasks are scheduled as usual; at the ``TICK_STRIKES``-th pass in a row ``st`` fails with a note
        (True)."""
        n = self._tick_strikes[st.id] = self._tick_strikes.get(st.id, 0) + 1
        if n == 1:
            _scheduler_log(f"tick {st.id}", err)
        if n < TICK_STRIKES:
            return False
        self._tick_strikes.pop(st.id, None)
        why = (err.strip().splitlines() or ["?"])[-1].split(":", 1)[0][:80]
        try:
            st.status, st.message, st.ended = FAILED, TICK_TASK_FAILED.format(why=why), time.time()
            self._log(st, "error", st.message)
        except Exception:  # noqa: BLE001
            _scheduler_log("tick_failed", traceback.format_exc())
        return True



def _default_apply_updates() -> dict:
    from .updater import apply_updates

    return apply_updates()


def _updater_last_installed() -> float:
    try:
        from .updater import last_installed_time

        return float(last_installed_time() or 0.0)
    except Exception:  # noqa: BLE001
        return 0.0
