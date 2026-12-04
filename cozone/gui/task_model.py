"""Qt table model + progress-bar delegate for the task list.

v0.11: the 目标 column shows the author folder once a profile / collection / short-link task saved a file (not a
``sec_uid``-style id), and :class:`TaskFilterProxy` filters by 来源 (manual / subscription automatic update, from
the task's ``priority``).

v0.14: a BT task's row comes from its transfer state (``TaskState.xfer_*``, the saved snapshot ``xfer``): the phase and
the rates in 信息 (:func:`bt_info_text`), 「1.2GB/5.9GB」 in 文件, the torrent's name in 目标 (elided in the middle,
hash / folder / uploaded / bottleneck in its tooltip), 磁力 / 种子 in 类型.  The bar is ``display_progress()`` (bytes),
busy while a torrent has no size yet.  A big YouTube / B站 file being downloaded shows the time left.  The 信息 text
of a BT / YouTube row drops its ``·`` parts from the end when the column is narrow (:class:`InfoDelegate`)."""
from __future__ import annotations

import os
import time
from collections import Counter

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QPointF, QRectF, QSortFilterProxyModel, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPalette
from PySide6.QtWidgets import QApplication, QStyle, QStyledItemDelegate

from ..core import platforms as PF
from ..core import task_display as TD
from ..core.models import KIND_LABELS, LONG_PLATFORMS, PLATFORM_LABELS, LinkKind, Platform
from ..core.router import classify
from ..core.scheduler import (CANCELED, DONE, FAILED, NEED_LOGIN, NEED_VERIFY, PAUSED, PRIORITY_NORMAL, QUEUED,
                              RUNNING, STATUS_LABELS, TaskState)
from ..core.subscriptions import type_text
from ..core.task_state import priority_tier, size_text
from . import theme
from .app import SEMANTIC_COLORS, ui_color
from .bandwidth_display import local_wait_text

COLUMNS = ["平台", "类型", "目标", "状态", "进度", "文件", "信息"]
COL_PROGRESS = 4
COL_STATUS = 3
COL_TARGET, COL_FILES, COL_INFO = 2, 5, 6
PRIORITY_TIP = "排在手动任务后，可右键置顶"
# v0.16: the 状态 tooltip of a queued / paused task by its priority tier (core.task_state.priority_tier)
BULK_PRIORITY_TIP = "排在手动和订阅任务后，可右键置顶"
PRIORITY_TIPS = {"auto": PRIORITY_TIP, "bulk": BULK_PRIORITY_TIP}
# v0.14 BT rows: the 信息 text per transfer state (events.TRANSFER_STATES; downloading: bt_info_text)
BT_STATE_TEXTS = {
    "metadata": "正在获取种子信息…（已连接 {peers} 个节点）",
    "checking": "校验 {pct}%",
    "stalled": "没有可用的节点，继续等待…",
    "moving": "正在移到保存位置…",
    "finished": "下载完成，正在收尾…",
}
# (v0.14 review ux_docs-5: stalled with peers connected - none of them has the missing data)
BT_STALLED_SOME = "连上 {peers} 个节点，但缺的数据没有人有，继续等待…"
BT_KIND_MAGNET, BT_KIND_TORRENT = "磁力", "种子"
INFO_SEP = " · "
# v0.14: the time left of the file downloading now, for a big file of these platforms (v0.18: then every other
# platform whose descriptor says ``eta``, in registry order)
ETA_PLATFORMS = ("youtube", "bilibili") + tuple(k for k in PF.keys(eta=True) if k not in ("youtube", "bilibili"))
ETA_MIN_BYTES = 20 * 1024 * 1024
# v0.16 display-only texts: the prefixes the 状态 pill makes redundant in 信息, a listing still being read, the
# progress cell's tooltip
DONE_PREFIXES = ("不完整：", "完成：")
LISTING_NOTE = "列表读取中"
COUNT_TIP = ("列表读取中：已找到 {n} 个文件（{files}）")
FETCH_TIP = "正在读取列表，还未找到文件"
FILES_TIP = "新下载 {ok} · 已存在 {skip}"

# status filter combo: label -> set of scheduler statuses (None = no status filter).  需要登录 / 需要验证 also match
# a DONE task whose login stopped working half-way (``TaskState.login_problem``), as the status bar counts it
STATUS_FILTERS: list[tuple[str, frozenset | None]] = [
    ("全部", None),
    ("排队中", frozenset({QUEUED})),
    ("下载中", frozenset({RUNNING})),
    ("已完成", frozenset({DONE})),
    ("失败", frozenset({FAILED})),
    ("需要登录", frozenset({NEED_LOGIN})),
    ("需要验证", frozenset({NEED_VERIFY})),
    ("已暂停/取消", frozenset({PAUSED, CANCELED})),
    ("需要处理", TD.ACTION_STATUSES),                    # v0.16: the 「需要处理」 chip
]
# v0.16 the 状态 chips (key, label, the statuses the proxy matches, tooltip); 「全部」 is the bar's own first chip
STATUS_FACETS: list[tuple[str, str, frozenset, str]] = [
    ("running", "下载中", frozenset({RUNNING}), "正在下载的任务（也包括还在获取作品列表的）"),
    ("queued", "排队", frozenset({QUEUED}), "排队等待开始的任务"),
    ("action", "需要处理", TD.ACTION_STATUSES, "失败、需要登录、需要验证、不完整或部分失败的任务"),
    ("done", "已完成", frozenset({DONE}), "已经下载结束的任务（也包括不完整 / 部分失败的）"),
    ("paused", "已暂停", frozenset({PAUSED, CANCELED}), "已暂停和已取消的任务"),
]


