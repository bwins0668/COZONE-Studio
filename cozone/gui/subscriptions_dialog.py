"""订阅 / 一键更新: a table of subscribed profiles with add / remove / update buttons.

The dialog does not download anything itself; "更新" hands the chosen
subscriptions to ``on_update(subs)`` (the main window), which adds one
incremental profile task per subscription through the scheduler.

v0.9: ``new_counts()`` (the main window: ``Library.new_counts``, keyed by ``Subscription.key``) gives the
posts each subscription's automatic updates brought that the user has not looked at yet; the 名称 cell shows
them as a red 「新 N」 pill (the column layout stays as it was).

v0.11: a click on the pill opens that subscription's new works (``on_open_new(sub)``); 「全部更新」 goes to
``on_update_all`` (marks 「新」 like the tray); a search box and a platform filter next to 只看失败; share short
links pasted / imported are resolved in a background thread (``core.subscriptions.resolve_link``) before they
are added, and every rejected line stays in the input box with the reason in the status line; the list can be
exported to / imported from a txt file; 下载内容 shows what an update would actually download (``effective``);
the overrides gained 最多 N 条 and 保存文案.  Rows are looked up by the cached ``Subscription.key`` (one dict per
refresh), so a refresh is O(N) instead of O(N²) classify calls.

v0.12: right-click 暂停 / 恢复, 检查周期 (跟随全局 / 每 N 小时 / 每天), 弹出通知 (on / off) and 修改链接…
(``on_relink(sub, url)``, the main window: a share short link is resolved here first); a 下次检查 column
(``schedule(sub)`` -> (text, tooltip)) and an 「已暂停」 filter; a run that ended because of this machine shows
「本机问题」 (no failure).

v0.13: 「恢复登录前暂停的订阅」 (``on_restore_login()`` -> status text) is shown while subscriptions the first-login
notice paused (``Subscription.login_paused``) are left.  A B站 主页's 「图片」 includes the UP主's 图文: said in
此订阅的下载内容… (a tooltip on 图片 and a hint line when a B站 主页 subscription is selected) and in the 下载内容
tooltip of B站 主页 rows (a 合集 / 收藏夹 downloads no 图文).

v0.16 (G4): with a filter on, 「全部更新」 reads 「更新显示的 N 个」 and updates only those (▾: 「更新全部」);
「移除选中」 (and Delete) asks first, writes subscriptions.json.bak and offers 「撤销」; a refresh while a name is being
edited waits until the editor closes (the typed name is never lost or given to another row); a multi-row selection
survives a refresh; Enter presses no button.
"""
from __future__ import annotations

import os
import time
from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QEvent, QItemSelection, QItemSelectionModel, QPoint, QRect, QSettings, QTimer, QUrl, Qt
from PySide6.QtGui import QColor, QDesktopServices, QKeySequence, QPalette, QShortcut, QTextCursor
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox,
                               QFileDialog, QFormLayout, QGroupBox, QHBoxLayout, QHeaderView, QInputDialog, QLabel,
                               QLineEdit, QMenu, QPushButton, QSpinBox, QStyle,
                               QStyledItemDelegate, QStyleOptionViewItem, QTableWidget, QTableWidgetItem,
                               QToolButton, QVBoxLayout, QWidget)

from ..core.models import KIND_LABELS, PLATFORM_LABELS, LinkKind, Platform
from ..core.router import classify, extract_urls
from ..core.settings import PLATFORMS, QUALITY_HEIGHTS, quality_label
from ..core.subscriptions import (INTERVAL_CHOICES, MAX_INTERVAL_HOURS, Subscription, SubscriptionStore, export_text,
                                  interval_text, is_short_profile_link, kind_label, parse_import, resolve_link,
                                  subscribe_problem, type_text)
from .app import ui_color
from .bulk_input import LinkInput
from .guards import confirm, settle_default
from .library_dialog import ElidedLabel, badge_size, paint_badge
from .qthreads import FnWorker, disconnect_all, release
from .theme import set_tier

# the first six columns are stable (tests and users rely on 名称 = 2, 上次新增 = 5); 链接 stays last
COLUMNS = ["平台", "类型", "名称", "添加时间", "上次更新", "上次新增", "连续失败", "最近错误", "下载内容", "下次检查",
           "链接"]
COL_NAME = 2
COL_ADDED, COL_LAST_RUN, COL_NEW, COL_STREAK, COL_ERROR, COL_MEDIA, COL_NEXT, COL_URL = 3, 4, 5, 6, 7, 8, 9, 10
# default section widths of the fixed columns (链接 takes the rest); the dialog opens wide enough for all of
# them plus ~200 px of 链接, so no horizontal scrollbar appears at the default size
# 下载内容 fits 「图片和视频 · 原画 · 全部 · 存文案」 (about 187 px in Microsoft YaHei UI 9.5 pt, the app font);
# 下次检查 fits 「11-05 17:04 · 不通知」 (about 127 px), 添加时间 / 上次更新 「2026-09-24 19:00」 (115 px)
COLUMN_WIDTHS = (80, 56, 130, 126, 126, 96, 66, 124, 200, 134)
DEFAULT_SIZE = (1368, 560)
# a narrower screen (1920 px at 150 % = 1280 px) gets a narrower window, never below the v0.11 width
MIN_DEFAULT_WIDTH = 1230
# v0.12 context menu entries / texts
PAUSE_ACTION, RESUME_ACTION = "暂停", "恢复"
INTERVAL_MENU = "检查周期"
NOTIFY_ACTION = "弹出通知"
RELINK_ACTION = "修改链接…"
RELINK_PROMPT = ("粘贴这个订阅的新链接：同一账号的新链接（例如小红书带新 xsec_token 的分享链接）直接替换；"
                 "账号改了名（X / TikTok / Instagram / Threads 的 @名）时名称、单独设置和运行记录都跟着走。")
PAUSED_TIP = ("暂停的订阅不参加自动更新、托盘「立即更新全部订阅」和「全部更新」，名称、单独设置和运行记录都保留；"
              "右键「更新」和「更新选中」照常可用")
# v0.13: the subscriptions the first-login notice's 「先暂停这些订阅」 paused (``Subscription.login_paused``)
RESTORE_LOGIN_ACTION = "恢复登录前暂停的订阅"
RESTORE_LOGIN_TIP = "只恢复保存小号登录时「先暂停这些订阅」暂停的订阅，连同它们当时暂停的排队任务"
LOCAL_OUTCOME = "本机问题"
MEDIA_FOLLOW_TIP = ("跟随全局：下载全部作品、不限日期（不受主窗口「最多 N 条」「日期范围」影响）；"
                    "图片 / 视频按主窗口的勾选，画质按「设置 → 画质与大小」，"
                    "文案按上次「开始下载」时「保存文案」的选择。"
                    "右键 →「此订阅的下载内容…」可单独设置")
OVERRIDE_ACTION = "此订阅的下载内容…"
# v0.13: a B站 主页 subscription's 「图片」 also brings the UP主's 图文 (bili_opus.enabled; a 合集 / 收藏夹 never
# does); 只勾「视频」 leaves them out
BILI_OPUS_TIP = "B站 主页：「图片」包括 UP主 的图文（插画、摄影、实况图等）；只勾「视频」就不下图文"
BILI_OPUS_HINT = "B站 主页：「图片」包括 UP主 的图文。只勾「视频」（单独指定下载内容）就不下图文。"
SORT_ROLE = Qt.UserRole + 1          # numeric sort key of a cell (time / count), when the text is not sortable
NEW_ROLE = Qt.UserRole + 2           # 名称 cell: unseen 「新」 posts of the subscription (painted as a pill)
EFFECTIVE_ROLE = Qt.UserRole + 3     # 下载内容 cell: what an update would download (painted dimmed when no override)
STREAK_RED = 3                       # fail_streak from which a row is painted red (below: amber)
NAME_TIP = "双击可改名"
NEW_NAME_TIP = "\n有 {n} 条订阅自动更新下载的新作品还没看（点名称右边的「新 {n}」查看）"
ALL_PLATFORMS = "全部平台"
REJECTED_HINT = "（没能加入的链接留在输入框里）"
# v0.16 (G4)
UPDATE_ALL = "全部更新"
UPDATE_SHOWN = "更新显示的 {n} 个"
UPDATE_ALL_TIP = "为每个订阅加入一个增量更新任务；新下载的作品会标「新」"
UPDATE_SHOWN_TIP = "只更新当前筛选出来的订阅（新下载的作品会标「新」）；▾ 里可以「更新全部」"
UPDATE_EVERY = "更新全部（{n} 个）"
UPDATE_MORE = "更多"
REMOVE_TITLE = "移除订阅"
REMOVE_ONE = "移除「{name}」？"
REMOVE_MANY = "移除 {n} 个订阅？"
REMOVE_TAIL = "已下载的文件不会删除；名称、单独设置和运行记录会一起移除（之后可以撤销）。"
REMOVE_DONE = "已移除 {n} 个订阅（移除前的列表已备份到 subscriptions.json.bak）"
REMOVE_DONE_NOBAK = "已移除 {n} 个订阅（移除前的列表没能备份到 subscriptions.json.bak；需要时点「撤销」放回）"
UNDO_TEXT = "撤销"
UNDO_DONE = "已撤销：{n} 个订阅回到列表"
DAMAGED_TEXT = "订阅列表文件读不出来（已另存为 {name}），这次的修改不会写入：请先在主窗口的提示里选择怎么处理"
DAMAGED_NOCOPY_TEXT = "订阅列表文件读不出来（也没能另存一份），这次的修改不会写入：请先在主窗口的提示里选择怎么处理"
IMPORT_MAX_BYTES = 5 * 1024 * 1024   # a subscription list is a few KB; refuse to read a big file picked by mistake


def new_badge_text(n: int) -> str:
    return f"新 {n}" if n < 1000 else "新 999+"


