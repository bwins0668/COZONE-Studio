"""MainWindow part 7: the task table — filter, selection, log pane, context menu, batch actions, status
bar text and tasks.json persistence (with archiving).

Split out of ``gui/main_window.py``: everything that acts on the scheduler's tasks from the table and the
toolbar (暂停 / 继续 / 置顶 / 移到队尾 / 重试 / 取消 / 删除 / 打开文件夹 / 登录后重试), the 更多 menu's batch
operations, ``_update_status`` and ``_save_tasks`` / ``_restore_tasks``.

v0.11: a task that finished after saving some files but whose login stopped working half-way (``error_kind``
need_login / need_verify, ``TaskState.login_problem``) counts in 「N 个任务需要登录 / 需要验证」 and gets
「登录 … 后重试」; 「处理验证」 opens the failed link in the platform's login window (verify mode) and, once the
verification is gone, lifts the scheduler's hold and retries the platform's tasks (also from the hold's notice /
balloon: ``_verify_from_notice``); 「复制日志（已脱敏）」 copies the task log through the diagnostics redaction.
The 需要登录 / 需要验证 filters show those finished tasks too; 加入订阅 judges a share short link by its resolved
target; idle automatic updates are archived without a notice.

v0.26.2 keeps legacy BT records as read-only history. Their recorded links, logs and result locations remain
viewable, but queue actions, file selection, BT settings and BT data removal are unavailable.
"""
from __future__ import annotations

import copy
import json
import logging
import os
import time
import weakref
from pathlib import Path

from PySide6.QtCore import QEvent, QItemSelectionModel, QObject, QTimer, QUrl
from PySide6.QtGui import QDesktopServices, QGuiApplication, QRegion
from PySide6.QtWidgets import QMenu, QMessageBox

from .. import __version__
from ..core import durable
from ..core import login_guard as _guard
from ..core import platforms as PF
from ..core import task_display as TD
from ..core.cookies import need_login_hint
from ..core.errors import LOCAL_LABELS
from ..core.models import PLATFORM_LABELS, Platform
from ..core.router import classify
from ..core.scheduler import (CANCELED, DONE, FAILED, NEED_LOGIN, NEED_VERIFY, PAUSED, QUEUED, RUNNING,
                              STATUS_LABELS, VERIFY_GATE, VERIFY_NOTICE_TITLE, TaskState, root_available)
from ..core.settings import LOGIN_PLATFORMS, atomic_write_text, scheduler_state_file, tasks_file
from ..core.task_results import ResultOwnerRef
from . import guards, icons
from . import status_strip as SS
from .bandwidth_display import budget_text
from .facets import Facet
from .login_dialog import LoginBrowser, webengine_available
from .mw_safety import ACTION_LOGIN_RETRY, login_kind
from .task_archive import (ARCHIVE_DAYS_DEFAULT, ARCHIVE_KEEP_DEFAULT, ArchiveDialog, append_archive, archive_split,
                           is_auto)
from .task_model import (COL_PROGRESS, SOURCE_AUTO, STATUS_FACETS, STATUS_FILTERS, busy_row,
                         fmt_bytes, label_platform, task_source)

RESTORE_HINT = "恢复了 {n} 个未完成的任务，队列已暂停，点工具栏「继续队列」开始下载"      # sticky until 继续
RESTORE_TRAY_HINT = "已恢复 {n} 个未完成任务并继续下载"                                 # --tray: no pause
# (v0.13 final review) restored queued tasks a first-login gate holds again: they wait for its notice's choice
RESTORE_GATED = "，其中 {k} 个{platforms}任务等通知栏里的选择（刚保存了登录）"
RESTORE_ALL_GATED = "已恢复 {n} 个未完成任务：都是{platforms}任务，等通知栏里的选择（刚保存了登录）"
# (v0.13 regression check) ... and those held again with the subscriptions 「先暂停这些订阅」 paused
RESTORE_SUBS_HELD = "，其中 {k} 个{platforms}任务跟着暂停的订阅等着（在「订阅」窗口点「恢复登录前暂停的订阅」继续）"
RESTORE_ALL_SUBS_HELD = ("已恢复 {n} 个未完成任务：都是{platforms}任务，跟着暂停的订阅等着"
                         "（在「订阅」窗口点「恢复登录前暂停的订阅」继续）")
RESTORE_ALL_HELD = "已恢复 {n} 个未完成任务，都没有继续下载"           # (+ RESTORE_GATED + RESTORE_SUBS_HELD)
RESTORE_TAKEOVER_HINT = "已接管另一个 COZONE 的 {n} 个未完成任务"                     # after a takeover: no pause
# v0.13: ... also in the notice history (the status bar shows it 15 s only); {ver} = 「（v0.12.0）」, unknown: " "
RESTORE_TAKEOVER_NOTICE = "已接管另一个 COZONE{ver}的 {n} 个未完成任务，下载继续"
# (v0.13 light check) ... and when a first-login gate holds every one of them again: nothing 「下载继续」 (the same
# choice as the unattended start's RESTORE_ALL_*; the 15 s message is the same text with ver=" ")
RESTORE_TAKEOVER_ALL_GATED = ("已接管另一个 COZONE{ver}的 {n} 个未完成任务：都是{platforms}任务，"
                              "等通知栏里的选择（刚保存了登录）")
RESTORE_TAKEOVER_ALL_SUBS_HELD = ("已接管另一个 COZONE{ver}的 {n} 个未完成任务：都是{platforms}任务，"
                                  "跟着暂停的订阅等着（在「订阅」窗口点「恢复登录前暂停的订阅」继续）")
# (+ RESTORE_GATED + RESTORE_SUBS_HELD)
RESTORE_TAKEOVER_ALL_HELD = "已接管另一个 COZONE{ver}的 {n} 个未完成任务，都没有继续下载"
RESTORE_HELD = "；{platforms} 需要人工验证，带登录的任务等「处理验证」后继续"
# v0.17: tasks.json was damaged and the list came back from tasks.json.bak - the queue is always paused then (an
# unattended start and a takeover too: what finished after the backup would be downloaded again); {at} = 「04:10」,
# 「11-09 04:10」 for a backup of another day
RESTORE_BAK_HINT = "已从 {at} 的备份恢复 {n} 个任务；备份之后完成的任务可能会再下一次，确认后点「继续队列」"
RESTORE_BAK_HINT_NO_TIME = "已从备份恢复 {n} 个任务；备份之后完成的任务可能会再下一次，确认后点「继续队列」"
RESTORE_BAK_KEY = "local:tasks-bak"             # (an important notice: it stays until the queue goes on)
# ... or tasks.json is held by another program (not damaged): this run neither sets it aside nor writes it
TASKS_LOCKED = "任务列表文件被其他程序占用，本次不会覆盖它；关闭占用它的程序后重启 COZONE"
TASKS_LOCKED_KEY = "local:tasks-locked"
# ... or it was damaged and there is no usable backup ({name}: what the damaged file is called now)
TASKS_DAMAGED = "任务列表文件损坏，已另存为 {name} 并清空"
# a takeover keeps the old instance's 暂停队列 only from a scheduler_state.json written this recently (it quits seconds
# before the new one restores)
WAITS_PAUSED_FRESH_S = 600
# ... and only from one written with the tasks.json it restores (right after it, at exit; slack for file time stamps):
# an older one is from an earlier run before a version that saves none (v0.10) wrote tasks.json
WAITS_TASKS_SLACK_S = 10
OUT_DIR_MISSING = "下载目录不存在：{path}"
# v0.12 本机问题 notices (the scheduler's on_local; one per problem): title per cause, the disk notice's buttons
LOCAL_TITLES = {"disk": "磁盘空间不足", "root": "下载目录不可用", "net": "网络不可用"}
ACTION_OPEN_DIR, ACTION_CLEANUP, ACTION_GO_ON = "打开下载目录", "清理临时文件", "仍然继续"
ACTION_SETTINGS = "修改下载目录"
GO_ON_NOTICE = "已忽略保留空间，继续下载 {n} 个任务（磁盘真的写满时会再次等待）"
# 「仍然继续」 after the wait already ended (nothing waits for disk space any more): the check stays off all the same
# - also for a refused task that runs its hourly retry right now (its refusal restarts it without the check, regr4 ui-9)
GO_ON_NONE = "现在没有等待磁盘空间的任务；排队中和正在重试的下载在空间恢复前不检查保留空间（磁盘真的写满时会再次等待）"
# (final review) the same as the notice's button, on a task that waits for disk space (the notice may be gone: ✕);
# like that button it lets every task waiting for space go, not only the selected ones - the entry says how many
ACTION_GO_ON_TASK = "仍然继续（全部 {n} 个等待磁盘空间的任务）"
GO_ON_TASK_TIP = ("不再等待磁盘空间：所有等待磁盘空间的任务（不只是选中的）现在开始，空间恢复前不检查保留空间"
                  "（磁盘真的写满时会再次等待）")
# the scheduler's on_local_over "back": the problem is over (a short notice; the warning does not come back)
LOCAL_BACK = {"disk": "磁盘空间够了，等待的下载继续进行", "root": "下载目录又能用了，等待的任务继续进行",
              "net": "网络恢复了，等待的任务继续进行"}
# v0.14 review ux_docs-1: a drive only BT folders use (not the download dir's): its notices say 「BT 保存位置」 and
# their buttons open / change that folder (``Scheduler.local_bt_path``)
BT_LOCAL_TITLES = {"disk": "BT 保存位置空间不足", "root": "BT 保存位置不可用"}
ACTION_OPEN_BT, ACTION_BT_SETTINGS = "打开 BT 保存位置", "修改 BT 保存位置"
BT_LOCAL_BACK = {"disk": "BT 保存位置所在的磁盘空间够了，等待的种子继续下载",
                 "root": "BT 保存位置又能用了，等待的种子继续下载"}
LOCAL_BACK_MS = 8000
ARCHIVED_NOTICE = "已把 {n} 条历史任务移入归档（更多 → 查看归档…）"
# tasks.json is rewritten at most every PROGRESS_SAVE_S seconds for byte-progress changes alone; status /
# order / counter changes still save on the 3 s timer (a download otherwise rewrote the whole file every 3 s)
PROGRESS_SAVE_S = 30.0
# v0.17: tasks.json.bak (the last good list) is refreshed when it is older than this; after a failed write the next
# tries wait this long - the 1st, the 2nd and every later failure in a row (the GUI thread never retries in a loop)
TASKS_KEEP_BAK_S = 600
SAVE_BACKOFF_S = (3.0, 30.0, 60.0)
RETRYABLE = frozenset({FAILED, NEED_LOGIN, NEED_VERIFY, CANCELED, PAUSED, DONE})  # 重试 is a no-op on QUEUED / RUNNING
LOGIN_STATUSES = (NEED_LOGIN, NEED_VERIFY)        # TaskState.login_problem values offered 「登录 … 后重试」
# keyboard shortcuts of the task table (also shown in the context menu)
KEY_PAUSE, KEY_REMOVE, KEY_FRONT, KEY_BACK = "Space", "Delete", "Ctrl+Up", "Ctrl+Down"
# v0.14 BT tasks (module docstring)
ACTION_PICK_FILES = "选择文件…"
ACTION_COPY_MAGNET = "复制磁力链接"
ACTION_REMOVE_KEEP = "删除任务（保留文件）"
ACTION_REMOVE_DATA = "删除任务和已下载的数据（移到回收站）"
PICK_NOT_YET = "取到种子信息后才能选择文件"
PICK_SAVED_RUNNING = "已按新的选择重新开始「{name}」：先保存续传点，已下好的部分不会重下"
PICK_SAVED = "已保存「{name}」的新选择：{how}"
PICK_SAME = "「{name}」的选择没有变化"
META_NOTICE = "已取到种子信息：{files} 个文件，{size}（「{name}」）"
ACTION_META_PICK = "选择文件"
BT_DONE_TITLE = "BT 下载完成"
BT_DONE_TEXT = "「{name}」：{msg}"                  # (title BT_DONE_TITLE; v0.14 review ux_docs-6: no 「完成：完成：」)
REMOVE_DATA_TITLE = "删除任务和已下载的数据"
REMOVE_DATA_ASK = ("删除这 {n} 个 BT 任务，并把它们已经下载的数据移到回收站吗？\n\n{paths}\n\n"
                   "正在下载的会先保存续传点再停下（最多 8 秒）；回收站放不下的文件不会删除，会列出来。")
REMOVE_DATA_NONE = "（还没有下载的数据）"
REMOVE_DATA_DONE = "已删除 {n} 个 BT 任务：{files} 个文件移到了回收站"
REMOVE_DATA_LEFT = "；{k} 个文件没能移到回收站"
TRASH_WAIT_EXTRA_S = 5.0                 # after the stop grace: the scheduler's own end of the attempt
TRAY_TIP_MAX = 127                       # characters Windows shows in a tray icon's tooltip
# v0.16 the toolbar texts the window changes (暂停 / 继续队列; 重试失败 / 清除完成 with the filter's scope)
PAUSE_TEXT, RESUME_TEXT = "暂停队列", "继续队列"
RETRY_TEXT, CLEAR_TEXT = "重试失败", "清除完成"
# v0.16 the persistent platform pause (Scheduler.pause_platform): tasks of the platform added later wait as well
PAUSE_PLATFORM_TIP = ("暂停这个平台：排队中和下载中的任务停下（续传点保留），之后加入的该平台任务也不会开始，"
                      "直到「继续本平台」")
RESUME_PLATFORM_TIP = "继续这个平台：解除暂停，该平台已暂停的任务重新排队"
PLATFORM_PAUSED = "已暂停 {label}：停下了 {n} 个任务；之后加入的 {label} 任务也会等着，直到「继续本平台」"
PLATFORM_PAUSED_NONE = "已暂停 {label}：现在没有它的任务在排队或下载；之后加入的 {label} 任务会等着，直到「继续本平台」"
# ... and the bulk rows it stopped: they leave the list and wait in 批量管理 until the platform goes on
PLATFORM_PAUSED_BULK = ("已暂停 {label}：停下了 {n} 个任务，另有 {k} 条批量任务回到批量管理等待；"
                        "之后加入的 {label} 任务也会等着，直到「继续本平台」")
PLATFORM_PAUSED_ONLY_BULK = ("已暂停 {label}：{k} 条批量任务回到批量管理等待；"
                             "之后加入的 {label} 任务也会等着，直到「继续本平台」")
PLATFORM_RESUMED = "已继续 {label}：{n} 个任务重新排队"
PLATFORM_RESUMED_NONE = "已继续 {label}（没有暂停中的任务）"
PLATFORM_NOT_PAUSED = "{label} 没有暂停，也没有已暂停的任务"
# v0.16 Delete: asked when it stops or unloads something, or takes many rows; undone within UNDO_MS
DELETE_ASK_ROWS = 20
UNDO_MS = 10_000
DELETE_TITLE = "从列表移除"
DELETE_ASK = "从列表移除这 {n} 个任务吗？已下载的文件保留。"
DELETE_RUNNING = "· {k} 个正在下载：会被停止，不能撤销"
DELETE_QUEUED = "· {k} 个在排队：不再下载"
DELETE_PAUSED = "· {k} 个已暂停：不再继续下载"
DELETE_BULK = "· {k} 个是批量导入的：回到批量管理里暂停，不写进归档"
DELETE_UNDO_NOTE = "移除的任务写进归档；10 秒内可以在提示栏点「撤销」（正在下载的除外）。"
DELETE_OK = "移除 {n} 个"
DELETED = "已从列表移除 {n} 个任务（文件保留）"
DELETED_BULK = "；{k} 个批量导入的任务回到批量管理里暂停"
DELETED_RUNNING = "；{k} 个正在下载的已停止"
UNDO_TEXT = "撤销"
UNDONE = "已撤销：{n} 个任务回到列表"
UNDO_SKIPPED = "；{k} 个没有恢复（同一链接已经在队列里）"
UNDO_EXPIRED = "撤销已过期（只能撤销最近一次、10 秒内的移除）"
# the archive lines of a removal that can still be undone, next to tasks.json: a crash inside the undo window must not
# lose those rows (tasks.json no longer has them); the next start archives what it finds there
REMOVED_FILE = "tasks_removed.json"
REMOVE_TEXT = "从列表移除（文件保留）"
# v0.16 清除完成 with tasks that need a look (不完整 / 部分失败 / 需要登录或验证): asked, keeping them by default
CLEAR_TITLE = "清除完成"
CLEAR_ASK = ("要清除的 {n} 个任务里有 {k} 个需要处理（不完整 / 部分失败 / 需要登录或验证）。\n"
             "清除后它们只在归档里，补齐或重试要从归档里找回链接。")
CLEAR_KEEP = "只清除其余 {n} 个"
CLEAR_ALL = "全部清除（{n} 个）"
CLEARED = "已清除 {n} 个已完成 / 已取消的任务（可在「更多 → 查看归档…」里找到）"
CLEARED_KEPT = "；保留了 {k} 个需要处理的"
CLEAR_NONE = "没有可清除的已完成任务"
# v0.17: in the 需要处理 view 清除完成 is off (those rows are what is left to do)
CLEAR_ATTENTION_TIP = "「需要处理」视图里不清除：这些任务还要你处理（重试、登录或补齐）；切到「全部」或「已完成」再清除"
RETRY_NONE = "没有失败的任务"
# v0.17: 「重试失败」 queues only what may work now (task_display.retry_skip); the rest is named, and
# 「仍然全部重试」 takes it
RETRY_SCOPED = "已重新排队 {n} 个"
RETRY_SCOPED_NONE = "没有可以直接重试的任务"
RETRY_SKIPPED = "跳过 {k} 个（{why}）"
RETRY_LOGIN = "{k} 个需要登录（右键「登录 {label} 并重试」）"
ACTION_RETRY_ALL = "仍然全部重试"
RETRY_SCOPE_KEY = "retry-scope"
RETRY_SCOPE_MS = 15_000
# v0.16 「重试失败 ▾」: the failed rows shown, 补齐不完整 (a full scan, by hand only), 重试全部失败
RETRY_STATUSES = frozenset({FAILED, NEED_LOGIN, NEED_VERIFY})
COMPLETE_TEXT = "补齐不完整（{n}）"
COMPLETE_TIP = "不完整的任务（列表没读完就结束了）重新排队，每个都把列表完整扫描一遍；只在你点的时候做"
COMPLETE_TITLE = "补齐不完整的任务"
COMPLETE_ASK = ("补齐 {n} 个不完整的任务吗？\n\n"
                "它们会重新排队，每个都把主页 / 列表完整扫描一遍（不按「只补新内容」提前停下）；已经下载的文件会跳过，"
                "不会重下。\n{pace}")