def status_keys(st) -> tuple:
    """(scheduler status, half-way login problem, display status) of a task: what the 状态 filter compares."""
    return (getattr(st, "status", ""), getattr(st, "login_problem", "") or "", TD.display_status(st))


def status_matches(st, statuses) -> bool:
    """The 状态 filter's rule: the task's status, half-way login problem or display status is in ``statuses``."""
    return any(k in statuses for k in status_keys(st) if k)

# v0.11 source filter combo: label -> TaskFilterProxy.source ('' = every task); v0.16: the bulk import rows.  The
# values are the priority tiers (core.task_state.priority_tier)
SOURCE_MANUAL, SOURCE_AUTO, SOURCE_BULK = "manual", "auto", "bulk"
SOURCE_FILTERS: list[tuple[str, str]] = [("全部来源", ""), ("手动添加", SOURCE_MANUAL), ("订阅自动更新", SOURCE_AUTO),
                                         ("批量导入", SOURCE_BULK)]
SOURCE_TIP = "按来源筛选，置顶的自动任务算手动"
# 目标 shows the author folder for these link kinds once a file was saved (a post keeps its id)
FOLDER_TARGET_KINDS = (LinkKind.PROFILE.value, LinkKind.COLLECTION.value, LinkKind.SHORT.value)


def task_source(st) -> str:
    """Where a task came from by its priority tier: 'manual' | 'auto' (subscription automatic update) | 'bulk'."""
    return priority_tier(getattr(st, "priority", PRIORITY_NORMAL))


def is_auto_task(st) -> bool:
    """A subscription *automatic* update task (v0.16: the 'auto' priority tier - a bulk import row is not one)."""
    return task_source(st) == SOURCE_AUTO

# status / platform -> semantic colour name (gui.app.SEMANTIC_COLORS); resolved per theme at paint time.
# PAUSED has no semantic colour of its own: it is drawn in the palette's muted text (see status_color).
STATUS_COLORS = {
    DONE: "ok",
    FAILED: "error",
    NEED_LOGIN: "warn",
    NEED_VERIFY: "warn",
    RUNNING: "running",
    PAUSED: "muted",
}

PLATFORM_COLORS = {p: p for p in PF.keys() if p in SEMANTIC_COLORS}       # (v0.16: the platform registry's order)


def paused_color() -> QColor:
    """Colour of the 已暂停 status: the theme's muted text, or (when the theme table has no such entry) the
    palette's placeholder text, so it is always distinct from the live statuses and readable in both modes."""
    c = ui_color("muted")
    if c.isValid():
        return c
    app = QApplication.instance()
    return app.palette().color(QPalette.PlaceholderText) if app is not None else QColor()


def status_color(status: str) -> QColor:
    """Theme-aware foreground colour of a task status (invalid QColor = default text)."""
    if status == PAUSED:
        return paused_color()
    name = STATUS_COLORS.get(status)
    return ui_color(name) if name else QColor()


def platform_color(platform: str) -> QColor:
    name = PLATFORM_COLORS.get(platform)
    return ui_color(name) if name else QColor()


def is_long(st) -> bool:
    """A BT task (``models.LONG_PLATFORMS``)."""
    try:
        return st.spec.platform in LONG_PLATFORMS
    except AttributeError:
        return False


def bt_ident(st) -> str:
    """The torrent's ident (40 hex / 'm' + 64 hex) of a BT task, '' when its link names none."""
    from ..core import torrent_meta as TM

    return TM.magnet_ident(getattr(getattr(st, "spec", None), "url", ""))


def bt_name(st) -> str:
    """A BT task's name: the torrent's (transfer events / snapshot), else the magnet's dn, else the hash's start;
    direction overrides and control characters show as '�' (they could disguise a name, as in the file list)."""
    from .bt_files_dialog import display_name

    name = str(getattr(st, "xfer_name", "") or "").strip()
    if name:
        return display_name(name)
    from ..core import torrent_meta as TM

    try:
        m = TM.parse_magnet(st.spec.url)
    except (ValueError, AttributeError):
        return display_name(getattr(getattr(st, "spec", None), "url", ""))
    return display_name((m.name or "").strip() or (f"{m.ident[:8]}…" if m.ident else st.spec.url))


def _target(st: TaskState) -> str:
    """The 目标 column: the link's user / post id, else the url; v0.11: for a profile / collection / short link the
    author folder (``st.folder``, known once a file was saved) instead of an id like ``MS4wLjABAAAA…``.
    ``classify`` runs a dozen regexes, and the filter proxy asks for this on every row for every keystroke, so
    the result is cached on the task (keyed by the url, which a retry / resume may refresh, and the folder).
    v0.14: a BT task shows the torrent's name (:func:`bt_name`)."""
    folder = getattr(st, "folder", "") or ""
    long = is_long(st)
    if long:
        folder = "\0" + str(getattr(st, "xfer_name", "") or "")       # (its name, not its folder, decides)
    cached = getattr(st, "_target_cache", None)
    if cached is not None and cached[0] == st.spec.url and cached[1] == folder:
        return cached[2]
    name = os.path.basename(folder.rstrip("\\/")) if folder and st.spec.kind in FOLDER_TARGET_KINDS else ""
    if long:
        text = bt_name(st)
    elif name:
        text = name
    elif st.spec.platform == "sites":
        text = TD.site_target(st)
    else:
        r = classify(st.spec.url)
        text = yt_handle(st.spec.url, r) or r.ident or st.spec.url
    try:
        st._target_cache = (st.spec.url, folder, text)
    except AttributeError:          # a slotted / frozen stand-in: just don't cache
        pass
    return text


