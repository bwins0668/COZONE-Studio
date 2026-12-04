"""MainWindow part 4: subscriptions (订阅) — manual / automatic updates and run bookkeeping.

Split out of ``gui/main_window.py``: the automatic update timer tick and its status text, the "batch done"
tray notice, the 订阅 dialog entry point, 加入订阅 from the context menu, ``update_subscriptions`` and
``_record_subscription_run`` (per-subscription success / failure streaks).

v0.9 「新内容」 - the rule (``_marks_new``): a file that a task of a subscription **automatic** update (the timer
and the tray's 「立即更新全部订阅」, i.e. ``update_subscriptions(auto=True)``) newly downloads (scheduler file
status ``ok``, not ``skip``) marks its post 「新」 in the library, with the subscription's ``sub_key`` as source.
Tasks started by hand - pasted links, the 订阅 window's 更新选中, 重试 of such a task - never mark anything,
and neither does 重建索引.  An automatic task keeps marking after 置顶 (``_auto_ids``) and after a restart
(``priority == PRIORITY_AUTO`` is saved in tasks.json).  When the automatic batch is complete the notice /
balloon says how many posts are new (distinct ``(folder, work id)`` of the batch's ``ok`` files, counted when
the files arrive, so it does not depend on the background indexer having caught up) and a click on that
balloon opens 已下载内容 on 新内容 (``TrayMixin._balloon_clicked``).

v0.11:
* a subscription update gets its own options (``InputMixin._sub_task_options``): never the input box's
  最多 N 条 / 日期范围 / 保存文案;
* the 订阅 window's 「全部更新」 marks 「新」 like the tray (``_auto_ids``) but queues at manual priority;
* share short links are resolved in the background before they are subscribed (right-click 加入订阅 and the
  订阅 window); the worker's own resolution in the task log is used when there is one, also to decide what the
  right-click menu offers (``_subscribe_judgement``: nothing for a single work, 「已在订阅中」 for a subscribed target);
* unattended runs: the batch notice counts failures by kind (限流 / 需要登录 / 需要验证 / 其它) and a click
  opens the 订阅 window on 只看失败; the first 需要登录 of an automatic batch is reported at once (需要验证 is
  reported by the scheduler's hold); logins that expire within 7 days are reported once per platform before a
  batch; platforms held for a human verification (core/login_guard) skip their logged-in subscriptions;
* a run that downloaded files but had failed files or a login problem is recorded as 「部分失败」 (the failure
  streak is kept); the subscription's name is filled in from the task's author folder.

v0.12:
* every batch settles on its own (``_Batch``): a batch queued while an earlier one still runs never swallows that
  one's new works or failures; ``_auto_batch`` stays as a view (the task ids of every unsettled batch);
* tray balloons only for news: a batch with no new works and no new / changed problem pops none and is one merged
  history line 「当天自动更新 N 批，均无新内容」; an unsolved old problem (same subscription + same failure kind,
  需要登录 per platform, login expiry) is reminded at most once a day, also across restarts (core.notify_policy);
  a subscription with 通知 off never pops one (the history still gets it); the tray's 「立即更新全部订阅」 always ends
  with exactly one result balloon;
* paused subscriptions stay out of automatic / tray / 「全部更新」 runs; each subscription follows the global
  interval or its own (``interval_hours``) and only due ones are queued;
* a final failure of kind ``local`` (this machine's problem) is no subscription failure (no streak, no back-off;
  the batch notice says 「N 个订阅因本机问题没有完成」 apart from the failures, without 「查看失败的订阅」);
* 修改链接… (``_relink_subscription``), the one-time B站 list key migration (``_migrate_sub_keys``) and the
  automatic name handed to the engines as ``TaskSpec.folder_hint``.

v0.13 小号把关: when 抖音 / 小红书 go from no login in use to one (the login window's save, a picked cookies.txt, the
browser's cookies), that platform's queued profile / collection tasks are paused at once - the login window calls
``_first_login_gate`` before it writes the login, the other ways ``_forget_login_reminders`` before the queued tasks
take it - and a notice that stays says how many subscriptions the next updates would run with the 小号 and about how
many of them scan everything once (抖音 folders at the anonymous limit, 小红书 profiles that needed a login), with
「先暂停这些订阅」 (also pauses those subscriptions, recorded in ``Subscription.login_paused``; the 订阅 window's
「恢复登录前暂停的订阅」 brings back exactly these and their tasks) and 「照常更新」 (the tasks go on).  Until the user
chose, automatic updates of that platform wait; nothing chosen: the tasks stay paused and the notice stays.
Integration: a waiting gate is kept in ``first_login_gate.json`` (a restart before the choice keeps it, also one that
paused no task); 「照常更新」 also updates at once the subscriptions an automatic update held meanwhile; a login that is
gone again (退出登录) ends the gate, its tasks go on without a login.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import time

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QMessageBox

from ..core import login_guard, relocate
from ..core.legacy_names import legacy_schema
from ..core.cookies import cookie_status, need_login_hint
from ..core.library import derive_meta, is_indexable
from ..core.models import PLATFORM_LABELS, LinkKind, Platform, TaskSpec
from ..core.notify_policy import day_of, problem_due
from ..core.router import classify
from ..core.scheduler import (DONE, FAILED, NEED_LOGIN, NEED_VERIFY, PAUSED, PRIORITY_AUTO, PRIORITY_NORMAL, QUEUED,
                              RUNNING, TaskState)
from ..core.task_state import AUTO_UPDATE_LOST_NOTE, AUTO_UPDATE_NOTE, INTERRUPTED_NOTE
from ..core.settings import LOGIN_PLATFORMS, app_dir, atomic_write_text, quality_label
from ..core.subscriptions import (Subscription, author_folder_name, backoff_seconds, is_short_profile_link,
                                  kind_label, migrate_legacy_keys, resolve_link, sub_backoff_active, sub_key,
                                  subscribe_problem, subscription_route)
from .qthreads import FnWorker, release
from .subscriptions_dialog import SubscriptionsDialog
from .thumbs import rename_cached

_log = logging.getLogger("cozone.gui")

AUTO_SUB_TICK_MS = 60_000         # how often the automatic subscription update is considered
SUB_RUN_STATUSES = (DONE, FAILED, NEED_LOGIN, NEED_VERIFY)     # final outcomes recorded on the subscription
SUB_STREAK_NOTIFY = 3             # consecutive failed runs of one subscription -> one notice
SUB_STREAK_HINT = "订阅「{name}」已连续 {n} 次失败（{kind}），请检查链接或登录状态"
AUTO_DONE = "订阅自动更新完成：{subs} 个订阅，新增 {files} 个文件"
AUTO_DONE_NEW = AUTO_DONE + "（{works} 条新作品，在「已下载内容」勾选「新内容」查看）"
AUTO_NEW_TITLE = "订阅自动更新完成"
AUTO_NEW_BALLOON = "{subs} 个订阅，{works} 条新作品（{files} 个文件）。点击这里查看「新内容」。"
TRAY_ROUTE_NEW = "library_new"    # TrayMixin._tray_route: a click on the balloon opens 已下载内容 → 新内容
# v0.11: failures of an automatic batch, holds, login alerts
TRAY_ROUTE_SUBS_FAILED = "subs_failed"   # ... opens the 订阅 window on 只看失败
TRAY_ROUTE_LOGIN = "login"               # ... opens 登录管理
# (fail_group's "local" is no failure: the batch notice counts it apart, AUTO_LOCAL)
FAIL_GROUPS = (("rate_limited", "限流"), ("need_login", "需要登录"), ("need_verify", "需要验证"),
               ("local", "本机问题"), ("other", "其它"))
AUTO_FAILED = "；{n} 个订阅失败（{parts}）"
AUTO_LOCAL = "；{n} 个订阅因本机问题没有完成"      # v0.12: disk full / drive missing / network down, no failure
AUTO_FAIL_TITLE = "订阅自动更新：有订阅失败"
AUTO_FAIL_BALLOON = "{subs} 个订阅中 {n} 个失败（{parts}）{new}。点击这里查看失败的订阅。"
AUTO_HELD = "，{n} 个带登录的订阅因 {platforms} 需要人工验证而跳过（处理验证后恢复）"
AUTO_LOGIN_ALERT = "{platform} 需要登录{hint}：订阅自动更新暂时下载不全，重新登录后下次更新会补齐"
LOGIN_EXPIRY_ALERT = "登录即将过期或已过期：{items}。过期后订阅只能下载公开内容，请在「登录」里重新登录"
ACTION_FAILED = "查看失败的订阅"
ACTION_NEW = "查看新内容"
ACTION_LOGIN = "登录…"
# 「部分失败」: the run downloaded files, but not everything
PARTIAL_LOGIN = "下载中途需要登录（新增 {ok} 个文件），列表没有下载完"
PARTIAL_VERIFY = "下载中途需要人工验证（新增 {ok} 个文件），列表没有下载完"
PARTIAL_FILES = "{fail} 个文件下载失败（新增 {ok} 个），下次更新会重试"
# v0.16: a run whose listing was cut short is a 「部分成功」 too (it used to count as a clean one)
PARTIAL_INCOMPLETE = "更新不完整：列表在中途被中断（新增 {ok} 个文件），下次更新会完整扫描，已下载的不会重下"
# v0.16: a manual update that added nothing because every subscription was queued already
ALL_QUEUED = "订阅更新：全部 {n} 个订阅都已在队列中，没有加入新任务"
ALL_QUEUED_PAUSED = "订阅更新：{n} 个订阅都已在队列中，{paused} 个已暂停的订阅没有更新，没有加入新任务"
# v0.16: subscriptions.json could not be read at start-up (core.subscriptions: set aside, never overwritten)
SUBS_DAMAGED_KEY = "local:subscriptions"
SUBS_DAMAGED = ("订阅列表文件 subscriptions.json 读不出来（可能已损坏），已另存为 {name}；本次没有加载订阅，"
                "在你选择之前也不会覆盖原文件")
SUBS_DAMAGED_NOCOPY = ("订阅列表文件 subscriptions.json 读不出来（可能已损坏），也没能另存一份；本次没有加载订阅，"
                       "在你选择之前不会覆盖它")
ACTION_SUBS_BACKUP = "从备份恢复（{n} 个）"
ACTION_SUBS_FRESH = "重新开始"
ACTION_SUBS_FOLDER = "打开配置文件夹"
SUBS_RESTORED = "已从 subscriptions.json.bak 恢复 {n} 个订阅（损坏的文件仍在配置文件夹里）"
SUBS_FRESH = "订阅列表重新开始：之后的修改照常保存（损坏的文件仍在配置文件夹里）"
# v0.12: quiet batches, the tray's own update, notice keys (core.notify_policy)
AUTO_QUIET = "当天自动更新 {n} 批，均无新内容"          # (an entry of an earlier day shows its date)
TRAY_DONE_TITLE = "订阅更新完成"
TRAY_QUIET = "订阅更新完成：{subs} 个订阅，没有新内容"
TRAY_QUIET_BALLOON = "{subs} 个订阅都检查过了，没有新内容。"
QUIET_KEY = "auto:quiet"                  # per-day counter; the history line is keyed auto:quiet:<day>
QUEUED_KEY = "auto:queued"                # 「订阅自动更新：已加入 N 个任务」 (merged in the history)
EXPIRY_KEY = "login:expiry"               # 「登录即将过期或已过期」 (merged in the history)
# 修改链接… (v0.12): X / TikTok / Instagram / Threads name the author folder after the @name (v0.17: relocate's list,
# which the platforms added since join by their descriptor: Bluesky)
HANDLE_PLATFORMS = relocate.HANDLE_PLATFORMS
RELINK_BUSY = "「{name}」还有更新任务在排队、下载或暂停中：等它结束（或删掉该任务）后再修改链接"
RELINK_SAME = "「{name}」已换成新链接（同一账号）：名称、单独设置和运行记录不变"
# (another account, another 合集 or a link without an account id: the question before it said which - regr4 ui-6)
RELINK_MOVED = "「{name}」已换成新链接：名称、单独设置、运行记录都跟着走"
RELINK_ASK = ("新链接的账号和原来的不同（{old} → {new}）。\n确定是同一个作者改了账号名吗？"
              "名称、单独设置、运行记录和资料库里的「新」都会跟着换过去。")
# ... on 抖音 / B站 / 微博 / 小红书, which find the folders by the account id (a renamed account keeps it): another
# id is another account - the old folders keep the old one's id, so the new one's works go to a folder of its nickname,
# shared only by the same nickname (accounts claim step 5; final review regr2 folders-1, regr3 folders-5 / ui-2)
RELINK_FOLDERS = "另一个账号的作品下载到按它的昵称命名的文件夹（昵称和原来的一样时共用那个文件夹）"
RELINK_ASK_ID = ("新链接的账号和原来的不同（{old} → {new}）。\n确定要把这个订阅换成新链接吗？"
                 "名称、单独设置、运行记录和资料库里的「新」都会跟着换过去；\n"
                 "已下载的文件夹仍归原来的账号，" + RELINK_FOLDERS + "，原来的文件夹不改名。")
# ... the old link names no account id (微博 /n/<name> or a custom address, B站 ml<fid>): the folder is found by the
# account the engine resolves - a v0.11 folder that recorded no account yet is not protected
RELINK_ASK_NOID = ("新链接和原来的不同（{old} → {new}），原来的链接里没有账号 id。\n确定要把这个订阅换成新链接吗？"
                   "名称、单独设置、运行记录和资料库里的「新」都会跟着换过去；\n"
                   "同一个账号接着用原来的文件夹；原来的文件夹还没记下账号时（升级后这个订阅还没更新过），"
                   "另一个账号的作品也会存进去。")
# ... the old link names it, the new one does not: decided by the account at the next update
RELINK_ASK_NEWNOID = ("新链接里没有账号 id（{old} → {new}），下次更新时按账号判断。\n确定要把这个订阅换成新链接吗？"
                      "名称、单独设置、运行记录和资料库里的「新」都会跟着换过去；\n"
                      "同一个账号接着用原来的文件夹，" + RELINK_FOLDERS + "。")
# ... an 抖音 合集 (its id is the 合集's, not an account's: the author folder of v0.11 data records nobody yet - another
# author's 合集 is saved there, final review regr4 ui-2 / folders-3)
RELINK_ASK_MIX = ("新链接是另一个合集（{old} → {new}）。\n确定要把这个订阅换成新链接吗？"
                  "名称、单独设置、运行记录和资料库里的「新」都会跟着换过去；\n"
                  "已下载的合集文件夹仍归原来的合集，新合集下载到它自己的合集文件夹；"
                  "原来的作者文件夹还没记下账号时（升级后这个订阅还没更新过），另一个作者的合集也会存进那个作者文件夹。")
# the same author, another list (B站 合集 / 列表 / 收藏夹 have their own key)
RELINK_ASK_LIST = ("新链接是同一个作者的另一个合集 / 列表 / 收藏夹。\n确定要把这个订阅换成新链接吗？"
                   "名称、单独设置、运行记录和资料库里的「新」都会跟着换过去。")
RELINK_MOVED_LIST = "「{name}」已换成新链接（同一个作者的另一个列表）：名称、单独设置、运行记录都跟着走"
# v0.14: a YouTube playlist (its id is the list's, not a channel's: the folder goes by the list id)
RELINK_ASK_YT_LIST = ("新链接是另一个播放列表（{old} → {new}）。\n确定要把这个订阅换成新链接吗？"
                      "名称、单独设置、运行记录和资料库里的「新」都会跟着换过去；\n"
                      "已下载的播放列表文件夹仍归原来的播放列表，新的播放列表下载到它自己的文件夹。")
RELINK_CANCELLED = "没有修改链接"
# (Library.rename_src moves every post of the subscription, seen ones too: not only those still 「新」)
RELINK_NEW_MOVED = "资料库里来自这个订阅的 {n} 个作品已跟着换到新链接"
RELINK_NEW_FAILED = "资料库里「新」的来源没能迁移（{err}）"
FOLDER_ASK = "要把旧文件夹「{old}」改名为「{new}」吗？\n改名后下次更新沿用已下载的作品，不会把整个账号重新下载一遍。"
FOLDER_RENAMED = "文件夹已改名为「{new}」"
# (the library's own 「文件夹改名…」 keeps 收藏 / 标签 with the posts; a rename in Explorer would not)
FOLDER_NOT_RENAMED = ("文件夹没有改名：{msg}（之后也可以在「已下载内容」里右键这个作者的作品，用「文件夹改名…」"
                      "把「{old}」改名为「{new}」）")
FOLDER_KEPT = "旧文件夹「{old}」保持原名：下次更新会按新账号名新建文件夹，已下载的作品会再下载一遍"
FOLDER_EXISTS = "新账号名的文件夹「{new}」已经存在，旧文件夹「{old}」没有改动"
# v0.13 小号把关: the first login of 抖音 / 小红书 (none in use before) pauses that platform's queued profile /
# collection tasks at once and asks what the subscriptions should do (``_first_login_gate``)
GATE_PLATFORMS = ("douyin", "xiaohongshu")
GATE_KINDS = ("profile", "collection", "short")          # (a share short link may be a profile)
GATE_TITLE = "登录"
GATE_HEAD = "保存了{label}登录：{n} 个{label}订阅的下次更新会带小号运行"
# (v0.13 final review: what the user decides on - the paused tasks - comes before the estimate; at the default window
# width a long estimate elided it)
GATE_PAUSED = "；排队中的 {k} 个任务已先暂停"
GATE_SCANS = "；约 {m} 个订阅会各做一次完整扫描（每个最长 20 分钟）"
GATE_ONLY_TASKS = "保存了{label}登录：排队中的 {k} 个{label}任务已先暂停（继续后会带小号下载）"
ACTION_GATE_PAUSE = "先暂停这些订阅"
ACTION_GATE_GO = "照常更新"
GATE_NOTE = "已暂停（登录前排队）："                       # the task line of a task the gate paused
GATE_TASK_WAIT = GATE_NOTE + "在通知栏选「照常更新」或「先暂停这些订阅」"
GATE_TASK_GO = GATE_NOTE + "在通知栏选「照常更新」"        # (a notice that counts no subscription: its only button)
GATE_WAIT_NOTES = (GATE_TASK_WAIT, GATE_TASK_GO)
GATE_TASK_SUBS = GATE_NOTE + "在「订阅」窗口点「恢复登录前暂停的订阅」继续"
GATE_TASK_HAND = GATE_NOTE + "右键「继续」后会带小号下载"
GATE_GO_DONE = "{label}照常更新：继续了 {k} 个排队的任务，订阅的下次更新带小号运行"
GATE_SUBS_DONE = "已暂停 {n} 个{label}订阅{tasks}：首测做完后在「订阅」窗口点「恢复登录前暂停的订阅」"
GATE_SUBS_TASKS = "（排队的 {k} 个任务也保持暂停）"
# (v0.13 final review) 「先暂停这些订阅」 when every subscription the notice counted was paused by hand meanwhile (or,
# v0.13 regression check, deleted)
GATE_SUBS_NONE = "通知里数到的{label}订阅都已暂停或删除，没有改动"
GATE_SUBS_NONE_TASKS = "；排队的 {k} 个任务保持暂停：右键「继续」后会带小号下载"
GATE_HELD = "，{n} 个{platforms}订阅等通知栏里的选择（刚保存了登录）"
GATE_RESTORED = "已恢复 {n} 个登录前暂停的订阅"
GATE_RESTORED_TASKS = "，继续了 {k} 个任务"
GATE_NONE = "没有登录前暂停的订阅"
GATE_GO_NONE = "{label}照常更新：订阅的下次更新带小号运行"        # (no task was paused)
GATE_GO_HELD = "；等待中的 {n} 个订阅现在更新"      # (「照常更新」: the subscriptions an automatic update held)
GATE_LOGGED_OUT = "{label}已经没有登录：登录前暂停的 {k} 个任务照常继续（不带登录）"
# (v0.13 regression check) the gate ends at a start because the login cannot be used now (a deleted export, a
# cookies.txt on a drive not connected yet): what starts once it can be used again takes it
GATE_LOGIN_GONE = "{label}的登录现在用不了：登录前暂停的 {k} 个任务照常继续（开始时登录还用不了的不带登录）"
# (v0.13 regression check) 「重试失败」 of tasks that ran without the login, while the login's first-test choice waits
GATE_RETRY_WAIT = "{k} 个{label}任务等通知栏里的选择（刚保存了登录）"
GATE_RETRY_SUBS = "{k} 个{label}任务跟着暂停的订阅等着（在「订阅」窗口点「恢复登录前暂停的订阅」继续）"
# the gates that wait for the choice survive a restart (also one that paused no task); v0.12 never reads the file
GATE_FILE = "first_login_gate.json"

GATE_FORMAT = "cozone-first-login-gate"
GATE_VERSION = 1


class _Batch:
    """One automatic (timer) or tray batch of subscription tasks (v0.12): settled on its own once none of its tasks
    is unfinished."""
    __slots__ = ("ids", "subs", "held", "held_loud", "tray", "login_alerted", "login_seen")

    def __init__(self, ids, subs: int = 0, held: dict | None = None, tray: bool = False, held_loud=()):
        self.ids: set[str] = set(ids)
        self.subs = int(subs)                    # subscriptions of the update (the notice's 「N 个订阅」)
        self.held = dict(held or {})             # platform -> subscriptions skipped for a verification hold
        self.held_loud = set(held_loud)          # ... of those, platforms with a subscription whose 通知 is on
        self.tray = bool(tray)                   # 托盘「立即更新全部订阅」: always one result balloon
        self.login_alerted = False               # the batch's 需要登录 alert was told (通知 on)
        self.login_seen: set[str] = set()        # tasks whose 需要登录 was looked at (a change event comes twice)


def _label(platform: str) -> str:
    try:
        return PLATFORM_LABELS[Platform(platform)]
    except ValueError:
        return platform


def _claimed_folder(folders: list[str], key: str, folder_keys) -> str | None:
    """``accounts.find_folder``'s answer from a scan done once (``_claims``): of the folders listing ``key``, the most
    recently written one - read again from disk, so a stale index never points elsewhere."""
    def mtime(p: str) -> int:
        try:
            return os.stat(p).st_mtime_ns
        except OSError:
            return 0
    if not folders:
        return None
    best = max(folders, key=mtime)
    try:
        return best if key in (folder_keys(best) or ()) else None
    except OSError:
        return None


def _when(ts: float, now: float) -> str:
    """'14:00' today, else '11-04 14:00'."""
    same = time.localtime(ts)[:3] == time.localtime(now)[:3]
    return time.strftime("%H:%M" if same else "%m-%d %H:%M", time.localtime(ts))


def _same_key(failing, held) -> str:
    """History key of a batch notice without news: the same failing subscriptions / kinds and held platforms
    give the same key (one merged entry)."""
    parts = sorted(f"{sub_key(t.spec.url)}={g}" for t, g in failing) + sorted(f"held={p}" for p in held or ())
    return "auto:same:" + hashlib.sha1("\n".join(parts).encode("utf-8")).hexdigest()[:12]


def fail_group(st: TaskState | None) -> str:
    """'' when the task ended fine, else the batch notice group: rate_limited / need_login / need_verify /
    local (v0.12: this machine's problem) / other.  A DONE run counts when it hit a login problem half-way or has
    failed files (「部分失败」)."""
    if st is None:
        return ""
    if st.status in (FAILED, NEED_LOGIN, NEED_VERIFY):
        kind = st.error_kind or {NEED_LOGIN: "need_login", NEED_VERIFY: "need_verify"}.get(st.status, "")
    elif st.status == DONE and st.error_kind in ("need_login", "need_verify"):
        kind = st.error_kind
    elif st.status == DONE and st.fail > 0:
        kind = "other"
    else:
        return ""
    return kind if kind in ("rate_limited", "need_login", "need_verify", "local") else "other"


def partial_of(st: TaskState) -> tuple[str, str]:
    """``(error kind, text)`` when a DONE run is a 「部分失败」, else ``("", "")``."""
    if st.error_kind == "need_login":
        return "need_login", PARTIAL_LOGIN.format(ok=st.ok_run)
    if st.error_kind == "need_verify":
        return "need_verify", PARTIAL_VERIFY.format(ok=st.ok_run)
    if getattr(st, "incomplete", False):
        return "incomplete", PARTIAL_INCOMPLETE.format(ok=st.ok_run)
    if st.fail > 0:
        return "partial", PARTIAL_FILES.format(fail=st.fail, ok=st.ok_run)
    return "", ""


def effective_text(opts) -> str:
    """'图片和视频 · 原画 · 全部' (+ ' · 存文案'): what a subscription update would download."""
    img, vid = bool(getattr(opts, "images", True)), bool(getattr(opts, "videos", True))
    parts = ["图片和视频" if img and vid else ("仅图片" if img else "仅视频")]
    q = quality_label(getattr(opts, "max_height", 0) or 0)
    if q:
        parts.append(q)
    n = getattr(opts, "max_items", None)
    parts.append(f"最多 {n} 条" if n else "全部")
    if getattr(opts, "captions", False):
        parts.append("存文案")
    return " · ".join(parts)


class SubscriptionsMixin:
    """Subscription updates (toolbar, tray, timer) and the per-subscription run records."""

    # ================================================================ automatic subscription updates
    def _now(self) -> float:
        """The window's clock (tests set ``_clock`` to a fake one)."""
        clock = getattr(self, "_clock", None)
        if clock is not None:
            try:
                return float(clock())
            except Exception:  # noqa: BLE001 - a broken test clock
                pass
        return time.time()

    @staticmethod
    def _global_interval(hours: int) -> float:
        interval = float(hours) * 3600
        try:  # soak / test hook: shorten the interval without changing the saved setting
            interval = float(os.environ.get("OG_SUB_INTERVAL_SEC") or interval)
        except ValueError:
            pass
        return interval

    def _next_check_at(self, sub: Subscription, hours: int) -> float:
        """When ``sub`` is next due: its own interval after its last check / run, else the global interval after
        the last automatic batch (v0.11)."""
        own = int(getattr(sub, "interval_hours", 0) or 0)
        if own > 0:
            return max(float(sub.last_check or 0.0), float(sub.last_run or 0.0)) + own * 3600
        return float(self.s.sub_last_auto_run or 0.0) + hours * 3600

    def _auto_update_tick(self, now: float | None = None) -> bool:
        """Every minute: queue the subscriptions that are due (v0.12: each follows the global interval or its own;
        paused ones never; the global switch 0 = 关闭 turns every automatic update off), then the open 订阅 window's
        下次检查 cells follow.  Returns True if it queued an update.  v0.13: a first-login gate that waited comes back
        here at the latest (``_gate_recover``; normally the start's first status update did it already)."""
        if getattr(self.subs, "read_only", False):
            return False
        try:
            self._gate_recover()
        except Exception:  # noqa: BLE001 - a hint only
            _log.exception("小号把关的通知没能恢复")
        try:
            return self._queue_due_subscriptions(now)
        finally:
            dlg = getattr(self, "_subs_dlg", None)
            if dlg is not None:
                try:
                    dlg.refresh_schedule()
                except Exception:  # noqa: BLE001 - a display hint only
                    pass

    def _queue_due_subscriptions(self, now: float | None = None) -> bool:
        if getattr(self.subs, "read_only", False):
            return False
        hours = int(self.s.sub_auto_hours or 0)
        if hours <= 0 or not len(self.subs):
            return False
        now = self._now() if now is None else now
        global_due = now - float(self.s.sub_last_auto_run or 0.0) >= self._global_interval(hours)
        due = [s for s in self.subs.items if not s.paused and (
            now >= self._next_check_at(s, hours) if s.interval_hours > 0 else global_due)]
        if global_due:
            self.s.sub_last_auto_run = now
            try:
                self.s.save()
            except Exception:  # noqa: BLE001
                pass
        if not due:
            return False
        for s in due:
            s.last_check = now
        self.subs.save()
        self.update_subscriptions(due, auto=True)
        self._update_status()
        return True

    def _auto_run_text(self, now: float | None = None) -> str:
        """'下次订阅自动更新 …' for the status bar / subscriptions dialog; '' when the feature is off (or every
        subscription is paused).  v0.13 integration: a start that restored the task list brought back a first-login gate
        that waited already (``_restore_tasks`` holds the queue until ``_gate_recover`` ran); without a task list the
        first call - the status bar's at the start - does it (once), before 「继续队列」 can start anything."""
        if getattr(self.subs, "read_only", False):
            return "订阅列表只读：本次不自动更新，解除占用并重新打开后再试"
        self._gate_recover()
        hours = int(self.s.sub_auto_hours or 0)
        if hours <= 0 or not len(self.subs):
            return ""
        active = [s for s in self.subs.items if not s.paused]
        if not active:
            return ""
        now = self._now() if now is None else now
        nxt = min(self._next_check_at(s, hours) for s in active)
        if nxt <= now:
            return "订阅自动更新：即将开始"
        return "下次订阅自动更新 " + _when(nxt, now)

    def _sub_schedule(self, sub: Subscription, now: float | None = None, with_when: bool = False) -> tuple:
        """The 订阅 window's 下次检查 cell and its tooltip for ``sub``; ``with_when``: also when that is (the column's
        sort key: +inf for 已暂停 / 不自动更新)."""
        now = self._now() if now is None else now
        hours = int(self.s.sub_auto_hours or 0)
        if sub.interval_hours > 0:
            cycle = sub.interval_text
        else:
            cycle = f"跟随全局（每 {hours} 小时）" if hours > 0 else "跟随全局（自动更新已关闭）"
        tip = [f"检查周期：{cycle}"]
        when = float("inf")
        if sub.paused:
            text = "已暂停"
            tip.append("已暂停：不参加自动更新、托盘「立即更新全部订阅」和「全部更新」，右键「更新」和「更新选中」照常可用")
        elif hours <= 0:
            text = "不自动更新"
            tip.append("设置里的「订阅自动更新间隔」是「关闭」：只在手动更新时检查")
        else:
            nxt = self._next_check_at(sub, hours)
            if sub_backoff_active(sub, now):
                nxt = max(nxt, float(sub.last_run or 0.0) + backoff_seconds(sub))
                tip.append("连续失败，暂缓重试")
            when = nxt
            text = "即将" if nxt <= now else _when(nxt, now)
            tip.append(f"下次检查：{text}" + ("（已经到了：一分钟内检查）" if nxt <= now else ""))
        if sub.notify:
            tip.append("通知：开")
        else:
            text += " · 不通知"
            tip.append("通知：关（不弹托盘气泡，通知历史里仍会记录）")
        return (text, "\n".join(tip), when) if with_when else (text, "\n".join(tip))

    # ---------------------------------------------------------------- batches (v0.12: each settles on its own)
    def _batch_list(self) -> list:
        b = getattr(self, "_batches", None)
        if b is None:
            b = self._batches = []
        return b

    def _sync_batch_view(self) -> None:
        """``_batch_ids_view``: a frozen copy the scheduler thread reads (``_note_new_work``)."""
        self._batch_ids_view = frozenset().union(*[b.ids for b in self._batch_list()])

    @property
    def _auto_batch(self) -> set:
        """Compatibility view (the v0.11 name): the task ids of every batch not settled yet."""
        return set().union(*[b.ids for b in self._batch_list()])

    @_auto_batch.setter
    def _auto_batch(self, ids) -> None:
        """Assigning keeps only these ids in the unsettled batches (``mw_tasks._forget``: ``self._auto_batch -=
        ids``); ids in no batch yet form a new one; an empty set drops every batch (no notice)."""
        ids = set(ids or ())
        batches = self._batch_list()
        known: set = set()
        for b in batches:
            known |= b.ids
            b.ids &= ids
        if not ids:
            batches.clear()
        elif ids - known:
            batches.append(_Batch(ids - known, len(ids - known)))
        self._sync_batch_view()

    @property
    def _auto_batch_subs(self) -> int:
        b = self._batch_list()
        return b[-1].subs if b else 0

    @_auto_batch_subs.setter
    def _auto_batch_subs(self, n) -> None:
        b = self._batch_list()
        if b:
            b[-1].subs = int(n or 0)

    def _batch_of(self, task_id: str) -> _Batch | None:
        return next((b for b in self._batch_list() if task_id in b.ids), None)

    def _check_auto_batch(self, st: TaskState) -> None:
        """When every task of a batch has finished, tell the user (``_finish_auto_batch``).  With new posts the
        balloon says how many and a click on it opens 已下载内容 on 新内容 (``_tray_route``); with failed
        subscriptions (v0.11) the notice counts them by kind and a click opens the 订阅 window on 只看失败."""
        if st.id not in getattr(self, "_batch_ids_view", frozenset()) or st.unfinished:
            return
        reported = getattr(self, "_subscription_login_reported", None)
        if callable(reported):
            reported(st)
        self._auto_login_alert(st, self._batch_of(st.id))
        self._finish_auto_batch()

    def _finish_auto_batch(self) -> None:
        """Settle every batch none of whose tasks is unfinished any more, each on its own; also called when the user
        deleted (or the archive took) batch tasks (``_forget``): the last pending one may be gone."""
        batches = self._batch_list()
        for b in list(batches):
            tasks = [self.sched.tasks.get(i) for i in b.ids]
            if not any(t is not None for t in tasks):
                batches.remove(b)                          # nothing of it is left to report on
                continue
            if any(t is not None and t.unfinished for t in tasks):
                continue
            batches.remove(b)
            self._sync_batch_view()
            try:
                self._settle_batch(b, [t for t in tasks if t is not None])
            except Exception:  # noqa: BLE001 - one batch's notice must never break the others
                _log.exception("订阅更新的批次通知失败")
        self._sync_batch_view()

    def _settle_batch(self, b: _Batch, tasks: list[TaskState]) -> None:
        """The notice of one finished batch.  A balloon pops for new works, a new / changed problem, an old one
        not reminded today, or always for the tray's own update; never for subscriptions with 通知 off.  A
        subscription stopped by this machine's problem (kind local) is no failure: a clause of its own, not counted
        by 「查看失败的订阅」 / 只看失败, and no balloon for it (its local:… notice tells it)."""
        now = self._now()
        new_files = sum(int(t.ok_run or 0) for t in tasks)      # (also what an attempt before a wait saved)
        by_task = self._take_new_works_by(b.ids)
        works = len(set().union(*by_task.values())) if by_task else 0
        groups: dict[str, int] = {}
        failing: list[tuple[TaskState, str]] = []
        for t in tasks:
            g = fail_group(t)
            if g:
                groups[g] = groups.get(g, 0) + 1
                failing.append((t, g))
        n_local = groups.pop("local", 0)
        n_fail = len(failing) - n_local                  # real failures of the subscriptions
        held = b.held
        if not (works or new_files or failing or held):
            self._quiet_batch(b, now, len(tasks))
            return
        subs = {t.id: self.subs.find(t.spec.url) for t in tasks}

        def loud(t: TaskState) -> bool:
            s = subs.get(t.id)
            return s is None or bool(s.notify)

        pop = b.tray or any(loud(t) and (t.ok_run > 0 or by_task.get(t.id)) for t in tasks)
        pop = pop or any(loud(t) and self._problem_due(t, g, now) for t, g in failing)
        pop = pop or any(self._held_due(p, now) for p in b.held_loud)
        if pop:                                           # these problems have been told today
            for t, g in failing:
                if loud(t):
                    self._mark_problem(t, g, now)
            for p in b.held_loud:
                self._notify_policy().mark(f"verify:{p}", self._hold_sig(p), now)
            self.subs.save()
        text = (AUTO_DONE_NEW.format(subs=b.subs, files=new_files, works=works) if works
                else AUTO_DONE.format(subs=b.subs, files=new_files))
        parts = "、".join(f"{label} {groups[k]}" for k, label in FAIL_GROUPS if groups.get(k))
        if n_fail:
            text += AUTO_FAILED.format(n=n_fail, parts=parts)
        if n_local:
            text += AUTO_LOCAL.format(n=n_local)
        text += self._held_text(held)
        verify = self._verify_actions(held)
        # the same problems batch after batch are one entry in the history (news are never merged)
        key = "" if (works or new_files) else _same_key(failing, held)
        if not n_fail:
            level = "warn" if n_local else "info"
            if not works:
                self.notify(text, level=level, actions=verify or None, key=key)
                if pop:
                    self._tray_message("COZONE", text)
                return
            self.notify(text, level=level, actions=[(ACTION_NEW, self._open_library_new)] + verify)
            if pop:
                self._tray_message(AUTO_NEW_TITLE, AUTO_NEW_BALLOON.format(subs=b.subs, files=new_files, works=works))
                if self.s.tray_notify:                  # a balloon is up (托盘气泡提示 on): its click opens 新内容
                    self._tray_route = TRAY_ROUTE_NEW   # (set after it: _tray_message resets the route)
            return
        actions = [(ACTION_FAILED, self._open_failed_subscriptions)]
        if works:
            actions.append((ACTION_NEW, self._open_library_new))
        self.notify(text, level="warn", actions=actions + verify, key=key)
        if pop:
            new = f"，{works} 条新作品" if works else ""
            self._tray_message(AUTO_FAIL_TITLE, AUTO_FAIL_BALLOON.format(subs=b.subs, n=n_fail, parts=parts, new=new))
            if self.s.tray_notify:
                self._tray_route = TRAY_ROUTE_SUBS_FAILED

    def _quiet_batch(self, b: _Batch, now: float, checked: int = 0) -> None:
        """A batch without anything new: the tray's own update says so in its one balloon (``checked``: the
        subscriptions it really ran, not the ones skipped as already queued / backed off); an automatic one pops
        none and counts into the day's merged history line 「当天自动更新 N 批，均无新内容」."""
        if b.tray:
            n = int(checked or b.subs)
            self.notify(TRAY_QUIET.format(subs=n))
            self._tray_message(TRAY_DONE_TITLE, TRAY_QUIET_BALLOON.format(subs=n))
            return
        try:
            n = self._notify_policy().bump(QUIET_KEY, now)
        except Exception:  # noqa: BLE001
            n = 1
        self.notify(AUTO_QUIET.format(n=n), key=f"{QUIET_KEY}:{day_of(now)}", counted=False)

    # ---------------------------------------------------------------- which problems are worth a balloon
    def _platform_problem(self, platform: str, group: str) -> tuple[str, str]:
        """(notify key, sig) of a problem of the whole platform: 需要登录 / 需要验证 ('' = per subscription)."""
        if group == "need_login":
            return f"login:{platform}", ""
        if group == "need_verify":
            return f"verify:{platform}", self._hold_sig(platform)
        return "", ""

    def _problem_due(self, st: TaskState, group: str, now: float) -> bool:
        """Is the problem ``group`` of the subscription of ``st`` new / changed or not reminded today?  本机问题
        never is: its own notices (local:… keys) tell it."""
        if group == "local":
            return False
        key, sig = self._platform_problem(st.spec.platform, group)
        if key:
            try:
                return self._notify_policy().due(key, sig, now)
            except Exception:  # noqa: BLE001
                return True
        sub = self.subs.find(st.spec.url)
        return True if sub is None else problem_due(sub.alert_kind, sub.alert_at, group, now)

    def _mark_problem(self, st: TaskState, group: str, now: float) -> None:
        """Remember that the problem was told now (the subscription's own state is saved by the caller)."""
        if group == "local":
            return
        key, sig = self._platform_problem(st.spec.platform, group)
        if key:
            try:
                self._notify_policy().mark(key, sig, now)
            except Exception:  # noqa: BLE001
                pass
            return
        sub = self.subs.find(st.spec.url)
        if sub is not None:
            sub.alert_kind, sub.alert_at = group, now

    def _held_due(self, platform: str, now: float) -> bool:
        try:
            return self._notify_policy().due(f"verify:{platform}", self._hold_sig(platform), now)
        except Exception:  # noqa: BLE001
            return True

    def _forget_login_reminders(self, platforms) -> None:
        """The saved login of these platforms changed (logged in again, logged out, another cookies.txt): their
        需要登录 / 登录即将过期 are new problems again, so the next one pops at once, also the same day.  v0.13: a first
        login of 抖音 / 小红书 runs the 小号 gate first (``_gate_check``) - synchronously, before the caller
        (``_refresh_queued_specs``) gives the queued tasks the new login and pokes the scheduler."""
        try:
            self._gate_check(platforms)
        except Exception:  # noqa: BLE001 - the reminders below are forgotten all the same
            _log.exception("小号把关失败")
        try:
            pol = self._notify_policy()
            for p in platforms:
                for key in (f"login:{p}", f"expiry:{p}"):
                    pol.forget(key)
                    pol.forget(f"{key}:bar")          # (the once-a-day of the bar, ``_login_expiry_items``)
        except Exception:  # noqa: BLE001 - a reminder state is never worth an error
            _log.exception("登录提醒状态没能更新")

    # ================================================================ v0.13: 小号把关 (a first 抖音 / 小红书 login)
    def _note_gate_logins(self) -> None:
        """At start-up: which of 抖音 / 小红书 carry a login now (``_gate_check`` compares the next change with it)."""
        self._gate_logged = {p: self._login_in_use(p) for p in GATE_PLATFORMS}

    def _login_in_use(self, platform: str) -> bool:
        """Tasks of ``platform`` started now would send a login (``Settings.cookie_spec``)."""
        try:
            return bool(self.s.cookie_spec(platform))
        except Exception:  # noqa: BLE001
            return False

    def _gate_seen(self, platform: str, logged: bool) -> None:
        seen = getattr(self, "_gate_logged", None)
        if isinstance(seen, dict):
            seen[platform] = bool(logged)

    def _gates(self) -> dict:
        """``{platform: {"tasks": ids the gate paused, "subs": keys of the subscriptions it counted, "held": keys of
        those an automatic update held meanwhile, "at": when}}`` while its notice waits for 「先暂停这些订阅」 /
        「照常更新」 (v0.13 integration: kept on disk too, ``_gate_save``)."""
        g = getattr(self, "_gate_state", None)
        if g is None:
            g = self._gate_state = {}
        return g

    def _gate_save(self) -> None:
        """The gates that wait for the choice, in ``GATE_FILE`` of the app folder (platform, the subscriptions it
        counted, those held, when; atomic), so a restart before the choice keeps them - also one that paused no task.
        Called on every change; no gate left: the file goes (our own bookkeeping file).  v0.12 never reads it."""
        self._gate_recover()                     # (a gate recorded by the last start is merged in first)
        gates = {p: {"at": float(g.get("at") or 0.0), "subs": [str(k) for k in g.get("subs", ())],
                     "held": sorted(str(k) for k in g.get("held", ()))}
                 for p, g in sorted(self._gates().items()) if p in GATE_PLATFORMS}
        text = json.dumps({"format": GATE_FORMAT, "version": GATE_VERSION, "gates": gates},
                          ensure_ascii=False) if gates else ""
        if text == getattr(self, "_gate_saved", None):
            return
        f = app_dir() / GATE_FILE
        try:
            if text:
                atomic_write_text(f, text)
            else:
                f.unlink(missing_ok=True)
        except OSError:
            _log.warning("小号把关的记录没能写入 %s", f, exc_info=True)
            return
        self._gate_saved = text

    @staticmethod
    def _gate_load() -> dict:
        """``{platform: {"at", "subs", "held"}}`` as ``_gate_save`` wrote it; a damaged or unknown file is ignored."""
        try:
            d = json.loads((app_dir() / GATE_FILE).read_text("utf-8"))
        except (OSError, ValueError):
            return {}
        if not (isinstance(d, dict) and d.get("format") in (GATE_FORMAT, legacy_schema(GATE_FORMAT))
                and d.get("version") == GATE_VERSION
                and isinstance(d.get("gates"), dict)):
            return {}
        out: dict = {}
        for p, g in d["gates"].items():
            subs, held = (g.get("subs"), g.get("held", [])) if isinstance(g, dict) else (None, None)
            if p not in GATE_PLATFORMS or not isinstance(subs, list) or not isinstance(held, list):
                continue
            try:
                at = float(g.get("at") or 0.0)
            except (TypeError, ValueError):
                at = 0.0
            out[p] = {"at": at, "subs": [k for k in subs if isinstance(k, str) and k],
                      "held": {k for k in held if isinstance(k, str) and k}}
        return out

    @staticmethod
    def _gate_key(platform: str) -> str:
        return f"verify:first-login:{platform}"     # (an important key: it stays until the user chose)

    def _first_login_gate(self, platform: str, how: str = "export"):
        """Called by login_dialog right before it writes a login of ``platform``: the login window's export (``how``
        "export", which tasks use in the 自动 cookie mode only), a picked cookies.txt ("file": also Cookie 状态), the
        browser's cookies ("browser") or 设置 switching to 自动 with a login export there ("auto").  A first login of
        抖音 / 小红书 (none in use now) runs the gate before anything is written, so no queued task starts with it
        while the window is still open.  Returns an undo for a write that failed, else None."""
        if platform not in GATE_PLATFORMS:
            return None
        if self._login_in_use(platform):
            self._gate_seen(platform, True)
            return None
        if how == "export" and self.s.cookie_choice(platform).mode != "auto":
            return None                              # (that export is not what the tasks send)
        ids = self._run_gate(platform)
        self._gate_seen(platform, True)
        return lambda: self._gate_undo(platform, ids)

    def _gate_check(self, platforms) -> None:
        """The saved login of ``platforms`` changed (``_forget_login_reminders``): 抖音 / 小红书 that carry a login now
        and did not at the last look (start-up, or the last change) run the gate - one the login window saved has run
        it already.  A state not looked at yet (no start-up snapshot) never runs it.  v0.13 integration: a platform
        whose login is gone again (退出登录, 设置 → 不使用) while its gate waits drops the gate (``_gate_logout``)."""
        seen = getattr(self, "_gate_logged", None)
        if not isinstance(seen, dict):
            return
        self._gate_recover()
        for p in platforms or ():
            if p not in GATE_PLATFORMS:
                continue
            had, has = seen.get(p), self._login_in_use(p)
            seen[p] = has
            if has and had is False:
                self._run_gate(p)
            elif not has and p in self._gates():
                self._gate_logout(p)

    def _gate_logout(self, platform: str) -> int:
        """The login a waiting gate was for is gone: no 小号 to hold back for, so the tasks it paused go on as they
        were queued (without a login), the notice and the record go.  Returns how many tasks went on."""
        k = sum(1 for t in self._gate_tasks(platform) if self.sched.resume(t.id))
        self._gates().pop(platform, None)
        self._gate_unwatch(platform)
        self._gate_save()
        if k:
            self.notify(GATE_LOGGED_OUT.format(label=_label(platform), k=k), title=GATE_TITLE,
                        key=self._gate_key(platform), timeout_ms=8000, counted=False)
        else:
            self._drop_gate_notice(platform)
        return k

    def _run_gate(self, platform: str) -> list[str]:
        """Pause the platform's queued profile / collection tasks (subscription or pasted; a running one finishes as it
        started, without the login) and tell the user; returns the ids paused now.  No subscription and no task of the
        platform: nothing is said."""
        self._gate_recover()                     # (a gate the last start recorded first: the record keeps both)
        subs = [s.key for s in self.subs.items if s.platform == platform and not s.paused]
        ids = self._gate_hold(platform, GATE_TASK_WAIT if subs else GATE_TASK_GO)
        g = self._gates().setdefault(platform, {"tasks": set(), "subs": [], "held": set(), "at": self._now()})
        g["tasks"] |= set(ids)
        g["subs"] = subs
        self._gate_notice(platform)
        self._gate_save()
        return ids

    def _gate_hold(self, platform: str, note: str | None = None) -> list[str]:
        """Pause the platform's queued profile / collection tasks (``note``, default ``_gate_wait_note``) and watch its
        running ones (``_gate_watched``); returns the ids paused now."""
        note = note or self._gate_wait_note(platform)
        ids, running = [], set()
        for st in list(self.sched.tasks.values()):
            if st.spec.platform != platform or (st.resolved_kind or st.spec.kind) not in GATE_KINDS:
                continue
            if st.status == RUNNING:
                running.add(st.id)               # (watched: queued again, it would start with the login, _gate_watch)
            elif st.status == QUEUED and self._gate_pause(st):
                st.message = note
                ids.append(st.id)
                self._task_changed(st)
        self._gate_watched().update(dict.fromkeys(running, GATE_TASK_WAIT))
        return ids

    def _gate_pause(self, st: TaskState) -> bool:
        """Pause a queued task for the gate.  (v0.13 regression check) One the automatic extractor update parked
        (``AUTO_UPDATE_NOTE``) is an ordinary task then (``Scheduler.unpark``): the update's end no longer re-queues it
        - else 「照常更新」 during the update, or a restart, made its next failure with the old extractor final."""
        parked = str(st.message or "") == AUTO_UPDATE_NOTE
        if not self.sched.pause(st.id):
            return False
        if parked:
            self.sched.unpark(st.id)
        return True

    def _gate_wait_note(self, platform: str) -> str:
        """(v0.13 final review) The note of a task held for the platform's notice names only the buttons the notice
        has: one that counts no subscription (only pasted tasks) offers 「照常更新」 alone (``GATE_TASK_GO``)."""
        g = self._gates().get(platform)
        if g is None:
            subs = any(s.platform == platform and not s.paused for s in self.subs.items)
        else:
            subs = any(self.subs.get(k) is not None for k in g.get("subs", ()))
        return GATE_TASK_WAIT if subs else GATE_TASK_GO

    def _task_changed(self, st: TaskState) -> None:
        try:
            self.sched.on_change(st)
        except Exception:  # noqa: BLE001 - a row refresh only
            pass

    def _gate_watched(self) -> dict:
        """(integration) ``{task id: the note it gets when held}``: profile / collection tasks that ran when their
        platform's gate ran (they started without the login).  Queued again before the user let the paused tasks go
        (an automatic retry, the watchdog, a wait for this machine) they would start with the login: ``_gate_watch``
        holds them like the paused ones - for the notice (GATE_TASK_WAIT), or after 「先暂停这些订阅」 like its
        tasks."""
        w = getattr(self, "_gate_watch_ids", None)
        if w is None:
            w = self._gate_watch_ids = {}
        return w

    def _gate_unwatch(self, platform: str, keep=None) -> None:
        """The user let ``platform``'s paused tasks go (or no login is left): its running ones are not held any more;
        ``keep(task, note)`` -> True keeps one."""
        watched = self._gate_watched()
        for i, note in list(watched.items()):
            t = self.sched.tasks.get(i)
            if t is None or (t.spec.platform == platform and not (keep is not None and keep(t, note))):
                watched.pop(i, None)

    def _gate_watch(self, st: TaskState) -> None:
        """Every change event of a task comes here (cheap): a watched task queued again is paused with its note; one
        that ended as it started is forgotten.  v0.13 final review: so is a task the scheduler parked for its automatic
        extractor update that would start with the 小号 once it is queued again (``_gate_parked``)."""
        watched = getattr(self, "_gate_watch_ids", None)
        note = watched.get(st.id) if watched else None
        if note is None:
            note = self._gate_parked(st)
            if note is None:
                return
        if st.status == QUEUED and self._gate_pause(st):
            if watched:
                watched.pop(st.id, None)
            if note != GATE_TASK_WAIT:
                st.message = note
                self._task_changed(st)
                return
            p = st.spec.platform
            fresh = p not in self._gates()
            g = self._gates().setdefault(p, {"tasks": set(), "subs": [], "held": set(), "at": self._now()})
            g["tasks"].add(st.id)
            st.message = self._gate_wait_note(p)
            self._task_changed(st)
            got, bar = self._gate_text(p), getattr(self, "notices", None)
            if fresh or (got is not None and g.get("form") != len(got[1])):
                # (nothing else was counted: the notice comes now - v0.13 regression check: also when its form
                # changed, e.g. every subscription it counted was deleted: its buttons and the tasks' notes follow)
                self._gate_notice(p, got)
                self._gate_save()
            elif got is not None and bar is not None:   # (K + 1: the notice says so, its buttons and place stay)
                bar.retext(self._gate_key(p), got[0], title=GATE_TITLE)
        elif not st.unfinished and watched:
            watched.pop(st.id, None)

    def _gate_parked(self, st: TaskState) -> str | None:
        """(v0.13 final review) A profile / collection task of 抖音 / 小红书 that the scheduler parked for its automatic
        extractor update (平台多次失败: QUEUED with AUTO_UPDATE_NOTE) after it ran without the login: queued again once
        the update ends, it would start with the 小号 - while the platform's first-login notice waits, or after
        「先暂停这些订阅」 paused its subscription.  The note it is held with then (GATE_TASK_WAIT: for the notice),
        else None.  Held at the park (it waits there up to 2 h); one this window only sees re-queued (the update ended
        at once: 「内核…，重新排队」) is held too while it has not started yet."""
        p, msg = st.spec.platform, str(st.message or "")
        parked = msg == AUTO_UPDATE_NOTE or (st.auto_updated and msg.startswith("内核") and msg.endswith("，重新排队"))
        if (st.status != QUEUED or not parked or p not in GATE_PLATFORMS
                or (st.resolved_kind or st.spec.kind) not in GATE_KINDS or not self._login_in_use(p)):
            return None
        ran = float(st.started or 0.0)
        anon = not login_guard.carries_login(st.spec)
        g = self._gates().get(p)
        if g is not None:
            return GATE_TASK_WAIT if (anon or ran < float(g.get("at") or 0.0)) else None
        sub = self.subs.find(st.spec.url)
        if sub is not None and sub.paused and sub.login_paused:
            return GATE_TASK_SUBS if (anon or ran < float(sub.login_paused)) else None
        return None

    def _gate_retry_note(self, st: TaskState) -> str | None:
        """(v0.13 regression check) 「重试失败」 (toolbar / 更多 →「重试全部失败」 - every failed task at once) of a
        抖音 / 小红书 profile / collection task that last ran without the login while the login is in use now: queued
        again it would start with the 小号 - while the platform's first-login notice waits, or after 「先暂停这些订阅」
        paused its subscription.  The note it waits with then (``Scheduler.retry`` ``hold``), else None.  The single
        右键「重试」 and 「登录…后重试」 stay the user's call."""
        p = st.spec.platform
        if (p not in GATE_PLATFORMS or (st.resolved_kind or st.spec.kind) not in GATE_KINDS
                or login_guard.carries_login(st.spec) or not self._login_in_use(p)):
            return None
        if p in self._gates():
            return self._gate_wait_note(p)
        sub = self.subs.find(st.spec.url)
        return GATE_TASK_SUBS if sub is not None and sub.paused and sub.login_paused else None

    def _gate_retry_held(self, held: list[TaskState]) -> str:
        """The tasks 「重试失败」 held (``_gate_retry_note``): those of a waiting notice join its tasks (counted, the
        notice keeps its buttons); returns what to say ('' when none)."""
        waits: dict[str, int] = {}
        subs: dict[str, int] = {}
        for t in held:
            p = t.spec.platform
            if str(t.message or "") in GATE_WAIT_NOTES and p in self._gates():
                self._gates()[p].setdefault("tasks", set()).add(t.id)
                waits[p] = waits.get(p, 0) + 1
            else:
                subs[p] = subs.get(p, 0) + 1
        for p in waits:
            self._gate_notice(p)                     # (K + n)
        return "；".join([GATE_RETRY_WAIT.format(k=k, label=_label(p)) for p, k in waits.items()]
                        + [GATE_RETRY_SUBS.format(k=k, label=_label(p)) for p, k in subs.items()])

    def _gate_tasks(self, platform: str) -> list[TaskState]:
        """The tasks the platform's gate paused that still wait for the choice."""
        ids = (self._gates().get(platform) or {}).get("tasks", ())
        return [t for t in (self.sched.tasks.get(i) for i in ids)
                if t is not None and t.status == PAUSED and str(t.message or "").startswith(GATE_NOTE)]

    def _gate_waits(self, platform: str) -> bool:
        """The platform's gate still has something to choose for - a subscription it counted (paused by hand or not),
        a task it paused: ``_gate_text`` is not None (without its estimate's folder scan)."""
        g = self._gates().get(platform) or {}
        return any(self.subs.get(k) is not None for k in g.get("subs", ())) or bool(self._gate_tasks(platform))

    def _gate_text(self, platform: str):
        """``(text, actions)`` of the platform's gate notice; None once it counts no subscription and no task."""
        g = self._gates().get(platform) or {}
        subs = [s for s in (self.subs.get(k) for k in g.get("subs", ())) if s is not None]
        n, k = len(subs), len(self._gate_tasks(platform))
        if not (n or k):
            return None
        label = _label(platform)
        go = (ACTION_GATE_GO, lambda p=platform: self._gate_go(p))
        if n:
            m = self._gate_scans(platform, subs)
            text = (GATE_HEAD.format(label=label, n=n) + (GATE_PAUSED.format(k=k) if k else "")
                    + (GATE_SCANS.format(m=m) if m else ""))
            return text, [(ACTION_GATE_PAUSE, lambda p=platform: self._gate_pause_subs(p)), go]
        return GATE_ONLY_TASKS.format(label=label, k=k), [go]

    def _gate_notice(self, platform: str, got=None) -> None:
        got = got or self._gate_text(platform)
        if got is None:
            if self._gates().pop(platform, None) is not None:
                self._gate_save()
            self._drop_gate_notice(platform)         # (nothing left to choose for)
            return
        note = self._gate_wait_note(platform)        # (the tasks' note names the buttons this notice has)
        for t in self._gate_tasks(platform):
            if t.message in GATE_WAIT_NOTES and t.message != note:
                t.message = note
                self._task_changed(t)
        g = self._gates().get(platform)
        if g is not None:
            g["form"] = len(got[1])                  # (with subscriptions: two buttons; tasks only: one - _gate_watch)
        self.notify(got[0], title=GATE_TITLE, level="warn", actions=got[1], key=self._gate_key(platform))

    def _drop_gate_notice(self, platform: str) -> None:
        drop = getattr(getattr(self, "notices", None), "drop", None)
        if callable(drop):
            drop(self._gate_key(platform))

    def _gate_remind(self, platform: str) -> None:
        """An automatic update of ``platform`` waits for its gate: a notice closed with ✕ meanwhile comes back with
        its two buttons (else nothing but a restart could end the wait); one still on the bar or waiting underneath
        another important notice stays as it is."""
        got = self._gate_text(platform)
        bar = getattr(self, "notices", None)
        if got is not None and bar is not None and (self._gate_key(platform) in getattr(bar, "held_keys", ())
                                                    or getattr(bar, "sticky", "") == f"{GATE_TITLE}：{got[0]}"):
            return
        self._gate_notice(platform, got)

    def _gate_scans(self, platform: str, subs: list[Subscription]) -> int:
        """About how many of ``subs`` the login makes scan everything once: 抖音 profiles whose author folder records
        the anonymous limit (``cap``; folders known from the library, the account record or the automatic name), 小红书
        profiles whose last run needed a login.  An estimate."""
        if platform == "xiaohongshu":
            return sum(1 for s in subs if s.kind == LinkKind.PROFILE.value and s.last_error_kind == "need_login")
        from ..engines.common import CAP, IncompleteMarker

        def capped(folder: str) -> bool:
            try:
                st = IncompleteMarker(folder).read()
            except Exception:  # noqa: BLE001
                return False
            return st.get("kind") == CAP or bool(st.get("cap"))

        profiles = [s for s in subs if s.kind == LinkKind.PROFILE.value]
        claims = self._claims(platform) if profiles else {}
        return sum(1 for s in profiles if any(capped(f) for f in self._sub_folders(s, claims)))

    def _claims(self, platform: str) -> dict | None:
        """(v0.13 final review) ``{account key: [author folders whose .og_account lists it]}`` of the platform folder
        from one read-only scan (``accounts.scan_platform``) - the notice's estimate used to scan the whole platform
        folder again for every subscription (150 subscriptions, 600 author folders: seconds on the GUI thread).  None
        when it cannot be read (``_sub_folders`` asks ``find_folder`` then)."""
        try:
            from ..engines import accounts

            base = os.path.join(str(self.s.out_dir or ""), platform)
            out: dict[str, list[str]] = {}
            if os.path.isdir(base):
                for name, keys in accounts.scan_platform(base, write=False).items():
                    for k in keys:
                        out.setdefault(k, []).append(os.path.join(base, name))
            return out
        except Exception:  # noqa: BLE001 - an estimate only
            return None

    def _sub_folders(self, sub: Subscription, claims: dict | None = None) -> list[str]:
        """Author folders of ``sub`` known without a request (read only): its 「新」 posts' folders, the folder whose
        account record names it, the one its automatic name names.  ``claims``: the platform's ``_claims`` (else one
        ``accounts.find_folder``)."""
        out: list[str] = []
        lib = getattr(self, "library", None)
        try:
            out += [str(f) for f in (lib.folders_of_src(sub.key) if lib is not None else [])]
        except Exception:  # noqa: BLE001 - e.g. the database is locked right now
            pass
        try:
            from ..engines import accounts

            base = os.path.join(str(self.s.out_dir or ""), sub.platform)
            key = accounts.subscription_keys(sub.platform, sub.kind, sub.ident)[0]
            if key and claims is not None:
                f = _claimed_folder(claims.get(key) or [], key, accounts.folder_keys)
                if f is not None:
                    out.append(f)
            elif key and os.path.isdir(base):
                f = accounts.find_folder(base, key, write=False)
                if f is not None:
                    out.append(str(f))
            a, _b = accounts.hint_parts(self._folder_hint(sub))
            if a:
                out.append(os.path.join(base, a))
        except Exception:  # noqa: BLE001 - an estimate only
            pass
        return list(dict.fromkeys(os.path.normcase(os.path.normpath(f)) for f in out))

    def _gate_go(self, platform: str) -> int:
        """「照常更新」: the tasks the gate paused go on (with the login now), the subscriptions update as usual - and
        those an automatic update held while the gate waited (it marked them checked) update now, as one automatic
        batch, instead of only at their next interval."""
        n = sum(1 for t in self._gate_tasks(platform) if self.sched.resume(t.id))
        g = self._gates().pop(platform, None) or {}
        self._gate_unwatch(platform, keep=lambda t, note: note != GATE_TASK_WAIT)   # (an earlier 先暂停 stays)
        self._gate_save()
        keys = set(g.get("held", ()))
        held = [s for s in self.subs.items if s.key in keys and s.platform == platform and not s.paused]
        added = 0
        if held:
            self._drop_gate_notice(platform)         # (the batch's own notice stays on the bar after the one below)
            added = self.update_subscriptions(held, auto=True)[0]
        text = (GATE_GO_DONE if n else GATE_GO_NONE).format(label=_label(platform), k=n)
        self.notify(text + (GATE_GO_HELD.format(n=added) if added else ""), title=GATE_TITLE,
                    key=self._gate_key(platform), timeout_ms=8000, counted=False)
        return n

    def _gate_pause_subs(self, platform: str) -> int:
        """「先暂停这些订阅」: the subscriptions the notice counted (not those paused by hand) are paused and recorded
        (``Subscription.login_paused``); the paused tasks stay paused.  The 订阅 window's 「恢复登录前暂停的订阅」
        brings back exactly these, with their tasks.  Returns how many were paused."""
        tasks = self._gate_tasks(platform)
        g = self._gates().pop(platform, None) or {}
        self._gate_save()
        now = self._now()
        subs = [s for s in (self.subs.get(k) for k in g.get("subs", ())) if s is not None and not s.paused]
        for s in subs:
            s.paused, s.login_paused = True, now
        if subs:
            self.subs.save()
        keys = {s.key for s in subs}
        for t in tasks:
            t.message = GATE_TASK_SUBS if sub_key(t.spec.url) in keys else GATE_TASK_HAND
            self._task_changed(t)
        watched = self._gate_watched()                   # (the running ones, once queued again, the same way)
        for i, note in list(watched.items()):
            t = self.sched.tasks.get(i)
            if t is not None and t.spec.platform == platform and note == GATE_TASK_WAIT:
                watched[i] = GATE_TASK_SUBS if sub_key(t.spec.url) in keys else GATE_TASK_HAND
        # (v0.13 final review) what was queued for these subscriptions meanwhile (their 「更新」 while the notice
        # waited) waits with them too - the choice covers it - and their running ones once they are queued again
        for t in list(self.sched.tasks.values()):
            if (t.spec.platform != platform or (t.resolved_kind or t.spec.kind) not in GATE_KINDS
                    or sub_key(t.spec.url) not in keys or t.id in watched):
                continue
            if t.status == QUEUED and self._gate_pause(t):
                t.message = GATE_TASK_SUBS
                tasks.append(t)
                self._task_changed(t)
            elif t.status == RUNNING:
                watched[t.id] = GATE_TASK_SUBS
        extra = GATE_SUBS_TASKS.format(k=len(tasks)) if tasks else ""
        if subs:
            text = GATE_SUBS_DONE.format(n=len(subs), label=_label(platform), tasks=extra)
        else:                                            # (every one it counted was paused by hand meanwhile)
            text = GATE_SUBS_NONE.format(label=_label(platform)) + (
                GATE_SUBS_NONE_TASKS.format(k=len(tasks)) if tasks else "")
        self.notify(text, title=GATE_TITLE, key=self._gate_key(platform), timeout_ms=15000, counted=False)
        if self._subs_dlg is not None:
            self._subs_dlg.refresh()
        return len(subs)

    def _restore_login_paused(self, keys=None) -> str:
        """「恢复登录前暂停的订阅」 of the 订阅 window: the subscriptions 「先暂停这些订阅」 paused come back, with the
        tasks of theirs the gate paused; nothing else.  ``keys``: only these (the window's 恢复 of some of them by
        hand), else all.  Returns the window's status text."""
        want = None if keys is None else set(keys)
        subs = [s for s in self.subs.items if s.login_paused and (want is None or s.key in want)]
        if not subs:
            return GATE_NONE
        keys = {s.key for s in subs}
        for s in subs:
            s.paused, s.login_paused = False, 0.0
        self.subs.save()
        k = 0
        for t in list(self.sched.tasks.values()):
            if t.status == PAUSED and str(t.message or "").startswith(GATE_NOTE) and sub_key(t.spec.url) in keys:
                k += bool(self.sched.resume(t.id))
        watched = self._gate_watched()                   # (their running tasks may take the login now)
        for i, note in list(watched.items()):
            t = self.sched.tasks.get(i)
            if note == GATE_TASK_SUBS and (t is None or sub_key(t.spec.url) in keys):
                watched.pop(i, None)
        text = GATE_RESTORED.format(n=len(subs)) + (GATE_RESTORED_TASKS.format(k=k) if k else "")
        for p in {s.platform for s in subs}:
            if p in self._gates():
                self._gate_notice(p)        # (a later first login of it still waits for the choice: recounted, stays)
        self.notify(text, title=GATE_TITLE, timeout_ms=8000)
        if self._subs_dlg is not None:
            self._subs_dlg.refresh()
        return text

    def _gate_undo(self, platform: str, ids: list[str]) -> None:
        """The login the gate ran for could not be written: the tasks it paused go on as before."""
        for i in ids:
            t = self.sched.tasks.get(i)
            if t is not None and t.status == PAUSED and str(t.message or "").startswith(GATE_NOTE):
                self.sched.resume(i)
        g = self._gates().get(platform)
        if g is not None:
            g["tasks"] -= set(ids)
            if not self._gate_tasks(platform):
                self._gates().pop(platform, None)
                self._drop_gate_notice(platform)
            self._gate_save()
        logged = self._login_in_use(platform)
        if not logged:
            self._gate_unwatch(platform)
        self._gate_seen(platform, logged)

    def _gate_held_text(self, gated: dict) -> str:
        if not gated:
            return ""
        return GATE_HELD.format(n=sum(gated.values()), platforms="、".join(_label(p) for p in gated))

    def _gate_recover(self) -> None:
        """Once after a start: the gates that waited for the choice come back with the notice, its buttons and the hold
        of the platform's automatic updates - those ``_gate_save`` recorded and those whose tasks tasks.json kept
        PAUSED with their note - and the platform's queued profile / collection tasks are held as when the gate ran
        (``_gate_hold``).  Only while the platform's login is still in use: else the record goes and the tasks it paused
        go on without a login, as after 退出登录 (``GATE_LOGGED_OUT``, v0.13 final review)."""
        if getattr(self, "_gate_recovered", False):
            return
        self._gate_recovered = True
        try:
            self._gate_rearm()
        except Exception:  # noqa: BLE001 - never in the way of a login being saved / an update
            _log.exception("小号把关的通知没能恢复")

    def _gate_rearm(self) -> None:
        waiting: dict = {}
        for t in list(self.sched.tasks.values()):
            if t.status == PAUSED and t.spec.platform in GATE_PLATFORMS and str(t.message or "") in GATE_WAIT_NOTES:
                waiting.setdefault(t.spec.platform, set()).add(t.id)
        self._gate_hold_login_paused()
        recorded = self._gate_load()
        changed = False
        for p in GATE_PLATFORMS:
            rec, ids = recorded.get(p), waiting.get(p, set())
            if p in self._gates():
                continue
            if not self._login_in_use(p):
                # (the login it waited for is gone - 退出登录 in a rollback, a deleted export, a cookies.txt on a drive
                # missing at boot: nothing to hold back for, as ``_gate_logout`` - v0.13 final review)
                changed = changed or rec is not None
                k = sum(1 for i in ids if self.sched.resume(i))
                if k:
                    # (v0.13 regression check: a cookies.txt on a drive connected later is used by the tasks that
                    # start after that - 「不带登录」 only for those that start before)
                    self.notify(GATE_LOGIN_GONE.format(label=_label(p), k=k), title=GATE_TITLE,
                                key=self._gate_key(p), timeout_ms=8000, counted=False)
                continue
            if not (rec or ids):
                continue
            subs = rec["subs"] if rec else [s.key for s in self.subs.items if s.platform == p and not s.paused]
            self._gates()[p] = {"tasks": set(ids), "subs": subs, "held": set(rec["held"]) if rec else set(),
                                "at": rec["at"] if rec else self._now()}
            if self._login_in_use(p):
                # what was queued meanwhile waits too (a task the exit interrupted, what v0.12 queued in a rollback)
                self._gates()[p]["tasks"] |= set(self._gate_hold(p))
            self._gate_notice(p)
            changed = True
        if changed:
            self._gate_save()

    def _gate_hold_login_paused(self) -> int:
        """(final integration) At a start: a profile / collection task of a subscription 「先暂停这些订阅」 paused that
        the exit queued again (it ran when the login was saved; the watch of such tasks, ``_gate_watch``, lasts one
        session) waits like the subscription's paused tasks - not started with the 小号 - until 「恢复登录前暂停的订阅」
        or 恢复 lets them go.  Returns how many were held."""
        n = 0
        for t in list(self.sched.tasks.values()):
            p = t.spec.platform
            # (v0.13 final review: also one the exit left parked for the automatic extractor update - a scheduler
            # re-queue that never ran; a task resumed by hand never has either note)
            if (t.status != QUEUED or str(t.message or "") not in (INTERRUPTED_NOTE, AUTO_UPDATE_LOST_NOTE)
                    or p not in GATE_PLATFORMS or (t.resolved_kind or t.spec.kind) not in GATE_KINDS
                    or not self._login_in_use(p)):
                continue
            sub = self.subs.find(t.spec.url)
            if sub is not None and sub.paused and sub.login_paused and self.sched.pause(t.id):
                t.message = GATE_TASK_SUBS
                self._task_changed(t)
                n += 1
        return n

    def _auto_login_alert(self, st: TaskState, batch: _Batch | None = None) -> None:
        """The first 需要登录 of a batch: say so right away, not only in the batch notice hours later - at most
        once a day per platform (v0.12; the batch notice still counts it).  One of a subscription with 通知 off goes
        to the history only and leaves the alert to the next one.  需要验证 is left to the scheduler's hold notice
        (no second alert)."""
        if batch is not None and (batch.login_alerted or st.id in batch.login_seen):
            return
        login = st.status == NEED_LOGIN or (st.status in (FAILED, DONE) and st.error_kind == "need_login")
        if not login:
            return
        sub = self.subs.find(st.spec.url)
        loud = sub is None or bool(sub.notify)
        if batch is not None:
            batch.login_seen.add(st.id)
            batch.login_alerted = loud        # (one with 通知 off does not use up the batch's alert)
        p = st.spec.platform
        key = f"login:{p}"
        try:
            pol, now = self._notify_policy(), self._now()
            if not pol.due(key, "", now):
                return
            if not loud:
                # no balloon (it would mark the key): the bar is told once a day all the same (final review
                # lifecycle-7: it used to come back with every batch)
                if not pol.due(f"{key}:bar", "", now):
                    return
                pol.mark(f"{key}:bar", "", now)
        except Exception:  # noqa: BLE001
            pass
        try:
            hint = need_login_hint(p, self.s)
        except Exception:  # noqa: BLE001 - a hint must never break the notice
            hint = ""
        self.notify(AUTO_LOGIN_ALERT.format(platform=_label(p), hint=hint), title="订阅", level="warn",
                    tray=loud, actions=[(ACTION_LOGIN, self._open_login_manager)],
                    route=TRAY_ROUTE_LOGIN, key=key)

    def _login_expiry_items(self, subs) -> tuple[list[str], bool]:
        """「抖音 2026-11-20（还有 3 天）」 for every platform of ``subs`` whose saved login expires within 7 days
        or has expired (core.cookies.cookie_status) - per platform at most once a day, and at once when it went
        from 即将过期 to 已过期 (v0.12, remembered across restarts).  Also whether a balloon is due: only for a
        platform with a subscription whose 通知 is on."""
        pol, now = self._notify_policy(), self._now()
        loud = {getattr(s, "platform", "") for s in subs if getattr(s, "notify", True)}
        items, tray = [], False
        for p in sorted({getattr(s, "platform", "") for s in subs} & set(LOGIN_PLATFORMS), key=LOGIN_PLATFORMS.index):
            try:
                cs = cookie_status(p, self.s)
            except Exception:  # noqa: BLE001
                continue
            if cs.state not in ("soon", "expired"):
                continue
            key, sig = f"expiry:{p}", f"{cs.state}:{int(cs.earliest_expiry or 0)}"
            # the bar is told once a day as well (``:bar``), also for a platform whose subscriptions all have 通知
            # off - it used to come back with every batch; the balloon only for a loud one, so a loud subscription
            # added later the same day still gets its balloon (final review lifecycle-7)
            bar = pol.due(f"{key}:bar", sig, now)
            pop = p in loud and pol.due(key, sig, now)
            if not (bar or pop):
                continue
            pol.mark(f"{key}:bar", sig, now)
            if pop:
                pol.mark(key, sig, now)
                tray = True
            items.append(f"{_label(p)} {cs.expiry_text() or cs.state_text}")
        return items, tray

    def _held_for_login(self, platform: str, cache: dict) -> bool:
        """Is ``platform`` held for a human verification (core/login_guard, set by the scheduler) while its tasks
        would carry a login?  Such subscriptions are left out of automatic batches."""
        if platform not in cache:
            try:
                cache[platform] = bool(self.s.cookie_spec(platform)) and login_guard.held(platform) is not None
            except Exception:  # noqa: BLE001 - a broken guard file means nothing is held
                cache[platform] = False
        return cache[platform]

    @staticmethod
    def _held_text(held: dict) -> str:
        if not held:
            return ""
        return AUTO_HELD.format(n=sum(held.values()), platforms="、".join(_label(p) for p in held))

    def _verify_actions(self, held) -> list:
        """「处理验证」 buttons for the platforms a notice names as held: the hold's own notice may have been replaced
        in the notice bar's single sticky slot by now (``_verify_from_notice`` needs no task, it falls back to the
        hold's link)."""
        from .mw_tray import ACTION_VERIFY       # (mw_tray imports this module)

        ps = list(held or ())
        return [(ACTION_VERIFY if len(ps) == 1 else f"{ACTION_VERIFY}（{_label(p)}）",
                 lambda p=p: self._verify_from_notice(p)) for p in ps]

    # ================================================================ 新内容 (v0.9): which downloads mark posts new
    def _marks_new(self, st: TaskState) -> bool:
        """Does a file this task downloads mark its post 「新」?  Only subscription *automatic* updates (see the
        module docstring).  Called from the scheduler thread (set membership / int reads only)."""
        return st.id in self._auto_ids or st.priority == PRIORITY_AUTO

    def _new_src(self, st: TaskState) -> str:
        """The subscription key (``subscriptions.sub_key``) recorded as the source of the posts a task marks."""
        src = self._new_src_of.get(st.id)
        if src is None:
            try:
                src = sub_key(st.spec.url)
            except Exception:  # noqa: BLE001 - a bookkeeping helper must never break the file hook
                src = ""
            self._new_src_of[st.id] = src
        return src

    def _note_new_work(self, st: TaskState, path: str) -> None:
        """Scheduler thread: remember the post of a freshly downloaded file for its batch's notice (reads the frozen
        ``_batch_ids_view`` only)."""
        if st.id not in getattr(self, "_batch_ids_view", frozenset()) or not is_indexable(path):
            return
        try:
            m = derive_meta(path)
        except Exception:  # noqa: BLE001
            return
        key = (os.path.normcase(m["folder"]), m["work_id"])
        with self._new_works_lock:
            self._new_works.setdefault(st.id, set()).add(key)

    def _take_new_works(self, task_ids) -> int:
        """Distinct new posts recorded for these tasks (and forget them)."""
        sets = self._take_new_works_by(task_ids).values()
        return len(set().union(*sets)) if sets else 0

    def _take_new_works_by(self, task_ids) -> dict[str, set]:
        """``{task id: its new posts}`` recorded for these tasks (and forget them); tasks without any are left out."""
        with self._new_works_lock:
            got = {i: self._new_works.pop(i, None) for i in task_ids}
        return {i: s for i, s in got.items() if s}

    def _sub_new_counts(self) -> dict[str, int]:
        """``{subscription key: unseen 「新」 posts}`` for the 订阅 window (empty without a library)."""
        lib = getattr(self, "library", None)
        if lib is None:
            return {}
        try:
            return lib.new_counts()
        except Exception:  # noqa: BLE001 - e.g. the database is locked right now
            return {}

    # ================================================================ subscriptions
    def _open_subscriptions(self, only_failed: bool = False):
        if self._subs_dlg is None:
            self._subs_dlg = SubscriptionsDialog(self.subs, self.update_subscriptions, self,
                                                 new_counts=self._sub_new_counts,
                                                 on_update_all=self._update_all_from_dialog,
                                                 on_open_new=self._open_sub_new,
                                                 effective=self._sub_effective_text,
                                                 proxy_for=self._sub_proxy_for,
                                                 on_pending=self._resolve_for_subscribe,
                                                 schedule=lambda s: self._sub_schedule(s, with_when=True),
                                                 on_relink=self._relink_subscription,
                                                 on_restore_login=self._restore_login_paused,
                                                 held_text=self._last_gated_text,
                                                 on_check_update=lambda rows, source: self._sub_update_controller().preview(rows, source),
                                                 on_update_details=lambda: self._sub_update_controller().show(),
                                                 on_retry_save=lambda: self._sub_update_controller().retry_save(),
                                                 persistence_status=lambda: self._sub_update_controller().persistence_status())
            self._subs_dlg.finished.connect(self._subs_closed)
        else:
            self._subs_dlg.refresh()
        if only_failed:
            self._subs_dlg.show_only_failed()
        self._subs_dlg.show()
        self._subs_dlg.raise_()
        self._subs_dlg.activateWindow()
        return self._subs_dlg

    def _open_failed_subscriptions(self):
        """The 订阅 window on 只看失败 (the batch notice's action; the balloon goes through _balloon_clicked)."""
        return self._open_subscriptions(only_failed=True)

    def _open_sub_new(self, sub: Subscription):
        """「新 N」 of one subscription: 已下载内容 on that subscription's new works (G3: ``show_new(src=…)``)."""
        return self._open_library_new(src=sub_key(sub.url))

    def _sub_effective_text(self, sub: Subscription) -> str:
        """What an update of ``sub`` would download right now (the 订阅 window's 下载内容 column)."""
        images, videos = self.cb_img.isChecked(), self.cb_vid.isChecked()
        if not (images or videos):
            images = videos = True
        img, vid = sub.media_choice(images, videos)
        return effective_text(self._sub_task_options(sub.platform, sub, img, vid))

    def _sub_proxy_for(self, url: str):
        try:
            return self.s.proxy_for(classify(url).platform.value)
        except Exception:  # noqa: BLE001
            return None

    def _subs_closed(self, *_):
        if self._subs_dlg is not None:
            self._subs_dlg.deleteLater()
            self._subs_dlg = None

    def _subscribe_tasks(self, sel: list[TaskState]) -> int:
        """Right-click → 加入订阅: add the selected profile / collection tasks to the subscription list.  A share
        short link (v0.11) is subscribed under its target: taken from the task log when the worker resolved it
        already, else resolved in the background (the result is reported in a notice).  Returns how many were
        added right away."""
        new = existing = 0
        bad: list[str] = []
        pending: list[str] = []
        notes = getattr(self.subs, "notes", None)
        if isinstance(notes, list):
            notes.clear()
        for t in sel:
            url = t.spec.url
            if is_short_profile_link(url):
                final = self._short_target_of(t)
                if not final:
                    pending.append(url)
                    continue
                url = final
            sub, created = self.subs.add(url)
            if sub is None:          # e.g. the share link turned out to be one video: say so, not "already there"
                bad.append(subscribe_problem(url) or "不是主页或合集链接")
            elif created:
                new += 1
            else:
                existing += 1
        if self._subs_dlg is not None:
            self._subs_dlg.refresh()
        total = len(self.subs)
        msg = ""
        said = [t for _k, t in (notes if isinstance(notes, list) else [])]      # (v0.14 review ux_docs-2)
        if said:
            msg = "；".join(said)
            existing -= len(said)
        if new or existing > 0 or not (pending or bad or said):
            msg += ("；" if msg else "") + ((f"已加入 {new} 个订阅" if new else "所选主页已经在订阅列表中")
                                            + f"（共 {total} 个），点工具栏「订阅」一键更新")
        if bad:
            msg += ("；" if msg else "") + f"{len(bad)} 个不能订阅（{bad[0]}{' 等' if len(set(bad)) > 1 else ''}）"
        if pending:
            msg += ("；" if msg else "") + f"正在解析 {len(pending)} 个分享短链接，解析后加入订阅…"
            self._resolve_for_subscribe(pending)
        self.notify(msg, level="warn" if bad else "info", timeout_ms=8000)
        return new

    def _subscribe_judgement(self, st: TaskState) -> tuple[str, str]:
        """``(link, problem)`` of a task for 右键「加入订阅」 ('' problem = it can be offered).  A share short link
        is judged by its target once that is known (``_short_target_of``): a single work or a 喜欢 / 收藏 tab is
        no subscription, and an existing subscription is found under the target, never the short link.  An
        unknown target is ``(short link, '')``: resolved in the background when the entry is clicked."""
        url = st.spec.url
        if is_short_profile_link(url):
            final = self._short_target_of(st)
            return (final, subscribe_problem(final)) if final else (url, "")
        return url, subscribe_problem(url)

    def _subscribed(self, link: str) -> bool:
        """A usable subscription exists for ``link`` (a 「喜欢 / 收藏」 list subscribed before v0.11 shares the works
        page's key but is none: 加入订阅 turns it into the works page, ``SubscriptionStore.add``)."""
        sub = self.subs.find(link)
        return sub is not None and not subscribe_problem(sub.url)

    def _short_target_of(self, st: TaskState) -> str:
        """The target of a short-link task when known without a request: the input preview resolved it, or the
        worker logged 「→ <url>」 after 「解析短链接」."""
        url = st.spec.url
        cands = [self._short_resolved(url)] if hasattr(self, "_short_resolved") else []
        cands += [str(item[2])[2:].strip() for item in reversed(list(st.logs or []))
                  if len(item) > 2 and str(item[2]).startswith("→ ")]
        for cand in cands:
            try:
                r = classify(cand) if cand else None
            except ValueError:
                r = None
            # a target the preview / worker reached that is a real page (a login wall or a dead end is not)
            if r is not None and r.platform != Platform.UNKNOWN and r.kind not in (LinkKind.SHORT, LinkKind.UNKNOWN):
                return cand
        return ""

    def _resolve_for_subscribe(self, entries: list) -> None:
        """Resolve share short links in the background and subscribe their targets (``_on_subscribe_resolved``
        reports the result).  ``entries``: links, or ``(link, name)`` pairs (the 订阅 window hands over the ones
        it was still resolving when it closed)."""
        jobs = []
        for e in entries:
            u, name = (e, "") if isinstance(e, str) else (e[0], e[1] if len(e) > 1 else "")
            jobs.append((u, name, self._sub_proxy_for(u)))

        def work(stop):
            return [(u, name) + tuple(resolve_link(u, proxy)) for u, name, proxy in jobs if not stop()]

        t = FnWorker(work, abandon=True)            # a hung lookup never holds up the exit (see qthreads)
        t.done.connect(self._on_subscribe_resolved, Qt.QueuedConnection)
        t.start()
        release(t)                                 # ends on its own; the result arrives through the signal

    def _on_subscribe_resolved(self, result, error) -> None:
        new = existing = 0
        bad: list[str] = []
        cache = self._short_cache_dict() if hasattr(self, "_short_cache_dict") else {}
        for short, name, final, problem in result or []:
            if problem:
                bad.append(problem)
                continue
            cache[short] = final
            sub, created = self.subs.add(final, name or "")
            if sub is None:
                bad.append(subscribe_problem(final) or "不是主页或合集链接")
            elif created:
                new += 1
            else:
                existing += 1
        if error:
            bad.append(f"无法解析短链接（{error}）")
        if self._subs_dlg is not None:
            self._subs_dlg.refresh()
        parts = []
        if new:
            parts.append(f"已加入 {new} 个订阅")
        if existing:
            parts.append(f"{existing} 个已在订阅列表中")
        if bad:
            parts.append(f"{len(bad)} 个不能订阅（{bad[0]}{' 等' if len(set(bad)) > 1 else ''}）")
        if parts:
            self.notify("分享短链接：" + "，".join(parts), level="warn" if bad else "info", timeout_ms=10_000)

    def update_subscriptions(self, subs: list[Subscription], auto: bool = False, tray: bool = False) -> tuple[int, int]:
        """Add one incremental profile task per subscription. Returns (added, skipped-as-duplicate).

        Never opens a dialog, so it is safe to call from the automatic timer / tray menu (``auto=True``
        additionally remembers the started tasks so a tray notice can be shown when they are all done).
        v0.12: ``auto`` / ``tray`` leave paused subscriptions out; ``tray`` (托盘「立即更新全部订阅」) queues like
        ``auto`` and its batch always ends with one result balloon.
        """
        auto = bool(auto or tray)
        return self._queue_subscriptions(subs, auto=auto, mark_new=auto, tray=tray, skip_paused=auto)

    def _update_all_from_dialog(self, subs: list[Subscription]) -> tuple[int, int]:
        """The 订阅 window's 「全部更新」 (v0.11): marks 「新」 like the tray's update, queued at manual priority;
        paused subscriptions are left out (v0.12); v0.13 final review: those of a platform whose first-login notice
        waits for the choice wait too (``_last_queue["gated"]``, said in the window: ``_last_gated_text``)."""
        return self._queue_subscriptions(subs, auto=False, mark_new=True, skip_paused=True)

    def _last_gated_text(self) -> str:
        """「，N 个抖音订阅等通知栏里的选择（刚保存了登录）」 of the last bulk update ('' when none waited)."""
        return self._gate_held_text(dict((getattr(self, "_last_queue", None) or {}).get("gated") or {}))

    @staticmethod
    def _folder_hint(sub: Subscription) -> str:
        """``TaskSpec.folder_hint``: the name filled in from the author folder (a collection's 「作者 / 列表」 as it
        is); never a name the user typed."""
        return str(sub.name or "") if getattr(sub, "name_auto", False) else ""

    def _sub_update_controller(self):
        controller = getattr(self, "_subscription_updates", None)
        if controller is None:
            from .subscription_update_controller import SubscriptionUpdateController
            controller = self._subscription_updates = SubscriptionUpdateController(self)
        return controller

    def _close_subscription_updates(self):
        controller = getattr(self, "_subscription_updates", None)
        if controller is not None:
            controller.close()

    def _queue_subscriptions(self, subs: list[Subscription], auto: bool, mark_new: bool, tray: bool = False,
                             skip_paused: bool = False, *, _operation_id=None, _target_tokens=None) -> tuple[int, int]:
        controller = self._sub_update_controller()
        if controller.closed or getattr(self, "_exit_saved", False):
            return 0, 0
        op = controller.operations.get(_operation_id) if _operation_id else controller.create(
            subs, auto=auto, mark_new=mark_new, tray=tray, skip_paused=skip_paused)
        if op is None:
            return 0, 0
        tokens = set(_target_tokens) if _target_tokens is not None else None
        targets = [target for target in op.intent.targets if tokens is None or target.token in tokens]
        if getattr(self.subs, "read_only", False):
            for target in targets:
                op.set(target.token, "readonly", "订阅列表只读，未创建任务；解除占用并重新打开后再试。")
            self._last_queue = dict(added=0, skipped=0, backed_off=0, held={}, paused=0, gated={})
            if targets:
                self._last_queue["readonly"] = len(targets)
                self.notify("订阅列表只读：本次没有创建更新任务，解除占用并重新打开后再试。", level="warn")
            op.finish()
            controller.publish()
            return 0, 0
        members = {id(member): member for member in self.subs.items}
        valid = []
        for target in targets:
            if target.ref.matches(self.subs, members):
                valid.append(target)
            else:
                op.set(target.token, "changed", "原订阅已移除、替换或下载选择已变化，未采用旧请求。")
        targets = valid
        if not targets:
            self._last_queue = dict(added=0, skipped=0, backed_off=0, held={}, paused=0, gated={})
            op.finish()
            controller.publish()
            return 0, 0
        added = skipped = 0
        duplicates = 0
        batch: set[str] = set()
        backed_off = 0
        held: dict[str, int] = {}
        held_loud: set[str] = set()
        held_cache: dict[str, bool] = {}
        gated: dict[str, int] = {}             # v0.13: automatic updates wait while a 小号 gate waits for the choice
        # (v0.13 final review: the 订阅 window's 「全部更新」 too - every bulk update; a subscription's own 「更新」
        # and a pasted link are the user's call)
        bulk = auto or mark_new
        if bulk:
            try:
                self._gate_recover()
            except Exception:  # noqa: BLE001 - a hint only
                _log.exception("小号把关的通知没能恢复")
        pending = self._gates() if bulk else {}
        for p in [p for p in pending if not self._gate_waits(p)]:
            # (v0.13 regression check) nothing left to choose for (its tasks let go by hand, the subscriptions it
            # counted deleted): the gate ends here - not holding these for a notice that would go right after
            pending.pop(p, None)
            self._gate_save()
            self._drop_gate_notice(p)
        paused = 0
        if skip_paused:
            for target in targets:
                if target.ref.member.paused:
                    paused += 1
                    op.set(target.token, "paused", "此入口跳过已暂停的订阅，单独更新仍可手动选择。")
            targets = [target for target in targets if not target.ref.member.paused]
        subs = [target.ref.member for target in targets]
        # checked before the batch starts
        expiring, expiry_tray = self._login_expiry_items(subs) if auto else ([], False)
        now = self._now()
        from ..core import sites
        cold = [target for target in targets if target.ref.member.platform == "sites"
                and classify(target.ref.url).platform == Platform.UNKNOWN and sites.match_cached(target.ref.url) is None]
        if cold:
            controller.warm(op, cold)
        cold_tokens = {target.token for target in cold}
        for target in targets:
            sub = target.ref.member
            if target.token in cold_tokens:
                # The worker may already have populated the shared cache. Its owned queued callback alone admits it.
                skipped += 1
                continue
            r = subscription_route(target.ref.url)
            if r is None:
                skipped += 1
                if target.token not in cold_tokens:
                    op.set(target.token, "unsupported", "当前没有可用的订阅更新路由。")
                continue
            active = self.sched.find_active(r.url)
            if active is not None or self._bulk_has_active(r.url):
                skipped += 1
                duplicates += 1
                task_id = active.id if active is not None else ""
                if active is not None:
                    controller.bind_task(op, target, active)
                op.set(target.token, "duplicate", "当前主队列或批量队列已有任务，没有重复创建。", task_id)
                continue
            if auto and sub_backoff_active(sub, now):
                # a subscription that keeps failing (e.g. Bilibili anonymous listing hit by 412 every batch in
                # the soak run) is not re-tried on every timer tick: 10 min x 2^streak, at most 6 h
                backed_off += 1
                op.set(target.token, "backoff", "连续失败，按原自动更新策略暂缓重试。")
                continue
            p = r.platform.value
            if auto and self._held_for_login(p, held_cache):
                held[p] = held.get(p, 0) + 1
                if getattr(sub, "notify", True):
                    held_loud.add(p)
                op.set(target.token, "held", "平台正等待登录或验证，未创建自动更新任务。")
                continue
            if p in pending:
                gated[p] = gated.get(p, 0) + 1
                pending[p].setdefault("held", set()).add(sub.key)     # (「照常更新」 updates it at once)
                op.set(target.token, "gated", "刚保存登录，等待通知栏里的更新选择。")
                continue
            # per-subscription download choice (此订阅的下载内容…): overrides the 图片 / 视频 boxes, 画质上限,
            # 最多 N 条 and 保存文案; the input box's one-off options are never used (v0.11)
            opts = target.content.apply(self._sub_task_options(p, sub, target.content.images, target.content.videos))
            spec = TaskSpec(url=r.url, platform=p, kind=r.kind.value, out_dir=self.s.out_dir,
                            cookies=self.s.cookie_spec(p), proxy=self.s.proxy_for(p), options=opts,
                            folder_hint=self._folder_hint(sub))
            # automatic (timer) updates queue behind everything the user added by hand
            st = self.sched.try_add(spec, priority=PRIORITY_AUTO if auto else PRIORITY_NORMAL)
            if st is None:
                skipped += 1
                duplicates += 1
                op.set(target.token, "duplicate", "提交时原子复核发现已有任务，没有重复创建。")
                continue
            st._sub_update_owner = target.ref
            st._sub_update_operation_id = op.operation_id
            st._sub_update_row_token = target.token
            op.set(target.token, "queued", "已创建任务；执行进度和重试由任务列表管理。", st.id)
            controller.bind_task(op, target, st)
            batch.add(st.id)
            if mark_new:
                self._auto_ids.add(st.id)       # marks 「新」 even after 置顶 resets its priority
            added += 1
        if auto and added:
            # a batch of its own: an earlier one that is still running keeps its works and failures (v0.12)
            self._batch_list().append(_Batch(batch, len(subs), held, tray=tray, held_loud=held_loud))
            self._sync_batch_view()
        if gated:
            self._gate_save()
        for p in gated:
            # v0.13: the first-login notice is on the bar again (closed meanwhile?) - before the notices below, so it
            # comes back after them
            try:
                self._gate_remind(p)
            except Exception:  # noqa: BLE001 - a hint only
                _log.exception("小号把关的通知没能恢复")
        # what the tray's 「立即更新全部订阅」 says when nothing was added (its balloon is all a tray user sees)
        self._last_queue = {"added": added, "skipped": skipped, "backed_off": backed_off, "held": dict(held),
                            "paused": paused, "gated": dict(gated)}
        preparing = sum(op.outcomes[target.token].state in ("preparing", "preparing_other") for target in targets)
        not_added = skipped - duplicates - preparing
        if duplicates != skipped:
            self._last_queue["duplicates"] = duplicates
        if not_added:
            self._last_queue["not_added"] = not_added
        if preparing:
            self._last_queue["preparing"] = preparing
        if added:
            self.notify(("订阅自动更新" if auto else "订阅更新") + f"：已加入 {added} 个任务"
                        + (f"，跳过 {duplicates} 个已在队列中的" if duplicates else "")
                        + (f"，{preparing} 个正在准备站点或已有检查，尚未加入任务" if preparing else "")
                        + (f"，{backed_off} 个连续失败的订阅暂缓重试" if backed_off else "")
                        + (f"，{paused} 个已暂停的订阅没有更新" if paused else "")
                        + self._held_text(held) + self._gate_held_text(gated),
                        timeout_ms=0 if auto else 8000, actions=self._verify_actions(held) or None,
                        key=QUEUED_KEY if auto else "")
        elif held:
            self.notify("订阅自动更新：没有加入任务" + self._held_text(held) + self._gate_held_text(gated),
                        level="warn", actions=self._verify_actions(held))
        elif gated:
            # (short: the first-login notice with its buttons comes back after it)
            self.notify(("订阅自动更新" if auto else "订阅更新") + "：没有加入任务" + self._gate_held_text(gated),
                        level="warn", timeout_ms=8000)
        elif preparing and (tray or not auto):
            self.notify(f"订阅更新：{preparing} 个正在准备站点或已有检查，尚未加入任务；可查看本次更新详情。",
                        timeout_ms=8000)
        elif not_added and (tray or not auto):
            self.notify(f"订阅更新：{not_added} 个未能加入任务，可查看本次更新详情中的原因。",
                        level="warn", timeout_ms=8000)
        elif duplicates and (tray or not auto) and not backed_off:
            # (v0.16: it used to say nothing; paused subscriptions are counted apart - not 「全部」 then)
            self.notify(ALL_QUEUED_PAUSED.format(n=duplicates, paused=paused) if paused else ALL_QUEUED.format(n=duplicates),
                        timeout_ms=8000)
        if expiring:
            text = LOGIN_EXPIRY_ALERT.format(items="、".join(expiring))
            self.notify(text, title="登录", level="warn", actions=[(ACTION_LOGIN, self._open_login_manager)],
                        key=EXPIRY_KEY)
            if expiry_tray:
                self._tray_message("登录", text)
                if self.s.tray_notify:                  # (set after it: _tray_message resets the route)
                    self._tray_route = TRAY_ROUTE_LOGIN
        op.finish()
        controller.publish()
        return added, skipped

    def _warm_sites_subscriptions(self, subs, **options) -> None:
        # Keep the private compatibility entry point on the same captured-intent path.
        self._queue_subscriptions(subs, **options)

    def _subs_damage_notice(self) -> bool:
        """v0.16: subscriptions.json could not be read at start-up: a persistent notice with the ways on (the backup,
        starting over, the folder); the file is not overwritten meanwhile.  True when shown."""
        if getattr(self.subs, "read_only", False):
            self.notify("订阅列表被其他程序占用：本次只读，关闭占用它的程序后重启 COZONE",
                        title="订阅", level="warn", key=SUBS_DAMAGED_KEY, counted=False)
            return True
        recovered = getattr(self.subs, "load_recovered", None)
        if isinstance(recovered, dict) and recovered.get("source") == "bak" and not self.subs.damaged:
            text = SUBS_RESTORED.format(n=len(self.subs.items))
            if recovered.get("aside"):
                text += f"（坏文件另存为 {os.path.basename(recovered['aside'])}）"
            self.notify(text, title="订阅", level="warn", key=SUBS_DAMAGED_KEY,
                        timeout_ms=20_000, counted=False)
            return True
        damaged = str(getattr(self.subs, "damaged", "") or "")
        if not damaged:
            return False
        copied = os.path.normcase(damaged) != os.path.normcase(str(self.subs.path))
        actions = []
        backup = self.subs.backup_items() if hasattr(self.subs, "backup_items") else None
        if backup:
            actions.append((ACTION_SUBS_BACKUP.format(n=len(backup)), self._subs_restore_backup))
        if copied and os.path.isfile(damaged):
            actions.append((ACTION_SUBS_FRESH, self._subs_start_over))
        actions.append((ACTION_SUBS_FOLDER, self._open_app_dir))
        self.notify(SUBS_DAMAGED.format(name=os.path.basename(damaged)) if copied else SUBS_DAMAGED_NOCOPY,
                    title="订阅", level="error",
                    actions=actions, key=SUBS_DAMAGED_KEY, counted=False)
        return True

    def _subs_restore_backup(self) -> int:
        n = self.subs.restore_backup()
        if n < 0:
            return self._subs_damage_notice() and -1
        self.notices.drop(SUBS_DAMAGED_KEY)
        self.notify(SUBS_RESTORED.format(n=n), title="订阅", key=SUBS_DAMAGED_KEY, timeout_ms=10_000, counted=False)
        if self._subs_dlg is not None:
            self._subs_dlg.refresh()
        return n

    def _subs_start_over(self) -> None:
        if not self.subs.start_over():
            self._subs_damage_notice()
            return
        self.notices.drop(SUBS_DAMAGED_KEY)
        self.notify(SUBS_FRESH, title="订阅", key=SUBS_DAMAGED_KEY, timeout_ms=10_000, counted=False)
        if self._subs_dlg is not None:
            self._subs_dlg.refresh()

    def _open_app_dir(self) -> None:
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices

        QDesktopServices.openUrl(QUrl.fromLocalFile(str(app_dir())))

    def _subscription_of(self, spec: TaskSpec) -> Subscription | None:
        """The subscription with the link of ``spec`` (None: none, or the list is being edited right now) - also
        from the scheduler thread (``_refresh_spec``)."""
        try:
            return self.subs.find(spec.url) if len(self.subs) else None
        except Exception:  # noqa: BLE001 - the GUI thread may be editing the list right now
            return None

    def _max_height_for_spec(self, spec: TaskSpec) -> int:
        """Video height cap of a task (``_refresh_spec``, scheduler thread): the 画质上限 override of the
        subscription with this link when it has one, else the per-platform setting."""
        h = getattr(self._subscription_of(spec), "max_height", None)
        return int(h) if h is not None else self.s.max_height_for(spec.platform)

    def _record_subscription_run(self, st: TaskState) -> None:
        """When a task for a subscribed link finishes, remember when and how many new files it found; a final
        failure (FAILED / NEED_LOGIN / NEED_VERIFY, i.e. after the automatic retries) is recorded with its
        ErrorKind and message, and the 3rd consecutive failure raises one notice.  A DONE run with failed files
        or a login problem half-way is a 「部分失败」 (v0.11: the streak is kept, not reset)."""
        controller = getattr(self, "_subscription_updates", None)
        if getattr(self, "_exit_saved", False) or controller is not None and controller.closed:
            return
        try:
            self._gate_watch(st)              # (v0.13: every task change event passes here)
        except Exception:  # noqa: BLE001 - never in the way of the run records
            _log.exception("小号把关没能暂停重新排队的任务")
        if st.unfinished:                     # queued / running / paused
            self._sub_done.discard(st.id)     # a retry may complete again later
            self._sub_skip.discard(st.id)
            return
        if st.status not in SUB_RUN_STATUSES or st.id in self._sub_skip or st.id in self._sub_done \
                or not len(self.subs):
            return
        self._sub_done.add(st.id)
        owner = getattr(st, "_sub_update_owner", None)
        if owner is not None and not owner.is_member(self.subs):
            return  # A completed old task never records its run against a same-URL replacement.
        store = self.subs
        self._backfill_sub_name(st)
        if st.status == DONE:
            kind, err = partial_of(st)
            # (``ok_run``: an attempt that waited for this machine, or was retried, saved files too)
            sub = store.record_run(st.spec.url, st.ok_run, st.ended or None, error_kind=kind, error=err,
                                       partial=bool(kind))
        else:
            # (v0.12: kind "local" - this machine's problem - is recorded by record_run without streak / back-off)
            kind = st.error_kind or {NEED_LOGIN: "need_login", NEED_VERIFY: "need_verify"}.get(st.status, "transient")
            sub = store.record_run(st.spec.url, 0, st.ended or None, ok=False, error_kind=kind,
                                       error=st.message)
        self._sub_update_controller().track_write(store, sub, store.last_run_write)
        if st.status != DONE:
            if sub is not None and kind != "local" and sub.fail_streak == SUB_STREAK_NOTIFY:
                self._streak_notice(st, sub, kind)
        if sub is not None and self._subs_dlg is not None:
            self._subs_dlg.refresh()

    def _streak_notice(self, st: TaskState, sub: Subscription, kind: str) -> None:
        """The 3rd consecutive failure: a notice; its balloon (hidden window) only when the problem was not
        reminded today and the subscription's 通知 is on (v0.12) - and never for a task of a batch, whose own notice
        decides (one balloon per problem)."""
        now = self._now()
        group = fail_group(st) or "other"
        in_batch = st.id in getattr(self, "_batch_ids_view", frozenset())
        due = not in_batch and bool(sub.notify) and self._problem_due(st, group, now)
        if due:
            self._mark_problem(st, group, now)
            self.subs.save()
        text = SUB_STREAK_HINT.format(name=sub.name or sub.ident, n=sub.fail_streak, kind=kind_label(kind))
        self.notify(text, title="订阅", level="warn")
        if due and not self.isVisible():
            self._tray_message("订阅", text)

    # ================================================================ v0.12: B站 list keys, 修改链接…
    def _migrate_sub_keys(self) -> int:
        """Once, at start-up before any add / update: the 「新」 posts of a B站 list subscription move to its new key
        (core.subscriptions.migrate_legacy_keys).  Returns how many posts moved.  v0.13: also the logins the 小号 gate
        compares the next login change with (``_note_gate_logins``)."""
        try:
            self._note_gate_logins()
        except Exception:  # noqa: BLE001 - no snapshot: the gate then runs from the login window only
            _log.exception("登录状态没能读出")
        lib = getattr(self, "library", None)
        try:
            moved = migrate_legacy_keys(self.subs, lib.rename_src if lib is not None else None)
        except Exception:  # noqa: BLE001 - never worth a failed start
            _log.exception("订阅身份迁移失败")
            return 0
        return sum(n for _old, _new, n in moved)

    def _confirm_sub(self, title: str, text: str) -> bool:
        """A yes / no question over the 订阅 window (tests replace it).  v0.17: its own name - as ``_confirm`` it was
        hidden behind the task list's ``_confirm(title, text, ok_text)`` since v0.16, and both questions raised."""
        parent = self._subs_dlg if getattr(self, "_subs_dlg", None) is not None else self
        return QMessageBox.question(parent, title, text) == QMessageBox.Yes

    def _relink_subscription(self, sub: Subscription, url: str) -> str:
        """修改链接… of the 订阅 window: ``sub`` takes ``url`` (a share short link is resolved by the window first).
        The same account only replaces the link; another one (an @name that changed) keeps name, settings and run
        records, moves the library's 「新」 source along and offers to rename the old author folder
        (core.relocate.rename_folder; X / TikTok / Instagram / Threads).  Returns the text for the status line."""
        name = sub.name or sub.ident
        if self.sched.find_active(sub.url):
            return RELINK_BUSY.format(name=name)
        why = self.subs.relink_problem(sub, url)
        if why:
            return why
        r = classify(url)
        old_key, old_ident, old_hint = sub.key, sub.ident, self._folder_hint(sub)
        same_author = (r.ident or "").lower() == (old_ident or "").lower()     # (a B站 list of the same UP主)
        if sub.platform == "youtube":
            same_author = (r.ident or "") == (old_ident or "")     # (v0.14: YouTube ids keep their case)
        other = self._relink_ask(sub.platform, sub.kind, old_ident, r.ident or "")
        ask = RELINK_ASK_LIST if same_author else other.format(old=old_ident, new=r.ident)
        if r.key() != old_key and not self._confirm_sub("修改链接", ask):
            return RELINK_CANCELLED
        _old, why = self.subs.relink(sub, url)
        if why:
            return why
        if sub.key == old_key:
            return RELINK_SAME.format(name=sub.name or sub.ident)
        parts = [(RELINK_MOVED_LIST if same_author else RELINK_MOVED).format(name=sub.name or sub.ident)]
        lib = getattr(self, "library", None)
        try:                                      # (before the 「新」 source moves: it tells the old folders)
            self._keep_old_folders(sub.platform, sub.kind, old_key, old_ident, sub.ident, old_hint)
        except Exception:  # noqa: BLE001 - a help for the next update, never a reason to fail the relink
            _log.exception("原账号的文件夹没能记下账号")
        if lib is not None:
            try:
                n = lib.rename_src(old_key, sub.key)
                if n:
                    parts.append(RELINK_NEW_MOVED.format(n=n))
            except Exception as e:  # noqa: BLE001 - e.g. the database is locked right now
                parts.append(RELINK_NEW_FAILED.format(err=type(e).__name__))
        if sub.platform in HANDLE_PLATFORMS:
            parts.append(self._offer_folder_rename(sub.platform, old_ident, sub.ident))
        if self._subs_dlg is not None:
            self._subs_dlg.refresh()
        return "；".join(p for p in parts if p)

    @staticmethod
    def _relink_ask(platform: str, kind: str, old_ident: str, new_ident: str) -> str:
        """The 修改链接 question for a link of another account: what happens to the downloaded folders depends on what
        the links name for sure (final review regr3 folders-5 / ui-2: every 抖音 / B站 / 微博 / 小红书 link was promised
        a folder of its own - not so for a link without an id, nor for a same nickname - and 抖音 合集 ids were
        called 账号)."""
        from ..engines import accounts

        if platform in HANDLE_PLATFORMS or platform not in accounts.ID_PLATFORMS:
            return RELINK_ASK
        if platform == "douyin" and kind == "collection":
            return RELINK_ASK_MIX
        if platform == "youtube" and kind == "collection":      # (v0.14: not 「没有账号 id」)
            return RELINK_ASK_YT_LIST
        if not accounts.subscription_keys(platform, kind, old_ident)[0]:
            return RELINK_ASK_NOID
        if not accounts.subscription_keys(platform, kind, new_ident)[0]:
            return RELINK_ASK_NEWNOID
        return RELINK_ASK_ID

    def _keep_old_folders(self, platform: str, kind: str, old_key: str, old_ident: str, new_ident: str,
                          hint: str) -> int:
        """修改链接… of an 抖音 / B站 / 微博 / 小红书 subscription to another account (another id, or another 抖音
        合集): the old one's folders that record no account yet (v0.11 data) record its id now - the folders its 「新」
        posts are in (``old_key``, before they move to the new key) and the one its automatic name names (``hint``,
        which stays the next ``folder_hint``) - so neither that name nor a later 「文件夹改名…」 hands them to the new
        account: it gets a folder of its own, whatever the order of the steps (final review regr2 folders-1; a folder
        a v0.12 update had marked behaved so already).  A link that names no id for sure (微博 /n/<name>: maybe the
        same account, found by its id by the engine) marks nothing, nor does a fallback name or a folder named after an
        account id (it is that account's by its very name and no claim hands it to another:
        ``accounts.other_id_folder``; after a second 修改链接 the 「新」 posts of the first account are the old key's -
        its id folder must not record the second one, final review regr3 folders-1).  A B站 收藏夹 is saved under its
        owner's folder, whom the link may not name (a 收藏夹 collected from another UP主): that folder records the
        收藏夹 itself, a key that names no account - the next account's hint does not take it, the owner's own claim
        adds its id (regr3 folders-3) - and the accounts of the owner's own subscriptions that live there
        (``_folder_owners``: its profile, its 合集; never the relinked subscription's new account), which keep finding
        it by the id when the owner renamed, its nickname could not be read or it was renamed with 「文件夹改名…」
        (final review regr4 ui-1 / folders-1); the same 收藏夹 under its 播放全部 link (ml<fid>) marks nothing.
        Returns how many folders were marked."""
        from ..engines import accounts

        if platform not in accounts.ID_PLATFORMS:
            return 0
        old_a, old_l = accounts.subscription_keys(platform, kind, old_ident)
        new_a, new_l = accounts.subscription_keys(platform, kind, new_ident)
        old_a = old_a if old_a != new_a else ""
        old_l = old_l if old_l != new_l else ""
        fav = ""
        if old_a and ":fav:" in str(old_key or "") and str(old_key).count(":") >= 3:
            fav = str(old_key).split(":", 3)[3]
            if str(new_ident or "").lower() == "ml" + fav.split(":", 1)[-1].lower():
                return 0                                # (the same 收藏夹: its folders stay its own)
            old_a = accounts.list_key(platform, fav)
        if not (old_a or old_l):
            return 0
        authors: dict[str, None] = {}
        lists: dict[str, None] = {}
        lib = getattr(self, "library", None)
        for f in (lib.folders_of_src(old_key) if lib is not None else []):
            f = os.path.normpath(f)
            up = os.path.dirname(f)
            if os.path.basename(up).lower() == platform:                    # <platform>/<author>
                authors.setdefault(f, None)
            elif os.path.basename(os.path.dirname(up)).lower() == platform:  # <platform>/<author>/<list>
                authors.setdefault(up, None)
                lists.setdefault(f, None)
        a, b = accounts.hint_parts(hint)
        if a:
            base = os.path.join(str(self.s.out_dir or ""), platform, a)
            authors.setdefault(os.path.normpath(base), None)
            if b:
                lists.setdefault(os.path.normpath(os.path.join(base, b)), None)
        n = 0
        for key, folders in ((old_a, authors), (old_l, lists)):
            for d in folders if key else ():
                name = os.path.basename(d)
                if (accounts._fallback_name(name, platform) if folders is authors
                        else name in accounts.FALLBACK_AUTHORS) or (folders is authors
                                                                    and accounts.id_named(platform, name)):
                    continue
                try:
                    if accounts.folder_keys(d) == frozenset() and accounts.add_key(d, key, name):
                        n += 1
                        if fav and folders is authors:
                            for k in self._fav_owner_keys(platform, d, new_a):
                                accounts.add_key(d, k, name)
                except OSError:
                    continue
        if n:
            _log.info("修改链接：原来的 %d 个文件夹记下了原账号（%s），新账号下载到自己的文件夹", n, old_a or old_l)
        return n

    def _fav_owner_keys(self, platform: str, folder: str, new_a: str) -> list[str]:
        """The account keys of the subscriptions that live in the author folder ``folder`` of a relinked 收藏夹's owner
        (``_folder_owners``: 「新」 posts in it, an automatic name naming it; a 收藏夹's link never counts) - except
        ``new_a``: the relinked subscription's automatic name still names the folder, its new account must not get
        it."""
        try:
            keys = self._folder_owners(platform, folder)[0]
        except Exception:  # noqa: BLE001 - e.g. the database is locked right now: the 收藏夹's key alone
            _log.debug("收藏夹所有者的订阅没能读出", exc_info=True)
            return []
        return [k for k in keys or () if k and k != new_a]

    def _offer_folder_rename(self, platform: str, old_ident: str, new_ident: str) -> str:
        """The account's @name changed: offer to rename ``<下载目录>/<platform>/<old>`` to the new name, so the next
        update finds what was downloaded (G1's rename_folder; refused while a task of the platform runs)."""
        from ..engines.base import safe_name

        base = os.path.join(str(self.s.out_dir or ""), platform)
        old_dir = os.path.join(base, safe_name(old_ident, 60))
        new_dir = os.path.join(base, safe_name(new_ident, 60))
        old, new = os.path.basename(old_dir), os.path.basename(new_dir)
        if os.path.normcase(old_dir) == os.path.normcase(new_dir) or not os.path.isdir(old_dir):
            return ""
        if os.path.exists(new_dir):
            return FOLDER_EXISTS.format(old=old, new=new)
        if not self._confirm_sub("文件夹改名", FOLDER_ASK.format(old=old, new=new)):
            return FOLDER_KEPT.format(old=old)
        spellings = self._stored_spellings(old_dir)
        try:
            ok, msg = relocate.rename_folder(self.library, old_dir, new_dir,
                                             running=lambda: relocate.running_tasks(self.sched),
                                             root=str(self.s.out_dir or "") or None)     # (v0.17: the download dir)
        except Exception as e:  # noqa: BLE001 - the rename must never break the window
            _log.exception("文件夹改名失败")
            ok, msg = False, f"{type(e).__name__}: {e}"
        if ok:                                    # (G1's message also says how many library posts followed)
            self._move_thumbs(spellings, new_dir)
            return str(msg or "") or FOLDER_RENAMED.format(new=new)
        return FOLDER_NOT_RENAMED.format(msg=msg or "未知原因", old=old, new=new)

    def _stored_spellings(self, folder: str) -> list[str]:
        """How the library spells ``folder`` (its paths keep the case they were written with, an @name in a link may
        differ); read before a rename."""
        lib = getattr(self, "library", None)
        if lib is None:
            return []
        try:
            want = os.path.normcase(os.path.normpath(os.path.abspath(folder)))
            return sorted({f[:len(want)] for f in lib.folder_posts()
                           if os.path.normcase(f) == want or os.path.normcase(f).startswith(want + os.sep)})
        except Exception:  # noqa: BLE001 - only the thumbnails need it
            return []

    def _move_thumbs(self, spellings: list[str], new_dir: str) -> None:
        """After 修改链接 renamed an author folder: its cached thumbnails follow (like 「文件夹改名…」 of 已下载内容),
        so they are not made again and the old ones do not stay behind."""
        lib = getattr(self, "library", None)
        if lib is None or not spellings:
            return
        try:
            new = os.path.normpath(os.path.abspath(new_dir))
            rename_cached((s + p[len(new):], p) for p in lib.paths_under(new) for s in spellings)
        except Exception:  # noqa: BLE001 - thumbnails are made again when they are missing
            _log.debug("缩略图没能跟着改名", exc_info=True)

    # ---------------------------------------------------------------- 「文件夹改名…」, a folder not marked yet (v0.12)
    def _folder_owners(self, platform: str, folder: str, memo: dict | None = None) -> tuple[list[str], object]:
        """已下载内容 「文件夹改名…」 of an 抖音 / B站 / 微博 / 小红书 author or list folder without ``.og_account``
        (made by v0.11, no v0.12 update since): ``(keys, follow)`` -- the account keys to record in it before the
        rename, so the next update finds it by the account, and ``follow(new folder)`` (None: nothing follows) that
        gives the subscriptions whose automatic name is this folder the new name (their next ``folder_hint``).  Who
        lives there: a subscription whose 「新」 posts in the library are in this very folder, one whose automatic name
        names it and, for an author folder named after an account id (v0.11 could not read the nickname), the
        subscription of that id - their author ids, an 抖音 合集's mix id.  A B站 list's list id is never recorded
        (final review folders-1): v0.11 keyed every list of one UP主 alike, so the 「新」 posts of a list removed since
        went to the list subscribed later (the v0.12 key migration; 修改链接 to another list of the UP主 moves them as
        well), and its automatic name may be another list's -- its name follows, and the update checks the folder's
        videos.  ([], None) = nobody known.  ``memo`` (v0.13 integration): a dict the caller keeps while it asks about
        many folders (「重复作品」): the library is read once for all of them (``Library.sources_by_folder``) and the
        subscriptions' names once per platform."""
        from ..engines.accounts import hint_parts, other_id_folder, subscription_keys
        from ..engines.base import safe_name

        path = os.path.normpath(str(folder or ""))
        name, up = os.path.basename(path), os.path.dirname(path)
        is_list = os.path.basename(up).lower() != platform
        keys: list[str] = []
        named: list[Subscription] = []

        def same(a: str, b: str) -> bool:                  # (folder names: no case on Windows)
            return bool(a) and a.casefold() == b.casefold()

        def take(sub: Subscription) -> None:
            # (no list id given: a B站 list names none, see above; an 抖音 合集's ident is its mix id)
            author, lst = subscription_keys(sub.platform, sub.kind, sub.ident)
            k = lst if is_list else author
            if not is_list and k and (":fav:" in str(sub.key or "") or other_id_folder(platform, name, k)):
                # a B站 收藏夹's link may name another user than its owner, whose folder this is; a folder named after
                # an account id is that account's (after 修改链接 the 「新」 posts here are another one's: final review
                # regr3 folders-2 / -3)
                return
            if k and k not in keys:
                keys.append(k)

        lib = getattr(self, "library", None)
        try:
            if memo is None:
                srcs = lib.sources_in(path) if lib is not None else []
            else:
                if "sources" not in memo:
                    memo["sources"] = {}              # (read once, also when that read fails)
                    memo["sources"] = lib.sources_by_folder() if lib is not None else {}
                srcs = memo["sources"].get(path.rstrip("\\/"), [])
        except Exception:  # noqa: BLE001 - e.g. the database is locked right now
            srcs = []
        for src in srcs:
            sub = self.subs.get(src)
            if sub is not None and sub.platform == platform:
                take(sub)
        names = memo.get(("names", platform)) if memo is not None else None
        if names is None:
            # (sub, automatic name's author part, its list part, the id folder's name)
            names = [(sub, *hint_parts(self._folder_hint(sub)), safe_name(sub.ident, 60))
                     for sub in self.subs.items if sub.platform == platform]
            if memo is not None:
                memo[("names", platform)] = names
        for sub, a, b, id_name in names:
            if is_list:
                hit = bool(b) and same(a, os.path.basename(up)) and same(b, name)
            elif platform in HANDLE_PLATFORMS:
                # (v0.13 integration) an X / Threads / Instagram / TikTok author folder is named after the @name: the
                # subscription of that @name downloads into it (no account key, and its automatic name is never set
                # when it equals the folder: without this 「重复作品」 knew no folder of theirs as 「在用」)
                hit = same(a, name) or same(id_name, name)
            else:
                hit = same(a, name)
                if not hit and same(id_name, name) and not (a and os.path.isdir(os.path.join(up, a))):
                    take(sub)             # (the id folder - unless its automatic name is another folder that exists)
            if hit:
                named.append(sub)
                take(sub)
        if not named:
            return keys, None
        return keys, lambda new: self._names_follow(named, is_list, name, os.path.basename(os.path.normpath(new)))

    def _names_follow(self, subs: list[Subscription], is_list: bool, old: str, new: str) -> int:
        """After 「文件夹改名…」: the automatic names of ``subs`` that named the folder ``old`` name ``new`` instead
        (the author part 「作者 / 列表」, or the list part); a name the user typed stays.  Returns how many changed."""
        n = 0
        for sub in subs:
            if not sub.name_auto:
                continue
            a, sep, b = str(sub.name or "").partition(" / ")
            if is_list and sep and b.strip().casefold() == old.casefold():
                sub.name = f"{a.strip()} / {new}"
            elif not is_list and a.strip().casefold() == old.casefold():
                sub.name = new + (f" / {b.strip()}" if sep else "")
            else:
                continue
            n += 1
        if n:
            self.subs.save()
            if self._subs_dlg is not None:
                self._subs_dlg.refresh()
        return n

    def _backfill_sub_name(self, st: TaskState) -> None:
        """A subscription still named by its id (MS4wLjABAAAA…) takes the author folder name of its task."""
        try:
            name = author_folder_name(st.folder, st.spec.out_dir, st.spec.platform, st.spec.kind)
            if name:
                self.subs.backfill_name(st.spec.url, name)
        except Exception:  # noqa: BLE001 - a nicety, never worth breaking the bookkeeping
            pass