def bili_opus_sub(sub) -> bool:
    """A B站 主页 subscription: its 「图片」 also brings the UP主's 图文 (the engine's works-page run only)."""
    return getattr(sub, "platform", "") == "bilibili" and getattr(sub, "kind", "") == LinkKind.PROFILE.value


class _NameDelegate(QStyledItemDelegate):
    """The 名称 cell: the name as usual (elided before the pill) plus a red 「新 N」 pill at the right edge when the
    subscription brought posts the user has not looked at yet.  Editing (双击可改名) is the default line edit;
    a click on the pill calls ``on_pill(index)`` (v0.11)."""

    def __init__(self, parent=None, on_pill: Callable | None = None):
        super().__init__(parent)
        self.on_pill = on_pill

    def _pill(self, option, index) -> tuple[QStyleOptionViewItem, str, QRect] | None:
        n = int(index.data(NEW_ROLE) or 0)
        if n <= 0:
            return None
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        text = new_badge_text(n)
        pill = QRect(QPoint(0, 0), badge_size(opt.font, text))
        pill.moveCenter(opt.rect.center())
        pill.moveRight(opt.rect.right() - 4)
        return opt, text, pill

    def pill_rect(self, option, index) -> QRect:
        """Where the pill of ``index`` is painted (an empty rect without one)."""
        p = self._pill(option, index)
        return p[2] if p else QRect()

    def paint(self, painter, option, index) -> None:
        p = self._pill(option, index)
        if p is None:
            super().paint(painter, option, index)
            return
        opt, text, pill = p
        style = opt.widget.style() if opt.widget is not None else QApplication.style()
        room = style.subElementRect(QStyle.SE_ItemViewItemText, opt, opt.widget).width() - pill.width() - 10
        opt.text = opt.fontMetrics.elidedText(opt.text, Qt.ElideRight, max(0, room))   # never under the pill
        style.drawControl(QStyle.CE_ItemViewItem, opt, painter, opt.widget)
        paint_badge(painter, pill, opt.font, text)

    def editorEvent(self, event, model, option, index) -> bool:  # noqa: N802
        if self.on_pill is not None and event.type() in (QEvent.MouseButtonRelease, QEvent.MouseButtonDblClick) \
                and event.button() == Qt.LeftButton:
            rect = self.pill_rect(option, index)
            if not rect.isEmpty() and rect.contains(event.position().toPoint()):
                if event.type() == QEvent.MouseButtonRelease:
                    self.on_pill(index)
                return True                       # a double click on the pill does not start renaming
        return super().editorEvent(event, model, option, index)


class _MediaDelegate(QStyledItemDelegate):
    """The 下载内容 cell: the override text as usual; without an override the options an update would actually
    use (``EFFECTIVE_ROLE``) are painted dimmed, so every row shows what it downloads."""

    def paint(self, painter, option, index) -> None:
        eff = str(index.data(EFFECTIVE_ROLE) or "")
        if index.data(Qt.DisplayRole) or not eff:
            super().paint(painter, option, index)
            return
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        opt.text = ""
        style = opt.widget.style() if opt.widget is not None else QApplication.style()
        style.drawControl(QStyle.CE_ItemViewItem, opt, painter, opt.widget)
        rect = style.subElementRect(QStyle.SE_ItemViewItemText, opt, opt.widget).adjusted(2, 0, -2, 0)
        selected = bool(opt.state & QStyle.State_Selected)
        painter.save()
        painter.setPen(opt.palette.color(QPalette.HighlightedText if selected else QPalette.PlaceholderText))
        painter.setFont(opt.font)
        painter.drawText(rect, int(Qt.AlignVCenter | Qt.AlignLeft),
                         opt.fontMetrics.elidedText(eff, Qt.ElideRight, max(0, rect.width())))
        painter.restore()


# the one-line status under the table: it never widens the window (a long 修改链接 result made it 2400 px wide); a
# caller's tooltip belongs to the text it was set with (final review ui-9: it used to stick to later, cut texts)
_StatusLabel = ElidedLabel


class _Item(QTableWidgetItem):
    """Table cell that sorts by its numeric ``SORT_ROLE`` when both sides carry one (dates, counts)."""

    def __lt__(self, other) -> bool:  # noqa: D105
        a, b = self.data(SORT_ROLE), other.data(SORT_ROLE)
        if a is not None and b is not None:
            try:
                return float(a) < float(b)
            except (TypeError, ValueError):
                pass
        return self.text() < other.text()


def status_colors(palette: QPalette) -> tuple[QColor, QColor]:
    """(red, amber) foreground colours derived from the palette: brighter on a dark base so they stay
    readable in dark mode, deeper on a light one.  The dark values are the theme's ``error`` / ``warn``
    colours (gui.app.SEMANTIC_COLORS), so a failed subscription row matches a failed task row."""
    dark = palette.color(QPalette.Base).lightness() < 128
    if dark:
        return ui_color("error", dark=True), ui_color("warn", dark=True)
    return QColor("#c0392b"), QColor("#b36b00")


def _label_platform(p: str) -> str:
    try:
        return PLATFORM_LABELS[Platform(p)]
    except ValueError:
        return p


def display_name(s) -> str:
    """The 名称 cell: the subscription's name; v0.14: a YouTube channel subscribed by its @name and not named yet shows
    the @name as the link spells it (the key keeps it in lower case)."""
    name = str(getattr(s, "name", "") or "")
    ident = str(getattr(s, "ident", "") or "")
    if getattr(s, "platform", "") == "youtube" and ident.startswith("@") and (not name or name == ident):
        try:
            from urllib.parse import unquote, urlparse

            first = next((p for p in urlparse(str(getattr(s, "url", "") or "")).path.split("/") if p), "")
        except ValueError:
            first = ""
        handle = unquote(first)
        if handle.lower() == ident.lower():
            return handle
    return name or ident


def _label_kind(k: str) -> str:
    try:
        return KIND_LABELS[LinkKind(k)]
    except ValueError:
        return k


def _fmt_time(ts: float, never: str = "从未") -> str:
    if not ts:
        return never
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


def _lines_with(text: str, urls) -> str:
    """The lines of ``text`` that mention one of ``urls`` (a bare handle line counts without its scheme)."""
    keys = []
    for u in urls:
        keys.append(u)
        if "://" in u:
            keys.append(u.split("://", 1)[1])
    out = [ln for ln in (text or "").splitlines() if ln.strip() and any(k and k in ln for k in keys)]
    return "\n".join(out)


def _lines_without(text: str, urls) -> str:
    """``text`` without the lines that mention one of ``urls``."""
    urls = [u for u in urls if u]
    return "\n".join(ln for ln in (text or "").splitlines() if not any(u in ln for u in urls))


def _why(reasons: list[str]) -> str:
    """'单个作品不能订阅…' / '… 等' for the status line."""
    if not reasons:
        return ""
    return reasons[0] + (" 等" if len(set(reasons)) > 1 else "")


class SubscriptionOverrideDialog(QDialog):
    """此订阅的下载内容…: images / videos / 画质上限 / 最多 N 条 / 保存文案 for one or more subscriptions
    (None = follow global)."""

    # 「跟随主窗口」: Settings.captions is what the main window's 保存文案 box held at the last 开始下载 (there is no
    # caption option in 设置)
    CAPTION_CHOICES = (("follow", "跟随主窗口（上次开始下载时的选择）"), ("yes", "保存文案(.txt)"),
                       ("no", "不保存文案"))

    def __init__(self, subs: list[Subscription], parent=None):
        super().__init__(parent)
        self.setWindowTitle("此订阅的下载内容")
        self.setMinimumWidth(440)
        first = subs[0] if subs else None
        names = "、".join((s.name or s.ident) for s in subs[:3]) + (f" 等 {len(subs)} 个" if len(subs) > 3 else "")
        head = QLabel(f"订阅：{names}" if names else "")
        head.setWordWrap(True)

        own_media = first is not None and (first.images is not None or first.videos is not None)
        self.box_media = QGroupBox("单独指定下载内容（不勾选 = 跟随主窗口的「图片」「视频」）")
        self.box_media.setCheckable(True)
        self.box_media.setChecked(own_media)
        ml = QHBoxLayout(self.box_media)
        self.cb_images = QCheckBox("图片")
        self.cb_videos = QCheckBox("视频")
        self.cb_images.setChecked(True if not own_media or first.images is None else bool(first.images))
        self.cb_videos.setChecked(True if not own_media or first.videos is None else bool(first.videos))
        ml.addWidget(self.cb_images)
        ml.addWidget(self.cb_videos)
        ml.addStretch(1)
        self.bili_hint: QLabel | None = None           # v0.13: B站's 「图片」 includes the UP主's 图文
        if any(bili_opus_sub(s) for s in subs):
            self.cb_images.setToolTip(BILI_OPUS_TIP)
            self.bili_hint = QLabel(BILI_OPUS_HINT)
            self.bili_hint.setWordWrap(True)
            self.bili_hint.setForegroundRole(QPalette.PlaceholderText)

        self.quality = QComboBox()
        self.quality.addItem("跟随全局", None)
        for h in QUALITY_HEIGHTS:
            self.quality.addItem(quality_label(h), h)
        cur = getattr(first, "max_height", None)
        self.quality.setCurrentIndex(max(0, self.quality.findData(cur)) if cur is not None else 0)
        self.quality.setToolTip("跟随全局 = 按「设置 → 画质与大小」里该平台的画质上限")
        # v0.11: a subscription update never takes the input box's 最多 N 条 / 保存文案
        self.max_items = QSpinBox()
        self.max_items.setRange(0, 100000)
        self.max_items.setSpecialValueText("全部")
        self.max_items.setSuffix(" 条")
        self.max_items.setValue(int(getattr(first, "max_items", None) or 0))
        self.max_items.setToolTip("每次更新最多处理多少条作品；「全部」= 不限（订阅默认下载全部作品）")
        self.captions = QComboBox()
        for key, text in self.CAPTION_CHOICES:
            self.captions.addItem(text, key)
        cap = getattr(first, "captions", None)
        self.captions.setCurrentIndex(0 if cap is None else (1 if cap else 2))
        self.captions.setToolTip("跟随主窗口 = 按上次「开始下载」时主窗口「保存文案(.txt)」的勾选")
        form = QFormLayout()
        form.addRow("视频画质上限", self.quality)
        form.addRow("最多下载", self.max_items)
        form.addRow("保存文案", self.captions)

        hint = QLabel("只影响之后的更新：已下载的文件不会按新的设置重新下载。订阅更新不使用主窗口的"
                      "「最多 N 条」「日期范围」。")
        hint.setWordWrap(True)
        hint.setForegroundRole(QPalette.PlaceholderText)
        self.btns = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.btns.button(QDialogButtonBox.Ok).setText("确定")
        self.btns.button(QDialogButtonBox.Cancel).setText("取消")
        self.btns.accepted.connect(self.accept)
        self.btns.rejected.connect(self.reject)
        for cb in (self.cb_images, self.cb_videos):
            cb.toggled.connect(self._check_ok)
        self.box_media.toggled.connect(self._check_ok)

        lay = QVBoxLayout(self)
        lay.addWidget(head)
        lay.addWidget(self.box_media)
        if self.bili_hint is not None:
            lay.addWidget(self.bili_hint)
        lay.addLayout(form)
        lay.addWidget(hint)
        lay.addWidget(self.btns)
        self._check_ok()

    def _check_ok(self, *_) -> None:
        """图片和视频至少勾一个 when the media choice is overridden."""
        ok = not self.box_media.isChecked() or self.cb_images.isChecked() or self.cb_videos.isChecked()
        self.btns.button(QDialogButtonBox.Ok).setEnabled(ok)

    def values(self) -> tuple[bool | None, bool | None, int | None]:
        """(images, videos, max_height) as chosen; None = follow global."""
        if self.box_media.isChecked():
            img, vid = self.cb_images.isChecked(), self.cb_videos.isChecked()
        else:
            img = vid = None
        h = self.quality.currentData()
        return img, vid, (int(h) if h is not None else None)

    def more_values(self) -> tuple[int | None, bool | None]:
        """(max_items, captions) as chosen (v0.11); None = every post / follow the settings."""
        n = int(self.max_items.value())
        key = self.captions.currentData()
        return (n or None), (None if key == "follow" else key == "yes")