def yt_handle(url: str, route) -> str:
    """A YouTube channel named by its @handle: the handle as the link spells it (``Route.ident`` keeps it in lower
    case), as the 订阅 window shows it; '' for any other link."""
    ident = str(getattr(route, "ident", "") or "")
    if getattr(route, "platform", None) != Platform.YOUTUBE or not ident.startswith("@"):
        return ""
    from urllib.parse import unquote, urlparse

    try:
        first = next((p for p in urlparse(str(url or "")).path.split("/") if p), "")
    except ValueError:
        return ""
    handle = unquote(first)
    return handle if handle.lower() == ident.lower() else ""


def size_short(n) -> str:
    """Bytes as 「1.2GB」 / 「180.0MB」 / 「0B」 (the 文件 column of a BT task)."""
    return fmt_bytes(n) if n else "0B"


def rate_text(n) -> str:
    """Bytes / s as 「112MB/s」 / 「1.0MB/s」 / 「512KB/s」 / 「0B/s」: one decimal below 100 of the unit."""
    try:
        v = max(0.0, float(n or 0))
    except (TypeError, ValueError):
        v = 0.0
    for unit in ("B", "KB", "MB", "GB"):
        if v < 1024 or unit == "GB":
            if unit == "B":
                return f"{v:.0f}B/s"
            return f"{v:.0f}{unit}/s" if v >= 100 else f"{v:.1f}{unit}/s"
        v /= 1024
    return f"{v:.1f}GB/s"


def eta_text(seconds) -> str:
    """Seconds left as 「52 秒」 / 「4 分 20 秒」 / 「1 小时 5 分」 / 「2 天 3 小时」."""
    try:
        s = max(0, int(round(float(seconds))))
    except (TypeError, ValueError):
        return ""
    if s < 60:
        return f"{s} 秒"
    if s < 3600:
        m, r = divmod(s, 60)
        return f"{m} 分" + (f" {r} 秒" if r else "")
    if s < 86400:
        h, r = divmod(s, 3600)
        m = r // 60
        return f"{h} 小时" + (f" {m} 分" if m else "")
    d, r = divmod(s, 86400)
    h = r // 3600
    return f"{d} 天" + (f" {h} 小时" if h else "")


def bt_info_text(st) -> str:
    """The 信息 column of a running BT task: its phase (``BT_STATE_TEXTS``) or, while it downloads,
    「↓112MB/s ↑1.0MB/s · 剩余 52 秒 · 节点 63（做种 41）」 with the bottleneck hint after the rates; the stop note
    (``st.message``) while its worker saves the resume point; ``st.message`` before the first transfer event."""
    if getattr(st, "stopping", "") or st.status != RUNNING:
        return st.message or ""
    state = str(getattr(st, "xfer_state", "") or "")
    if not state:
        return st.message or ""
    if state == "downloading":
        parts = [f"↓{rate_text(st.current_speed())} ↑{rate_text(st.current_up_speed())}"]
        hint = str(getattr(st, "xfer_hint", "") or "").strip()
        if hint:
            parts.append(hint)
        eta = getattr(st, "xfer_eta", None)
        if eta is not None:
            parts.append(f"剩余 {eta_text(eta)}")
        # (v0.14 review ux_docs-5: 「做种」 for the seeds - 「种子」 is a torrent everywhere else)
        parts.append(f"节点 {int(st.xfer_peers or 0)}（做种 {int(st.xfer_seeds or 0)}）")
        return INFO_SEP.join(parts)
    total = int(st.xfer_total or 0)
    pct = int(min(1.0, max(0, int(st.xfer_done or 0)) / total) * 100) if total > 0 else 0
    tmpl = BT_STALLED_SOME if (state == "stalled" and int(st.xfer_peers or 0) > 0) else BT_STATE_TEXTS.get(state)
    if tmpl is None:
        return st.message or ""
    return tmpl.format(peers=int(st.xfer_peers or 0), seeds=int(st.xfer_seeds or 0), pct=pct)


def _web_info_text(st) -> str:
    """The 信息 column of a running web task: the file downloading now, its bytes and the speed; v0.14: the time left
    of a big YouTube / B站 file."""
    size = (f"  {_fmt_bytes(st.cur_done)}/{_fmt_bytes(st.cur_total)}" if st.cur_total
            else f"  {_fmt_bytes(st.cur_done)}" if st.cur_done else "")
    speed = st.current_speed()
    text = f"{st.cur_name}{size}" + (f" · {_fmt_bytes(speed)}/s" if speed else "")
    try:
        # (v0.14 review core-4: what is left of everything downloading now - the video and the audio stream together -
        # at the task's speed, not of the stream the last bytes event named)
        done, total = st.inflight()
        left = total - done
        big = st.spec.platform in ETA_PLATFORMS and total >= ETA_MIN_BYTES
    except (TypeError, ValueError, AttributeError):
        left, big = 0, False
    if big and speed > 0 and left > 0:
        text += f"{INFO_SEP}剩余 {eta_text(left / speed)}"
    return text


def shown_message(st) -> str:
    """``st.message`` as the 信息 column shows it (v0.16, display only): a finished task's message without the
    「不完整：」「完成：」 the status pill says already."""
    msg = str(getattr(st, "message", "") or "")
    if getattr(st, "status", "") == DONE:
        for prefix in DONE_PREFIXES:
            if msg.startswith(prefix):
                msg = msg[len(prefix):]
    return msg


def _bandwidth_wait_text(st) -> str:
    if (st.status != RUNNING or getattr(st, "canceled", False) or getattr(st, "pausing", False)
            or getattr(st, "stopping", "") or getattr(st, "error_kind", "") in ("need_login", "need_verify", "local")):
        return ""
    return local_wait_text(getattr(st, "bandwidth_wait", None))