COMPLETE_PACE = "其中 {k} 个是 Instagram：{limit}{rest}。"
COMPLETE_PACE_ONE = "同时只下 1 个，一个一个来"
COMPLETE_PACE_MANY = "同时最多下 {limit} 个"
# (the Instagram 节奏 mode of 设置: on / after_block / off)
COMPLETE_PACE_REST = {"on": "（主页之间会休息一会儿）",
                      "after_block": "（被跳回首页后的一段时间里，主页之间会休息一会儿）"}
COMPLETE_OK = "补齐 {n} 个"
COMPLETED = "已重新排队 {n} 个不完整的任务（完整扫描）"
COMPLETE_NONE = "没有不完整的任务"
# v0.16 the filter chips: the status chips' dot colours, the platform badges, an added task the filter hides
STATUS_ROLES = {"running": "accent", "queued": "muted", "action": "error", "done": "ok", "paused": "muted"}
BADGES = {"paused": ("已暂停", "{label}：已暂停，之后加入的任务也等着（右键「继续本平台」）"),
          "held": ("需验证", "{label}：等待验证（在「登录管理」里完成验证后继续）"),
          "cooldown": ("限流", "{label}：限流冷却至 {clock}"),
          "rest": ("休息", "{label}：休息至 {clock}（只有主页、合集等列表任务等着）")}
LOGIN_BADGE = ("需登录", "{label}：有 {n} 个任务需要登录或验证（右键任务可登录后重试）")
CHIP_TIP = "{label}：{n} 个任务（Ctrl+点可以多选，右键：暂停 / 继续、重试失败、清除已完成）"
HIDDEN_ADDED = "已添加 {n} 个任务（{platforms}），当前筛选没有显示{it}"
SHOW_ALL = "显示全部"
EMPTY_LIST = "还没有任务：把链接粘贴到上面的输入框，点「开始下载」"
EMPTY_FILTER = "当前筛选下没有任务（点「清除」显示全部）"
FACETS_DELAY_MS = 150
STATES_TTL = 0.5                # s: one look at the platforms' states serves the waits, the badges and the chips
# the scheduler's own notes on a queued row that a wait text says better (download window / cooldown countdown)
GATE_PREFIXES = ("等待下载时段", "平台限流，等待 ")


def _snap_id(d: dict) -> str:
    """The task id of a ``TaskState.to_dict`` snapshot ('' when it has none)."""
    spec = d.get("spec") if isinstance(d, dict) else None
    return str(spec.get("id") or "") if isinstance(spec, dict) else ""


def restore_bak_text(n: int, bak_mtime, now: float | None = None) -> str:
    """The notice of a task list read back from tasks.json.bak (``bak_mtime``: when the backup was written)."""
    try:
        at = time.localtime(float(bak_mtime))
        today = time.localtime(time.time() if now is None else float(now))
    except (TypeError, ValueError, OverflowError, OSError):
        return RESTORE_BAK_HINT_NO_TIME.format(n=n)
    stamp = time.strftime("%H:%M" if at[:3] == today[:3] else "%m-%d %H:%M", at)
    return RESTORE_BAK_HINT.format(at=stamp, n=n)


def _save_signature(st: TaskState) -> tuple:
    """What tasks.json would change by (everything but the byte counters): a change here must save soon.  v0.14: a
    long task's snapshot (``xfer``: it changes on a new state only)."""
    xfer = getattr(st, "xfer", None)
    return (st.status, st.order, st.priority, st.ok, st.skip, st.fail, st.total, st.message, st.folder,
            st.retries, st.incomplete, st.error_kind, st.interrupted, getattr(st, 'result_history', None),
            tuple(sorted(xfer.items())) if isinstance(xfer, dict) else ())


def is_bt(st) -> bool:
    # Legacy records remain recognizable after BT leaves the supported platforms.
    return getattr(getattr(st, "spec", None), "platform", "") == "bt"


def _bt_retired() -> bool:
    # v0.44: BT is a real download platform again while the gate is open; only a
    # closed gate keeps historical records read-only.
    from ..core import bt_policy

    return not bt_policy.bt_enabled()


def readonly_bt_record(st):
    """Keep a detached legacy record without making it dispatchable again."""
    result = copy.deepcopy(st)
    if not _bt_retired():
        return result
    if result.status in (RUNNING, QUEUED, PAUSED):
        result.status = PAUSED
        result.speed = 0.0
        result.message = "旧版 BT 记录（只读）；内置 BT 下载已移除"
    return result


def tray_tip(text: str) -> str:
    """A tray tooltip within Windows' limit (``TRAY_TIP_MAX`` characters)."""
    text = str(text or "")
    return text if len(text) <= TRAY_TIP_MAX else text[:TRAY_TIP_MAX - 1] + "…"


def need_counts(tasks) -> tuple[int, int]:
    """(需要登录, 需要验证) for the status bar: the tasks with that status plus the finished ones whose login stopped
    working half-way (``TaskState.login_problem``).  v0.16: counted as the login notices count them
    (``mw_safety.login_kind``: 匿名访问受限 and 登录已失效 are 需要登录 as well)."""
    kinds = []
    for t in tasks:
        try:
            kinds.append(login_kind(t))
        except Exception:  # noqa: BLE001 - a broken row counts nowhere
            kinds.append("")
    return sum(k in ("login", "anon", "expired") for k in kinds), sum(k == "verify" for k in kinds)


def task_log_text(st: TaskState) -> str:
    """The task's log as plain text (link, state, every line) -- unredacted; 「复制日志（已脱敏）」 scrubs it.
    A magnet's link shows direction overrides and the like as � (its dn may carry them)."""
    url = st.spec.url
    lines = [f"链接：{url}", f"状态：{STATUS_LABELS.get(st.status, st.status)}  {st.message}",
             f"文件：新下载 {st.ok} / 已存在 {st.skip} / 失败 {st.fail}", ""]
    lines += [f"{ts} [{lvl}] {msg}" for ts, lvl, msg in list(st.logs)]
    return "\n".join(lines)


class _TaskAnimationDriver(QObject):
    """Legacy start/stop surface backed by one subscription to the window's frame clock."""

    def __init__(self, owner, clock, policy):
        super().__init__(owner)
        self._owner = weakref.ref(owner)
        self._clock = clock
        self._active = False
        self._closed = False
        self._token = clock.subscribe(self._frame, active=False)
        owner.table.viewport().installEventFilter(self)
        owner.table.horizontalScrollBar().valueChanged.connect(self._check)
        header = owner.table.horizontalHeader()
        header.sectionResized.connect(self._check)
        header.sectionMoved.connect(self._check)
        policy.changed.connect(self._check)
        owner.destroyed.connect(self.close)

    def _check(self, *_args):
        owner = self._owner()
        if owner is not None and not self._closed:
            owner._anim_check()

    def eventFilter(self, watched, event):  # noqa: N802
        if event.type() in (QEvent.Resize, QEvent.Show, QEvent.Hide):
            owner = self._owner()
            if owner is not None and not self._closed:
                owner._anim_check()
        return False

    def _frame(self, now):
        owner = self._owner()
        if self._active and not self._closed and owner is not None:
            owner._anim_tick(now)

    def start(self):
        if not self._closed and not self._active:
            self._active = True
            self._clock.update_active(self._token, True)

    def stop(self):
        if not self._closed and self._active:
            self._active = False
            self._clock.update_active(self._token, False)

    def isActive(self):  # noqa: N802
        return self._active and not self._closed

    def close(self, *_args):
        if not self._closed:
            self._closed = True
            self._active = False
            self._clock.unsubscribe(self._token)