class SubscriptionsDialog(QDialog):
    def __init__(self, store: SubscriptionStore, on_update: Callable[[list[Subscription]], tuple[int, int]],
                 parent=None, new_counts: Callable[[], dict] | None = None,
                 on_update_all: Callable[[list[Subscription]], tuple[int, int]] | None = None,
                 on_open_new: Callable[[Subscription], object] | None = None,
                 effective: Callable[[Subscription], str] | None = None,
                 proxy_for: Callable[[str], str | None] | None = None,
                 on_pending: Callable[[list[tuple[str, str]]], object] | None = None,
                 schedule: Callable[[Subscription], tuple[str, str]] | None = None,
                 on_relink: Callable[[Subscription, str], str] | None = None,
                 on_restore_login: Callable[..., str] | None = None,
                 held_text: Callable[[], str] | None = None, *,
                 on_check_update: Callable[[list[Subscription], str], object] | None = None,
                 on_update_details: Callable[[], object] | None = None,
                 on_retry_save: Callable[[], object] | None = None,
                 persistence_status: Callable[[], dict] | None = None):
        super().__init__(parent)
        self.store = store
        # (v0.13 final review) what 「全部更新」 left waiting for a first-login notice
        # (「，N 个抖音订阅等通知栏里的选择…」)
        self.held_text = held_text
        self.on_update = on_update
        self.on_update_all = on_update_all         # 「全部更新」 (v0.11: marks 「新」); None = on_update
        self.new_counts = new_counts               # () -> {Subscription.key: unseen 「新」 posts} (v0.9)
        self.on_open_new = on_open_new             # sub -> open its new works (v0.11)
        self.effective = effective                 # sub -> '图片和视频 · 原画 · 全部' (v0.11)
        self.proxy_for = proxy_for                 # url -> proxy for resolving short links (v0.11)
        # [(short link, name)] still being resolved when the window closes -> the main window finishes them
        self.on_pending = on_pending
        self.schedule = schedule                   # sub -> (下次检查 text, tooltip) (v0.12)
        self.on_relink = on_relink                 # (sub, new link) -> status text (v0.12); None = store only
        # (keys=None) -> status text: 「恢复登录前暂停的订阅」 (v0.13, the main window: those subscriptions - all, or
        # the ``keys`` resumed by hand - and their tasks)
        self.on_restore_login = on_restore_login
        self.on_check_update = on_check_update
        self.on_update_details = on_update_details
        self.on_retry_save = on_retry_save
        self.persistence_status = persistence_status
        self._by_key: dict[str, Subscription] = {}
        self._counts: dict = {}
        self._workers: dict[int, FnWorker] = {}    # short-link resolutions in flight, by job id
        self._jobs: dict[int, list[tuple[str, str]]] = {}     # their (short link, name) entries
        self._relink_workers: dict[int, FnWorker] = {}        # 修改链接…: short links being resolved (v0.12)
        self._closed = False
        self.last_rejected: dict[str, str] = {}    # link -> why it was not added (latest add)
        self.last_pending: list[str] = []          # short links being resolved (latest add)
        self.setWindowTitle("订阅更新")
        self.resize(*self._default_size())
        self.setModal(False)

        tip = QLabel("把常看的主页加入订阅，之后点「全部更新」就能一次性补齐所有新作品（增量下载，只拿没下过的）。\n"
                     "在任务列表里右键一个主页任务也可以「加入订阅」；"
                     "App 里「分享 → 复制链接」得到的短链接可以直接粘贴。")
        tip.setWordWrap(True)
        # "下次自动更新 …" — filled by the main window (see MainWindow._auto_run_text); empty = auto update off
        self.auto_label = QLabel("")
        self.auto_label.setForegroundRole(QPalette.PlaceholderText)
        self.auto_label.setVisible(False)

        # v0.17: the main window's link box - every paste on its own line, the links alone, repeats left out
        self.add_box = LinkInput()
        self.add_box.setTabChangesFocus(True)
        self.add_box.rejected.connect(self._input_rejected)
        self.add_box.pasted.connect(self._input_pasted)
        self.add_box.files_dropped.connect(self._dropped_files)
        self.add_box.setPlaceholderText("粘贴主页 / 合集链接（也可以是 YouTube 频道 / 播放列表）或 App 分享的短链接，"
                                        "每行一个，然后点「添加」…")
        self.add_box.setFixedHeight(56)
        self.btn_add = QPushButton("添加")
        self.btn_add.clicked.connect(self._add_from_box)
        add_row = QHBoxLayout()
        add_row.addWidget(self.add_box, 1)
        add_row.addWidget(self.btn_add, 0, Qt.AlignTop)

        # filters (v0.11): search + platform + 只看失败
        self.search = QLineEdit()
        self.search.setPlaceholderText("搜索名称 / 链接…")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._apply_filter)
        self.platform_filter = QComboBox()
        self.platform_filter.addItem(ALL_PLATFORMS, "")
        for p in PLATFORMS:
            self.platform_filter.addItem(_label_platform(p), p)
        self.platform_filter.currentIndexChanged.connect(self._apply_filter)
        self.cb_failed = QCheckBox("只看失败")
        self.cb_failed.setToolTip("只显示上次更新失败或部分失败的订阅（连续失败 ≥ 1）；"
                                  "因本机问题（磁盘空间 / 下载目录 / 网络）没有完成的不算失败")
        self.cb_failed.toggled.connect(self._apply_filter)
        self.cb_paused = QCheckBox("已暂停")
        self.cb_paused.setToolTip("只显示暂停的订阅。" + PAUSED_TIP)
        self.cb_paused.toggled.connect(self._apply_filter)
        filter_row = QHBoxLayout()
        filter_row.addWidget(self.search, 1)
        filter_row.addWidget(self.platform_filter)
        filter_row.addWidget(self.cb_failed)
        filter_row.addWidget(self.cb_paused)

        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setHorizontalHeaderLabels(COLUMNS)
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.table.setAlternatingRowColors(True)
        self.table.setWordWrap(False)
        self.table.setSortingEnabled(True)
        self.table.setTextElideMode(Qt.ElideRight)      # long errors / links end in …, the full text is the tooltip
        h = self.table.horizontalHeader()
        for c, w in enumerate(COLUMN_WIDTHS):
            h.resizeSection(c, w)
        h.setSectionResizeMode(COL_URL, QHeaderView.Stretch)
        h.setMinimumSectionSize(40)
        h.setSortIndicatorShown(True)
        h.setSortIndicator(COL_ADDED, Qt.AscendingOrder)       # default: the order they were added in
        self.name_delegate = _NameDelegate(self.table, on_pill=self._pill_clicked)
        self.table.setItemDelegateForColumn(COL_NAME, self.name_delegate)
        self.table.setItemDelegateForColumn(COL_MEDIA, _MediaDelegate(self.table))
        self.table.itemChanged.connect(self._item_changed)
        self.table.itemSelectionChanged.connect(self._update_buttons)
        self.table.doubleClicked.connect(self._double_clicked)
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._context_menu)

        self.btn_update_all = QPushButton(UPDATE_ALL)
        self.btn_update_all.setObjectName("primary")
        self.btn_update_all.setToolTip(UPDATE_ALL_TIP)
        self.btn_update_all.clicked.connect(self._update_all_clicked)
        # v0.16: with a filter on the button updates the rows shown; 「更新全部」 stays here
        self.btn_update_more = QToolButton()                # (its menu arrow is the ▾)
        self.btn_update_more.setText(UPDATE_MORE)
        self.btn_update_more.setPopupMode(QToolButton.InstantPopup)
        self.btn_update_more.setToolTip("更多更新方式：更新全部订阅")
        self.btn_update_more.setAccessibleName("更多更新方式")
        self._more_menu = QMenu(self.btn_update_more)
        self._update_every = self._more_menu.addAction(UPDATE_EVERY.format(n=0),
                                                       lambda: self._update(list(self.store.items), all_=True))
        self.btn_update_more.setMenu(self._more_menu)
        self.btn_update_more.setVisible(False)
        self.btn_update_sel = QPushButton("更新选中")
        self.btn_update_sel.clicked.connect(lambda: self._update(self._selected()))
        self.btn_override = QPushButton("下载内容…")
        self.btn_override.setToolTip("为选中的订阅单独指定图片 / 视频、画质上限、最多条数和保存文案（默认跟随全局）")
        self.btn_override.clicked.connect(lambda: self.edit_override(self._selected()))
        self.btn_open = QPushButton("在浏览器打开")
        self.btn_open.clicked.connect(lambda: self._open_in_browser(self._selected()))
        self.btn_remove = QPushButton("移除选中")
        set_tier(self.btn_remove, "danger")      # (v0.16: removing subscriptions is a danger button)
        self.btn_remove.clicked.connect(self._remove_selected)
        self.btn_undo = QPushButton(UNDO_TEXT)
        self.btn_undo.setToolTip("把刚才移除的订阅放回列表（名称、单独设置和运行记录都在）")
        self.btn_undo.clicked.connect(self.undo_remove)
        self.btn_undo.setVisible(False)
        self._removed: list = []
        self._refresh_pending = False
        self.btn_io = QToolButton()
        self.btn_io.setText("导入 / 导出")
        self.btn_io.setPopupMode(QToolButton.InstantPopup)
        io_menu = QMenu(self.btn_io)
        io_menu.addAction("从 txt 文件导入…", self._import_dialog)
        io_menu.addAction("导出为 txt 文件…", self._export_dialog)
        self.btn_io.setMenu(io_menu)
        self.btn_io.setToolTip("订阅列表导出为 txt（每行一个链接），或从这样的文件导入")
        # v0.13: shown while subscriptions paused by the first-login notice (「先暂停这些订阅」) are left
        self.btn_restore_login = QPushButton(RESTORE_LOGIN_ACTION)
        self.btn_restore_login.setToolTip(RESTORE_LOGIN_TIP)
        self.btn_restore_login.clicked.connect(self.restore_login_paused)
        self.btn_restore_login.setVisible(False)
        close = QPushButton("关闭")
        close.clicked.connect(self.close)
        self.status = _StatusLabel("")
        self.status.setForegroundRole(QPalette.PlaceholderText)
        self.status.setWordWrap(False)

        # Optional update receipts belong to the main window; this window only hands over a fixed row list.
        self.update_receipt_row = QWidget(self)
        receipt_row = QHBoxLayout(self.update_receipt_row)
        receipt_row.setContentsMargins(0, 0, 0, 0)
        self.btn_check_update = QToolButton()
        self.btn_check_update.setText("检查本次更新")
        self.btn_check_update.setAccessibleName("检查本次更新")
        self.btn_check_update.setToolTip("有选中项时检查选中项，否则检查当前显示的订阅；不会直接创建任务")
        self.btn_check_update.setPopupMode(QToolButton.MenuButtonPopup)
        check_menu = QMenu(self.btn_check_update)
        self._check_every = check_menu.addAction("检查全部订阅", lambda: self._check_update("all"))
        self.btn_check_update.setMenu(check_menu)
        self.btn_check_update.clicked.connect(lambda: self._check_update())
        self.btn_check_update.setVisible(on_check_update is not None)
        self.btn_update_details = QPushButton("本次更新详情")
        self.btn_update_details.clicked.connect(self._show_update_details)
        self.btn_update_details.setVisible(on_update_details is not None)
        self.btn_retry_save = QPushButton("重试保存")
        self.btn_retry_save.clicked.connect(self._retry_update_save)
        self.btn_retry_save.setVisible(False)
        self.write_status = QLabel("")
        self.write_status.setTextFormat(Qt.PlainText)
        self.write_status.setWordWrap(True)
        self.write_status.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard)
        self.write_status.setVisible(False)
        for widget in (self.btn_check_update, self.btn_update_details, self.btn_retry_save):
            receipt_row.addWidget(widget)
        receipt_row.addWidget(self.write_status, 1)
        self.update_receipt_row.setVisible(any(callback is not None for callback in
                                               (on_check_update, on_update_details, persistence_status)))

        btns = QHBoxLayout()
        btns.addWidget(self.btn_update_all)
        btns.addWidget(self.btn_update_more)
        btns.addWidget(self.btn_update_sel)
        btns.addWidget(self.btn_override)
        btns.addWidget(self.btn_open)
        btns.addWidget(self.btn_remove)
        btns.addWidget(self.btn_io)
        btns.addWidget(self.btn_restore_login)
        btns.addWidget(self.status, 1)
        btns.addWidget(self.btn_undo)
        btns.addWidget(close)

        lay = QVBoxLayout(self)
        lay.addWidget(tip)
        lay.addWidget(self.auto_label)
        lay.addLayout(add_row)
        lay.addLayout(filter_row)
        lay.addWidget(self.table, 1)
        lay.addWidget(self.update_receipt_row)
        lay.addLayout(btns)
        # v0.16: a refresh while a name is being edited waits for the editor (closeEditor); Delete = 移除选中
        self.name_delegate.closeEditor.connect(self._editor_closed)
        self._del_shortcut = QShortcut(QKeySequence(QKeySequence.Delete), self.table)
        self._del_shortcut.setContext(Qt.WidgetShortcut)
        self._del_shortcut.activated.connect(self._remove_selected)
        settle_default(self, None)
        self.refresh()
        saved = self._geometry_store()
        geometry = saved.value("subs/geometry")
        header = saved.value("subs/header")
        try:
            if geometry is not None:
                self.restoreGeometry(geometry)
            if header is not None:
                self.table.horizontalHeader().restoreState(header)
        except (TypeError, ValueError):
            pass

    # ------------------------------------------------------------------ table
    def refresh(self) -> None:
        """Rebuild the table from the store (also called by the main window when a task finishes).  The
        current sort column / order and the selection survive; failed subscriptions are coloured (amber for
        1–2 consecutive failures or a 部分失败, red from 3) and the filters are re-applied.  v0.16: while a name is
        being edited nothing changes (the refresh runs once the editor closes); the whole selection is kept."""
        self._refresh_persistence()
        if self.table.state() == QAbstractItemView.EditingState:
            self._refresh_pending = True
            return
        self._refresh_pending = False
        selected_platform = self.platform_filter.currentData()
        platform_counts: dict[str, int] = {}
        for subscription in self.store.items:
            platform_counts[subscription.platform] = platform_counts.get(subscription.platform, 0) + 1
        from ..core import platforms as PF

        self.platform_filter.blockSignals(True)
        self.platform_filter.clear()
        self.platform_filter.addItem(ALL_PLATFORMS, "")
        for key in PF.ordered(platform_counts):
            self.platform_filter.addItem(f"{PF.label(key)}（{platform_counts[key]:,}）", key)
        self.platform_filter.setCurrentIndex(max(0, self.platform_filter.findData(selected_platform)))
        self.platform_filter.blockSignals(False)
        selected = {s.key for s in self._selected()}
        cur = self._sub_at(self.table.currentRow()) if self.table.currentRow() >= 0 else None
        current_key = cur.key if cur is not None else None
        h = self.table.horizontalHeader()
        sort_col, sort_order = h.sortIndicatorSection(), h.sortIndicatorOrder()
        red, amber = status_colors(self.palette())
        counts: dict = {}
        if self.new_counts is not None:
            try:
                counts = dict(self.new_counts() or {})
            except Exception:  # noqa: BLE001 - the counts are a hint; the table must always show
                counts = {}
        self._counts = counts
        items = list(self.store.items)
        self._by_key = {s.key: s for s in items}
        self.table.blockSignals(True)
        self.table.setSortingEnabled(False)           # rows must not move while they are being filled
        self.table.setRowCount(len(items))
        for row, s in enumerate(items):
            key = s.key
            outcome = s.outcome
            if outcome == "never":
                new = "—"
            elif outcome == "ok":
                new = f"{s.last_new} 个文件"
            elif outcome == "partial":
                new = f"{s.last_new} 个文件（{kind_label(s.last_error_kind or 'partial')}）"
            else:
                new = "失败"
            streak = int(s.fail_streak or 0)
            err = s.last_error if (streak or not s.last_ok) else ""
            err_cell = (f"{kind_label(s.last_error_kind)}：{err}" if s.last_error_kind and err
                        else err or (kind_label(s.last_error_kind) if s.last_error_kind else ""))
            local = s.local_pending                  # v0.12: the last attempt stopped because of this machine
            if local:
                new = LOCAL_OUTCOME
                err_cell = f"{LOCAL_OUTCOME}：{s.local_error}" if s.local_error else LOCAL_OUTCOME
            media = s.override_text()
            eff = ""
            if self.effective is not None:
                try:
                    eff = str(self.effective(s) or "")
                except Exception:  # noqa: BLE001 - a display hint only
                    eff = ""
            nxt, nxt_tip, nxt_at = self._schedule_of(s)
            values = [_label_platform(s.platform), type_text(s.kind, s.platform, s.url), display_name(s),
                      _fmt_time(s.added, "—"), _fmt_time(s.last_run), new,
                      str(streak) if streak else "", err_cell.splitlines()[0][:120] if err_cell else "",
                      media, nxt, s.url]
            sort_keys = {COL_ADDED: s.added, COL_LAST_RUN: s.last_run,
                         COL_NEW: s.last_new if outcome in ("ok", "partial") else -1, COL_STREAK: streak,
                         COL_NEXT: nxt_at}
            color = red if streak >= STREAK_RED else (amber if streak or outcome == "partial" else None)
            unseen = int(counts.get(key) or 0)
            for c, v in enumerate(values):
                it = _Item(v)
                it.setData(Qt.UserRole, key)
                if c in sort_keys:
                    it.setData(SORT_ROLE, float(sort_keys[c] or 0))
                if c == COL_NAME:
                    it.setData(NEW_ROLE, unseen)
                    it.setToolTip(NAME_TIP + (NEW_NAME_TIP.format(n=unseen) if unseen else ""))
                else:
                    it.setFlags(it.flags() & ~Qt.ItemIsEditable)
                if c == COL_URL:
                    it.setToolTip(s.url)
                elif c == COL_ERROR:
                    it.setToolTip(err_cell)                   # the full text (the cell is truncated)
                elif c == COL_MEDIA:
                    it.setData(EFFECTIVE_ROLE, eff)
                    bili = f"\n{BILI_OPUS_TIP}" if bili_opus_sub(s) else ""     # (v0.13; the cell stays short)
                    if v:
                        it.setToolTip(f"此订阅单独设置：{v}" + (f"\n实际下载：{eff}" if eff else "") + bili)
                    else:                                     # (the cell itself may be elided)
                        it.setToolTip((f"实际下载：{eff}\n" if eff else "") + MEDIA_FOLLOW_TIP + bili)
                elif c == COL_STREAK and streak:
                    it.setToolTip(f"连续 {streak} 次更新失败" + ("，请检查链接或登录状态" if streak >= STREAK_RED else ""))
                elif c == COL_NEW and local:
                    it.setToolTip("上次更新因本机问题（磁盘空间不足 / 下载目录不可用 / 网络不可用）没有完成，"
                                  "不算订阅失败")
                elif c == COL_NEW and outcome == "partial":
                    it.setToolTip("这次更新下载了一部分：" + (s.last_error or kind_label(s.last_error_kind)))
                elif c == COL_NEXT:
                    it.setToolTip(nxt_tip)
                if color is not None:
                    it.setForeground(color)
                self.table.setItem(row, c, it)
        self.table.setSortingEnabled(True)
        if sort_col >= 0:
            self.table.sortItems(sort_col, sort_order)
        if selected or current_key:
            # (v0.16: one selection for all the rows: selectRow per row kept only the last one)
            model, sm = self.table.model(), self.table.selectionModel()
            sel = QItemSelection()
            last = model.columnCount() - 1
            for row in range(self.table.rowCount()):
                it = self.table.item(row, 0)
                key = it.data(Qt.UserRole) if it is not None else None
                if key in selected:
                    sel.select(model.index(row, 0), model.index(row, last))
                if key is not None and key == current_key:
                    sm.setCurrentIndex(model.index(row, 0), QItemSelectionModel.NoUpdate)
            sm.select(sel, QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Rows)
        self.table.blockSignals(False)
        self._apply_filter()
        self._update_buttons()
        damaged = str(getattr(self.store, "damaged", "") or "")
        if damaged:
            # (no copy could be written: the store names subscriptions.json itself)
            copied = os.path.normcase(damaged) != os.path.normcase(str(getattr(self.store, "path", "") or ""))
            self.status.setText(DAMAGED_TEXT.format(name=Path(damaged).name) if copied else DAMAGED_NOCOPY_TEXT)
        n = sum(1 for s in items if getattr(s, "login_paused", 0))
        self.btn_restore_login.setVisible(bool(n) and self.on_restore_login is not None)
        self.btn_restore_login.setToolTip(RESTORE_LOGIN_TIP + (f"（{n} 个订阅）" if n else ""))

    def restore_login_paused(self) -> str:
        """「恢复登录前暂停的订阅」 (v0.13): the main window brings back the subscriptions 「先暂停这些订阅」 paused and
        their tasks; returns the status text."""
        text = ""
        if self.on_restore_login is not None:
            try:
                text = str(self.on_restore_login() or "")
            except Exception as e:  # noqa: BLE001 - the window must stay usable
                text = f"没有恢复（{type(e).__name__}: {e}）"
        self.refresh()
        if text:
            self.status.setText(text)
        return text

    def refresh_schedule(self) -> None:
        """Only the 下次检查 cells (the main window's minute tick, 设置 changed the interval): the times move on
        without rebuilding the table."""
        sorting = self.table.isSortingEnabled()
        self.table.setSortingEnabled(False)
        self.table.blockSignals(True)
        try:
            for row in range(self.table.rowCount()):
                s, it = self._sub_at(row), self.table.item(row, COL_NEXT)
                if s is None or it is None:
                    continue
                text, tip, when = self._schedule_of(s)
                it.setText(text)
                it.setToolTip(tip)
                it.setData(SORT_ROLE, when)
        finally:
            self.table.blockSignals(False)
            self.table.setSortingEnabled(sorting)

    def _default_size(self) -> tuple[int, int]:
        """DEFAULT_SIZE, narrowed to fit the screen's available width (v0.12: 下次检查 made it wider)."""
        w, h = DEFAULT_SIZE
        try:
            scr = self.screen() or QApplication.primaryScreen()
            avail = scr.availableGeometry().width() if scr is not None else 0
        except Exception:  # noqa: BLE001 - a size hint only
            avail = 0
        if avail > 0:
            w = max(MIN_DEFAULT_WIDTH, min(w, avail - 40))
        return w, h

    def _schedule_of(self, s: Subscription) -> tuple[str, str, float]:
        """(下次检查 text, tooltip, sort key): the main window's ``schedule`` - ``(text, tip)`` or ``(text, tip,
        when)``, when = the time of the next check (即将: one in the past, 已暂停 / 不自动更新: +inf) - or what the
        subscription alone tells.  The column sorts by the time, not by the text (「11-05 17:04」 used to come
        before 「22:18」)."""
        if self.schedule is not None:
            try:
                got = tuple(self.schedule(s))
                when = float(got[2]) if len(got) > 2 and got[2] is not None else float("inf")
                return str(got[0] or ""), str(got[1] or ""), when
            except Exception:  # noqa: BLE001 - a display hint only
                pass
        text = "已暂停" if s.paused else interval_text(s.interval_hours)
        return (text + ("" if s.notify else " · 不通知"), f"检查周期：{interval_text(s.interval_hours)}",
                float("inf") if s.paused else float(s.interval_hours or 0))

    def _filters_active(self) -> bool:
        return bool(self.search.text().strip()) or bool(self.platform_filter.currentData())

    def _apply_filter(self, *_) -> None:
        """只看失败 / 已暂停 / platform / search: hide the rows that do not match."""
        only_failed = self.cb_failed.isChecked()
        only_paused = self.cb_paused.isChecked()
        needle = self.search.text().strip().lower()
        plat = self.platform_filter.currentData() or ""
        shown = 0
        for row in range(self.table.rowCount()):
            s = self._sub_at(row)
            hide = s is None
            if not hide and only_failed:
                hide = s.last_ok and not s.fail_streak
            if not hide and only_paused:
                hide = not s.paused
            if not hide and plat:
                hide = s.platform != plat
            if not hide and needle:
                hay = f"{s.name}\n{s.ident}\n{s.url}\n{_label_platform(s.platform)}".lower()
                hide = needle not in hay
            self.table.setRowHidden(row, hide)
            shown += 0 if hide else 1
        total = self.table.rowCount()
        filtered = shown < total
        self.btn_update_all.setText(UPDATE_SHOWN.format(n=shown) if filtered else UPDATE_ALL)
        self.btn_update_all.setToolTip(UPDATE_SHOWN_TIP if filtered else UPDATE_ALL_TIP)
        self.btn_update_more.setVisible(filtered)
        self._update_every.setText(UPDATE_EVERY.format(n=total))
        if only_failed:
            self.status.setText(f"失败的订阅：{shown} / {total}")
        elif only_paused:
            self.status.setText(f"已暂停的订阅：{shown} / {total}")
        elif self._filters_active():
            self.status.setText(f"显示 {shown} / {total} 个订阅")
        elif self.status.text().startswith(("失败的订阅：", "显示 ", "已暂停的订阅：")):
            self.status.setText("")

    def show_only_failed(self) -> None:
        """只看失败 with the other filters cleared (the batch notice / balloon click)."""
        self.search.blockSignals(True)
        self.search.clear()
        self.search.blockSignals(False)
        self.platform_filter.blockSignals(True)
        self.platform_filter.setCurrentIndex(0)
        self.platform_filter.blockSignals(False)
        self.cb_paused.blockSignals(True)
        self.cb_paused.setChecked(False)
        self.cb_paused.blockSignals(False)
        if self.cb_failed.isChecked():
            self._apply_filter()
        else:
            self.cb_failed.setChecked(True)

    def visible_subscriptions(self) -> list[Subscription]:
        """Subscriptions currently shown, in table (sorted) order."""
        out = []
        for row in range(self.table.rowCount()):
            if not self.table.isRowHidden(row):
                s = self._sub_at(row)
                if s is not None:
                    out.append(s)
        return out

    def set_auto_text(self, text: str) -> None:
        """Show / hide the "next automatic update" line (called by the main window)."""
        self.auto_label.setText(text or "")
        self.auto_label.setVisible(bool(text))

    def unseen_of(self, sub: Subscription) -> int:
        """The 「新」 count the table shows for ``sub`` (tests)."""
        for row in range(self.table.rowCount()):
            it = self.table.item(row, COL_NAME)
            if it is not None and it.data(Qt.UserRole) == sub.key:
                return int(it.data(NEW_ROLE) or 0)
        return 0

    def row_of(self, sub: Subscription) -> int:
        """The table row showing ``sub`` (-1 when none)."""
        for row in range(self.table.rowCount()):
            it = self.table.item(row, 0)
            if it is not None and it.data(Qt.UserRole) == sub.key:
                return row
        return -1

    def _sub_at(self, row: int) -> Subscription | None:
        it = self.table.item(row, 0)
        if it is None:
            return None
        key = it.data(Qt.UserRole)
        s = self._by_key.get(key)                  # built by refresh(): no classify, no list scan per row
        return s if s is not None else self.store.get(key)

    def _selected(self) -> list[Subscription]:
        rows = sorted({i.row() for i in self.table.selectedIndexes()})
        return [s for s in (self._sub_at(r) for r in rows) if s]

    def _update_buttons(self) -> None:
        has_sel = bool(self._selected())
        has_any = bool(self.store.items)
        self.btn_update_all.setEnabled(has_any)
        for b in (self.btn_update_sel, self.btn_override, self.btn_open, self.btn_remove):
            b.setEnabled(has_sel)
        readonly = bool(getattr(self.store, "read_only", False))
        self.btn_check_update.setEnabled(has_any and not readonly)
        self._check_every.setEnabled(has_any and not readonly)
        if readonly:
            for button in (self.btn_add, self.btn_remove, self.btn_override, self.btn_update_all,
                           self.btn_update_sel, self.btn_update_more, self.btn_undo, self.btn_restore_login):
                button.setEnabled(False)
            self.add_box.setReadOnly(True)
            self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
            for action in self.btn_io.menu().actions():
                if "导入" in action.text():
                    action.setEnabled(False)
            self.status.setText("订阅文件被其他程序占用，当前只读；可以查看和导出，释放文件后重新打开程序。")

    def _check_update(self, source: str | None = None) -> None:
        if self.on_check_update is None or getattr(self.store, "read_only", False):
            return
        if source == "all":
            subs = list(self.store.items)
        else:
            subs = self._selected()
            source = "selected" if subs else "visible"
            if not subs:
                subs = self.visible_subscriptions()
        self.on_check_update(list(subs), source)

    def _show_update_details(self) -> None:
        if self.on_update_details is not None:
            self.on_update_details()

    def _retry_update_save(self) -> None:
        if self.on_retry_save is not None and not getattr(self.store, "read_only", False):
            self.on_retry_save()
        self._refresh_persistence()

    def _refresh_persistence(self) -> None:
        info = self.persistence_status() if self.persistence_status is not None else {}
        pending = bool(info.get("pending", 0))
        message = str(info.get("message", "") or "")
        if pending and "未保存" not in message:
            message = "本次结果未保存。" + message
        self.write_status.setText(message)
        self.write_status.setVisible(pending)
        self.btn_retry_save.setVisible(pending and self.on_retry_save is not None)
        self.btn_retry_save.setEnabled(bool(info.get("can_retry", False))
                                      and not getattr(self.store, "read_only", False))

    def _item_changed(self, item: QTableWidgetItem) -> None:
        if getattr(self.store, "read_only", False):
            return
        if item.column() == COL_NAME:
            self.store.rename(item.data(Qt.UserRole), item.text())

    def _editor_closed(self, *_a) -> None:
        """The name editor closed: a refresh that waited for it runs now."""
        if self._refresh_pending:
            QTimer.singleShot(0, self, self.refresh)

    def _update_all_clicked(self) -> None:
        """「全部更新」, or with a filter on 「更新显示的 N 个」 (only the rows shown)."""
        shown = self.visible_subscriptions()
        if len(shown) < self.table.rowCount():
            self._update(shown, all_=True)
        else:
            self._update(list(self.store.items), all_=True)

    def _double_clicked(self, idx) -> None:
        """Double click opens the profile in the browser - except on 名称, where it starts renaming."""
        if idx.column() == COL_NAME:
            return
        self._open_in_browser([self._sub_at(idx.row())])

    def _pill_clicked(self, index) -> None:
        s = self._sub_at(index.row())
        if s is not None:
            self.open_new_of(s)

    def open_new_of(self, sub: Subscription) -> bool:
        """「新 N」 of one subscription: its new works in 已下载内容 (``on_open_new``)."""
        if self.on_open_new is None or sub is None:
            return False
        self.on_open_new(sub)
        n = int(self._counts.get(sub.key) or 0)
        self.status.setText(f"已打开「{sub.name or sub.ident}」的新作品" + (f"（{n} 条）" if n else ""))
        return True

    # ------------------------------------------------------------------ actions
    def add_links(self, text: str) -> tuple[int, int, int]:
        """Add every profile / collection link in ``text``; returns (new, existing, unsupported).  Share short
        links are resolved in the background and added later (``last_pending``); why a link was refused is in
        ``last_rejected``."""
        return self._add_entries([(u, "") for u in extract_urls(text)])

    def _add_entries(self, entries: list[tuple[str, str]]) -> tuple[int, int, int]:
        if getattr(self.store, "read_only", False):
            self.last_rejected = {url: "订阅文件被占用，当前只读" for url, _name in entries}
            return 0, 0, len(entries)
        new = existing = bad = 0
        self.last_rejected, self.last_pending = {}, []
        shorts: list[tuple[str, str]] = []
        notes = getattr(self.store, "notes", None)
        if isinstance(notes, list):
            notes.clear()
        try:
            for u, name in entries:
                if is_short_profile_link(u):
                    shorts.append((u, name))
                    continue
                if classify(u).platform == Platform.UNKNOWN:
                    from ..core import sites

                    if sites.match_cached(u) is None:
                        shorts.append((u, name))
                        continue
                why = subscribe_problem(u)
                sub, created = (None, False) if why else self.store.add(u, name, save=False)
                if sub is None:
                    bad += 1
                    self.last_rejected[u] = why or "不是主页或合集链接"
                elif created:
                    new += 1
                else:
                    existing += 1
        finally:
            self.last_notes = list(notes) if isinstance(notes, list) else []
            widened = any(k == "widened" for k, _ in self.last_notes)
            if new or widened or self._unsaved():
                self.store.save()             # one write for the whole paste / import (500 lines: not 500 writes)
        if new or any(k == "widened" for k, _ in self.last_notes):
            self.refresh()
        if shorts:
            self.last_pending = [u for u, _ in shorts]
            self._resolve_async(shorts)
        return new, existing, bad

    def _resolve_async(self, entries: list[tuple[str, str]]) -> None:
        """Resolve share short links off the GUI thread; ``_on_resolved`` adds the results."""
        jobs = []
        for u, name in entries:
            try:
                proxy = self.proxy_for(u) if self.proxy_for is not None else None
            except Exception:  # noqa: BLE001
                proxy = None
            jobs.append((u, name, proxy))
        self._job_seq = getattr(self, "_job_seq", 0) + 1
        jid = self._job_seq

        def work(stop):
            rows = []
            for u, name, proxy in jobs:
                if stop():
                    break
                if classify(u).platform == Platform.UNKNOWN:
                    from ..core import sites

                    sites.match(u)           # Offline extractor matching stays out of the GUI thread.
                rows.append((u, name) + tuple(resolve_link(u, proxy)))     # never raises
            return jid, rows

        t = FnWorker(work, abandon=True)      # closing / quitting never waits on a hung lookup (see qthreads)
        t.done.connect(self._on_resolved, Qt.QueuedConnection)
        self._workers[jid] = t
        self._jobs[jid] = list(entries)
        t.start()
        release(t)                            # kept alive until it ends; the dialog may close any time

    @property
    def resolving(self) -> int:
        """Short-link resolutions whose result has not arrived yet."""
        return len(self._workers)

    def _on_resolved(self, result, error) -> None:
        jid, rows = result if isinstance(result, tuple) and len(result) == 2 else (None, [])
        if self._closed:                      # late result: the main window got these links at close (_stop_workers)
            return
        if jid is None:                       # FnWorker failures have no successful (jid, rows) return value.
            sender = self.sender()
            jid = next((key for key, worker in self._workers.items() if worker is sender), None)
        self._workers.pop(jid, None)
        self._jobs.pop(jid, None)
        if getattr(self.store, "read_only", False):
            self.status.setText("订阅文件被占用，解析结果没有写入；请保留输入链接")
            return
        new = existing = 0
        accepted: list[str] = []
        rejected: dict[str, str] = {}
        for short, name, final, why in rows or []:
            if why:
                rejected[short] = why
                continue
            sub, created = self.store.add(final, name, save=False)
            if sub is None:
                rejected[short] = subscribe_problem(final) or "不是主页或合集链接"
                continue
            accepted.append(short)
            if created:
                new += 1
            else:
                existing += 1
        if new or self._unsaved():
            self.store.save()
        if error:
            rejected.setdefault("", f"无法解析短链接（{error}）")
        self.last_rejected.update({k: v for k, v in rejected.items() if k})
        if accepted and not self._unsaved():
            self._set_box(_lines_without(self.add_box.toPlainText(), accepted))
        if new:
            self.refresh()
        parts = []
        if new:
            parts.append(f"新增 {new} 个订阅")
        if existing:
            parts.append(f"{existing} 个已在列表中")
        if rejected:
            parts.append(f"{len(rejected)} 个不能订阅（{_why(list(rejected.values()))}）" + REJECTED_HINT)
        self.status.setText("分享短链接：" + ("，".join(parts) if parts else "没有可加入的链接") + self._save_warning())
        self.status.setToolTip("\n".join(f"{u}：{w}" for u, w in self.last_rejected.items()))

    def _set_box(self, text: str) -> None:
        """The 添加 box holds ``text`` now (one undo step; the cursor at the end, where the next paste goes on a line
        of its own)."""
        box = self.add_box
        if box.toPlainText() == text:
            return
        c = box.textCursor()
        c.beginEditBlock()
        c.select(QTextCursor.Document)
        c.insertText(text)
        c.endEditBlock()
        box.setTextCursor(c)

    def _append_box(self, text: str) -> None:
        """``text`` at the end of the 添加 box, on lines of its own (what an imported list could not subscribe)."""
        text = (text or "").strip("\n")
        if not text:
            return
        box = self.add_box
        seen = {line.strip() for line in box.toPlainText().splitlines() if line.strip()}
        fresh = []
        for line in text.splitlines():
            key = line.strip()
            if key and key not in seen:
                fresh.append(line)
                seen.add(key)
        text = "\n".join(fresh)
        if not text:
            return
        c = QTextCursor(box.document())
        c.movePosition(QTextCursor.End)
        c.beginEditBlock()
        c.insertText(("\n" if box.toPlainText().strip() and c.positionInBlock() else "") + text)
        c.endEditBlock()

    def _dropped_files(self, paths) -> None:
        """Files dropped on / pasted into the 添加 box: the first .txt is imported as a subscription list."""
        lists = [str(p) for p in paths or () if str(p).lower().endswith(".txt") and os.path.isfile(str(p))]
        if not lists:
            self.status.setText("只能拖入链接或 .txt 订阅列表（每行一个链接）")
            return
        try:
            self.import_from(lists[0])
        except OSError as e:
            self.status.setText(f"读不了 {os.path.basename(lists[0])}：{e.strerror or type(e).__name__}")

    def _input_rejected(self, text: str) -> None:
        if "批量导入" in text:
            text = ("订阅输入超过直接粘贴上限，原内容已保留；请拆成较小的 txt 文件，"
                    "用「导入 / 导出 → 从 txt 文件导入…」加入。")
        self.status.setText(text)

    def _input_pasted(self, result) -> None:
        if getattr(self.store, "read_only", False):
            return
        parts = []
        if result.links:
            parts.append("已放入文本，点「添加」解析主页 / 合集" if result.big else
                         f"已放入 {result.links} 个链接，点「添加」加入订阅")
        if result.dup:
            parts.append(f"跳过 {result.dup} 个重复链接")
        if parts:
            self.status.setText("；".join(parts))

    def _add_from_box(self) -> None:
        text = self.add_box.toPlainText()
        if not text.strip():
            return
        new, existing, bad = self.add_links(text)
        self._report_add(text, new, existing, bad)

    def _report_add(self, text: str, new: int, existing: int, bad: int) -> None:
        parts = []
        if new:
            parts.append(f"新增 {new} 个订阅")
        # (v0.14 review ux_docs-2: a YouTube channel widened from one tab, or another tab of one subscribed so: said)
        notes = [t for _k, t in getattr(self, "last_notes", [])]
        existing -= len(notes)
        if existing > 0:
            parts.append(f"{existing} 个已在列表中")
        parts += notes
        if bad:
            parts.append(f"{bad} 个不能订阅（{_why(list(self.last_rejected.values()))}）")
        if self.last_pending:
            parts.append(f"正在解析 {len(self.last_pending)} 个分享短链接…")
        msg = "，".join(parts) if parts else "没有识别到链接"
        if bad:
            msg += REJECTED_HINT
        self.status.setText(msg + self._save_warning())
        self.status.setToolTip("\n".join(f"{u}：{w}" for u, w in self.last_rejected.items()))
        if parts and not self._unsaved():      # a failed save must not consume the user's only copy
            self._set_box(_lines_with(text, list(self.last_rejected) + self.last_pending))

    def _unsaved(self) -> bool:
        return bool(getattr(self.store, "save_failed", "") or getattr(self.store, "damaged", ""))

    def _save_warning(self) -> str:
        return "；修改尚未保存到磁盘，请保留输入或导出列表，检查文件权限后重试" if self._unsaved() else ""

    def _confirm_remove(self, subs: list[Subscription]) -> bool:
        """「移除选中」 asks first; 「取消」 is the default (tests replace this method)."""
        text = (REMOVE_ONE.format(name=display_name(subs[0])) if len(subs) == 1 else
                REMOVE_MANY.format(n=len(subs))) + REMOVE_TAIL
        return confirm(self, REMOVE_TITLE, text, ok_text="移除", danger=True)

    def _remove_selected(self) -> int:
        """Remove only after confirmation and while the store is writable."""
        if getattr(self.store, "read_only", False):
            return 0
        subs = self._selected()
        if not subs or not self._confirm_remove(subs):
            return 0
        n = self.store.remove(s.key for s in subs)
        self._removed = list(getattr(self.store, "last_removed", []) or [])
        self.refresh()
        done = REMOVE_DONE if getattr(self.store, "backup_written", True) else REMOVE_DONE_NOBAK
        self.status.setText(done.format(n=n))
        self.btn_undo.setVisible(bool(self._removed))
        return n

    def undo_remove(self) -> int:
        """「撤销」 of the last 移除: the subscriptions come back at their old places (name, own settings, records)."""
        if getattr(self.store, "read_only", False):
            return 0
        removed, self._removed = self._removed, []
        self.btn_undo.setVisible(False)
        if not removed:
            return 0
        n = self.store.undo_remove(removed)
        self.refresh()
        self.status.setText(UNDO_DONE.format(n=n))
        return n

    def context_menu_for(self, subs: list[Subscription]) -> QMenu:
        """The right-click menu of the table for ``subs`` (built separately so tests can inspect it)."""
        m = QMenu(self)
        m.setToolTipsVisible(True)
        m.addAction("更新", lambda: self._update(subs))
        if len(subs) == 1 and self.on_open_new is not None:
            n = int(self._counts.get(subs[0].key) or 0)
            a = m.addAction(f"查看新作品（{n}）", lambda: self.open_new_of(subs[0]))
            a.setEnabled(n > 0)
        m.addAction(OVERRIDE_ACTION, lambda: self.edit_override(subs))
        # v0.12: pause / resume, check interval, notify switch, 修改链接…
        if any(not s.paused for s in subs):
            m.addAction(PAUSE_ACTION, lambda *_: self.set_paused(subs, True)).setToolTip(PAUSED_TIP)
        if any(s.paused for s in subs):
            m.addAction(RESUME_ACTION, lambda *_: self.set_paused(subs, False))
        im = m.addMenu(INTERVAL_MENU)
        im.setToolTipsVisible(True)
        current = {int(s.interval_hours or 0) for s in subs}
        for h in INTERVAL_CHOICES:
            a = im.addAction(interval_text(h), lambda *_, h=h: self.set_interval(subs, h))
            a.setCheckable(True)
            a.setChecked(current == {h})
            if h == 0:
                a.setToolTip("按「设置 → 订阅自动更新间隔」检查")
        custom = sorted(current - set(INTERVAL_CHOICES))
        a = im.addAction(f"自定义…（{interval_text(custom[0])}）" if len(current) == 1 and custom else "自定义…",
                         lambda *_: self._custom_interval(subs))
        a.setCheckable(True)
        a.setChecked(len(current) == 1 and bool(custom))
        on = all(s.notify for s in subs)
        na = m.addAction(NOTIFY_ACTION, lambda *_: self.set_notify(subs, not on))
        na.setCheckable(True)
        na.setChecked(on)
        na.setToolTip("关掉后这个订阅不再弹托盘气泡（新作品和失败仍记进通知历史）")
        if len(subs) == 1:
            m.addAction(RELINK_ACTION, lambda *_: self.relink_dialog(subs[0]))
        m.addAction("在浏览器打开", lambda: self._open_in_browser(subs))
        m.addSeparator()
        m.addAction("移除", self._remove_selected)
        return m

    # ------------------------------------------------------------------ v0.12: pause, interval, notify, relink
    def set_paused(self, subs: list[Subscription], paused: bool) -> int:
        """暂停 / 恢复 ``subs``; returns how many changed.  v0.13: 恢复 of subscriptions 「先暂停这些订阅」 paused also
        brings back the tasks of theirs the first-login notice paused (``on_restore_login(keys)``), as the button
        does - else such a task stayed paused and every later update skipped the subscription as already queued."""
        if getattr(self.store, "read_only", False):
            return 0
        subs = [s for s in subs if s]
        changed = sum(1 for s in subs if bool(s.paused) != bool(paused))
        back = [s.key for s in subs if not paused and getattr(s, "login_paused", 0)]
        if back and self.on_restore_login is not None:
            try:
                self.on_restore_login(back)
            except Exception:  # noqa: BLE001 - the store below resumes the subscriptions all the same
                pass
        n = max(changed, self.store.set_paused([s.key for s in subs], paused))
        self.refresh()
        self.status.setText(f"已暂停 {len(subs)} 个订阅：不参加自动更新、托盘「立即更新全部订阅」和「全部更新」，"
                            "右键「更新」和「更新选中」照常可用" if paused else f"已恢复 {len(subs)} 个订阅")
        return n

    def set_interval(self, subs: list[Subscription], hours: int) -> int:
        """检查周期 of ``subs``: 0 = follow the global interval; returns how many changed."""
        if getattr(self.store, "read_only", False):
            return 0
        subs = [s for s in subs if s]
        n = self.store.set_interval([s.key for s in subs], hours)
        self.refresh()
        self.status.setText(f"{len(subs)} 个订阅的检查周期：{interval_text(subs[0].interval_hours if subs else 0)}")
        return n

    def _custom_interval(self, subs: list[Subscription]) -> None:
        cur = int(subs[0].interval_hours or 0) if subs else 0
        hours, ok = QInputDialog.getInt(self, INTERVAL_MENU, f"每隔几小时检查一次（1–{MAX_INTERVAL_HOURS}）：",
                                        cur or 24, 1, MAX_INTERVAL_HOURS)
        if ok:
            self.set_interval(subs, hours)

    def set_notify(self, subs: list[Subscription], on: bool) -> int:
        """弹出通知 on / off for ``subs``; returns how many changed."""
        if getattr(self.store, "read_only", False):
            return 0
        subs = [s for s in subs if s]
        n = self.store.set_notify([s.key for s in subs], on)
        self.refresh()
        self.status.setText(f"已为 {len(subs)} 个订阅打开通知" if on else
                            f"已为 {len(subs)} 个订阅关闭通知：不再弹托盘气泡，新作品和失败仍记进通知历史")
        return n

    def relink_dialog(self, sub: Subscription) -> None:
        """修改链接…: ask for the new link (prefilled with the current one)."""
        text, ok = QInputDialog.getText(self, "修改链接", RELINK_PROMPT, QLineEdit.Normal, sub.url)
        if ok and str(text or "").strip():
            self.relink_to(sub, text)

    def relink_to(self, sub: Subscription, text: str) -> bool:
        """Give ``sub`` the link found in ``text``.  True when it was handled at once; a share short link is
        resolved in the background first (``relinking``)."""
        if getattr(self.store, "read_only", False):
            return False
        urls = extract_urls(text or "")
        if not urls:
            self.status.setText("修改链接：没有识别到链接")
            return False
        url = urls[0]
        if is_short_profile_link(url):
            self._resolve_relink(sub, url)
            self.status.setText("修改链接：正在解析分享短链接…")
            return False
        self._apply_relink(sub, url)
        return True

    @property
    def relinking(self) -> int:
        """修改链接… short-link resolutions whose result has not arrived yet."""
        return len(self._relink_workers)

    def _apply_relink(self, sub: Subscription, url: str) -> None:
        if getattr(self.store, "read_only", False):
            return
        if self.on_relink is not None:
            try:
                msg = str(self.on_relink(sub, url) or "")
            except Exception as e:  # noqa: BLE001 - the window must stay usable
                msg = f"修改链接失败（{type(e).__name__}）"
        else:
            _old, why = self.store.relink(sub, url)
            msg = why or "已修改链接"
        self.refresh()
        self.status.setText(msg)
        self.status.setToolTip(msg)

    def _resolve_relink(self, sub: Subscription, short: str) -> None:
        try:
            proxy = self.proxy_for(short) if self.proxy_for is not None else None
        except Exception:  # noqa: BLE001
            proxy = None
        key = sub.key
        self._job_seq = getattr(self, "_job_seq", 0) + 1
        jid = self._job_seq

        def work(stop):
            return jid, key, tuple(resolve_link(short, proxy))         # never raises

        t = FnWorker(work, abandon=True)
        t.done.connect(self._on_relink_resolved, Qt.QueuedConnection)
        self._relink_workers[jid] = t
        t.start()
        release(t)

    def _on_relink_resolved(self, result, error) -> None:
        if self._closed:
            return
        try:
            jid, key, (final, why) = result
        except (TypeError, ValueError):
            jid, key, final, why = None, "", "", ""
            sender = self.sender()
            jid = next((k for k, w in self._relink_workers.items() if w is sender), None)
        self._relink_workers.pop(jid, None)
        if error or not final:
            why = why or f"无法解析短链接（{error or '没有结果'}）"
        if why:
            self.status.setText(f"修改链接：{why}")
            return
        sub = self.store.get(key)
        if sub is None:
            self.status.setText("修改链接：这个订阅已经不在列表里了")
            return
        self._apply_relink(sub, final)

    def _context_menu(self, pos) -> None:
        if getattr(self.store, "read_only", False):
            return
        row = self.table.rowAt(pos.y())
        it = self.table.item(row, 0) if row >= 0 else None
        if it is not None and not it.isSelected():
            self.table.clearSelection()
            self.table.selectRow(row)
        subs = self._selected()
        if not subs:
            return
        m = self.context_menu_for(subs)
        m.setAttribute(Qt.WA_DeleteOnClose)
        m.popup(self.table.viewport().mapToGlobal(pos))

    def edit_override(self, subs: list[Subscription]) -> bool:
        """此订阅的下载内容…: ask, then store the choice on every given subscription.  True when saved."""
        if getattr(self.store, "read_only", False):
            return False
        subs = [s for s in subs if s]
        if not subs:
            return False
        dlg = SubscriptionOverrideDialog(subs, self)
        try:
            if dlg.exec() != QDialog.Accepted:
                return False
            img, vid, h = dlg.values()
            n_items, captions = dlg.more_values()
        finally:
            dlg.deleteLater()
        n = self.store.set_override([s.key for s in subs], img, vid, h, n_items, captions)
        self.refresh()
        self.status.setText(f"已更新 {n} 个订阅的下载内容：{subs[0].override_text() or '跟随全局'}")
        return True

    def _open_in_browser(self, subs) -> None:
        for s in [s for s in subs if s][:5]:
            QDesktopServices.openUrl(QUrl(s.url))

    def _update(self, subs: list[Subscription], all_: bool = False) -> None:
        if getattr(self.store, "read_only", False):
            self.status.setText("订阅文件被占用，当前只读，未创建更新任务")
            return
        if not subs:
            self.status.setText("没有可更新的订阅")
            return
        fn = self.on_update_all if (all_ and self.on_update_all is not None) else self.on_update
        added, skipped = fn(subs)
        msg = f"已加入 {added} 个更新任务"
        if skipped:
            msg += f"，{skipped} 个已在队列中"
        paused = sum(1 for s in subs if s.paused) if all_ else 0
        if paused:
            msg += f"，{paused} 个已暂停的订阅没有更新"
        if all_ and self.held_text is not None:
            try:
                msg += self.held_text()
            except Exception:  # noqa: BLE001 - a hint only
                pass
        if all_ and self.on_update_all is not None and added:
            msg += "（新下载的作品会标「新」）"
        self.status.setText(msg)

    # ------------------------------------------------------------------ txt import / export (v0.11)
    def export_to(self, path: str | Path) -> int:
        """Write every subscription's link (and name) to ``path``; returns how many."""
        items = list(self.store.items)
        Path(path).write_text(export_text(items), "utf-8")
        self.status.setText(f"已导出 {len(items)} 个订阅到 {Path(path).name}")
        return len(items)

    def import_from(self, path: str | Path) -> tuple[int, int, int]:
        """Add the links of a txt file (one per line, optional ``# 名称``); returns (new, existing, refused).
        Share short links are resolved in the background as when pasted."""
        if getattr(self.store, "read_only", False):
            self.status.setText("订阅文件被占用，当前只读，未导入列表")
            return 0, 0, 0
        if Path(path).stat().st_size > IMPORT_MAX_BYTES:          # a video picked by mistake: never read it whole
            self.status.setText(f"{Path(path).name} 太大，不像订阅列表（txt 文件，每行一个链接）")
            return 0, 0, 0
        with Path(path).open("rb") as stream:
            raw = stream.read(IMPORT_MAX_BYTES + 1)
        if len(raw) > IMPORT_MAX_BYTES:         # the file may have grown since stat()
            self.status.setText("订阅列表太大，未导入")
            return 0, 0, 0
        try:
            if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
                text = raw.decode("utf-16")
            else:
                try:
                    text = raw.decode("utf-8-sig")
                except UnicodeDecodeError:
                    text = raw.decode("gb18030")
        except UnicodeDecodeError:
            self.status.setText("订阅列表编码无法读取，请另存为 UTF-8 后重试；没有导入")
            return 0, 0, 0
        new, existing, bad = self._add_entries(parse_import(text))
        parts = [f"从 {Path(path).name} 导入：新增 {new} 个订阅"]
        if existing:
            parts.append(f"{existing} 个已在列表中")
        if bad:
            parts.append(f"{bad} 个不能订阅（{_why(list(self.last_rejected.values()))}）")
        if self.last_pending:
            parts.append(f"正在解析 {len(self.last_pending)} 个分享短链接…")
        self.status.setText("，".join(parts) + self._save_warning())
        self.status.setToolTip("\n".join(f"{u}：{w}" for u, w in self.last_rejected.items()))
        if self._unsaved():
            self._append_box(text)
        elif bad:
            self._append_box(_lines_with(text, list(self.last_rejected)))
        return new, existing, bad

    def _export_dialog(self) -> None:
        name = time.strftime("COZONE订阅_%Y%m%d.txt")
        path, _ = QFileDialog.getSaveFileName(self, "导出订阅列表", name, "文本文件 (*.txt)")
        if path:
            try:
                self.export_to(path)
            except OSError as e:
                self.status.setText(f"导出失败：{e}")

    def _import_dialog(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "导入订阅列表", "", "文本文件 (*.txt);;所有文件 (*)")
        if path:
            try:
                self.import_from(path)
            except OSError as e:
                self.status.setText(f"导入失败：{e}")

    # ------------------------------------------------------------------ lifetime
    @staticmethod
    def _geometry_store():
        from ..core.settings import app_dir

        return QSettings(str(app_dir() / "ui_state.ini"), QSettings.IniFormat)

    def done(self, r: int) -> None:  # noqa: D401 - every close path (✕, Esc, 关闭) ends here
        saved = self._geometry_store()
        saved.setValue("subs/geometry", self.saveGeometry())
        saved.setValue("subs/header", self.table.horizontalHeader().saveState())
        saved.sync()
        self._stop_workers()
        super().done(r)

    def _stop_workers(self) -> None:
        self._closed = True
        pending = [e for jid in self._workers for e in self._jobs.get(jid, [])]
        for t in list(self._workers.values()) + list(self._relink_workers.values()):
            disconnect_all(t.done)            # (already released: they end on their own)
            t.cancel()
        self._workers.clear()
        self._jobs.clear()
        self._relink_workers.clear()          # (a 修改链接… still resolving is dropped with the window)
        if pending and self.on_pending is not None and not getattr(self.store, "read_only", False):
            try:
                self.on_pending(pending)      # a link pasted just before closing is still subscribed
            except Exception:  # noqa: BLE001 - closing the window must never fail
                pass