def info_text(st) -> str:
    """The 信息 column (also its tooltip for a running task); v0.16: a listing still being read says so first."""
    if is_long(st):
        text = bt_info_text(st) if st.status == RUNNING else shown_message(st)
    elif st.status == RUNNING and st.cur_name:
        text = _web_info_text(st)
        text = LISTING_NOTE + INFO_SEP + text if TD.progress_mode(st) == "count" else text
    else:
        text = shown_message(st)
    waiting = _bandwidth_wait_text(st)
    return INFO_SEP.join(part for part in (text, waiting) if part)


def bt_target_tip(st) -> str:
    """The 目标 tooltip of a BT task: name, hash, folder, uploaded total, bottleneck hint."""
    lines = [f"名称：{bt_name(st)}"]
    ident = bt_ident(st)
    if ident:
        lines.append(f"哈希：{ident}")
    opts = getattr(st.spec, "options", None)
    bt = getattr(opts, "bt", None) if opts is not None else None
    folder = st.folder or (bt.get("root") if isinstance(bt, dict) else "") or ""
    if folder:
        lines.append(f"文件夹：{folder}")
    lines.append(f"已上传：{size_text(getattr(st, 'xfer_uploaded', 0))}")
    hint = str(getattr(st, "xfer_hint", "") or "").strip()
    if hint:
        lines.append(f"瓶颈：{hint}")
    return "\n".join(lines)


def _files_text(st: TaskState) -> str:
    if is_long(st) and int(getattr(st, "xfer_total", 0) or 0) > 0:         # v0.14: 「1.2GB/5.9GB」
        return f"{size_short(st.xfer_done)}/{size_short(st.xfer_total)}"
    if st.total or st.finished:
        # v0.16: a listing still being read shows the plain count (「1,820」 - a 1820/1830 reads like a share it is not)
        count = not is_long(st) and TD.progress_mode(st) == "count"
        s = f"{st.finished:,}" if count else f"{st.finished}/{max(st.total, st.finished)}"
        if st.fail:
            s += f"（失败{st.fail}）"
        return s
    return ""


def _ranges(rows: list[int]) -> list[tuple[int, int]]:
    """Sorted row numbers -> maximal contiguous (first, last) ranges."""
    out: list[tuple[int, int]] = []
    for r in rows:
        if out and out[-1][1] == r - 1:
            out[-1] = (out[-1][0], r)
        else:
            out.append((r, r))
    return out


def _label_platform(p: str) -> str:
    try:
        return PLATFORM_LABELS[Platform(p)]
    except ValueError:
        return p


label_platform = _label_platform       # (v0.14: every platform, 'bt' -> 「BT / 磁力」; the mw_* label helpers)


def _bt_kind(st) -> str:
    """类型 of a BT task: 种子 when it was added from a .torrent file, else 磁力."""
    bt = getattr(getattr(st.spec, "options", None), "bt", None)
    return BT_KIND_TORRENT if isinstance(bt, dict) and bt.get("torrent") else BT_KIND_MAGNET


def _display_progress(st) -> float:
    """The bar's value: ``TaskState.display_progress()`` (v0.14), ``progress()`` for a stand-in without it."""
    fn = getattr(st, "display_progress", None)
    return fn() if callable(fn) else st.progress()


def progress_busy(st) -> bool:
    """The bar is the busy indicator: a running task that knows no total yet (v0.14: a BT task by its transfer
    total - it has file events only at its end - every other task by its file count, as before)."""
    if not st or st.status != RUNNING:
        return False
    if is_long(st):
        return int(getattr(st, "xfer_total", 0) or 0) == 0
    return st.total == 0


def _label_kind(k: str) -> str:
    try:
        return KIND_LABELS[LinkKind(k)]
    except ValueError:
        return k


def _type_text(st) -> str:
    """The 类型 cell of a web task (``subscriptions.type_text``: YouTube's 播放列表 and one-tab channel links)."""
    return type_text(st.spec.kind, st.spec.platform, st.spec.url)


def fmt_bytes(n) -> str:
    if not n:
        return "0"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}TB"


_fmt_bytes = fmt_bytes


def progress_tip(st) -> str:
    """The 进度 cell's tooltip (v0.16): why a listing shows a count instead of a share, and the files so far."""
    files = FILES_TIP.format(ok=f"{int(st.ok or 0):,}", skip=f"{int(st.skip or 0):,}")
    if st.fail:
        files += f" · 失败 {int(st.fail):,}"
    mode = TD.progress_mode(st)
    if mode == "count":
        n = max(int(st.total or 0), st.finished)
        return COUNT_TIP.format(n=f"{n:,}", files=files)
    if mode == "busy":
        return FETCH_TIP
    if mode == "idle" or not (st.finished or st.total):
        return ""
    return files