class TasksMixin:
    """Task table, per-task / per-platform actions, status summary and the saved task list."""

    # ================================================================ filter
    def _clear_filter(self):
        self.search.clear()
        self._search_timer.stop()             # the debounce must not re-apply the cleared text later
        self.filter_status.setCurrentIndex(0)
        self.filter_platform.setCurrentIndex(0)
        self._chip_sync(lambda: (self.status_facets.clear_selection(), self.platform_facets.clear_selection()))
        self.proxy.clear()
        self._update_filter_count()
        self._ui_dirty()

    def _update_filter_count(self, *a):
        if self.proxy.active:
            self.filter_count.setText(f"显示 {self.proxy.rowCount()} / {self.model.rowCount()}")
        else:
            self.filter_count.setText("")
        self.filter_count.setVisible(bool(self.filter_count.text()))
        # v0.16: an empty list says why; the chips' counts and the scoped toolbar texts follow (debounced)
        hint = getattr(self, "empty_hint", None)
        if hint is not None:
            text = "" if self.proxy.rowCount() else (EMPTY_FILTER if self.model.rowCount() else EMPTY_LIST)
            if hint.text() != text:
                hint.setText(text)
                self._place_empty_hint()
            hint.setVisible(bool(text))
        self._facets_soon()

    # ================================================================ v0.16 the filter chips
    def _chip_sync(self, fn) -> None:
        """Run ``fn`` while the chips and the hidden combos follow each other (no feedback loop)."""
        was, self._facet_sync = getattr(self, "_facet_sync", False), True
        try:
            fn()
        finally:
            self._facet_sync = was

    def _status_chips_changed(self, sel) -> None:
        """A 状态 chip was picked: the proxy filters by its statuses; the hidden combo follows."""
        key = next(iter(sel), "")
        statuses, idx = None, 0
        if key.startswith("combo:"):
            idx = int(key[6:]) if key[6:].isdigit() else 0
            statuses = self.filter_status.itemData(idx) if 0 <= idx < self.filter_status.count() else None
        elif key:
            statuses = next((sts for k, _l, sts, _t in STATUS_FACETS if k == key), None)
            idx = next((i for i, (_l, sts) in enumerate(STATUS_FILTERS) if sts == statuses), 0)
        if not getattr(self, "_facet_sync", False):
            self._chip_sync(lambda: self.filter_status.setCurrentIndex(idx))
        self.proxy.set_statuses(statuses)
        self._update_filter_count()
        self._ui_dirty()

    def _status_combo_changed(self, i: int) -> None:
        """The hidden 状态 combo (older callers): the proxy follows, the chips show the same choice - an entry without
        a chip of its own (失败 / 需要登录 / 需要验证) as an extra chip while it is chosen."""
        statuses = self.filter_status.itemData(i)
        self.proxy.set_statuses(statuses)
        if getattr(self, "_facet_sync", False):
            return
        key = "" if statuses is None else next((k for k, _l, sts, _t in STATUS_FACETS if sts == statuses), f"combo:{i}")
        self._chip_sync(lambda: self.status_facets.set_selection({key} if key else ()))
        if key.startswith("combo:"):
            self._recount_chips()

    def _platform_chips_changed(self, sel) -> None:
        """平台 chips (Ctrl+click for several): the proxy shows those platforms; the hidden combo shows a single one."""
        if not getattr(self, "_facet_sync", False):
            idx = self.filter_platform.findData(next(iter(sel))) if len(sel) == 1 else 0
            self._chip_sync(lambda: self.filter_platform.setCurrentIndex(max(0, idx)))
        self.proxy.set_platforms(sel)
        self._update_filter_count()
        self._ui_dirty()

    def _platform_combo_changed(self, i: int) -> None:
        if getattr(self, "_facet_sync", False):
            return
        p = self.filter_platform.itemData(i) or ""
        self.proxy.set_platform(p)
        self._chip_sync(lambda: self.platform_facets.set_selection({p} if p else ()))

    def _facets_soon(self) -> None:
        """Recount the chips (and the scoped toolbar texts) a moment later: bursts of changes count once."""
        t = getattr(self, "_facet_timer", None)
        if t is None:
            t = self._facet_timer = QTimer(self, interval=FACETS_DELAY_MS, singleShot=True,
                                           timeout=self._recount_chips)
        if not t.isActive():
            t.start()

    def _platform_states(self, fresh: bool = False) -> dict:
        """``Scheduler.platform_states()`` (one stat of login_guard.json): asked once per refresh - the answer of the
        last STATES_TTL seconds is used again unless ``fresh``."""
        cached = getattr(self, "_states_cache", None)
        now = time.monotonic()
        if not fresh and cached is not None and now - cached[0] < STATES_TTL:
            return cached[1]
        try:
            states = dict(self.sched.platform_states() or {})
        except Exception:  # noqa: BLE001 - a broken guard file blocks nothing here
            states = {}
        self._states_cache = (now, states)
        return states

    def _platform_badge(self, p: str, states: dict, login_n: int) -> tuple[str, str]:
        block, until = states.get(p, ("", None))
        label = label_platform(p)
        if block in BADGES:
            badge, tip = BADGES[block]
            return badge, tip.format(label=label, clock=TD.clock_text(until) if until else "")
        if login_n:
            return LOGIN_BADGE[0], LOGIN_BADGE[1].format(label=label, n=login_n)
        return "", ""

    def _site_states(self) -> dict:
        try:
            return dict(self.sched.site_states() or {})
        except Exception:  # noqa: BLE001 - a display refresh must not stop the window
            return {}

    def _visible_tasks(self) -> list[TaskState]:
        """The tasks the table shows now (through the filter)."""
        out = []
        for r in range(self.proxy.rowCount()):
            t = self.proxy.task_at(r)
            if t is not None:
                out.append(t)
        return out

    def _scope_name(self) -> str:
        """What the filter shows, for the scoped toolbar texts: a platform, 「2 个平台」, a status chip or 「筛选」."""
        ps = PF.ordered(self.proxy.platforms) or tuple(self.proxy.platforms)
        if len(ps) == 1:
            return label_platform(ps[0])
        if ps:
            return f"{len(ps)} 个平台"
        f = next((self.status_facets.facet(k) for k in self.status_facets.selection()), None)
        return f.label if f is not None else "筛选"

    def _update_scope_labels(self) -> None:
        """「重试失败（小红书 3）」「清除完成（抖音 12）」 while a filter is on: those buttons act on the rows shown."""
        retry, clear = getattr(self, "retry_act", None), getattr(self, "clear_act", None)
        if retry is None or clear is None:
            return
        if self.proxy.active:
            rows = self._visible_tasks()
            scope = self._scope_name()
            nf = sum(t.status in RETRY_STATUSES for t in rows)
            nd = sum(t.status in (DONE, CANCELED) for t in rows)
            texts = (f"{RETRY_TEXT}（{scope} {nf}）", f"{CLEAR_TEXT}（{scope} {nd}）")
        else:
            texts = (RETRY_TEXT, CLEAR_TEXT)
        for act, text in ((retry, texts[0]), (clear, texts[1])):
            if act.text() != text:
                act.setText(text)
        facets = getattr(self, "status_facets", None)
        attention = facets is not None and facets.selection() == frozenset({"action"})
        tip = self.__dict__.setdefault("_clear_tip", clear.toolTip())
        if clear.isEnabled() == attention:
            clear.setEnabled(not attention)
            clear.setToolTip(CLEAR_ATTENTION_TIP if attention else tip)

    def _platform_chip_menu(self, key: str, pos) -> None:
        """Right click on a 平台 chip: pause / resume the platform (for good), retry its failed tasks, clear its
        finished ones, show only it."""
        p = str(key or "")
        if not p or p == "bt":
            return
        label = label_platform(p)
        tasks = [t for t in list(self.sched.tasks.values()) if t.spec.platform == p]
        failed = [t for t in tasks if t.status in RETRY_STATUSES]
        done = [t for t in tasks if t.status in (DONE, CANCELED)]
        m = QMenu(self)
        m.setToolTipsVisible(True)
        if p in (self.sched.paused_platforms() or {}):
            a = m.addAction(f"继续本平台（{label}）", lambda: self._resume_platform(p))
            a.setToolTip(RESUME_PLATFORM_TIP)
        else:
            a = m.addAction(f"暂停本平台（{label}）", lambda: self._pause_platform(p))
            a.setToolTip(PAUSE_PLATFORM_TIP)
        a = m.addAction(f"重试失败（{label} {len(failed)}）", lambda: self._retry_failed(failed))
        a.setEnabled(bool(failed))
        a = m.addAction(f"清除已完成（{label} {len(done)}）", lambda: self._clear_finished(done))
        a.setEnabled(bool(done))
        m.addSeparator()
        m.addAction(f"只看 {label}", lambda: self.platform_facets.set_selection({p}))
        m.exec(pos)
        m.deleteLater()

    def _task_at(self, idx) -> TaskState | None:
        """Task behind a view (proxy) index."""
        if idx is None or not idx.isValid():
            return None
        return self.proxy.task_at(idx.row())

    # ================================================================ tasks
    def _on_task_changed(self, st: TaskState):
        if self.sched.tasks.get(st.id) is not st:
            return
        hinted = self._login_hinted
        if st.status == NEED_LOGIN:
            # explain the likely cause from the cookie state ("（Cookie 可能已过期）" …; '' when there is no clue);
            # cookies.txt is parsed for it, so only once per NEED_LOGIN spell, not on every progress event
            if st.id not in hinted:
                hinted.add(st.id)
                hint = need_login_hint(st.spec.platform, self.s)
                if hint and hint not in (st.message or ""):
                    st.message = (st.message or "需要登录") + hint
        else:
            hinted.discard(st.id)
        fresh = st.id not in self.model._index
        counted = self.model._facet_of.get(st.id)
        self.model.upsert(st)
        if fresh or self.model._facet_of.get(st.id) != counted:
            self._facets_soon()                 # v0.16: a row came or changed its status: the chips' counts follow
        if fresh:
            self._note_hidden_row(st)
        if st.status == RUNNING:
            self._anim_check()
        # byte progress alone (every 0.3 s per running task) only asks for the slow save tier (see _save_tasks)
        sig = _save_signature(st)
        if self._bulk_owns(st.id):
            pass                                # v0.16: the bulk queue keeps its own rows (they are not in tasks.json)
        elif self._save_sigs.get(st.id) != sig:
            self._save_sigs[st.id] = sig
            self._tasks_dirty = True
            if not st.unfinished:
                # a task just ended: write tasks.json within ~0.3 s instead of on the next 3 s tick, so a crash
                # in that window does not make the restart treat the finished task as interrupted (soak 2 N2);
                # One parent-owned timer also coalesces callbacks, without postponing
                # the first completion's 300ms durability deadline during a burst.
                self._save_finished_soon()
        else:
            self._progress_dirty = True
        self._record_subscription_run(st)
        self._check_auto_batch(st)
        if not self._bulk_owns(st.id):
            # v0.16: login / platform safety (mw_safety); a bulk row's refusals are the breaker's (one notice per
            # platform, mw_bulk) - it leaves the list once it settled, so it never waits here for a login
            self._safety_watch(st)
        # 「改回原来的下载目录」 paused it while it downloaded into the new place: once its worker stopped it is queued
        # again, with the download directory set now (``resume`` refreshes the spec; mw_dialogs._root_back)
        back = getattr(self, "_root_back_ids", None)
        if back and st.id in back and st.status != RUNNING:
            back.discard(st.id)
            if st.status == PAUSED and not is_bt(st):
                self.sched.resume(st.id)
        # refresh the log pane only when it shows this very task (mapping the whole selection through the
        # proxy on every progress event froze the window after 全选)
        if st.id == self._log_task_id:
            self._follow_log(st)

    def _save_finished_soon(self) -> None:
        timer = getattr(self, "_finished_save_timer", None)
        if timer is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.setInterval(300)
            timer.timeout.connect(self._save_tasks)
            self._finished_save_timer = timer
        if not timer.isActive():
            timer.start()

    def _note_hidden_row(self, st: TaskState) -> None:
        """v0.16: a task added while a filter is on that the filter hides - said once for a burst of them (restored and
        bulk rows are not 「added」)."""
        restored = self.__dict__.setdefault("_restored_ids", set())
        if st.id in restored:
            restored.discard(st.id)
            return
        if not self.proxy.active or self._bulk_owns(st.id) or task_source(st) == SOURCE_AUTO:
            return                              # (an automatic subscription update was not 「added」 by anyone)
        row = self.model._index.get(st.id)
        if row is None or self.proxy.mapFromSource(self.model.index(row, 0)).isValid():
            return
        pending = self.__dict__.setdefault("_hidden_new", [])
        pending.append(st.spec.platform)
        if len(pending) == 1:
            QTimer.singleShot(300, self, self._tell_hidden_rows)

    def _tell_hidden_rows(self) -> None:
        plats = list(self.__dict__.get("_hidden_new") or ())
        self._hidden_new = []
        if not plats:
            return
        names = "、".join(label_platform(p) for p in (PF.ordered(set(plats)) or sorted(set(plats))))
        n = len(plats)
        self.notify(HIDDEN_ADDED.format(n=n, platforms=names, it="它" if n == 1 else "它们"), timeout_ms=10000,
                    actions=[(SHOW_ALL, self._clear_filter)], key="hidden-added")

    def _on_local_problem(self, what: str, text: str) -> None:
        """v0.12: the scheduler's ``on_local`` (through ``Bridge.local``, GUI thread): this machine's problem
        ``what`` (disk / root / net) began; ``text`` says what happens now.  Announced once per problem by the
        scheduler: a notice in the bar and the tray (``key`` ``local:<what>``, an important one); the disk notice
        offers 「打开下载目录」「清理临时文件」「仍然继续」, the drive notice 「修改下载目录」.  The waiting
        itself shows in the status bar's gate text (``Scheduler.gate_text``).  (No ``statusBar().showMessage``: here
        that is the notice bar too -- a second, unmerged history line that hid the buttons for 30 s.)
        A full disk or a missing drive needs the user: every new episode pops a balloon, also the same day (each call
        is one episode: its own ``sig``); a dead network heals by itself (sleep / wake …): one balloon a day at most,
        the history counts every episode (×N)."""
        text = str(text or "")
        label = LOCAL_LABELS.get(what, what or "未知")
        logging.getLogger("cozone.gui").warning("本机问题（%s）：%s", label, text[:300])
        title = LOCAL_TITLES.get(what)
        if not title:
            return                              # an unknown cause: logged only
        bt = self._local_bt(what)
        if bt:
            from ..core import bt_policy
            if not bt_policy.bt_enabled():
                return  # Legacy BT records do not create download/drive recovery actions.
            title = BT_LOCAL_TITLES.get(what, title)
        actions = None
        if what == "disk":
            first = (ACTION_OPEN_BT, lambda p=bt: self._open_folder(p)) if bt else (ACTION_OPEN_DIR, self._open_out_dir)
            actions = [first, (ACTION_CLEANUP, self._local_cleanup), (ACTION_GO_ON, self._local_go_on)]
        elif what == "root" and not bt:
            actions = [(ACTION_SETTINGS, self._open_settings)]
        sig = ""
        if what in ("disk", "root"):
            self._local_episodes = getattr(self, "_local_episodes", 0) + 1
            sig = f"{time.time():.3f}#{self._local_episodes}"       # (unique, also across restarts)
        self.notify(text, title=title, level="warn", tray=True, actions=actions, key=f"local:{what}", sig=sig)
        self._update_status()

    def _on_local_text(self, what: str, text: str) -> None:
        """v0.12: the scheduler's ``on_local_text`` (through ``Bridge.local_text``, GUI thread): the problem ``what``
        told already is the same one in another form now (one file did not fit -> the whole drive waits; another amount
        of room to make; final review regr3 scheduler-3 / ui-3): its notice says ``text`` from now on - on the bar, also
        behind or under another notice, and in its history entry - without a new balloon and without counting another
        episode.  A notice that is over or was closed (✕) stays so."""
        title = LOCAL_TITLES.get(what)
        if not title:
            return
        if self._local_bt(what):
            title = BT_LOCAL_TITLES.get(what, title)
        text = str(text or "")
        logging.getLogger("cozone.gui").warning("本机问题（%s）现在：%s", LOCAL_LABELS.get(what, what), text[:300])
        self.notices.retext(f"local:{what}", text, title=title)
        self._update_status()

    def _local_bt(self, what: str) -> str:
        """The BT folder the scheduler's problem ``what`` is about ('' = the download dir's; v0.14 review ux_docs-1)."""
        fn = getattr(self.sched, "local_bt_path", None)
        try:
            return str(fn(what) or "") if callable(fn) else ""
        except Exception:  # noqa: BLE001
            return ""

    def _on_local_over(self, what: str, how: str) -> None:
        """v0.12: the scheduler's ``on_local_over`` (through ``Bridge.local_over``, GUI thread): no problem of kind
        ``what`` is left -- "back" (space / drive / network back: a short notice says so) or "idle" (nobody waits for it
        any more).  Its warning leaves the bar and does not come back after other notices; the history keeps it."""
        if what not in LOCAL_TITLES:
            return
        self.notices.drop(f"local:{what}")
        if how == "back":
            # (keyed: the same 「…恢复了」 notices are one entry in the history, ×N)
            back = BT_LOCAL_BACK.get(what) if self._local_bt(what) else None
            self.notify(back or LOCAL_BACK[what], timeout_ms=LOCAL_BACK_MS, key=f"local-back:{what}")
        self._update_status()

    def _local_cleanup(self) -> None:
        """「清理临时文件」 of the 磁盘空间不足 notice: 维护 on its 清理 tab (the existing cleanup, scanned afresh)."""
        dlg = self._open_maintenance()
        tabs = getattr(dlg, "tabs", None)
        if tabs is None:
            return
        for i in range(tabs.count()):
            if tabs.tabText(i) == "清理":
                tabs.setCurrentIndex(i)
                break
        busy = getattr(dlg, "cleanup_busy", None)
        if callable(getattr(dlg, "rescan", None)) and not (callable(busy) and busy()):
            dlg.rescan()

    def _local_go_on(self) -> int:
        """「仍然继续」 of the 磁盘空间不足 notice: the tasks waiting for disk space start now (no 保留空间 check until
        the disk is really full).  Returns how many (0: the wait had ended already -- the check is off all the same)."""
        n = self.sched.go_on_disk()
        self.notices.drop("local:disk")             # (handled: the warning does not come back after this notice)
        self.notify(GO_ON_NOTICE.format(n=n) if n else GO_ON_NONE, timeout_ms=8000, key="local-go-on")
        self._update_status()
        return n

    def _selected(self) -> list[TaskState]:
        """Selected tasks in view order (the view shows the filter proxy: map back to the source model)."""
        rows = sorted({self.proxy.mapToSource(i).row() for i in self.table.selectionModel().selectedRows()})
        return [t for t in (self.model.task_at(r) for r in rows) if t]

    # v0.20 independent controls. Legacy synchronous context-menu methods below retain their contract.
    def _make_queue_control_strip(self):
        from .queue_control_controller import QueueControlDialog, QueueControlStrip

        existing = getattr(self, '_queue_control_strip', None)
        if existing is not None:
            return existing
        strip = self._queue_control_strip = QueueControlStrip(self)
        self.queue_control_strip = strip
        self.queue_control_dialog = QueueControlDialog(strip, self)
        self.queue_control_dialog.results_button.clicked.connect(lambda _checked=False: self._open_task_results())
        controller = self._queue_control_controller_obj()
        for action, button in (('pause', strip.pause), ('resume', strip.resume), ('retry', strip.retry)):
            button.clicked.connect(lambda _checked=False, action=action: self._submit_queue_control(action))
        strip.stop.clicked.connect(controller.stop_remaining)
        strip.scope.currentIndexChanged.connect(self._queue_view_changed)
        self.table.selectionModel().selectionChanged.connect(self._queue_view_changed)
        for signal in (self.proxy.rowsInserted, self.proxy.rowsRemoved, self.proxy.modelReset, self.proxy.layoutChanged):
            signal.connect(self._queue_view_changed)
        self._refresh_queue_controls()
        return strip

    def _open_queue_controls(self):
        if getattr(self, '_queue_control_closed', False):
            return
        self._make_queue_control_strip()
        dialog = getattr(self, 'queue_control_dialog', None)
        if dialog is not None and not getattr(self, '_queue_control_closed', False):
            self._refresh_queue_controls()
            dialog.show()
            dialog.raise_()
            dialog.activateWindow()
            self._queue_control_strip.scope.setFocus()

    def _result_probe_controller_obj(self):
        controller = getattr(self, '_result_probe_controller', None)
        if controller is None:
            from .result_probe_controller import ResultProbeController

            controller = self._result_probe_controller = ResultProbeController(self, job=self.sched._job)
        return controller

    def _result_reveal_controller_obj(self):
        controller = getattr(self, '_result_reveal_controller', None)
        if controller is None:
            from .result_reveal_controller import ResultRevealController

            controller = self._result_reveal_controller = ResultRevealController(self, job=self.sched._job)
        return controller

    def _open_task_results(self, state=None, *, expected_ref=None):
        if getattr(self, '_result_ui_closed', False):
            return None
        if state is None:
            selected = self._selected()
            if len(selected) != 1:
                self.notify('先选择一个任务查看下载结果。', timeout_ms=5000)
                return None
            state = selected[0]
        with self.sched._lock:
            ref = ResultOwnerRef.capture(state) if expected_ref is None else expected_ref
            current = self.sched.tasks.get(state.id) is state and ref.matches(state)
        if not current:
            self.notify('原任务已变化，请重新选择后查看结果。', timeout_ms=5000)
            return None
        from .task_result_dialog import TaskResultDialog

        dialog = getattr(self, '_task_result_dialog', None)
        if dialog is None:
            dialog = self._task_result_dialog = TaskResultDialog(self.sched, self._result_probe_controller_obj(), self,
                reveal_controller=self._result_reveal_controller_obj())
            identity = id(dialog)
            dialog.finished.connect(lambda _result, key=identity: self._result_dialog_finished(key))
        if not dialog.show_task(state, expected_ref=ref):
            dialog.close()
            self.notify('原任务已变化，请重新选择后查看结果。', timeout_ms=5000)
            return None
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()
        (dialog.table if dialog.table.rowCount() else dialog.refresh_button).setFocus()
        return dialog

    def _result_dialog_finished(self, identity):
        if id(getattr(self, '_task_result_dialog', None)) == identity:
            self._task_result_dialog = None

    def _close_task_results(self):
        self._result_ui_closed = True
        dialog = getattr(self, '_task_result_dialog', None)
        if dialog is not None:
            dialog.close()
        for name in ('_result_probe_controller', '_result_reveal_controller'):
            controller = getattr(self, name, None)
            if controller is not None:
                controller.close()

    def _queue_control_controller_obj(self):
        controller = getattr(self, '_queue_control_controller', None)
        if controller is None:
            from .queue_control_controller import QueueControlController

            self.sched.control_retry_policy = self._queue_control_retry_policy
            controller = self._queue_control_controller = QueueControlController(self.sched, self)
            controller.snapshot_changed.connect(self._render_queue_control)
            controller.busy_changed.connect(lambda _busy: self._refresh_queue_controls())
            controller.message_changed.connect(self._queue_control_message)
            controller.operation_applied.connect(self._queue_control_applied)
        return controller

    def _queue_control_applied(self, result):
        if result.action != 'retry' or getattr(self, '_queue_control_closed', False):
            return
        from .mw_subscriptions import GATE_WAIT_NOTES

        held = []
        for item in result.items:
            if item.outcome != 'applied' or item.status != PAUSED or item.current_ref is None:
                continue
            # Never attach a replacement owner/new attempt to an old login notice.
            if self.sched.capture_control_refs([item.ref.task_id]) != (item.current_ref,):
                continue
            state = self.sched.tasks.get(item.ref.task_id)
            if state is not None and state.message in GATE_WAIT_NOTES:
                held.append(state)
        if held:
            self._gate_retry_held(held)

    def _queue_view_changed(self, *_args):
        self._queue_view_revision = getattr(self, '_queue_view_revision', 0) + 1
        self._refresh_queue_controls()

    def _queue_control_ids(self, kind):
        retired = _bt_retired()
        if kind == 'selected':
            rows = sorted({i.row() for i in self.table.selectionModel().selectedRows()})
            return tuple(t.id for t in (self.proxy.task_at(r) for r in rows)
                         if t is not None and not (is_bt(t) and retired))
        if kind == 'visible':
            return tuple(t.id for t in self._visible_tasks() if not (is_bt(t) and retired))
        if kind == 'main_queue':
            return tuple(t.id for t in self.sched.tasks.values() if not (is_bt(t) and retired))
        raise ValueError('unknown task scope')

    def _submit_queue_control(self, action):
        strip = getattr(self, '_queue_control_strip', None)
        if strip is None:
            return None
        kind = strip.scope.currentData()
        label = {'selected': '所选任务', 'visible': '当前列表全部任务', 'main_queue': '主列表全部任务'}[kind]
        ids = self._queue_control_ids(kind)
        if not ids:
            return None
        return self._queue_control_controller_obj().submit(
            action, ids, kind=kind, label=label,
            view_revision=getattr(self, '_queue_view_revision', 0), command_kind='failed')

    def _queue_control_retry_policy(self, state, command_kind):
        """Called only by scheduler.apply_control off the GUI thread, on a detached task snapshot."""
        if is_bt(state) and _bt_retired():
            return "旧版 BT 记录只读；内置 BT 下载已移除", ""
        if command_kind != 'failed':
            return '', ''
        p = state.spec.platform
        try:
            holds = set(self.sched.held_platforms())
        except Exception:  # noqa: BLE001 - retain the older retry policy's fail-closed credential decision
            holds = set(LOGIN_PLATFORMS)
        cooling = set(self.sched.export_waits().get('cooldown_until', {}))
        logged = self._login_in_use(p)
        reason = TD.retry_skip(state, logged, held=p in holds, cooling=p in cooling)
        if reason:
            return reason, ''
        note = self._gate_retry_note(state)
        if not note and not getattr(self, '_gate_recovered', False):
            # Startup UI recovery must not be invoked here: it emits notices and changes other tasks.
            # Reading its existing durable record is safe on this explicit background retry path.
            from .mw_subscriptions import GATE_KINDS, GATE_PLATFORMS

            if (p in GATE_PLATFORMS and (state.resolved_kind or state.spec.kind) in GATE_KINDS
                    and not _guard.carries_login(state.spec) and logged and p in self._gate_load()):
                note = self._gate_wait_note(p)
        return '', note or ''

    def _refresh_queue_controls(self):
        if getattr(self, '_queue_control_closed', False):
            return
        counts = {'selected': len(self.table.selectionModel().selectedRows()),
                  'visible': self.proxy.rowCount(), 'main_queue': len(self.sched.tasks)}
        count_text = f"所选 {counts['selected']} · 当前列表 {counts['visible']} · 主列表 {counts['main_queue']}"
        button = getattr(self, 'queue_control_btn', None)
        if button is not None:
            button.setToolTip(count_text + '\n打开固定范围的暂停、继续、重试及操作结果；不改变全局队列开关')
        strip = getattr(self, '_queue_control_strip', None)
        if strip is None:
            return
        strip.counts.setText(count_text)
        self.queue_control_dialog.results_button.setEnabled(counts['selected'] == 1)
        controller = self._queue_control_controller_obj()
        enabled = not controller.busy and counts.get(strip.scope.currentData(), 0) > 0
        for button in (strip.pause, strip.resume, strip.retry):
            button.setEnabled(enabled)
        strip.stop.setVisible(controller.busy)
        strip.gate.setText('全局队列已暂停：只拦后续派发，正在运行的任务继续' if self.sched.paused
                           else '全局后续派发已开启；单项暂停、网站和本机保护仍然有效')
        controller.refresh()

    def _queue_control_message(self, text):
        strip = getattr(self, '_queue_control_strip', None)
        if strip is not None and not getattr(self, '_queue_control_closed', False):
            strip.feedback.setText(text)

    def _render_queue_control(self, view):
        strip = getattr(self, '_queue_control_strip', None)
        if strip is None or getattr(self, '_queue_control_closed', False):
            return
        snapshot = view.snapshot
        if snapshot is None:
            strip.feedback.setText(f'{view.scope.label}：本次处理 0 项')
            strip.detail_text.setPlainText(view.error or '没有可处理的任务')
            return
        items = snapshot.result.items if snapshot.result is not None else ()
        counts = {outcome: sum(item.outcome == outcome for item in items)
                  for outcome in ('applied', 'requested', 'skipped', 'stale', 'failed')}
        accepted = '已暂停' if snapshot.plan.action == 'pause' else '已重新排队'
        held = sum(item.outcome == 'applied' and item.status == PAUSED for item in items) if snapshot.plan.action != 'pause' else 0
        parts = [f'{view.scope.label} {len(view.scope.task_ids)} 项', f"{accepted} {counts['applied'] - held}"]
        if held:
            from .mw_subscriptions import GATE_WAIT_NOTES

            choosing = sum(item.outcome == 'applied' and item.status == PAUSED and item.message in GATE_WAIT_NOTES
                           for item in items)
            if choosing:
                parts.append(f'等待选择 {choosing}；任务仍保持暂停')
            if held > choosing:
                parts.append(f'仍保持暂停 {held - choosing}；按任务说明继续')
        if counts['requested']:
            parts.append(f"已请求暂停 {counts['requested']}")
        if snapshot.state == 'stopped':
            parts.append('剩余操作已停止，已执行部分保留')
        for key, text in (('skipped', '跳过'), ('stale', '任务已变化'), ('failed', '未能执行')):
            if counts[key]:
                parts.append(f'{text} {counts[key]}')
        if view.lost_count:
            parts.append(f'已不在队列 {view.lost_count}')
        if snapshot.state in ('prepared', 'applying'):
            parts.append(f'后台处理中 {len(items)}/{len(snapshot.plan.refs)}')
        stopping = sum(p.phase in ('requested', 'stopping') for p in snapshot.progress)
        settled = sum(p.phase == 'settled' and p.final_status == PAUSED for p in snapshot.progress)
        if stopping:
            parts.append(f'{stopping} 项仍在停止中')
        if settled:
            parts.append(f'{settled} 项已停稳；续传点是否保存以任务实际记录为准')
        ended = {}
        for progress in snapshot.progress:
            if progress.phase == 'settled' and progress.final_status != PAUSED:
                ended[progress.final_status] = ended.get(progress.final_status, 0) + 1
        for status, count in ended.items():
            parts.append(f'停止结果：{STATUS_LABELS.get(status, "已结束")} {count} 项')
        if view.waits:
            parts.append('；'.join(view.waits))
        if view.error:
            parts.append(view.error)
        strip.feedback.setText('；'.join(parts))
        outcomes = {'applied': accepted, 'requested': '已请求暂停，等待停止结果',
                    'skipped': '未执行', 'stale': '任务已变化，未执行', 'failed': '执行失败'}
        reasons = {'operation_stopped': '停止剩余操作，未再受理', 'not_applicable': '当前状态不适用',
                   'login': '需要先处理登录', 'held': '等待处理验证', 'cooling': '网站冷却中',
                   'owner_conflict': '同一链接已有其他任务在处理', 'worker_finishing': '上一轮仍在收尾，请稍后再试',
                   'preparation_in_progress': '另一项准备仍在进行', 'task_changed': '任务已变化，请按当前状态重新选择',
                   'preparation_failed': '准备失败，原任务未变', 'already_stopping': '该任务已在停止中',
                   'invalid_refreshed_identity': '准备结果与原任务不符，未执行'}
        lines = [f'{view.scope.label}：固定 {len(view.scope.task_ids)} 个任务；切换筛选不会改变本次范围']
        for item in items:
            reason = reasons.get(item.reason, TD.RETRY_SKIP_LABELS.get(item.reason, ''))
            status = STATUS_LABELS.get(item.status, '')
            outcome = ('已受理，仍保持暂停' if item.outcome == 'applied' and item.status == PAUSED
                       and snapshot.plan.action != 'pause' else outcomes[item.outcome])
            lines.append(f'{label_platform(item.ref.platform)} · {item.ref.url}\n'
                         f'{outcome}' + (f'：{reason}' if reason else '')
                         + (f'（{status}）' if status else '')
                         + (f'\n{item.message}' if item.message and item.status == PAUSED else ''))
        for progress in snapshot.progress:
            state = STATUS_LABELS.get(progress.final_status, '尚未结束')
            lines.append(f'{progress.ref.url}\n停止结果：{state}；'
                         + ('进程已退出' if progress.process_exited else '尚未确认进程退出')
                         + ('；已收到停止回执' if progress.stopped_event else '；未确认续传点已保存'))
        strip.detail_text.setPlainText('\n\n'.join(lines))

    def _close_queue_control(self):
        self._queue_control_closed = True
        dialog = getattr(self, 'queue_control_dialog', None)
        if dialog is not None:
            dialog.hide()
        controller = getattr(self, '_queue_control_controller', None)
        if controller is not None:
            controller.close()

    def _show_log_context(self, st: TaskState | None) -> None:
        """v0.16: the log drawer's header names the task whose log it shows (「Instagram · natgeo」)."""
        lab = getattr(self, "log_context", None)
        if lab is None:
            return
        from .task_model import _target

        text = f"{label_platform(st.spec.platform)} · {_target(st)}" if st is not None else ""
        lab.setToolTip(text)
        lab.setText(text or self.log.placeholderText())

    def _show_log(self, *a):
        sel = self._selected()
        if not sel:
            self._log_task_id = None
            self._log_drawn = None
            self.log.clear()
            self._show_log_context(None)
            return
        st = sel[0]
        same = st.id == self._log_task_id
        if not same:
            self._show_log_context(st)
        self._log_task_id = st.id              # _on_task_changed refreshes the pane for this task only
        self._render_log(st, same)

    @staticmethod
    def _log_header(st: TaskState) -> list[str]:
        lines = [f"链接：{st.spec.url}"]
        if st.folder:
            lines.append(f"保存到：{st.folder}")
        if not st.logs and not st.unfinished:
            lines.append("（这是上次运行留下的记录，详细日志见工具栏「日志文件夹」）")
        return lines

    @staticmethod
    def _log_lines(entries, verbose: bool) -> list[str]:
        out = []
        for ts, lvl, msg in entries:
            if lvl == "debug" and (not verbose or not msg.strip()):
                continue
            mark = {"error": "❌", "warn": "⚠"}.get(lvl, " ")
            out.append(f"{ts} {mark} {msg}")
        return out

    def _render_log(self, st: TaskState, same: bool = True) -> None:
        """The whole log of ``st`` into the pane (a new task, 显示详细日志, a log that was cut or cleared)."""
        verbose = self.cb_verbose.isChecked()
        head = self._log_header(st)
        lines = head + self._log_lines(st.logs[-800:], verbose)
        bar = self.log.verticalScrollBar()
        at_bottom = bar.value() >= bar.maximum() - 4
        keep = bar.value()
        self.log.setPlainText("\n".join(lines))
        if at_bottom:
            bar.setValue(bar.maximum())
        elif same:
            bar.setValue(min(keep, bar.maximum()))   # v0.16: reading further up, the pane no longer jumps to the top
        logs = st.logs
        self._log_drawn = (st.id, verbose, tuple(head), len(logs), logs[0] if logs else None)
        self._log_stale = False

    def _follow_log(self, st: TaskState) -> None:
        """v0.17: an event of the task the pane shows - only its new lines are appended (the whole log is drawn again
        when the task, 显示详细日志, the header or the start of the log changed); a closed drawer draws nothing until it
        opens."""
        if not getattr(self, "_log_open", True):
            self._log_stale = True
            return
        drawn = getattr(self, "_log_drawn", None)
        logs = st.logs
        verbose = self.cb_verbose.isChecked()
        if (drawn is None or drawn[0] != st.id or drawn[1] != verbose or len(logs) < drawn[3]
                or (logs[0] if logs else None) is not drawn[4] or drawn[2] != tuple(self._log_header(st))):
            self._render_log(st, True)
            return
        if len(logs) == drawn[3]:
            return
        new = self._log_lines(logs[drawn[3]:], verbose)
        self._log_drawn = drawn[:3] + (len(logs), drawn[4])
        if not new:
            return
        bar = self.log.verticalScrollBar()
        at_bottom = bar.value() >= bar.maximum() - 4
        keep = bar.value()
        self.log.appendPlainText("\n".join(new))
        bar.setValue(bar.maximum() if at_bottom else min(keep, bar.maximum()))

    def _log_catch_up(self) -> None:
        """The drawer opened: the log it skipped while closed is drawn once."""
        if getattr(self, "_log_stale", False) and self._log_task_id:
            st = self.sched.tasks.get(self._log_task_id)
            if st is not None:
                self._render_log(st, True)
            self._log_stale = False

    def _context_menu(self, pos, sel=None, global_pos=None):
        # v0.53: the V3 table passes its own selection and a global cursor position; the legacy call (pos only)
        # keeps reading _selected() and mapping through the old table viewport, byte-for-byte as before.
        if sel is None:
            sel = self._selected()
        if not sel:
            return
        bt = [t for t in sel if is_bt(t)]
        web = [t for t in sel if not is_bt(t)]
        with self.sched._lock:
            result_ref = ResultOwnerRef.capture((web or sel)[0])
        m = QMenu(self)
        if not web:
            m.addAction("旧版 BT 记录（只读）").setEnabled(False)
            m.addAction("打开文件夹", lambda: self._open_task_folder(sel[0]))
            m.addAction("查看下载结果…", lambda: self._open_task_results(sel[0], expected_ref=result_ref)).setEnabled(len(sel) == 1)
            m.addAction(ACTION_COPY_MAGNET, lambda: self._copy_magnets(bt))
            m.addAction("复制日志（已脱敏）", lambda: self._copy_log_scrubbed(sel[0]))
            m.exec(global_pos if global_pos is not None else self.table.viewport().mapToGlobal(pos))
            m.deleteLater()
            return
        # Mixed selections apply editable actions only to supported download rows.
        sel, bt = web, []
        # v0.16: the login entries come first (mw_safety); the menu owns them
        top = list(self._login_actions(sel) or ())
        for a in top:
            a.setParent(m)
            m.addAction(a)
        if top:
            m.addSeparator()
        m.addAction("打开文件夹", lambda: self._open_task_folder(sel[0]))
        result_action = m.addAction("查看下载结果…", lambda: self._open_task_results(sel[0], expected_ref=result_ref))
        result_action.setEnabled(len(sel) == 1)
        result_action.setToolTip('查看一个任务的有限结果记录，主动检查当前位置；不依赖最后显示的文件夹')
        if web:                               # (v0.14: never a magnet: it would start another BT program)
            m.addAction("在浏览器打开链接", lambda: [QDesktopServices.openUrl(QUrl(t.spec.url)) for t in web[:5]])
        if bt:
            a = m.addAction(ACTION_COPY_MAGNET, lambda: self._copy_magnets(bt))
            a.setToolTip("复制磁力链接（不会在别的 BT 软件里打开）")
        if len(sel) == 1 and PF.disabled_platform_label(sel[0].spec.platform):
            action = m.addAction("将链接放回输入框重新识别", lambda: self._recheck_disabled_task(result_ref))
            action.setToolTip("保留原任务，在输入框查看当前识别结果。")
        if web:
            m.addAction("复制链接", lambda: QGuiApplication.clipboard().setText("\n".join(t.spec.url for t in sel)))
        a = m.addAction("复制日志（已脱敏）", lambda: self._copy_log_scrubbed(sel[0]))
        a.setToolTip("复制这个任务的日志：链接参数、登录账号昵称、用户名和下载目录已隐去，可直接发给别人排查")
        if self.library is not None and not is_bt(sel[0]):          # (BT downloads are not in the library)
            m.addAction("📚 在已下载内容中查看该用户", lambda: self._show_user_in_library(sel[0]))
        # a share short link counts by its target when the worker / preview resolved it (a single video offers no
        # 加入订阅; an already subscribed profile says so); an unknown target is resolved on click
        judged = [(t, *self._subscribe_judgement(t)) for t in sel]
        subscribable = [t for t, _link, why in judged if not why]
        if subscribable:
            m.addSeparator()
            already = all(self._subscribed(link) for _t, link, why in judged if not why)
            a = m.addAction("已在订阅中（打开订阅更新）" if already else "🔔 加入订阅",
                            (lambda: self._open_subscriptions()) if already
                            else (lambda: self._subscribe_tasks(subscribable)))
            a.setToolTip("订阅后可以在工具栏「订阅更新」里一键补齐这些主页的新作品")
        m.addSeparator()
        n = len(sel)

        def count(k: int, what: str) -> str:
            """「（2 个排队中）」when the entry applies to only part of a mixed selection."""
            return f"（{k} 个{what}）" if 0 < k < n else ""

        # single-task 暂停 / 继续 (multi-select aware: each entry acts on the tasks it applies to; the texts say
        # how many that is, so nothing is skipped silently)
        k = sum(t.active for t in sel)
        if k:
            a = m.addAction(f"⏸ 暂停{count(k, '可暂停')}\t{KEY_PAUSE}", lambda: self._pause_tasks(sel))
            # (v0.14 review ux_docs-6: a torrent keeps its resume point in .incomplete, no .part)
            a.setToolTip(f"暂停所选任务：下载中的任务停止但保留续传点{'' if bt else '（.part）'}，排队中的任务不再开始")
        k = sum(t.status == PAUSED for t in sel)
        if k:
            a = m.addAction(f"▶ 继续{count(k, '已暂停')}\t{KEY_PAUSE}", lambda: self._resume_tasks(sel))
            a.setToolTip("继续所选的已暂停任务（重新排队，从续传点接着下）")
        k = sum(t.status == QUEUED for t in sel)
        if k:
            a = m.addAction(f"置顶{count(k, '排队中')}\t{KEY_FRONT}", lambda: self._move_front(sel))
            a.setToolTip("所选排队中的任务下一个开始")
            a = m.addAction(f"移到队尾{count(k, '排队中')}\t{KEY_BACK}", lambda: self._move_back(sel))
            a.setToolTip("所选排队中的任务排到最后")
        if any(t.status == QUEUED and t.local_wait == "disk" for t in sel):
            waiting = sum(1 for t in list(self.sched.tasks.values()) if t.status == QUEUED and t.local_wait == "disk")
            a = m.addAction(ACTION_GO_ON_TASK.format(n=waiting), self._local_go_on)   # (also once its notice is gone)
            a.setToolTip(GO_ON_TASK_TIP)
        k = sum(t.status in RETRYABLE for t in sel)
        a = m.addAction(f"重试{count(k, '可重试')}", lambda: self._retry_tasks(sel))
        a.setEnabled(k > 0)                                   # a no-op on 排队中 / 下载中 tasks: say so
        a.setToolTip("重新排队所选的失败 / 需要登录 / 需要验证 / 已取消 / 已暂停 / 已完成任务")
        m.addAction("取消", lambda: self._cancel_tasks(sel))
        a = m.addAction(f"{REMOVE_TEXT}\t{KEY_REMOVE}", lambda: self._delete_tasks(sel))
        a.setToolTip("从列表移除所选任务，已下载的文件保留；移除的任务写进归档，10 秒内可以撤销")
        m.addSeparator()
        p0 = sel[0].spec.platform
        label0 = label_platform(p0)
        m.addAction(f"暂停本平台（{label0}）", lambda: self._pause_platform(p0)).setToolTip(PAUSE_PLATFORM_TIP)
        m.addAction(f"继续本平台（{label0}）", lambda: self._resume_platform(p0)).setToolTip(RESUME_PLATFORM_TIP)
        # v0.11: also tasks that finished DONE after their login stopped working half-way (login_problem)
        held = self.sched.held_platforms()
        verify_p = next((t.spec.platform for t in sel if t.spec.platform in LOGIN_PLATFORMS
                         and (t.login_problem == NEED_VERIFY or t.spec.platform in held)), "")
        if verify_p:
            m.addSeparator()
            a = m.addAction(f"处理验证（{PLATFORM_LABELS[Platform(verify_p)]}）",
                            lambda: self._handle_verify(verify_p, sel))
            a.setToolTip("在登录窗口里打开这个任务的链接，完成滑块 / 验证码后，暂停的带登录任务自动继续")
        # the status, or DONE with a half-way one (v0.14: never a platform without a login - YouTube, BT); v0.16: not
        # when the first entries already offer 「登录 X 并重试」 for that platform (the same action, listed once)
        login = [t for t in sel if t.login_problem in LOGIN_STATUSES and t.spec.platform in LOGIN_PLATFORMS]
        offered = {a.text() for a in top}
        if login and ACTION_LOGIN_RETRY.format(label=PF.label(login[0].spec.platform)) not in offered:
            if not verify_p:
                m.addSeparator()
            p = login[0].spec.platform
            m.addAction(f"登录 {PLATFORM_LABELS[Platform(p)]} 后重试", lambda: self._login_and_retry(p, sel))
        m.setToolTipsVisible(True)            # QMenu hides action tooltips by default: the explanations above
        m.exec(global_pos if global_pos is not None else self.table.viewport().mapToGlobal(pos))
        m.deleteLater()                       # a parented QMenu would otherwise live until the window closes

    def _recheck_disabled_task(self, owner):
        show_workspace = getattr(self, "set_workspace", None)
        if callable(show_workspace):
            show_workspace("capture")
        with self.sched._lock:
            state = self.sched.tasks.get(owner.task_id)
            current = (state is not None and owner.matches(state)
                       and PF.disabled_platform_label(state.spec.platform))
        if not current:
            self.notify("原任务已变化，请重新选择。", timeout_ms=5000)
            return
        from ..core.router import extract_link_occurrences

        if extract_link_occurrences(owner.url) != [owner.url]:
            self.notify("原任务没有单个可识别的链接，请检查后自行粘贴。", timeout_ms=5000)
            return
        added = self._place_at_end(owner.url, builtin_only=False)
        target = getattr(getattr(self, "_v3_capture", None), "edit", None) if getattr(self, "_v3_enabled", False) else None
        (target or self.input).setFocus()
        self.notify("已放回输入框，请查看识别结果。" if added else "链接已在输入框中，请查看识别结果。",
                    timeout_ms=5000)

    def _copy_magnets(self, sel: list[TaskState]) -> str:
        """Copy recorded legacy links without reading torrent or resume data."""
        links = [t.spec.url for t in sel if is_bt(t)]
        text = "\n".join(links)
        QGuiApplication.clipboard().setText(text)
        self.notify(f"已复制 {len(links)} 个磁力链接", timeout_ms=4000)
        return text

    def _retry_tasks(self, sel: list[TaskState]) -> int:
        n = 0
        for t in sel:
            if not is_bt(t) and t.status in RETRYABLE:
                self._refresh_spec(t.spec)          # cookies, out_dir and proxy as configured *now*
                self.sched.retry(t.id)
                n += 1
        return n

    def _cancel_tasks(self, sel: list[TaskState]) -> int:
        """取消 of the selected tasks.  A task cancelled while still queued never ran, so the scheduler leaves
        ``ended`` at 0 and the age rule of the archive would never see it: stamp it here."""
        n = 0
        for t in sel:
            if is_bt(t) or not t.unfinished:
                continue
            self.sched.cancel(t.id)
            if t.status == CANCELED and not t.ended:
                t.ended = time.time()
            n += 1
        return n

    # ------------------------------------------------------------ table shortcuts (Space / Delete / Ctrl+Up / Ctrl+Down)
    def _toggle_pause_selected(self) -> None:
        """Space: 暂停 the selected active tasks, or 继续 them when the selection is paused only."""
        sel = [t for t in self._selected() if not is_bt(t)]
        if any(t.active for t in sel):
            self._pause_tasks(sel)
        elif any(t.status == PAUSED for t in sel):
            self._resume_tasks(sel)

    def _remove_selected(self) -> None:
        """Delete (Ctrl+A, Delete): 从列表移除 the selected tasks - asked first when it stops, unloads or takes many."""
        sel = self._selected()
        if sel:
            self._delete_tasks(sel)

    # ------------------------------------------------------------ v0.16 从列表移除: a question, the archive, 撤销
    def _confirm(self, title: str, text: str, ok_text: str, danger: bool = False) -> bool:
        """A yes / no question whose default is 「取消」 (guards.confirm; tests replace this method)."""
        return guards.confirm(self, title, text, ok_text=ok_text, danger=danger)

    def _choose(self, title: str, text: str, buttons: list[tuple[str, str]], default: str) -> str:
        """A question with several answers ``[(key, label)]`` and 「取消」 (Esc); the key clicked, '' for 取消.  (Tests
        replace this method.)"""
        box = QMessageBox(self)
        box.setWindowTitle(title)
        box.setText(text)
        box.setIcon(QMessageBox.Question)
        made = {}
        for key, label in buttons:
            made[key] = box.addButton(label, QMessageBox.AcceptRole)
        cancel = box.addButton(guards.CANCEL_TEXT, QMessageBox.RejectRole)
        box.setDefaultButton(made.get(default, cancel))
        box.setEscapeButton(cancel)
        try:
            box.exec()
            clicked = box.clickedButton()
            return next((k for k, b in made.items() if b is clicked), "")
        finally:
            box.deleteLater()

    def _delete_tasks(self, sel: list[TaskState], ask: bool = True) -> int:
        """从列表移除 (Delete / the context menu): the files stay.  Asked first (默认「取消」) when a task is unfinished
        (downloading, queued or paused), a row belongs to the bulk queue, or more than DELETE_ASK_ROWS rows go.  The
        removed tasks go to the archive and come back with 「撤销」 within UNDO_MS - those that were not downloading,
        in their queue order; a downloading one is stopped for good.  Bulk rows go back to the bulk queue
        (``_bulk_release``), never to the archive.  Returns how many rows left the list."""
        sel = [t for t in sel if t.id in self.sched.tasks and not is_bt(t)]
        if not sel:
            return 0
        bulk = {t.id for t in sel if self._bulk_owns(t.id)}
        mine = [t for t in sel if t.id not in bulk]
        running = [t for t in mine if t.status == RUNNING]
        queued = [t for t in mine if t.status == QUEUED]
        paused = [t for t in mine if t.status == PAUSED]
        if ask and (running or queued or paused or bulk or len(sel) > DELETE_ASK_ROWS):
            lines = [DELETE_ASK.format(n=len(sel))]
            if running:
                lines.append(DELETE_RUNNING.format(k=len(running)))
            if queued:
                lines.append(DELETE_QUEUED.format(k=len(queued)))
            if paused:
                lines.append(DELETE_PAUSED.format(k=len(paused)))
            if bulk:
                lines.append(DELETE_BULK.format(k=len(bulk)))
            lines.append("")
            lines.append(DELETE_UNDO_NOTE)
            if not self._confirm(DELETE_TITLE, "\n".join(lines), DELETE_OK.format(n=len(sel)), danger=bool(running)):
                return 0
        self._commit_delete()                      # (an earlier removal cannot be undone any more)
        # (rows of an earlier removal whose archive write failed stay kept with this one: never overwritten)
        left, self._archive_left = list(getattr(self, "_archive_left", None) or ()), []
        keep = ("_sub_skip", "_sub_done", "_auto_ids")
        snaps = []
        for t in mine:
            if t.status == RUNNING:
                continue
            marks = {name: t.id in getattr(self, name, ()) for name in keep}
            marks["_new_src_of"] = self._new_src_of.get(t.id)
            snaps.append((t.to_dict(), marks))
        archive = left
        for t in mine:
            d = t.to_dict()
            if d.get("status") in (QUEUED, RUNNING, PAUSED):
                d.update(status=CANCELED, message="已从列表移除", ended=time.time())
            archive.append(d)
        order = [st.id for st in self.model.rows]
        if bulk:
            self._bulk_release(bulk)
        self._forget({t.id for t in mine})
        self._tasks_dirty = True
        self._undo_seq = getattr(self, "_undo_seq", 0) + 1
        token = self._undo_seq
        self._pending_delete = {"token": token, "snaps": snaps, "archive": archive, "order": order}
        self._keep_removed(archive)
        QTimer.singleShot(UNDO_MS, self, lambda tok=token: self._commit_delete(tok))
        text = (DELETED.format(n=len(sel)) + (DELETED_BULK.format(k=len(bulk)) if bulk else "")
                + (DELETED_RUNNING.format(k=len(running)) if running else ""))
        acts = [(UNDO_TEXT, lambda tok=token: self._undo_delete(tok))] if snaps else None
        self.notify(text, timeout_ms=UNDO_MS, actions=acts, key="delete-undo")
        self._update_status()
        return len(sel)

    def _commit_delete(self, token: int | None = None) -> int:
        """The undo window of a removal ended (or a new removal / the exit came): its tasks go to the archive.
        Returns how many archive lines were written."""
        pend = getattr(self, "_pending_delete", None)
        if not pend or (token is not None and pend.get("token") != token):
            return 0
        self._pending_delete = None
        rows = pend.get("archive") or []
        n = append_archive(rows)
        if n == len(rows):
            self._keep_removed([])              # (a failed write keeps them there: the next start tries again)
        else:
            self._archive_left = list(rows)     # (and the next removal keeps them with its own)
        return n

    @staticmethod
    def _keep_removed(records: list) -> None:
        """The archive lines of the removal that can still be undone go to REMOVED_FILE (none: the file goes)."""
        f = tasks_file().with_name(REMOVED_FILE)
        try:
            if records:
                atomic_write_text(f, json.dumps(list(records), ensure_ascii=False))
            else:
                f.unlink(missing_ok=True)
        except Exception:  # noqa: BLE001 - never let bookkeeping break the UI
            pass

    def _recover_removed(self) -> int:
        """Start-up, after the task list came back: a removal the last run could still undo when it ended without its
        exit save (a crash, a kill) - its rows go to the archive now, except those the restored list has again.
        Returns how many lines were written."""
        f = tasks_file().with_name(REMOVED_FILE)
        try:
            data = json.loads(f.read_text("utf-8"))
        except (OSError, ValueError):
            data = None
        if data is None:
            return 0
        rows = [d for d in data if isinstance(d, dict) and _snap_id(d) and _snap_id(d) not in self.sched.tasks] \
            if isinstance(data, list) else []
        n = append_archive(rows)
        if n or not rows:
            self._keep_removed([])
        return n

    def _undo_delete(self, token: int) -> int:
        """「撤销」: the removed tasks that were not downloading come back (queue order kept: their FIFO numbers and
        rows; a link queued again meanwhile is left out).  The ones that stay removed - stopped downloads, links
        queued again - still go to the archive.  Returns how many came back."""
        pend = getattr(self, "_pending_delete", None)
        if not pend or pend.get("token") != token:
            self.notify(UNDO_EXPIRED, timeout_ms=5000)
            return 0
        self._pending_delete = None
        back, skipped = 0, 0
        restored: set[str] = set()
        for d, marks in pend.get("snaps") or ():
            try:
                st = TaskState.from_dict(d)
            except Exception:  # noqa: BLE001 - a snapshot of our own: never expected
                skipped += 1
                continue
            if is_bt(st):
                st = readonly_bt_record(st)
            elif st.status in (QUEUED, PAUSED):
                self._refresh_spec(st.spec)         # the download dir / proxy / cookies as set now
            if self.sched.try_restore(st) is None:
                skipped += 1
                continue
            for name, on in marks.items():
                if name == "_new_src_of":
                    if on:
                        self._new_src_of[st.id] = on
                elif on:
                    getattr(self, name).add(st.id)
            self.model.upsert(st)
            restored.add(st.id)
            back += 1
        if back:
            self.model.set_order([i for i in pend.get("order") or () if i in self.model._index])
            self._tasks_dirty = True
            # (tasks.json lists them again before their kept copy goes: a crash right after 撤销 loses none)
            self._save_tasks()
        rest = [d for d in pend.get("archive") or () if _snap_id(d) not in restored]
        if not rest or append_archive(rest) == len(rest):
            self._keep_removed([])              # (the rows back in the list are skipped by the next start anyway)
        else:
            self._archive_left = rest           # (kept: the next removal keeps them with its own)
        self.notices.drop("delete-undo")
        self.notify(UNDONE.format(n=back) + (UNDO_SKIPPED.format(k=skipped) if skipped else ""), timeout_ms=6000)
        self._update_status()
        return back

    def _move_front_selected(self) -> None:
        self._move_front(self._selected())

    def _move_back_selected(self) -> None:
        self._move_back(self._selected())

    def _remove(self, sel):
        ids = {t.id for t in sel if not is_bt(t)}
        bulk = {i for i in ids if self._bulk_owns(i)}
        if bulk:
            self._bulk_release(bulk)            # v0.16: bulk rows go back through the bulk queue (mw_bulk)
        self._forget(ids - bulk)
        self._tasks_dirty = True

    def _forget(self, ids: set[str]) -> None:
        """Drop tasks from the scheduler, the table and every per-task bookkeeping set (no save).  When that takes
        the last pending task of the automatic batch, the batch is announced now (lifecycle-9: the removed task's
        own change never reaches ``_check_auto_batch``)."""
        in_batch = bool(ids & self._auto_batch)
        tracker = getattr(self, "_run_tracker_obj", None)
        if tracker is not None:
            tracker.remember([task for key in ids if (task := self.sched.tasks.get(key)) is not None])
        for i in ids:
            self.sched.remove(i)
        self.model.remove_ids(ids)
        self._sub_skip -= ids
        self._sub_done -= ids
        self._auto_batch -= ids
        self._auto_ids -= ids
        with self._new_works_lock:
            for k in ids:
                self._new_works.pop(k, None)
        for k in ids:
            self._save_sigs.pop(k, None)
            self._login_hinted.discard(k)
            self._new_src_of.pop(k, None)
        if self._log_task_id in ids:
            self._show_log()                  # the pane showed a removed task: follow the selection
        if in_batch:
            self._finish_auto_batch()

    # ------------------------------------------------------------ pause / resume / ordering (per task)
    def _pause_tasks(self, sel: list[TaskState]) -> int:
        n = sum(1 for t in sel if not is_bt(t) and self.sched.pause(t.id))
        if n:
            self.notify(f"已暂停 {n} 个任务（续传点已保留，右键「继续」接着下）", timeout_ms=6000)
        self._update_status()
        return n

    def _resume_tasks(self, sel: list[TaskState]) -> int:
        n = sum(1 for t in sel if not is_bt(t) and self.sched.resume(t.id))
        if n:
            self.notify(f"已继续 {n} 个任务" + ("（队列处于暂停状态，点「继续队列」才会开始）" if self.sched.paused else ""),
                        timeout_ms=6000)
        self._update_status()
        return n

    def _pause_platform(self, platform: str) -> int:
        """暂停本平台 (v0.16: for good - the platform's tasks added later wait too, until 继续本平台)."""
        if not platform or platform == "bt":
            return 0
        # (the bulk rows it stops leave the list and wait in the bulk queue: the notice counts them apart)
        bulk = sum(1 for t in list(self.sched.tasks.values())
                   if t.spec.platform == platform and t.active and self._bulk_owns(t.id))
        n = self.sched.pause_platform(platform)
        label = label_platform(platform)
        k = min(bulk, n)
        if k:
            text = (PLATFORM_PAUSED_BULK if n > k else PLATFORM_PAUSED_ONLY_BULK).format(label=label, n=n - k, k=k)
        else:
            text = (PLATFORM_PAUSED if n else PLATFORM_PAUSED_NONE).format(label=label, n=n)
        self.notify(text, timeout_ms=8000)
        self._update_status()
        return n

    def _resume_platform(self, platform: str) -> int:
        """继续本平台: the platform's pause ends and its paused tasks are queued again."""
        if not platform or platform == "bt":
            return 0
        try:
            was = platform in (self.sched.paused_platforms() or {})
        except Exception:  # noqa: BLE001
            was = False
        n = self.sched.resume_platform(platform)
        label = label_platform(platform)
        text = PLATFORM_RESUMED if n else (PLATFORM_RESUMED_NONE if was else PLATFORM_NOT_PAUSED)
        self.notify(text.format(label=label, n=n), timeout_ms=6000)
        self._update_status()
        return n

    def _reselect(self, ids: list[str]) -> None:
        """Select the rows of ``ids`` again after the model was re-arranged (置顶 / 移到队尾 reset it)."""
        sm = self.table.selectionModel()
        sm.clearSelection()
        first = None
        for i in ids:
            row = self.model._index.get(i)
            if row is None:
                continue
            idx = self.proxy.mapFromSource(self.model.index(row, 0))
            if idx.isValid():
                sm.select(idx, QItemSelectionModel.Select | QItemSelectionModel.Rows)
                first = idx if first is None else first
        if first is not None:
            # keyboard focus follows the moved rows (a reset used to leave currentIndex at -1)
            sm.setCurrentIndex(first, QItemSelectionModel.NoUpdate)

    def _move_front(self, sel: list[TaskState]) -> list[str]:
        ids = [t.id for t in sel if not is_bt(t)]
        if not ids:
            return []
        moved = self.sched.move_to_front(ids)
        if moved:
            self.model.set_order(self.sched.order)
            self._reselect(moved)
            self._tasks_dirty = True
        return moved

    def _move_back(self, sel: list[TaskState]) -> list[str]:
        ids = [t.id for t in sel if not is_bt(t)]
        if not ids:
            return []
        moved = self.sched.move_to_back(ids)
        if moved:
            self.model.set_order(self.sched.order)
            self._reselect(moved)
            self._tasks_dirty = True
        return moved

    def _select_all(self) -> None:
        show_workspace = getattr(self, "set_workspace", None)
        if callable(show_workspace):
            show_workspace("downloads")
        v3_table = getattr(getattr(self, "_v3_downloads", None), "table", None) if getattr(self, "_v3_enabled", False) else None
        if v3_table is not None:
            v3_table.setFocus()
            v3_table.selectAll()
            return
        self.table.setFocus()
        self.table.selectAll()

    # ------------------------------------------------------------ archive (tasks_archive.jsonl)
    def _archive_limits(self) -> tuple[int, int]:
        """(days, keep) from Settings with defaults; 0 disables the respective rule."""
        def num(name: str, default: int) -> int:
            try:
                return max(0, int(getattr(self.s, name, default) or 0))
            except (TypeError, ValueError):
                return 0
        return num("archive_days", ARCHIVE_DAYS_DEFAULT), num("archive_keep", ARCHIVE_KEEP_DEFAULT)

    def _archive_split(self, snap: list[dict], now: float | None = None) -> tuple[list[dict], list[dict]]:
        """Partition a scheduler snapshot into (keep in tasks.json, move to the archive) with the current
        Settings limits; see :func:`task_archive.archive_split`."""
        days, keep_n = self._archive_limits()
        return archive_split(snap, days, keep_n, now, protect=self._archive_protected())

    def _archive_protected(self) -> set[str]:
        """Settled tasks the count limit must not archive yet (lifecycle-3): the automatic batch still running (its
        notice counts them) and the 需要登录 / 需要验证 tasks of a platform held for a verification (the way to
        「处理验证」)."""
        ids = set(self._auto_batch)
        try:
            held = set(self.sched.held_platforms())
        except Exception:  # noqa: BLE001 - a broken guard file holds nothing
            held = set()
        if held:
            ids |= {t.id for t in list(self.sched.tasks.values())
                    if t.spec.platform in held and t.login_problem in LOGIN_STATUSES}
        return ids

    def _open_archive(self) -> "ArchiveDialog":
        dlg = getattr(self, "_archive_dlg", None)
        if dlg is None:
            dlg = ArchiveDialog(self)
            dlg.finished.connect(self._archive_closed)
            self._archive_dlg = dlg
        else:
            dlg.refresh()
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()
        return dlg

    def _archive_closed(self, *_):
        dlg = getattr(self, "_archive_dlg", None)
        if dlg is not None:
            dlg.deleteLater()
            self._archive_dlg = None

    def _login_and_retry(self, platform, sel):
        if platform not in LOGIN_PLATFORMS:             # (v0.14: no login window exists for YouTube / BT)
            return
        dlg = LoginBrowser(platform, self, self.s)
        ok = dlg.exec()
        dlg.deleteLater()
        if ok:
            self.sched.release_verify(platform)         # a fresh login also ends a 「需要人工验证」 hold
            if platform in LOGIN_PLATFORMS:             # ... and its persistent notice with the 「处理验证」 button
                self._drop_verify_notice(platform)
            for t in sel:
                if t.spec.platform == platform:
                    self._refresh_spec(t.spec)          # new cookies + current out_dir / proxy
                    self.sched.retry(t.id)
            self._refresh_queued_specs()                # ... and the waiting tasks take the new login too

    def _handle_verify(self, platform: str, sel: list[TaskState]) -> int:
        """「处理验证」: the failed link in the platform's login window (verify mode); once the user solved the
        verification there, lift the hold and retry the platform's tasks that stopped for it.  Returns how many
        tasks were retried (-1: the window was closed without finishing; 0 for a platform without a login)."""
        if platform not in LOGIN_PLATFORMS:
            return 0
        label = label_platform(platform)
        mine = [t for t in sel if t.spec.platform == platform]
        hold = self.sched.held_platforms().get(platform) or {}
        url = next((t.spec.url for t in mine if t.login_problem == NEED_VERIFY), "") or hold.get("url") or (
            mine[0].spec.url if mine else "")
        if webengine_available():
            dlg = LoginBrowser(platform, self, self.s, url=url or None, verify=True)
            ok = dlg.exec()
            dlg.deleteLater()
        else:
            ok = QMessageBox.question(
                self, "处理验证",
                f"精简版没有内置浏览器，无法在程序里处理验证。\n请在电脑浏览器里用同一个账号打开下面的链接完成验证，"
                f"再重新导出 cookies.txt：\n{url}\n\n完成后点「是」继续 {label} 的任务。") == QMessageBox.Yes
        if not ok:
            return -1
        self.sched.release_verify(platform)
        self._drop_verify_notice(platform)
        n = 0
        for t in list(self.sched.tasks.values()):
            if t.spec.platform != platform or t.status in (RUNNING, QUEUED):
                continue
            if t.status == NEED_VERIFY or (t in mine and t.login_problem):
                self._refresh_spec(t.spec)              # the cookies the window just exported
                self.sched.retry(t.id)
                n += 1
        self._refresh_queued_specs()                    # (the waiting ones take them too)
        self.notify(f"{label} 的验证已处理，继续下载（重试 {n} 个任务）", timeout_ms=6000)
        self._update_status()
        return n

    def _verify_from_notice(self, platform: str) -> int:
        """「处理验证」 of the scheduler's 「需要人工验证」 notice / balloon (v0.11): bring the window up, select the
        platform's tasks that stopped for the verification and run :meth:`_handle_verify` for them.  Returns its
        result; 0 when the hold is gone and no task waits for a verification any more."""
        # from the notice bar the window is up already (showNormal() would un-maximize it)
        if not self.isVisible() or self.isMinimized():
            self._show_from_tray()
        mine = [t for t in self.sched.tasks.values()
                if t.spec.platform == platform and t.login_problem == NEED_VERIFY]
        self._reselect([t.id for t in mine])
        if not mine and platform not in self.sched.held_platforms():
            label = label_platform(platform)
            self._drop_verify_notice(platform)
            self.notify(f"{label} 的验证已经处理过了", timeout_ms=6000)
            return 0
        return self._handle_verify(platform, mine)

    def _drop_verify_notice(self, platform: str) -> None:
        """The verification of ``platform`` is handled: its 「需要人工验证」 notice is persistent (and offers
        「处理验证」), so it would come back after the next short notice, or once an important notice on top of it is
        over - it ends by its key ``verify:<platform>`` (``_on_sched_notice``), shown, covered or waiting underneath
        (final review scheduler-1: it used to be dropped only when it was the sticky one, and ✕ now keeps a covered
        important one)."""
        if self.notices.drop(f"verify:{platform}"):
            return
        label = label_platform(platform)
        if self.notices.sticky.startswith(f"{VERIFY_NOTICE_TITLE}：{label} "):
            self.notices.clear()                        # (a hold notice without a key: its platform was not known)

    def _drop_released_verify_notices(self) -> None:
        """登录管理 / Cookie 状态 may have lifted a hold (a fresh login, 退出登录: ``login_guard.release``): the
        「需要人工验证」 notice of every platform no longer held goes as well."""
        try:
            held = set(self.sched.held_platforms())
        except Exception:  # noqa: BLE001 - a broken guard file: leave the notices alone
            return
        for p in LOGIN_PLATFORMS:
            if p not in held:
                self.notices.drop(f"verify:{p}")

    def _copy_log_scrubbed(self, st: TaskState | None) -> str:
        """「复制日志（已脱敏）」: the task log through the diagnostics redaction, onto the clipboard."""
        if st is None:
            return ""
        from ..core.diagnostics import scrub_text

        text = scrub_text(task_log_text(st))
        QGuiApplication.clipboard().setText(text)
        self.notify("已复制脱敏后的任务日志（链接参数、登录账号昵称、用户名、下载目录已隐去）", timeout_ms=5000)
        return text

    def _open_task_folder(self, st: TaskState | None):
        if st is not None and is_bt(st):          # v0.14: the torrent's folder, else the root it is pinned to
            self._open_folder(st.folder if st.folder and os.path.isdir(st.folder) else self._bt_root_of(st))
            return
        folder = (st.folder if st and st.folder else None) or os.path.join(self.s.out_dir, st.spec.platform if st else "")
        if not os.path.isdir(folder):
            folder = self.s.out_dir
        self._open_folder(folder)

    # ------------------------------------------------------------ v0.14 删除任务和已下载的数据（移到回收站）
    def _bt_data_paths(self, st: TaskState) -> list[str]:
        """Legacy BT data is outside the current application cleanup flow."""
        return []

    def _remove_with_data(self, sel: list[TaskState]) -> bool:
        """BT records are read-only; do not inspect or remove their data."""
        return False

    def _trash_after_stop(self, states: list[TaskState], deadline: float) -> None:
        """The removed BT engine never starts a data-removal worker."""
        return None

    def _on_bt_data_trashed(self, n: int, res, err) -> None:
        if err or not isinstance(res, dict):
            self.notify(f"BT 数据没能移到回收站：{err}", level="warn", timeout_ms=0)
            return
        failed = list(res.get("failed") or [])
        self.notify(REMOVE_DATA_DONE.format(n=n, files=len(res.get("trashed") or []))
                    + (REMOVE_DATA_LEFT.format(k=len(failed)) if failed else ""),
                    level="warn" if failed else "info", timeout_ms=0 if failed else 8000)
        self._last_bt_trash = res
        if failed:
            self._show_trash_refused(failed)

    def _show_trash_refused(self, failed: list) -> None:
        """The files the Recycle Bin refused, with 「打开文件夹」 (tests replace it)."""
        from .maintenance_dialog import show_refused

        show_refused(self, failed, self._open_folder)

    def _open_out_dir(self):
        self._open_folder(self.s.out_dir)

    def _open_folder(self, folder: str) -> bool:
        """Open ``folder`` in Explorer, creating it if needed.  A missing drive / share (unplugged disk) must
        not raise out of a slot: show a notice and offer the settings dialog instead."""
        try:
            if not root_available(folder):
                raise FileNotFoundError(folder)
            Path(folder).mkdir(parents=True, exist_ok=True)
        except OSError:
            msg = OUT_DIR_MISSING.format(path=folder)
            self.statusBar().showMessage(msg, 15000)
            if QMessageBox.question(self, "下载目录不存在", msg + "\n现在打开设置修改下载目录？") == QMessageBox.Yes:
                self._open_settings()
            return False
        QDesktopServices.openUrl(QUrl.fromLocalFile(folder))
        return True

    def _toggle_pause(self):
        self._set_paused(not self.sched.paused)

    def _set_paused(self, paused: bool):
        if not paused and getattr(self, "_restore_review_pending", False):
            try:
                self._restore_review_file().unlink(missing_ok=True)
            except OSError:
                self.notify("恢复确认状态无法保存，队列继续暂停；请检查配置文件夹权限后再点「继续队列」。",
                            level="warn", key=RESTORE_BAK_KEY)
                return
            self._restore_review_pending = False
            self._restore_review_durable = False
        self.sched.set_paused(paused)
        if not paused:
            self._bulk_resume_held()            # v0.16: 继续队列 also resumes the held bulk batches (mw_bulk)
            self.notices.drop(RESTORE_BAK_KEY)  # v0.17: the 「已从备份恢复」 notice has served its purpose
        changed = getattr(self, "_queue_pause_changed", None)
        if callable(changed):
            changed()                           # (a cooldown's notice says whether its tasks start by themselves)
        self.pause_act.setText(RESUME_TEXT if paused else PAUSE_TEXT)
        self.pause_act.setIcon(icons.icon("play" if paused else "pause"))
        if not paused and self._restore_hint:
            # the sticky "恢复了 N 个任务，队列已暂停" hint has served its purpose
            if self.statusBar().currentMessage() == self._restore_hint:
                self.statusBar().clearMessage()
            self._restore_hint = ""

    def _retry_failed(self, tasks=None, everything: bool = False) -> int:
        """「重试失败」 / 更多 →「重试全部失败」: every FAILED / NEED_LOGIN / NEED_VERIFY task again (v0.16: of
        ``tasks`` when given - the rows a filter shows, a platform's), with the login as configured now.  v0.13
        regression check: a 抖音 / 小红书 profile task that ran without the login waits instead while the login's
        first-login choice waits (or its subscription is paused for it) - re-queued and paused in one step
        (``Scheduler.retry`` ``hold``): it never starts with the 小号 before the choice.  Returns how many were queued
        again.  v0.17: only those that may work now (``task_display.retry_skip``) unless ``everything`` - the notice
        names the others and offers 「仍然全部重试」."""
        held = []
        n = 0
        self._gate_recover()                        # (a gate the last start recorded is back first; never raises)
        pool = list(self.sched.tasks.values()) if tasks is None else [t for t in tasks if t.id in self.sched.tasks]
        skip = None if everything else self._retry_skip_of()
        later: list[TaskState] = []
        why: dict[str, int] = {}
        login: dict[str, int] = {}
        for t in pool:
            if not is_bt(t) and t.status in (FAILED, NEED_LOGIN, NEED_VERIFY):
                reason = skip(t) if skip is not None else ""
                if reason:
                    later.append(t)
                    if reason == "login":
                        login[t.spec.platform] = login.get(t.spec.platform, 0) + 1
                    else:
                        why[reason] = why.get(reason, 0) + 1
                    continue
                note = self._gate_retry_note(t)     # (before the refresh gives it the login)
                self._refresh_spec(t.spec)          # cookies, out_dir and proxy as configured *now*
                self.sched.retry(t.id, hold=note or "")
                n += 1
                if note:
                    held.append(t)
        text = self._gate_retry_held(held) if held else ""
        if later:
            self._retry_scope_notice(n, later, why, login, text)
        elif text:
            self.notify("重试失败：" + text, level="warn", timeout_ms=8000)
        return n

    def _retry_skip_of(self):
        """v0.17: ``task -> reason`` of 「重试失败」 (task_display.retry_skip with each platform's login, hold and
        cooldown as they are now)."""
        try:
            holds = set(self.sched.held_platforms())
        except Exception:  # noqa: BLE001 - a broken guard file: as if held
            holds = set(LOGIN_PLATFORMS)
        cooling = {p for p, (b, _u) in self._platform_states(fresh=True).items() if b == "cooldown"}
        # platform_states displays one dominant state: paused/held can hide an active cooldown.
        export = getattr(self.sched, "export_waits", None)
        if callable(export):
            cooling.update(export().get("cooldown_until", {}))
        logged: dict[str, bool] = {}

        def skip(t) -> str:
            p = t.spec.platform
            if p not in logged:
                try:
                    logged[p] = bool(self._login_in_use(p))
                except Exception:  # noqa: BLE001
                    logged[p] = False
            return TD.retry_skip(t, logged[p], held=p in holds, cooling=p in cooling)
        return skip

    def _retry_scope_notice(self, n: int, later: list, why: dict, login: dict, gate: str = "") -> None:
        """「已重新排队 12 个；跳过 3 个（私密 2 · 已删除 1）、1 个需要登录（右键「登录 Instagram 并重试」）」 with
        「仍然全部重试」 for the ones left."""
        parts = []
        k = sum(why.values())
        if k:
            order = [r for r in TD.RETRY_SKIP_LABELS if why.get(r)]
            named = " · ".join(f"{TD.RETRY_SKIP_LABELS[r]} {why[r]}" for r in order)
            parts.append(RETRY_SKIPPED.format(k=k, why=named))
        for p in (PF.ordered(set(login)) or sorted(login)):
            parts.append(RETRY_LOGIN.format(k=login[p], label=label_platform(p)))
        head = RETRY_SCOPED.format(n=n) if n else RETRY_SCOPED_NONE
        text = head + "；" + "、".join(parts) + (f"；{gate}" if gate else "")
        ids = [t.id for t in later]

        def all_of_them() -> None:
            self._retry_failed([t for t in (self.sched.tasks.get(i) for i in ids) if t is not None], everything=True)
            self.notices.drop(RETRY_SCOPE_KEY)
        self.notify(text, timeout_ms=RETRY_SCOPE_MS, key=RETRY_SCOPE_KEY, counted=False,
                    actions=[(ACTION_RETRY_ALL, all_of_them)])

    def _retry_failed_scoped(self) -> int:
        """The toolbar's 重试失败: the failed rows the table shows (every failed task without a filter); with none it
        says so."""
        pool = self._visible_tasks() if self.proxy.active else None
        rows = list(self.sched.tasks.values()) if pool is None else pool
        if not any(t.status in RETRY_STATUSES for t in rows):
            self.notify(RETRY_NONE, timeout_ms=4000)
            return 0
        return self._retry_failed(pool)

    def _fill_retry_menu(self) -> None:
        """「重试失败 ▾」: 重试失败 (scoped) / 补齐不完整（N） / 重试全部失败."""
        m = self.retry_menu
        m.clear()
        m.addAction(self.retry_act.text(), self._retry_failed_scoped).setToolTip(
            "重新排队看得见的失败 / 需要登录 / 需要验证的任务" if self.proxy.active else "重新排队所有失败的任务")
        inc = [t for t in self._incomplete_tasks() if not is_bt(t)]
        a = m.addAction(COMPLETE_TEXT.format(n=len(inc)), self._complete_incomplete)
        a.setEnabled(bool(inc))
        a.setToolTip(COMPLETE_TIP)
        m.addSeparator()
        m.addAction("重试全部失败", self._retry_failed).setToolTip("重新排队所有失败的任务（不管筛选）")

    def _incomplete_tasks(self) -> list[TaskState]:
        """The 不完整 tasks (DONE, the listing cut short) the 补齐 entry would queue again: those the table shows."""
        pool = self._visible_tasks() if self.proxy.active else list(self.sched.tasks.values())
        return [t for t in pool if not is_bt(t) and TD.display_status(t) == TD.INCOMPLETE and not self._bulk_owns(t.id)]

    def _complete_incomplete(self) -> int:
        """补齐不完整 (by hand only): after a question naming how many and how they run, every incomplete task is queued
        again for one full scan (v0.17: ``Scheduler.retry(full_scan=True)`` - no early stop at files on disk, those
        files are skipped, not downloaded again; the task's 「只补新内容」 is left as it was, a complete run makes it
        incremental again).  Instagram's limit and pacing space them out.  Returns how many were queued."""
        inc = self._incomplete_tasks()
        if not inc:
            self.notify(COMPLETE_NONE, timeout_ms=5000)
            return 0
        ig = sum(t.spec.platform == Platform.INSTAGRAM.value for t in inc)
        limit = int((getattr(self.s, "limits", None) or {}).get(Platform.INSTAGRAM.value, 1) or 1)
        try:
            mode = str(self.s.ig_pacing_config().get("mode") or "")
        except Exception:  # noqa: BLE001 - a question text never fails
            mode = ""
        pace = COMPLETE_PACE.format(k=ig, limit=COMPLETE_PACE_ONE if limit <= 1 else
                                    COMPLETE_PACE_MANY.format(limit=limit),
                                    rest=COMPLETE_PACE_REST.get(mode, "")) if ig else ""
        if not self._confirm(COMPLETE_TITLE, COMPLETE_ASK.format(n=len(inc), pace=pace),
                             COMPLETE_OK.format(n=len(inc))):
            return 0
        n = 0
        held = []
        self._gate_recover()                        # (as 重试失败: a gate the last start recorded is back first)
        for t in inc:
            note = self._gate_retry_note(t)         # (before the refresh gives it the login)
            self._refresh_spec(t.spec)
            # v0.17: one full scan (the cut-off part lies behind files already saved); 「只补新内容」 stays as it was
            self.sched.retry(t.id, hold=note or "", full_scan=True)   # (the 小号 waits for the first-login choice)
            n += 1
            if note:
                held.append(t)
        self._tasks_dirty = True
        text = self._gate_retry_held(held) if held else ""
        self.notify(COMPLETED.format(n=n) + (f"；{text}" if text else ""), level="warn" if text else "info",
                    timeout_ms=8000)
        self._update_status()
        return n

    def _clear_finished(self, tasks=None, ask: bool = True) -> int:
        """清除已完成: DONE + CANCELED rows leave the list (into the archive; their log files stay); v0.16: of ``tasks``
        when given.  Rows that need a look (不完整 / 部分失败 / 需要登录) are asked about first and kept by default;
        bulk rows go back to the bulk queue, never into the archive."""
        pool = list(self.sched.tasks.values()) if tasks is None else [t for t in tasks if t.id in self.sched.tasks]
        done = [t for t in pool if not is_bt(t) and t.status in (DONE, CANCELED)]
        if not done:
            return 0
        attention = [t for t in done if TD.needs_action(t)]
        kept = 0
        if attention and ask:
            rest = len(done) - len(attention)
            buttons = ([("keep", CLEAR_KEEP.format(n=rest))] if rest else []) + [("all", CLEAR_ALL.format(n=len(done)))]
            choice = self._choose(CLEAR_TITLE, CLEAR_ASK.format(n=len(done), k=len(attention)), buttons,
                                  default="keep" if rest else "")
            if not choice:
                return 0
            if choice == "keep":
                done = [t for t in done if not TD.needs_action(t)]
                kept = len(attention)
        if not done:
            return 0
        bulk = {t.id for t in done if self._bulk_owns(t.id)}
        records = [t.to_dict() for t in done if t.id not in bulk]
        if records and append_archive(records) != len(records):
            self.notify("归档写入失败，已保留完成任务；请检查磁盘空间或归档文件权限后重试。", timeout_ms=8000)
            return 0
        self._remove(done)
        self.notify(CLEARED.format(n=len(done)) + (CLEARED_KEPT.format(k=kept) if kept else ""), timeout_ms=6000)
        return len(done)

    def _clear_finished_scoped(self) -> int:
        """The toolbar's 清除完成: the finished rows the table shows (all of them without a filter); with none it says
        so."""
        pool = self._visible_tasks() if self.proxy.active else None
        rows = list(self.sched.tasks.values()) if pool is None else pool
        if not any(t.status in (DONE, CANCELED) for t in rows):
            self.notify(CLEAR_NONE, timeout_ms=4000)
            return 0
        return self._clear_finished(pool)

    def _facets_refresh(self) -> None:
        """v0.16: recount the 状态 / 平台 filter chips and their badges - the main window calls this hook when a
        platform was paused / resumed or a cooldown / rest began, and once after start-up.  The platforms' states are
        read afresh, so the badges and the queued rows' wait texts change at once."""
        if getattr(self, "status_facets", None) is None:
            return
        self._refresh_waits(self._platform_states(fresh=True))
        self._recount_chips()

    def _recount_chips(self) -> None:
        """The chips' counts and badges (rows came and went, a status changed, a refresh): the status chips count
        within the chosen platforms and the platform chips within the chosen status."""
        sf = getattr(self, "status_facets", None)
        if sf is None:
            return
        t = getattr(self, "_facet_timer", None)
        if t is not None:
            t.stop()
        states = self._platform_states()
        site_states = self._site_states()
        items = list(self.model.facet_counts.items())         # ((platform, status keys), rows)
        psel = self.platform_facets.selection()
        sts_sel = self.proxy.statuses

        def hit(keys, statuses) -> bool:
            return any(k in statuses for k in keys if k)

        in_p = [(k, n) for (p, k), n in items if not psel or p in psel]
        facets = [Facet(key, label, sum(n for k, n in in_p if hit(k, sts)), role=STATUS_ROLES.get(key), tooltip=tip)
                  for key, label, sts, tip in STATUS_FACETS]
        extra = next((k for k in sf.selection() if k.startswith("combo:")), "")
        if extra:
            i = int(extra[6:]) if extra[6:].isdigit() else -1
            if 0 <= i < len(STATUS_FILTERS) and STATUS_FILTERS[i][1] is not None:
                label, sts = STATUS_FILTERS[i]
                facets.append(Facet(extra, label, sum(n for k, n in in_p if hit(k, sts))))
        sf.set_facets(facets, total=sum(n for _k, n in in_p))
        present = {p for (p, _k), _n in items}
        plats = []
        total = 0
        for p in (PF.ordered(present | set(psel)) or sorted(present | set(psel))):
            mine = [(k, n) for (q, k), n in items if q == p]
            n = sum(c for k, c in mine if sts_sel is None or hit(k, sts_sel))
            total += n
            login_n = sum(c for k, c in mine if k[1] in (NEED_LOGIN, NEED_VERIFY))
            badge, tip = self._platform_badge(p, states, login_n)
            tip = CHIP_TIP.format(label=label_platform(p), n=n) + (f"\n{tip}" if tip else "")
            if p == "sites":
                counts = self.model.site_domain_counts
                tip += "\n" + "\n".join(f"{domain} · {number:,} 个任务" for domain, number in sorted(counts.items()))
                cooling = [domain for domain, state in site_states.items() if state.get("state") == "cooldown"]
                if cooling:
                    if states.get(p, ("", None))[0] != "paused":
                        badge = cooling[0] + " 冷却" if len(cooling) == 1 else f"{len(cooling)} 个网站冷却"
                    tip += "\n" + "\n".join(domain + " 冷却至 " + TD.clock_text(site_states[domain]["until"])
                                            for domain in cooling if site_states[domain].get("until"))
            plats.append(Facet(p, label_platform(p), n, platform=p, badge=badge, tooltip=tip))
        self.platform_facets.set_facets(plats, total=total)
        self._update_scope_labels()

    def _update_status(self):
        self._refresh_queue_controls()
        ts = list(self.sched.tasks.values())
        downloadable = [t for t in ts if not is_bt(t)]
        run = sum(t.status == RUNNING for t in downloadable)
        q = sum(t.status == QUEUED for t in downloadable)
        pz = sum(t.status == PAUSED for t in downloadable)
        ok = sum(t.ok for t in ts)
        need, verify = need_counts(ts)              # v0.11: half-way login problems of finished tasks count too
        speed = self.sched.total_speed()
        rates = f"{fmt_bytes(speed)}/s" if speed > 0 else ""
        # v0.16: what the bulk queue holds besides (mw_bulk; all zero without bulk batches)
        bulk = self._bulk_summary()
        # left: compact, never grows ("运行 1 · 排队 3 · 2.4MB/s")
        brief = (f"运行 {run} · 排队 {q}" + (f"（批量另有 {bulk.pending:,}）" if bulk.pending else "")
                 + (f" · {rates}" if rates else ""))
        # right: current states, elided to the space left (full text in the tooltip)
        states = []
        if self.sched.paused:
            states.append("队列已暂停")
        if bulk.paused_batches or bulk.held:
            states.append(f"批量已暂停 · 剩 {bulk.pending:,} 条")
        if need:
            states.append(f"{need} 个任务需要登录（右键任务可登录后重试）")
        if verify:
            states.append(f"{verify} 个任务需要验证（右键任务「处理验证」）")
        gate = self.sched.gate_text()          # closed download window / platform cooldowns
        if gate:
            states.append(gate)
        auto = self._auto_run_text()
        if auto:
            states.append(auto)
        budget_getter = getattr(self.sched, "budget_state", None)
        budget = budget_text(budget_getter() if callable(budget_getter) else None)
        show_budget = callable(budget_getter) and budget.summary != "全局媒体上限：不限"
        if self.s.speed_limit_kb:
            label = "单任务限速" if show_budget else "限速"
            states.append(f"{label} {int(self.s.speed_limit_kb)} KB/s")
        if show_budget:
            states.append(budget.summary)
        detail = [f"运行中 {run}", f"排队 {q}", f"已下载文件 {ok}",
                  f"并发上限 {self.s.max_tasks}"]
        if pz:
            detail.insert(2, f"已暂停 {pz}")
        if rates:
            detail.append(rates)
        self.status_text = " · ".join(detail + states) + ("\n" + budget.detail if show_budget else "")
        self.status_label.setText(brief)
        self.status_label.setToolTip(self.status_text)
        # v0.17 (gui/status_strip.py): why nothing downloads right after the counts; on the right only what needs the
        # user, short (the full text stays the tooltip)
        sts = self._platform_states(fresh=True) if hasattr(self, "status_facets") else {}
        window = ((str(self.s.window_start), str(self.s.window_end)) if getattr(self.s, "window_enabled", False)
                  else None)
        reason = SS.idle_reason(ts, sts, queue_paused=bool(self.sched.paused), window=window)
        paused_key, paused_text = SS.paused_reason(ts, sts)
        reason = paused_text or reason
        self._paused_platform_reason = paused_text
        strip = getattr(self, "status_strip", None)
        if strip is not None:
            strip.set_reason(reason, platform=paused_key)
            strip.set_attention(self._attention_count())
        short_states = self._short_states(reason, need, verify, bulk)
        if show_budget:
            short_states.append(budget.summary)
        self._state_full = " · ".join(short_states)
        self.state_label.setToolTip(self.status_text)
        self._relayout_state_label()
        observe = getattr(self, "_run_observe", None)
        if callable(observe):
            observe(ts, sts)
        self._update_tray_tip(run, q, rates)
        if self._subs_dlg is not None:
            self._subs_dlg.set_auto_text(auto)
        if run:  # refresh speed / progress text of running rows
            self.model.refresh_running()
        # v0.16: what the queued rows wait for and the chips' badges, from one look at the platforms' states
        if hasattr(self, "status_facets"):
            self._refresh_waits(sts, ts)
            self._recount_chips()
            self._anim_check()
        # v0.53: feed the V3 status-bar extras; a no-op getattr when the gray flag is off (legacy unchanged).
        getattr(self, "_v3_status_refresh", lambda: None)()

    def _short_states(self, reason: str, need: int, verify: int, bulk) -> list[str]:
        """v0.17: the right side of the status bar - only what waits for the user, short: 队列已暂停 (unless the reason
        on the left says it), 批量已暂停, 需要登录 / 需要验证, this machine's problems."""
        out = []
        if self.sched.paused and reason != SS.REASON_QUEUE:
            out.append(SS.REASON_QUEUE)
        if bulk.paused_batches or bulk.held:
            out.append("批量已暂停")
        if need:
            out.append(f"{need} 个需要登录")
        if verify:
            out.append(f"{verify} 个需要验证")
        try:
            held = sorted(self.sched.held_platforms())
        except Exception:  # noqa: BLE001 - a broken guard file
            held = []
        out += [f"{label_platform(p)} 需要人工验证" for p in held]
        local = getattr(self.sched, "_local_gate_parts", None)
        if callable(local):
            try:
                out += [x for x in local() if x]
            except Exception:  # noqa: BLE001 - a status text never fails
                pass
        return out

    def _attention_count(self) -> int:
        """The rows of 需要处理 (the 需要处理 chip's count over every platform)."""
        counts = getattr(getattr(self, "model", None), "facet_counts", None) or {}
        return sum(n for (_p, keys), n in list(counts.items()) if any(k in TD.ACTION_STATUSES for k in keys if k))

    def _show_attention(self) -> None:
        """「需要处理 N ›」 / the run summary's 「查看需要处理」 / its balloon: the window, with only the rows that need
        the user (the 需要处理 chip)."""
        show_workspace = getattr(self, "set_workspace", None)
        if callable(show_workspace):
            show_workspace("downloads")
        show = getattr(self, "_show_from_tray", None)
        if callable(show) and not self.isVisible():
            show()
        facets = getattr(self, "status_facets", None)
        if facets is not None and facets.selection() != frozenset({"action"}):
            facets.set_selection({"action"})
        if getattr(self, "_v3_enabled", False):
            page = getattr(self, "_v3_downloads", None)
            if page is not None:
                page.set_seg("attention")

    def _refresh_waits(self, states: dict, tasks=None) -> None:
        """The 信息 text of every queued row of a blocked platform (``task_display.wait_text``; display only, never
        written into ``st.message``).  A verification hold only stops tasks that carry a login, and a rest only
        listings: the others show no hold / rest text."""
        limits = getattr(self.s, "limits", None) or {}
        window = ((str(self.s.window_start), str(self.s.window_end)) if getattr(self.s, "window_enabled", False)
                  else None)
        now = time.time()
        cache: dict = {}
        waits: dict[str, str] = {}
        site_states = self._site_states()
        for st in (list(self.sched.tasks.values()) if tasks is None else tasks):
            if st.status != QUEUED:
                continue
            msg = str(st.message or "")
            if msg and not msg.startswith(GATE_PREFIXES) and msg != VERIFY_GATE:
                continue                        # (its own text - a retry's reason - stays as it is)
            p = st.spec.platform
            block, until = states.get(p, ("", None))
            domain = TD.site_domain(st)
            site = site_states.get(domain, {})
            if domain and not block and site.get("state") == "cooldown":
                until = site.get("until")
                waits[st.id] = domain + (" 冷却至 " + TD.clock_text(until, now) if until else " 冷却中")
                continue
            if block == "held" and not _guard.carries_login(st.spec):
                continue
            if block == "rest" and not TD.is_listing(st):
                continue
            if not block:
                continue
            key = (p, block, until)
            if key not in cache:
                cache[key] = TD.wait_text(st, block, until, now=now, limit=limits.get(p), window=window)
            if cache[key]:
                waits[st.id] = cache[key]
        self.model.set_waits(waits)

    # ------------------------------------------------------------ v0.16 the busy bars' animation
    def _init_task_animation(self, policy=None, clock=None) -> None:
        """Attach the progress cells to the same frame clock as navigation."""
        old = getattr(self, "_anim_timer", None)
        if old is not None:
            old.stop()
            close = getattr(old, "close", None)
            if callable(close):
                close()
            delete = getattr(old, "deleteLater", None)
            if callable(delete):
                delete()
        policy = policy if policy is not None else getattr(self, "motion_policy", None)
        if policy is None:
            from .motion_policy import MotionPolicy

            policy = MotionPolicy(settings=getattr(self, "s", None), parent=self)
        clock = clock if clock is not None else getattr(self, "frame_clock", None)
        if clock is None:
            from .frame_clock import FrameClock

            clock = FrameClock(self, policy=policy, parent=self)
        self.motion_policy, self.frame_clock = policy, clock
        self._anim_timer = _TaskAnimationDriver(self, clock, policy)
        self._anim_check()

    def _stop_task_animation(self) -> None:
        timer = getattr(self, "_anim_timer", None)
        if timer is not None:
            timer.stop()

    def _busy_rows_in_view(self) -> list[int]:
        """The proxy rows in sight whose bar is a sliding block (none while the window is hidden or minimized)."""
        if not self.isVisible() or self.isMinimized():
            return []
        v3_page = getattr(self, "_v3_downloads", None) if getattr(self, "_v3_enabled", False) else None
        if v3_page is not None:
            table, model, prog_col = v3_page.table, v3_page.section, 3
        else:
            table, model, prog_col = self.table, self.proxy, COL_PROGRESS
        # The queue model keeps updating on every workspace. Only the visible
        # downloads table needs progress-bar animation.
        if getattr(self, "workspace_shell", None) is not None and not table.isVisibleTo(self):
            return []
        vp = table.viewport()
        if vp.width() <= 0 or vp.height() <= 0:
            return []
        x = table.columnViewportPosition(prog_col)
        width = table.columnWidth(prog_col)
        if table.isColumnHidden(prog_col) or width <= 0 or x >= vp.width() or x + width <= 0:
            return []
        top = table.rowAt(0)
        if top < 0:
            return []
        bottom = table.rowAt(vp.height() - 1)
        if bottom < 0:
            bottom = model.rowCount() - 1
        return [r for r in range(top, bottom + 1)
                if (st := model.task_at(r)) is not None and busy_row(st)]

    def _anim_check(self, *_a) -> None:
        """Subscribe only while a busy row is visible and motion is enabled."""
        t = getattr(self, "_anim_timer", None)
        if t is None:
            return
        policy = getattr(self, "motion_policy", None)
        if (policy is None or policy.enabled) and self._busy_rows_in_view():
            if not t.isActive():
                t.start()
        elif t.isActive():
            t.stop()

    def _anim_tick(self, _now=None) -> None:
        """One clock frame: repaint only the visible busy progress-cell region."""
        rows = self._busy_rows_in_view()
        policy = getattr(self, "motion_policy", None)
        if not rows or (policy is not None and not policy.enabled):
            self._stop_task_animation()
            return
        self._anim_frames = getattr(self, "_anim_frames", 0) + 1
        v3_page = getattr(self, "_v3_downloads", None) if getattr(self, "_v3_enabled", False) else None
        table, prog_col = (v3_page.table, 3) if v3_page is not None else (self.table, COL_PROGRESS)
        x, w = table.columnViewportPosition(prog_col), table.columnWidth(prog_col)
        vp = table.viewport()
        region = QRegion()
        for r in rows:
            region = region.united(QRegion(x, table.rowViewportPosition(r), w, table.rowHeight(r)))
        region = region.intersected(QRegion(vp.rect()))
        if not region.isEmpty():
            vp.update(region)

    def _update_tray_tip(self, run: int, q: int, rates: str) -> None:
        """v0.14: the tray tooltip with the totals and speeds (``TRAY_TIP_MAX`` characters at most); idle: the name."""
        tray = getattr(self, "tray", None)
        if tray is None:
            return
        tip = f"COZONE v{__version__}"
        if getattr(self, "_paused_platform_reason", ""):
            tip += "\n" + self._paused_platform_reason
        if run or q:
            tip += f"\n运行 {run} · 排队 {q}" + (f" · {rates}" if rates else "")
        else:
            last = getattr(getattr(self, "_run_tracker_obj", None), "last", None)
            if last is not None:
                tip += "\n" + last.tip()             # v0.17: 「上次 04:12 结束：完成 25 · 需要处理 3」
        tip = tray_tip(tip)
        if tip != getattr(self, "_tray_tip_text", None):
            self._tray_tip_text = tip
            try:
                tray.setToolTip(tip)
            except Exception:  # noqa: BLE001 - a tooltip never breaks the status update
                pass

    # ================================================================ v0.14 BT tasks
    def _bt_sets(self) -> tuple[set, set, set]:
        """(tasks seen running, tasks waiting for their metadata, tasks whose metadata was told) of this session."""
        d = self.__dict__
        return (d.setdefault("_bt_running", set()), d.setdefault("_bt_meta_wait", set()),
                d.setdefault("_bt_meta_told", set()))

    def _bt_watch(self, st: TaskState) -> None:
        """Legacy BT records never emit active-download notices."""
        return None

    def _bt_info(self, st: TaskState):
        """Legacy display never loads torrent or resume metadata."""
        return None

    def _bt_meta_notice(self, st: TaskState) -> None:
        """The removed BT engine has no metadata/file-selection notice."""
        return None

    def _bt_done_notice(self, st: TaskState) -> None:
        """Do not announce historical BT records as new downloads."""
        return None

    def _bt_root_of(self, st: TaskState) -> str:
        """Use only the recorded save location for legacy folder navigation."""
        return str(getattr(st.spec, "out_dir", "") or "")

    def _pick_files_of(self, task_id: str) -> bool:
        """BT file selection is unavailable in the search-only release."""
        return False

    def _pick_bt_task_files(self, st: TaskState) -> bool:
        """Legacy BT records cannot select files or restart downloads."""
        return False

    # ================================================================ persistence
    def _save_tasks(self, force: bool = False):
        """Write tasks.json when something worth saving changed.  Two tiers: structural changes (status, order,
        counters, message) save on the next 3 s tick; byte progress alone waits up to PROGRESS_SAVE_S, so an
        all-day download does not rewrite a 1.5 MB file every 3 s.  v0.12: never after the exit's save
        (``_shutdown``), and with the scheduler stopped only that forced save -- a late change event (a queued signal,
        the debounce timer) must not write tasks.json / the archive again over the next start's.

        v0.17: the write is ``durable.atomic_write_text`` with ``keep_bak=TASKS_KEEP_BAK_S`` (tasks.json.bak keeps the
        last good list).  A write that fails keeps the dirty flags, tells ``_write_failed('tasks', exc)`` and the next
        tries wait 3 s, 30 s, then 60 s each (``SAVE_BACKOFF_S``; the forced save of the exit always tries); a write
        that worked tells ``_write_ok('tasks')``.  Nothing at all while tasks.json has been held by another program
        since the start (``_tasks_readonly``, set by ``_restore_tasks``)."""
        if getattr(self, "_exit_saved", False) or (getattr(self.sched, "stopped", False) and not force):
            return
        if getattr(self, "_tasks_readonly", False):
            return
        if (getattr(self, "_restore_review_pending", False)
                and not getattr(self, "_restore_review_durable", False)):
            return                     # Keep the backup as the source until its safety marker can be saved.
        if force:
            self._commit_delete()                   # v0.16: a removal still undoable reaches the archive at exit
        now = time.time()
        if not force and time.monotonic() < getattr(self, "_save_retry_at", 0.0):
            return                                  # (the last write failed: the next try waits)
        if not (self._tasks_dirty or force):
            if not self._progress_dirty or now - self._last_save_at < PROGRESS_SAVE_S:
                return
        was_dirty, was_progress = self._tasks_dirty or force, self._progress_dirty
        self._tasks_dirty = False
        self._progress_dirty = False
        self._last_save_at = now
        try:
            dispatcher = getattr(self, "_bulk_dispatcher", None)
            if dispatcher is not None:
                snap = dispatcher.regular_snapshot()
            else:
                snap = self.sched.snapshot()
            # old / surplus finished entries move to tasks_archive.jsonl (and leave the table); unfinished
            # tasks are never dropped, so tasks.json stays small however long the app runs
            data, archive = self._archive_split(snap)
            archive_failed = bool(archive) and append_archive(archive) != len(archive)
            if archive and not archive_failed:
                self._forget({d["spec"]["id"] for d in archive if isinstance(d.get("spec"), dict)})
                # (force = shutting down: nobody would see the notice).  Automatic updates leave first and after
                # about every batch (their outcome was in the batch notice): only a pass that also took the user's
                # own tasks is worth a notice
                if not force and not all(is_auto(d) for d in archive):
                    self.notify(ARCHIVED_NOTICE.format(n=len(archive)), timeout_ms=8000)
            elif archive_failed:
                data = snap                 # The archive is not a durable copy yet.
            text = json.dumps(data, ensure_ascii=False)
            # v0.16: the same text again is not written (a bulk run changes no byte of tasks.json); the exit's save
            # still writes a missing file
            if text == getattr(self, "_saved_text", None) and tasks_file().exists():
                if archive_failed:
                    self._tasks_dirty = True
                    self._tasks_save_failed(OSError("任务归档写入失败，已保留原任务记录"))
                    return
                if getattr(self, "_save_fails", 0):
                    self._tasks_saved()             # (the list is what the file holds again: nothing left to write)
                return
            durable.atomic_write_text(tasks_file(), text, keep_bak=TASKS_KEEP_BAK_S)
            self._saved_text = text
            self._tasks_writes = getattr(self, "_tasks_writes", 0) + 1
            if archive_failed:
                self._tasks_dirty = True
                self._tasks_save_failed(OSError("任务归档写入失败，已保留原任务记录"))
                return
        except Exception as exc:  # noqa: BLE001 - never let bookkeeping break the UI
            self._tasks_dirty = self._tasks_dirty or was_dirty
            self._progress_dirty = self._progress_dirty or was_progress
            self._tasks_save_failed(exc)
            return
        self._tasks_saved()

    def _tasks_save_failed(self, exc: BaseException) -> None:
        """tasks.json could not be written: the next try waits (``SAVE_BACKOFF_S``), ``_write_failed`` is told."""
        n = self._save_fails = getattr(self, "_save_fails", 0) + 1
        self._save_retry_at = time.monotonic() + SAVE_BACKOFF_S[min(n, len(SAVE_BACKOFF_S)) - 1]
        try:
            self._write_failed("tasks", exc)
        except Exception:  # noqa: BLE001 - telling about it must never break the save timer
            logging.getLogger("cozone.gui").exception("任务列表保存失败的提示出错")

    def _tasks_saved(self) -> None:
        """tasks.json was written (or holds the list again): no wait before the next save, ``_write_ok`` is told."""
        self._save_fails = 0
        self._save_retry_at = 0.0
        try:
            self._write_ok("tasks")
        except Exception:  # noqa: BLE001
            logging.getLogger("cozone.gui").exception("任务列表保存成功的提示出错")

    def _save_waits(self) -> None:
        """scheduler_state.json at exit (``Scheduler.export_waits``): platform cooldowns, throttle and 暂停队列, so the
        next start - an upgrade taking over right now - does not restart a platform this one was cooling down.
        v0.18: ``durable.atomic_write_text(keep_bak=0)`` - the version it replaces is kept as scheduler_state.json.bak
        every time (``_load_waits`` falls back to it)."""
        if getattr(self, "_waits_retry", None):
            return              # Do not overwrite a temporarily locked original while background recovery runs.
        try:
            durable.atomic_write_text(scheduler_state_file(), json.dumps(self.sched.export_waits(), ensure_ascii=False),
                                      keep_bak=0)
        except Exception:  # noqa: BLE001 - never let bookkeeping break the exit
            pass

    def _load_waits(self) -> dict:
        """The previous instance's scheduler_state.json: its cooldowns / throttle go to the scheduler right away; the
        dict is kept for ``_restore_tasks`` (暂停队列 after a takeover).  v0.18 (contract C7): read with
        ``durable.read_json`` - only the file itself ('main') is removed after reading, as before; a damaged one is
        set aside and its backup used ('bak'); one another program holds ('locked') is left as it is.  The data (or
        ``{}``) goes to ``Scheduler.import_waits(..., source=)``; 'locked' / 'none' are told ``_waits_unread``."""
        f = scheduler_state_file()
        rr = durable.read_json(f, expect=dict)
        if rr.source == "main":
            try:
                f.unlink(missing_ok=True)
            except OSError:
                pass
        d = rr.data if isinstance(rr.data, dict) else {}
        self.sched.import_waits(d, source=rr.source)
        if rr.source in ("locked", "none"):
            try:
                self._waits_unread(rr.source)
            except Exception:  # noqa: BLE001 - a notice must never stop the start
                logging.getLogger("cozone.gui").exception("调度状态文件读不出的提示出错")
        return d

    @staticmethod
    def _waits_fresh(waits: dict) -> bool:
        try:
            return 0.0 <= time.time() - float(waits.get("saved") or 0.0) <= WAITS_PAUSED_FRESH_S
        except (TypeError, ValueError):
            return False

    @staticmethod
    def _waits_of(waits: dict, tasks: Path) -> bool:
        """Whether ``waits`` was saved by the instance that wrote ``tasks`` (tasks.json) at its exit, not before it."""
        try:
            return float(waits.get("saved") or 0.0) + WAITS_TASKS_SLACK_S >= tasks.stat().st_mtime
        except (OSError, TypeError, ValueError):
            return False

    @staticmethod
    def _restore_review_file() -> Path:
        """Sidecar only: tasks.json retains its frozen list format."""
        return tasks_file().with_name("tasks_restore_pending.json")

    def _load_restore_review(self) -> bool:
        try:
            self._restore_review_file().stat()
            exists = True
        except FileNotFoundError:
            exists = False
        except OSError:
            exists = True                 # An unreadable marker is not permission to resume.
        self._restore_review_pending = exists or getattr(self, "_restore_review_pending", False)
        self._restore_review_durable = exists
        return self._restore_review_pending

    def _require_restore_review(self) -> None:
        self._restore_review_pending = True
        if getattr(self, "_restore_review_durable", False):
            return
        try:
            durable.atomic_write_text(self._restore_review_file(), '{"needs_review":true,"version":1}')
            self._restore_review_durable = True
        except OSError:
            logging.getLogger("cozone.gui").warning("备份恢复确认状态未保存；继续暂停且不改写任务列表")

    def _restore_tasks(self):
        """The task list of the last run (``durable.read_json``), by where it came from: tasks.json itself; its backup
        (``'bak'``: the file was damaged and is set aside) - the queue is paused whatever started this run, with a
        notice that stays (``_restore_bak_notice``); nothing usable (``'none'``: set aside, an empty list); held by
        another program (``'locked'``: not damaged - never set aside, and this run never writes it:
        ``_tasks_readonly``)."""
        f = tasks_file()
        pending_review = self._load_restore_review()
        if pending_review:
            self._set_paused(True)
        res = durable.read_json(f, expect=list)
        source = res.source
        if source == "missing":
            return
        if source == "locked":
            self._tasks_readonly = True
            logging.getLogger("cozone.gui").warning("tasks.json 被其他程序占用，本次运行不读也不写：%s", res.error)
            self.notify(TASKS_LOCKED, level="warn", key=TASKS_LOCKED_KEY)
            if self.start_hidden:
                self._pending_restore = (TASKS_LOCKED, None)        # (the one balloon of show_initial says it too)
            return
        data = res.data if isinstance(res.data, list) else None
        from_bak = source == "bak" and bool(data)
        if from_bak:
            self._require_restore_review()
            pending_review = True
        if source == "bak" and not data and res.set_aside is None:
            return                  # (tasks.json was missing and its backup holds no task: nothing to tell)
        if data is None or (source != "main" and not from_bak):
            # (damaged, and no backup that holds a task: the broken file is kept for inspection, the list starts empty)
            aside = getattr(res, "set_aside", None)
            name = Path(str(aside)).name if aside else f.with_suffix(".json.bad").name
            self.statusBar().showMessage(TASKS_DAMAGED.format(name=name), 15000)
            return
        states = []
        for d in data:
            try:
                states.append(TaskState.from_dict(d))
            except Exception:  # noqa: BLE001
                continue
        promoted: dict[str, int] = {}
        for st in states:
            if st.spec.platform != "sites":
                continue
            route = classify(st.spec.url)
            if route.platform in (Platform.UNKNOWN, Platform.SITES) or not PF.builtin(route.platform.value):
                continue
            name = PF.label(route.platform.value)
            st.spec.platform, st.spec.kind = route.platform.value, route.kind.value
            st.logs.append((time.strftime("%H:%M:%S"), "info", f"这个链接现在由「{name}」下载（以前按其他网站下载）"))
            promoted[name] = promoted.get(name, 0) + 1
        if promoted:
            text = "；".join(f"{n} 个其他网站任务已改为 {name} 任务" for name, n in promoted.items())
            self.notify(text, key="v018:promoted", timeout_ms=10000)
        unfinished = sum(st.status == QUEUED for st in states)
        logging.getLogger("cozone.gui").info(
            "restored %d tasks from tasks.json: %d queued (%d re-queued after an interrupted run), %d paused",
            len(states), unfinished, sum(st.interrupted for st in states), sum(st.status == PAUSED for st in states))
        took_over = bool(getattr(self, "_resume_restored", False))
        waits = getattr(self, "_saved_waits", None) or {}
        if took_over and waits and not self._waits_of(waits, f):
            # v0.10 neither reads nor removes scheduler_state.json: one older than this tasks.json was left by an
            # earlier run, not by the instance just taken over (its cooldowns, still running, were taken over anyway)
            waits = {}
        resume = self.unattended or took_over
        if took_over and not self.unattended and waits.get("paused") and self._waits_fresh(waits):
            resume = False          # the old instance's queue was paused (暂停队列): it stays paused here too
        # v0.17: settings that are only the defaults (settings.json held by another program, no backup): the queue is
        # paused already and says why (mw_selfcheck: _hold_unread_settings); nothing goes on by itself
        unread = self._settings_unread()
        if pending_review or unread:
            # v0.17: a list from the backup may be minutes old: nothing starts before the user has looked - also on
            # an unattended start and after a takeover
            resume = False
        if took_over and not waits:
            # an older instance saves no scheduler state: a platform its restored tasks were waiting out a rate limit
            # for cools down once before anything of it starts (not right after a 412 / 429)
            self.sched.cool_restored(states)
        if (unfinished and not resume) or pending_review:
            # a visible start: don't start downloading the moment the window opens; let the user decide
            self._set_paused(True)
        # v0.13: nothing starts while the list goes back (an unattended start runs its queue at once): a first-login
        # gate that waited holds its platform's queued profile tasks first (mw_subscriptions._gate_recover)
        queued = [st.id for st in states if st.status == QUEUED]
        late = 0
        was_paused, self.sched.paused = self.sched.paused, True
        try:
            self._restore_states(states)
            if not resume and not pending_review and not unread:
                self._restore_notice(states, unfinished, resume)     # (the paused queue's hint: before, as ever)
        finally:
            try:
                self._gate_recover()
                if not resume:
                    # (v0.13 regression check) a gate that ended because its login is gone queued its paused tasks
                    # again: on a visible start they wait for 继续队列 like every restored task - (v0.13 light check)
                    # and the hint counts them, also next to other unfinished ones (those a gate holds stay counted)
                    late = len(set(queued) | {st.id for st in states if st.status == QUEUED})
            finally:
                self.sched.set_paused(was_paused or bool(late))
        if pending_review:
            self._restore_bak_notice(len(states), getattr(res, "bak_mtime", None))
            return
        if unread:
            return                  # (the notice about the settings says that the queue is paused)
        if late > unfinished:
            self._set_paused(True)
            self._restore_notice(states, late, resume)
        if resume:
            # (v0.13 final review) a queue that runs on is said once the gates are back: the tasks one holds again do
            # not 「继续下载」
            self._restore_notice(states, unfinished, resume, queued)

    def _restore_bak_notice(self, n: int, bak_mtime) -> None:
        """The list came back from tasks.json.bak and the queue is paused: a notice that stays until the queue goes on,
        with 「继续队列」; a start hidden in the tray says it in the one balloon of ``show_initial``."""
        text = restore_bak_text(n, bak_mtime)
        if not getattr(self, "_restore_review_durable", True):
            text += "；恢复确认状态未能保存，确认前任务列表不会改写"
        self.notify(text, level="warn", key=RESTORE_BAK_KEY, actions=[(RESUME_TEXT, lambda: self._set_paused(False))])
        if self.start_hidden:
            self._pending_restore = (text, None)

    def _restore_states(self, states) -> None:
        """The restored tasks go to the scheduler (the notice / status text of the restore: ``_restore_notice``)."""
        restored = self.__dict__.setdefault("_restored_ids", set())
        for st in states:
            if is_bt(st):
                st = readonly_bt_record(st)
            elif st.status in (QUEUED, PAUSED):
                self._refresh_spec(st.spec)     # current download dir / proxy / cookies, not last session's
            else:
                self._sub_skip.add(st.id)   # finished in an earlier session: not a new subscription run
            restored.add(st.id)             # (v0.16: not 「added」 for the hidden-by-filter notice)
            self.sched.restore(st)          # PAUSED tasks come back PAUSED: 继续 is the user's call

    def _restore_gated(self, queued, notes=None) -> tuple[int, str]:
        """(how many, 「抖音、小红书」) of the restored queued tasks a first-login gate holds again for its notice
        (``notes``: those held with one of these notes instead - GATE_TASK_SUBS: with their paused subscriptions)."""
        from .mw_subscriptions import GATE_WAIT_NOTES, _label

        notes = GATE_WAIT_NOTES if notes is None else notes
        out: dict = {}
        for i in queued:
            t = self.sched.tasks.get(i)
            if t is not None and t.status == PAUSED and str(t.message or "") in notes:
                out[t.spec.platform] = out.get(t.spec.platform, 0) + 1
        return sum(out.values()), "、".join(_label(p) for p in out)

    def _restore_notice(self, states, unfinished: int, resume: bool, queued=()) -> None:
        """The notice / status text of the restore - after the first-login gates came back (``_gate_recover``).
        v0.13 final review: the tasks a gate holds again are named - they wait for the notice's choice; v0.13
        regression check: and those held again with the subscriptions 「先暂停这些订阅」 paused."""
        from .mw_subscriptions import GATE_TASK_SUBS

        if not unfinished:
            return
        held = self._restored_holds(states)
        k, labels = self._restore_gated(queued) if resume else (0, "")
        ks, labels_s = self._restore_gated(queued, (GATE_TASK_SUBS,)) if resume else (0, "")
        gate = (RESTORE_GATED.format(k=k, platforms=labels) if k else "") + (
            RESTORE_SUBS_HELD.format(k=ks, platforms=labels_s) if ks else "")
        if self.unattended:
            # --tray / autostart: nobody would click 继续 -> keep downloading and say so (and that the logged-in tasks
            # of a platform held for a verification keep waiting: lifecycle-6)
            from .mw_tray import ACTION_VERIFY, TRAY_ROUTE_VERIFY

            if k + ks and k + ks >= unfinished:             # (nothing goes on)
                text = (RESTORE_ALL_GATED.format(n=k, platforms=labels) if not ks
                        else RESTORE_ALL_SUBS_HELD.format(n=ks, platforms=labels_s) if not k
                        else RESTORE_ALL_HELD.format(n=unfinished) + gate)
            else:
                text = RESTORE_TRAY_HINT.format(n=unfinished) + gate
            text += self._restore_held_text(held)
            if self.start_hidden:
                # one balloon together with show_initial()'s 「已在后台启动」: a second balloon right after would
                # replace this one, and with it what a click on it does (处理验证 for a held platform)
                self._pending_restore = (text, f"{TRAY_ROUTE_VERIFY}:{held[0]}" if held else None)
            else:
                # no tray: the window is shown, the notice bar says it (with 处理验证 for a held platform)
                actions = [(ACTION_VERIFY, lambda p=held[0]: self._verify_from_notice(p))] if held else None
                self.notify(text, actions=actions)
        elif resume:
            # took over a running COZONE (upgrade): its tasks go on here, as the takeover question said; v0.13: a
            # notice that stays (and its history entry) says so with the old version, under the 15 s message
            ver = self._took_over_version()
            ver = f"（v{ver}）" if ver else " "
            if k + ks and k + ks >= unfinished:
                # (v0.13 light check) nothing goes on - no 「下载继续」: the unattended start's choice above (the 15 s
                # message without the version, as RESTORE_TAKEOVER_HINT)
                tmpl, n, plats, tail = ((RESTORE_TAKEOVER_ALL_GATED, k, labels, "") if not ks
                                        else (RESTORE_TAKEOVER_ALL_SUBS_HELD, ks, labels_s, "") if not k
                                        else (RESTORE_TAKEOVER_ALL_HELD, unfinished, "", gate))
                notice, line = (tmpl.format(ver=v, n=n, platforms=plats) + tail for v in (ver, " "))
            else:
                notice = RESTORE_TAKEOVER_NOTICE.format(ver=ver, n=unfinished) + gate
                line = RESTORE_TAKEOVER_HINT.format(n=unfinished) + gate
            self.notify(notice + self._restore_held_text(held))
            self.statusBar().showMessage(line + self._restore_held_text(held), 15000)
        else:
            self._restore_hint = RESTORE_HINT.format(n=unfinished)
            # sticky until 继续队列 (see _set_paused); v0.17: with the button
            self.notices.push(self._restore_hint, actions=[(RESUME_TEXT, lambda: self._set_paused(False))])

    @staticmethod
    def _took_over_version() -> str:
        """The version of the COZONE this start took over (its answer to the instance guard), '' when unknown."""
        try:
            from PySide6.QtWidgets import QApplication

            from .app import SingleInstance

            app = QApplication.instance()
            for g in (app.findChildren(SingleInstance) if app is not None else []):
                peer = getattr(g, "took_over", None) or {}
                if peer.get("answered") and peer.get("version"):
                    return str(peer["version"])
        except Exception:  # noqa: BLE001 - a hint only
            pass
        return ""

    def _restored_holds(self, states) -> list[str]:
        """Platforms of restored queued tasks with a login that a 「需要人工验证」 hold keeps waiting."""
        try:
            held = self.sched.held_platforms()
        except Exception:  # noqa: BLE001
            return []
        out: list[str] = []
        for st in states:
            p = st.spec.platform
            if st.status == QUEUED and p in held and p not in out and st.spec.cookies:
                out.append(p)
        return out

    @staticmethod
    def _restore_held_text(held: list[str]) -> str:
        if not held:
            return ""
        return RESTORE_HELD.format(platforms="、".join(label_platform(p) for p in held))