class TaskModel(QAbstractTableModel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.rows: list[TaskState] = []
        self._index: dict[str, int] = {}
        # v0.16: what a queued row waits for (task id -> text; set once per refresh by the window, display only) and
        # the rows counted by (platform, status keys) for the filter chips (kept up to date by upsert / remove_ids)
        self.waits: dict[str, str] = {}
        self._facet_of: dict[str, tuple] = {}
        self.facet_counts: Counter = Counter()
        # Presentation aggregates follow task IDs, never row numbers: sorting,
        # filtering and archiving must not leave a cached row pointing at another task.
        self._running_ids: set[str] = set()
        self._site_of: dict[str, str] = {}
        self.site_domain_counts: Counter = Counter()

    # ---------------------------------------------------------------- Qt API
    def rowCount(self, parent=QModelIndex()):  # noqa: B008 - Qt's own signature (an invalid index default)
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()):  # noqa: B008
        return len(COLUMNS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if orientation == Qt.Horizontal and role == Qt.DisplayRole:
            return COLUMNS[section]
        return None

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        st = self.rows[index.row()]
        c = index.column()
        if role == Qt.DisplayRole:
            if c == 0:
                return TD.platform_text(st)
            if c == 1:
                return _bt_kind(st) if is_long(st) else _type_text(st)
            if c == 2:
                return _target(st)
            if c == 3:
                return TD.label(st)                 # v0.16: the display status (不完整 / 部分失败 / 获取中 …)
            if c == COL_PROGRESS:
                return _display_progress(st)
            if c == 5:
                return _files_text(st)
            if c == 6:
                wait = self.waits.get(st.id) if st.status == QUEUED else None
                return wait or info_text(st)
        if role == Qt.ToolTipRole:
            if c == 0 and st.spec.platform == "sites":
                return "其他网站：" + (TD.site_domain(st) or "未知网站")
            if c == 2:
                if is_long(st):
                    return bt_target_tip(st)
                return st.spec.url + (f"\n文件夹：{st.folder}" if st.folder else "")
            if c == COL_STATUS and st.status in (QUEUED, PAUSED) and task_source(st) in PRIORITY_TIPS:
                return PRIORITY_TIPS[task_source(st)]
            if c == COL_PROGRESS:
                return progress_tip(st) or None
            if c == 6 and st.status == QUEUED and self.waits.get(st.id):
                wait = self.waits[st.id]
                return wait + (f"\n{st.message}" if st.message and st.message != wait else "")
            if c == 5 and is_long(st) and (st.bytes_done or getattr(st, "xfer_files", 0)):
                files = int(getattr(st, "xfer_files", 0) or 0)
                return INFO_SEP.join(([f"{files} 个文件"] if files else [])
                                     + ([f"本任务已传输 {_fmt_bytes(st.bytes_done)}"] if st.bytes_done else []))
            if c == 5 and st.bytes_done:
                return f"本任务已传输 {_fmt_bytes(st.bytes_done)}"
            if c == 6:
                # (the rows whose 信息 drops parts keep the whole text here; the other platforms as before)
                if st.status == RUNNING and (is_long(st) or (st.cur_name and st.spec.platform in FIT_PLATFORMS)
                                             or _bandwidth_wait_text(st)):
                    return info_text(st)
                return st.message
        if role == Qt.ForegroundRole:
            if c == 3 and st.status in STATUS_COLORS:
                return status_color(st.status)
            if c == 0 and st.spec.platform in PLATFORM_COLORS:
                return platform_color(st.spec.platform)
        if role == Qt.UserRole:
            return st
        return None

    # ---------------------------------------------------------------- updates
    def upsert(self, st: TaskState) -> None:
        row = self._index.get(st.id)
        self._count(st)
        if row is None:
            self.beginInsertRows(QModelIndex(), len(self.rows), len(self.rows))
            self._index[st.id] = len(self.rows)
            self.rows.append(st)
            self.endInsertRows()
        else:
            if self.rows[row] is not st:
                self.waits.pop(st.id, None)
            self.rows[row] = st
            self.dataChanged.emit(self.index(row, 0), self.index(row, len(COLUMNS) - 1))

    # ---------------------------------------------------------------- v0.16 filter chip counts / queued rows' waits
    def _count(self, st) -> bool:
        """Count ``st`` under its (platform, status keys); True when that changed."""
        if st.status == RUNNING:
            self._running_ids.add(st.id)
        else:
            self._running_ids.discard(st.id)
        domain = TD.site_domain(st)
        old_domain = self._site_of.get(st.id, "")
        if domain != old_domain:
            if old_domain:
                self.site_domain_counts[old_domain] -= 1
                if self.site_domain_counts[old_domain] <= 0:
                    del self.site_domain_counts[old_domain]
            if domain:
                self._site_of[st.id] = domain
                self.site_domain_counts[domain] += 1
            else:
                self._site_of.pop(st.id, None)
        key = (str(getattr(st.spec, "platform", "") or ""), status_keys(st))
        old = self._facet_of.get(st.id)
        if old == key:
            return False
        if old is not None:
            self.facet_counts[old] -= 1
            if self.facet_counts[old] <= 0:
                del self.facet_counts[old]
        self._facet_of[st.id] = key
        self.facet_counts[key] += 1
        return True

    def recount(self) -> None:
        """Count every row again (after task states were changed without an update)."""
        self._facet_of, self.facet_counts = {}, Counter()
        self._running_ids, self._site_of, self.site_domain_counts = set(), {}, Counter()
        for st in self.rows:
            self._count(st)

    def set_waits(self, waits: dict) -> None:
        """The queued rows' wait texts (``task_display.wait_text``), repainting only the rows whose text changed."""
        old, self.waits = self.waits, dict(waits)
        for tid in set(old) | set(waits):
            if old.get(tid) != waits.get(tid):
                row = self._index.get(tid)
                if row is not None:
                    self.dataChanged.emit(self.index(row, COL_INFO), self.index(row, COL_INFO))

    def refresh_running(self) -> None:
        """Repaint the progress/info cells of running rows (speed display ticks once a second)."""
        rows = []
        for tid in tuple(self._running_ids):
            row = self._index.get(tid)
            if row is not None and self.rows[row].status == RUNNING:
                rows.append(row)
            else:
                self._running_ids.discard(tid)
        for first, last in _ranges(sorted(rows)):
            self.dataChanged.emit(self.index(first, COL_PROGRESS), self.index(last, len(COLUMNS) - 1))

    def remove_ids(self, ids: set[str]) -> None:
        """Drop the rows of ``ids`` as proper row removals (contiguous ranges, bottom-up), so the view keeps
        its selection, current index, scroll position and the log pane for every row that stays.  (A model
        reset would silently deselect the task the user is looking at each time the archive takes rows.)"""
        gone = sorted(i for i, st in enumerate(self.rows) if st.id in ids)
        if not gone:
            return
        for i in gone:
            tid = self.rows[i].id
            self._running_ids.discard(tid)
            domain = self._site_of.pop(tid, "")
            if domain:
                self.site_domain_counts[domain] -= 1
                if self.site_domain_counts[domain] <= 0:
                    del self.site_domain_counts[domain]
            key = self._facet_of.pop(self.rows[i].id, None)
            if key is not None:
                self.facet_counts[key] -= 1
                if self.facet_counts[key] <= 0:
                    del self.facet_counts[key]
            self.waits.pop(self.rows[i].id, None)
        for first, last in reversed(_ranges(gone)):
            self.beginRemoveRows(QModelIndex(), first, last)
            del self.rows[first:last + 1]
            self._index = {st.id: i for i, st in enumerate(self.rows)}
            self.endRemoveRows()

    def set_order(self, ids: list[str]) -> None:
        """Re-arrange the rows to follow ``ids`` (the scheduler's display order after 置顶 / 移到队尾); rows
        whose id is not listed keep their relative order at the end.  No-op when nothing moves.  Done as a
        layout change with persistent indexes moved along, so selection and the current (keyboard) row follow
        their tasks instead of being wiped by a reset."""
        pos = {tid: k for k, tid in enumerate(ids)}
        new = sorted(self.rows, key=lambda st: (pos.get(st.id, len(pos)), self._index.get(st.id, 0)))
        if [st.id for st in new] == [st.id for st in self.rows]:
            return
        self.layoutAboutToBeChanged.emit()
        old_persistent = self.persistentIndexList()
        old_rows = {id(st): i for i, st in enumerate(self.rows)}
        self.rows = new
        self._index = {st.id: i for i, st in enumerate(new)}
        new_rows = {id(st): i for i, st in enumerate(new)}
        by_old_row = {old_rows[k]: new_rows[k] for k in old_rows}
        to = [self.index(by_old_row.get(ix.row(), ix.row()), ix.column()) if ix.isValid() else ix
              for ix in old_persistent]
        self.changePersistentIndexList(old_persistent, to)
        self.layoutChanged.emit()

    def task_at(self, row: int) -> TaskState | None:
        return self.rows[row] if 0 <= row < len(self.rows) else None


class TaskFilterProxy(QSortFilterProxyModel):
    """Search / status / platform / source filter over :class:`TaskModel`.

    The view shows this proxy; everything that needs the task behind a view row
    goes through :meth:`task_at` (which maps back to the source model).  Filters
    are applied with ``invalidateFilter`` so the selection of rows that stay
    visible survives task updates.  ``cleared`` fires from :meth:`clear` (the 来源 combo follows it).

    v0.16: ``platforms`` (a set; empty = every platform, :meth:`set_platforms`) next to the one-platform
    ``set_platform``; ``statuses`` may name display statuses (core.task_display: 不完整, 部分失败, 获取中 …) as well as
    the scheduler's - a row matches when its status, its half-way login problem or its display status is in the set;
    来源 also knows the bulk import rows (``SOURCE_BULK``).
    """

    cleared = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.text = ""
        self.statuses: frozenset | None = None
        self.platform = ""
        self.platforms: frozenset = frozenset()
        self.source = ""                    # v0.11: "" | SOURCE_MANUAL | SOURCE_AUTO (v0.16: | SOURCE_BULK)
        self.task_scope: dict[str, tuple[str, int, int]] | None = None
        self.task_scope_mode = ""
        self.setDynamicSortFilter(True)

    # ---------------------------------------------------------------- filters
    @property
    def active(self) -> bool:
        return bool(self.text or self.statuses is not None or self.platforms or self.source or self.task_scope is not None)

    # Qt 6.10+ wants beginFilterChange() / endFilterChange() around a filter change; older Qt only has
    # invalidate(Rows)Filter().  Both keep the mapping (and therefore the selection) of rows that stay visible.
    def _begin(self) -> None:
        begin = getattr(self, "beginFilterChange", None)
        if begin is not None:
            begin()

    def _end(self) -> None:
        end = getattr(self, "endFilterChange", None)
        if end is not None:
            end()
            return
        (getattr(self, "invalidateRowsFilter", None) or self.invalidateFilter)()

    def set_text(self, text: str) -> None:
        self._begin()
        self.text = (text or "").strip().lower()
        self._end()

    def set_statuses(self, statuses: frozenset | None) -> None:
        self._begin()
        self.statuses = frozenset(statuses) if statuses is not None else None
        self._end()

    def set_platform(self, platform: str) -> None:
        """One platform ('' = every platform); the same as ``set_platforms({platform})``."""
        self.set_platforms({platform} if platform else ())

    def set_platforms(self, platforms) -> None:
        """v0.16: the platforms to show (an empty set = every platform)."""
        ps = frozenset(str(p) for p in (platforms or ()) if p)
        self._begin()
        self.platforms = ps
        self.platform = next(iter(ps)) if len(ps) == 1 else ""
        self._end()

    def set_source(self, source: str) -> None:
        """v0.11 来源: ``SOURCE_MANUAL`` / ``SOURCE_AUTO`` / ``SOURCE_BULK`` (v0.16) / '' (every task)."""
        self._begin()
        self.source = source if source in (SOURCE_MANUAL, SOURCE_AUTO, SOURCE_BULK) else ""
        self._end()

    def clear(self) -> None:
        self._begin()
        self.text, self.statuses, self.platform, self.platforms, self.source = "", None, "", frozenset(), ""
        self.task_scope = None
        self.task_scope_mode = ""
        self._end()
        self.cleared.emit()

    def set_task_scope(self, refs, *, mode: str = "") -> None:
        """None clears scope; an empty iterable deliberately matches no rows."""
        if mode not in ("", "unfinished"):
            raise ValueError("unknown task scope mode")
        scope = None if refs is None else {
            ref.task_id: (ref.owner_token, ref.membership, ref.attempt_epoch)
            for ref in refs if ref.owner_token}
        self._begin()
        self.task_scope = scope
        self.task_scope_mode = mode if scope is not None else ""
        self._end()

    # ---------------------------------------------------------------- lookup
    def task_at(self, row: int) -> TaskState | None:
        """Task behind a *proxy* row."""
        src = self.sourceModel()
        if src is None:
            return None
        idx = self.mapToSource(self.index(row, 0))
        return src.task_at(idx.row()) if idx.isValid() else None

    def filterAcceptsRow(self, source_row: int, source_parent: QModelIndex) -> bool:  # noqa: N802
        src = self.sourceModel()
        st = src.task_at(source_row) if src is not None else None
        if st is None:
            return False
        if self.task_scope is not None:
            from ..core.task_control import task_scope_identity

            expected = self.task_scope.get(st.id)
            if expected is None or task_scope_identity(st) != expected:
                return False
            if self.task_scope_mode == "unfinished" and st.status not in {QUEUED, RUNNING, PAUSED}:
                return False
        if self.platforms and st.spec.platform not in self.platforms:
            return False
        if self.statuses is not None and st.status not in self.statuses and not status_matches(st, self.statuses):
            return False
        if self.source and task_source(st) != self.source:
            return False
        if self.text:
            # the same texts the visible columns show (bar the progress bar), read straight from the task
            # (no data() round trips, and the 目标 column comes from its per-task cache - see _target)
            hay = (_label_platform(st.spec.platform), _bt_kind(st) if is_long(st) else _label_kind(st.spec.kind),
                   "" if is_long(st) else _type_text(st), _target(st),
                   STATUS_LABELS.get(st.status, st.status), TD.label(st), _files_text(st), st.message,
                   st.cur_name if st.status == RUNNING else "",
                   st.spec.url, st.spec.platform, st.status, st.folder)
            needle = self.text
            if not any(needle in str(v).lower() for v in hay if v):
                return False
        return True


# v0.16 the 进度 cell: [bar] [text], the bar left to right on a 6 px track (theme.paint_progress)
PROGRESS_PAD = 8                # inside the cell, left and right
PROGRESS_GAP = 8                # between the bar and its text
PROGRESS_TEXT_W = 84            # the text slot right of the bar (「1,830 个文件」, 「100%」)
BUSY_FPS = 12                   # frames per second of the sliding blocks (the window's animation timer)


def progress_layout(rect, text_w: float = PROGRESS_TEXT_W) -> tuple[QRectF, QRectF]:
    """(bar rect, text rect) of a 进度 cell: the bar fills what the text slot leaves, the text slot at most half."""
    r = QRectF(rect).adjusted(PROGRESS_PAD, 0, -PROGRESS_PAD, 0)
    tw = min(float(text_w), max(0.0, r.width() * 0.5))
    bar = QRectF(r.left(), r.top(), max(8.0, r.width() - tw - PROGRESS_GAP), r.height())
    text = QRectF(bar.right() + PROGRESS_GAP, r.top(), max(0.0, r.right() - bar.right() - PROGRESS_GAP), r.height())
    return bar, text


def progress_label(st, fm: QFontMetrics, width: float) -> str:
    """``task_display.progress_text`` for a slot ``width`` px wide: 「1,830 个文件 · 列表读取中」, else
    「1,830 个文件」, else elided."""
    text = TD.progress_text(st)
    if not text or fm.horizontalAdvance(text) <= width:
        return text
    head = text.split(INFO_SEP)[0]
    if fm.horizontalAdvance(head) <= width:
        return head
    return fm.elidedText(head, Qt.ElideRight, int(max(0.0, width)))


class ProgressDelegate(QStyledItemDelegate):
    """进度 (v0.16): the bar fills from the left in the colour of the task's display status - a known share (one work,
    a torrent by bytes, a listing that settled), a sliding block while a listing is still read (its total grows with
    every file found) or nothing is found yet, the empty track while queued - and its text sits right of it
    (``task_display.progress_text``).  The row background is style_table's; this paints the content only."""

    # QPC on Windows: Python 3.12 monotonic may be quantized to 15.625ms.
    # Pixel tests can still inject a deterministic clock without changing business timers.
    clock = staticmethod(time.perf_counter)

    def paint(self, painter, option, index):
        st = index.data(Qt.UserRole)
        if st is None:
            return
        selected = bool(option.state & QStyle.State_Selected)
        bar, slot = progress_layout(option.rect)
        value = TD.progress_value(st)
        mode = TD.progress_mode(st)
        role = theme.STATUS_ROLE.get(TD.display_status(st), "muted")
        phase = None
        if value is None:
            window = option.widget.window() if option.widget is not None else None
            policy = getattr(window, "motion_policy", None)
            phase = 0.5 if policy is not None and not policy.enabled else theme.busy_phase(self.clock())
        theme.paint_progress(painter, bar, value=value, role=role, phase=phase, selected=selected)
        font = theme.tabular(option.font)
        text = progress_label(st, QFontMetrics(font), slot.width())
        if text:
            painter.save()
            try:
                painter.setFont(font)
                painter.setPen(theme.token("text" if mode in ("ratio", "count", "busy") else "muted"))
                painter.drawText(slot, Qt.AlignVCenter | Qt.AlignLeft, text)
            finally:
                painter.restore()


def busy_row(st) -> bool:
    """A row whose bar is a sliding block (count / busy mode): the window's animation timer repaints it."""
    return st is not None and TD.progress_value(st) is None


class StatusDelegate(QStyledItemDelegate):
    """状态 (v0.16): a pill in the colour of the display status (下载中 accent, 完成 green, 不完整 / 部分失败 / 需要登录
    amber, 失败 red, the rest grey)."""

    def paint(self, painter, option, index):
        st = index.data(Qt.UserRole)
        if st is None:
            return
        status = TD.display_status(st)
        font = QFont(option.font)
        font.setPointSizeF(max(1.0, font.pointSizeF() * 0.92))
        theme.paint_pill(painter, QRectF(option.rect).adjusted(8, 0, -4, 0), TD.LABELS.get(status, status),
                         theme.STATUS_ROLE.get(status, "muted"), font=font,
                         selected=bool(option.state & QStyle.State_Selected))


class PlatformDelegate(QStyledItemDelegate):
    """平台 (v0.16): the platform's colour dot and its name in the text colour."""

    DOT_X = 12                  # the dot's left edge in the cell

    def paint(self, painter, option, index):
        st = index.data(Qt.UserRole)
        if st is None:
            return
        r = QRectF(option.rect)
        if st.spec.platform == "sites":
            theme.paint_mark(painter, QRectF(r.left() + self.DOT_X, r.center().y() - 8, 16, 16), "sites")
            offset = 16
        else:
            theme.paint_dot(painter, QPointF(r.left() + self.DOT_X + theme.DOT_D / 2, r.center().y()), st.spec.platform)
            offset = theme.DOT_D
        tr = r.adjusted(self.DOT_X + offset + 7, 0, -4, 0)
        text = str(index.data(Qt.DisplayRole) or "")
        painter.save()
        try:
            painter.setFont(option.font)
            painter.setPen(theme.token("text"))
            painter.drawText(tr, Qt.AlignVCenter | Qt.AlignLeft,
                             QFontMetrics(option.font).elidedText(text, Qt.ElideRight, int(tr.width())))
        finally:
            painter.restore()


class MutedDelegate(QStyledItemDelegate):
    """类型 (v0.16): secondary text in the muted colour."""

    def initStyleOption(self, option, index):  # noqa: N802 - Qt override
        super().initStyleOption(option, index)
        for role in (QPalette.Text, QPalette.HighlightedText):
            option.palette.setColor(role, theme.token("muted"))


class FilesDelegate(QStyledItemDelegate):
    """文件 (v0.16): tabular digits, so the counts line up."""

    def initStyleOption(self, option, index):  # noqa: N802 - Qt override
        super().initStyleOption(option, index)
        option.font = theme.tabular(option.font)


def fit_parts(text: str, fm, width: int, sep: str = INFO_SEP) -> str:
    """``text`` for a cell ``width`` px wide: whole ``sep`` parts are dropped from the end until it fits (「…」 marks
    the cut); a first part that is still too wide ends in … (``fm``: the cell's QFontMetrics)."""
    text = str(text or "")
    if width <= 0 or fm.horizontalAdvance(text) <= width:
        return text
    parts = text.split(sep)
    while len(parts) > 1:
        parts.pop()
        cand = sep.join(parts) + " …"
        if fm.horizontalAdvance(cand) <= width:
            return cand
    return fm.elidedText(parts[0], Qt.ElideRight, width)


def _text_width(option) -> int:
    """The width the style leaves for an item's text (its margins on both sides)."""
    w = option.widget
    style = w.style() if w is not None else QApplication.style()
    margin = style.pixelMetric(QStyle.PM_FocusFrameHMargin, None, w) + 1
    return option.rect.width() - 2 * margin


FIT_PLATFORMS = ("bt", "youtube")          # rows whose 信息 drops whole parts (the others end in … as before)
MUTED_INFO = frozenset({QUEUED, PAUSED, CANCELED, DONE})       # display statuses whose 信息 reads muted
LONG_ID = 20                    # 目标 texts longer than this without a space are ids: elided in the middle


class InfoDelegate(QStyledItemDelegate):
    """信息 (v0.14): in a narrow window a BT / YouTube row's ``·`` parts go from the end first
    (「↓112MB/s ↑1.0MB/s · 剩余 52 秒 …」), the full text stays in the tooltip."""

    def initStyleOption(self, option, index):  # noqa: N802 - Qt override
        super().initStyleOption(option, index)
        st = index.data(Qt.UserRole)
        platform = getattr(getattr(st, "spec", None), "platform", "")
        if platform in FIT_PLATFORMS and option.rect.width() > 0 and option.text:
            option.text = fit_parts(option.text, option.fontMetrics, _text_width(option))
        # v0.16: what needs no attention reads in the muted colour (the pill says what happened)
        if st is not None and TD.display_status(st) in MUTED_INFO:
            for role in (QPalette.Text, QPalette.HighlightedText):
                option.palette.setColor(role, theme.token("muted"))


class TargetDelegate(QStyledItemDelegate):
    """目标 (v0.14): a torrent's name is elided in the middle (the start and the end both tell names apart); v0.16: so
    is a long id (「MS4wLjAB…E1QrAg」)."""

    def initStyleOption(self, option, index):  # noqa: N802 - Qt override
        super().initStyleOption(option, index)
        st = index.data(Qt.UserRole)
        text = str(option.text or "")
        if st is not None and (is_long(st) or (len(text) > LONG_ID and not any(c.isspace() for c in text))):
            option.textElideMode = Qt.ElideMiddle
