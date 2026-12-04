"""📚 已下载内容: browse / search the local index of downloaded posts (core/library.py).

Non-modal window.  Filters: full-text box (caption / author / work id / link), platform, author
(the ``AUTHORS_MAX`` authors with the most posts; any other name works through the search box), date
range, kind.  Two views over the same result rows: the table (列表, ``QTableView`` over
:class:`_TableModel`) and a thumbnail grid (网格, ``QListView`` in icon mode with :class:`_GridModel` /
:class:`_ThumbDelegate`; thumbnails come from ``gui.thumbs`` - generated lazily for visible tiles on a
worker thread, cached on disk).

Scale (v0.7, tested at 50 000 posts / 150 000 files in tests/test_scale.py): results arrive in pages of
``PAGE`` rows - the first page plus ``count()`` is what a keystroke costs; scrolling to the bottom
(Qt's ``canFetchMore`` / ``fetchMore``) or 「加载更多」 appends the next page with keyset pagination
(``Library.search(after=...)``), and a quiet refresh after the background indexer wrote something
re-reads only the rows already loaded.  Both models are views over the row dicts, so even every row
loaded costs ~2 KB per post and no per-cell objects.

The view choice (and the window geometry) is remembered in ``ui_state.ini`` next to the main window's
state.  "重建索引" rescans the download directory in a QThread with a progress bar.

v0.8:
* 收藏与标签 - a ★ column in the list (click it), a ★ overlay on the grid tiles (click it), ``F`` on the
  selection, 「收藏 / 取消收藏」 and 「编辑标签…」 in the context menu; filters 「标签」 (combo) and
  「只看收藏」, and ``#标签`` in the search box (``Library.search(favorite=, tag=)``).
* 删除到回收站 - ``Del`` / the context menu / the button: the posts' files and caption .txt go to the
  Windows Recycle Bin (``core.trash``; never a hard delete - a file that cannot go there stays and is
  reported), then leave the index.  「按作者删除…」 does the same for every post of one author.
* 导出 - copies the posts (files + caption) to a folder, ``平台/作者/`` sub-folders or flat
  (``gui.library_export``).
Both run in an :class:`library_export.OpWorker` (progress bar + 「取消」) with the same ``shutdown()``
lifetime rules as the query / scan / thumbnail threads.  Nothing here downloads anything.

v0.9:
* 「新内容」 - posts a subscription *automatic* update downloaded carry ``is_new`` (core/library.py; the rule is
  in gui/mw_subscriptions.py).  A red 「新」 pill in the list's 新 column and on the grid tile (top right), the
  filter 「新内容（N）」 next to 「只看收藏」 (N = every new post of the library), 「全部标为已看」 and 「标为已看」
  in the context menu.  A post stops being new when the user *opens* it: shown in 大图浏览, or opened with the
  system program (「用系统程序打开」 / the button).  Seen posts keep their row in the 新内容 list (without the
  pill) until the next query, so nothing jumps away under the cursor.
* 大图浏览 - double-click / Enter / 「大图浏览」 opens :class:`viewer.ViewerDialog` on that post (the old
  double-click action is the context menu's 「用系统程序打开」).  The viewer walks this dialog's rows in its
  order and filter and acts through this dialog's methods (``set_favorite`` / ``edit_tags`` /
  ``delete_selected`` / ``open_folders`` / ``mark_seen``); ``shutdown()`` closes it.

v0.11:
* 排序 (发布时间 / 下载时间 / 大小 / 作者, keyset paging per order, remembered), 「最近下载」 (今天 / 本周, by the
  time a post was indexed) and 「来自订阅」 (``new_src``; ``show_new(src=...)`` opens a subscription's new works).
* 打开文件夹 opens Explorer with the file selected (``explorer /select``).
* 删除到回收站 remembers the names (``core.trash.record_deleted``): updates never download them again;
  「整理 → 已删除的作品…」 lists them and 「允许重新下载」 undoes it.  「整理 → 重复作品…」: the same work in several
  folders, the extra copies go to the recycle bin (and are remembered the same way).

v0.12:
* 「文件夹改名…」 (right-click): the folder of the post is renamed on the same drive and the library, the records in
  the folder and the cached thumbnails follow (``core.relocate.rename_folder``; refused while a task may write there -
  ``running`` = the main window's running tasks).  X / TikTok / Instagram / Threads find their folders by the handle:
  the question says that the next update makes a new one and downloads the account again (not for a change of case
  only).  An 抖音 / B站 / 微博 / 小红书 folder without ``.og_account`` (v0.11's, no v0.12 update since) gets the
  accounts of the subscriptions known to live in it once it is renamed, and their automatic names follow
  (``owners``, the main window's ``_folder_owners``); with nobody known the question says that the next download of
  it may start anew.  The result line is elided to the window (``ElidedLabel``; the tooltip has it all).
* 重建索引 finds moved posts again (``Library.scan``) and says 「保留了 N 个作品的收藏 / 标签 / 新」.

v0.13:
* The grid keeps its place.  QListView's batched layout starts over after a reset or an insert (and after a new width)
  and clamps the scroll bar to its first batch: a quiet refresh during downloads threw the view from row 477 back to
  row 52, and so did 加载更多, a delete, 只看收藏 losing a ★.  A quiet refresh (``refresh(keep=True)``) whose posts are
  the same updates the grid in place (``_GridModel.update_rows``: 编辑标签, 导出, 文件夹改名); otherwise the post in the
  middle of the grid is the anchor (``_grid_anchor``), the grid's picture is frozen while it is laid out again and the
  anchor goes back to its height (``_hold_grid`` / ``_restore_grid``) - nothing is painted, and no thumbnail asked
  for, at the clamped place.  The selection follows its posts.  The list view keeps its scroll value as before.  The
  progress bars and 「取消」 live in the status row (in the button row they widened a 1020 px window).
* 已删除的作品: a table over :class:`_DeletedModel`, filtered once typing pauses (30 000 works: a keystroke used to
  take 0.2-0.6 s).
* 重复作品: the copy in the folder an account claims (``.og_account`` + ``accounts.scan_platform``, read only) or a
  subscription uses (``owners``) is kept by default when it has every file of the other copies; otherwise the group
  starts unchecked with 「在用的文件夹缺 N 个文件」.  Nothing known: the v0.11 rule.  Final review: the copies are
  judged by their files on disk (``_on_disk``); such a group moves nothing until the user picked the copy to keep; the
  kept copy takes over the ★ / 标签 / 「新」 of the copies that go (``Library.hand_over``).
* 整理 →「导出收藏与标签…」/「导入…」 (``core.userdata``; an import only adds, the background indexer waits); one-click
  restore of a damaged ``library.db`` (:class:`RestoreDialog`, offered by the main window).
"""
from __future__ import annotations

import inspect
import os
import subprocess
import sys
import time
from collections.abc import Callable
from itertools import chain

from PySide6.QtCore import (QAbstractListModel, QAbstractTableModel, QDate, QEvent, QItemSelectionModel, QModelIndex,
                            QPoint, QRect, QRectF, QSettings, QSize, QThread, QTimer, QUrl, Qt, Signal)
from PySide6.QtGui import (QColor, QDesktopServices, QFont, QFontMetrics, QGuiApplication, QKeySequence, QPainter,
                           QPalette, QPen, QPixmap, QShortcut)
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QButtonGroup, QCheckBox, QComboBox, QCompleter,
                               QDateEdit,
                               QDialog, QDialogButtonBox, QFileDialog, QHBoxLayout, QHeaderView, QInputDialog, QLabel,
                               QLineEdit,
                               QListView, QMenu, QMessageBox, QProgressBar, QPushButton, QStackedWidget,
                               QStyle,
                               QStyledItemDelegate, QStyleOptionViewItem, QTableView, QToolButton, QTreeWidget,
                               QTreeWidgetItem, QVBoxLayout)

from ..core import relocate, trash
from ..core.library import (FILE_KINDS, KIND_LABELS, Library, author_label, normalize_tags, page_after,
                            root_has_files, site_domain)
from ..core.models import LIBRARY_PLATFORMS, platform_folder_of
from ..engines import accounts
from ..engines.base import safe_name
from . import icons
from .app import ui_color, ui_hex
from .guards import settle_default
from .library_export import OpWorker, export_posts, inside
from .library_organize import LibraryOrganizeDialog
from .library_presentation import (ElidedLabel, _fmt_date, _fmt_tags, _fmt_time, _label_platform, _summary, content_types, has_video,
                                   placeholder_label, recent_since, row_kinds, src_label, tag_list,
                                   thumb_source, type_badge)
from .library_previews import LibraryPreviewMixin, capture_preview_versions
from .library_queries import QueryCoordinator, QueryRequest, QueryWorker as _QueryThread
from .library_restore import (RESTORE_ACTION as RESTORE_ACTION, RESTORE_ANYWAY as RESTORE_ANYWAY,
                              RESTORE_KEY as RESTORE_KEY, RESTORE_LATER_HINT as RESTORE_LATER_HINT,
                              RESTORE_NOTICE as RESTORE_NOTICE, RESTORE_TITLE as RESTORE_TITLE,
                              RestoreDialog as RestoreDialog, _called as _called,
                              damaged_library as damaged_library,
                              offer_library_restore as offer_library_restore,
                              open_library_restore as open_library_restore)
from .qthreads import disconnect_all, release
from .studio.widgets import polish_studio_dialog, style_dialog_buttons
from .task_model import fmt_bytes
from .thumbs import ThumbLoader, rename_cached
from .viewer import BUSY_OP, ViewerDialog

COLUMNS = ["★", "新", "日期", "平台", "作者", "作品ID", "文案摘要", "标签", "文件数", "大小", "首个文件", "下载时间"]
(COL_FAV, COL_NEW, COL_DATE, COL_PLATFORM, COL_AUTHOR, COL_ID, COL_CAPTION, COL_TAGS, COL_N, COL_SIZE,
 COL_FILE, COL_ADDED) = range(len(COLUMNS))
COLUMN_WIDTHS = (30, 34, 92, 90, 120, 120, 260, 110, 60, 80)     # 首个文件 takes the rest
ADDED_WIDTH = 120                # 下载时间: shown instead of 首个文件 while sorting by 下载时间
# v0.11: 排序 / 最近下载 / 来自订阅
SORT_CHOICES = [("按发布时间", None), ("按下载时间", "added"), ("按大小", "size"), ("按作者", "author")]
SORT_TIP = "按发布时间、下载时间、大小或作者排序"
RECENT_CHOICES = [("下载时间不限", None), ("今天下载的", "today"), ("本周下载的", "week")]
RECENT_TIP = "按下载时间筛选，本周从周一算起"
SRC_ALL = "全部来源"
SRC_TIP = "按订阅筛选，包含已看的作品"
DELETE_NOTE = "订阅更新不再下载这些作品。可在「整理 → 已删除的作品」里恢复下载。"
# v0.12 文件夹改名 / 重建索引
RENAME_TIP = "在同一磁盘改名，作品与账号记录随同更新"
RENAME_ASK = "在同一磁盘内给「{name}」改名？收藏、标签和「新」会保留。"
# ... an 抖音 / B站 / 微博 / 小红书 author or list folder without an account record (.og_account: made by v0.11, no
# v0.12 update since) whose subscription is not known (none, one with a typed name, a B站 list): the next download of
# it may not find it after a rename.  Line breaks: the question box is as wide as its longest line
UNMARKED_NOTE = ("此文件夹没有账号记录，且未找到使用它的订阅。\n改名后再次下载可能新建文件夹，重下全部作品（包括已删除的）。\n可先更新订阅或粘贴链接下载一次，再改名。")
UNMARKED_TAIL = "；还没记下账号：再下载它可能会新建文件夹、全部重新下载"
REBUILD_TIP = ("扫描下载目录并更新索引")
KEPT_NOTE = "保留了 {n} 个作品的收藏 / 标签 / 新"
TOOLS_TIP = "管理重复、已删除作品及收藏与标签"
# v0.13 收藏不怕丢 (core.userdata)
UD_EXPORT = "导出收藏与标签…"
UD_EXPORT_TIP = "备份收藏、标签、新标记与下载时间"
UD_IMPORT = "导入…"
UD_IMPORT_TIP = "从备份添加收藏、标签和新标记"
UD_FILTER = "收藏与标签 (*.json)"
UD_NOTHING = "没有收藏、标签或「新」可以导出"
UD_ASK = ("从「{name}」导入 {n} 个作品的收藏、标签和「新」？\n\n只添加，保留现有收藏和标签。\n按平台、作品 ID、日期匹配；Instagram / Threads 还需文件名相同。")
# v0.13 「重复作品」: the copy in the folder an account / a subscription uses now
IN_USE_MARK = "（在用）"
IN_USE_TIP = "订阅或账号的当前下载目录"
IN_USE_MISSING = "在用的文件夹缺 {n} 个文件"
IN_USE_MISSING_TIP = ("在用副本缺文件，选定保留项后再勾选")
# (v0.13 final review) such a group moves nothing until the user picked the copy to keep, even when it is ticked
PICK_FIRST = "选择保留的副本"
PICK_FIRST_SUMMARY = "；{n} 组勾选了但还没选保留哪份（选中一份点「保留选中的这一份」）"
GONE_TIP = "{n} 个文件缺失，仅比较现有文件"
KEPT_LOST = "；{n} 组保留的那一份有文件已不在磁盘上，这些组没有移动（可以先「重建索引」）"
STAR_ON, STAR_OFF = "★", "☆"
NEW_MARK = "新"
NEW_TIP = "订阅下载后未打开过的作品"
NEW_FILTER = "新内容（{n}）"
NEW_FILTER_TIP = ("仅显示订阅下载后未打开的作品")
SEEN_ALL = "全部标为已看"
SEEN_ALL_TIP = "标记已看，保留作品文件"
TAGS_MAX = 200                   # the 标签 combo lists the N most used tags (others: ``#标签`` in the search box)
OP_STEPS = 1000                  # resolution of the export / delete progress bar
KINDS = [("全部", None)] + [(KIND_LABELS[kind], kind) for kind in FILE_KINDS]
PAGE = 200                       # rows per page; scrolling to the bottom (or 「加载更多」) appends the next page
# a quiet refresh re-reads every loaded row (v0.13 final review: a cap of 5000 threw a list scrolled deeper back to row
# ~5000 on every poll); with more loaded than this the background indexer's poll does it at most every KEEP_SLOW_S
KEEP_MAX = 5000
KEEP_SLOW_S = 30.0
AUTHORS_MAX = 300                # the author combo lists the N authors with the most posts (others: search box)
NO_INDEX_HINT = "尚未建立索引，点「重建索引」扫描已有下载"
MORE_HINT = "滚动到底部或点「加载更多」继续加载"
SEARCH_DELAY_MS = 200            # debounce of the search box / filter combos
POLL_MS = 3000                   # how often the window checks whether the background indexer added something
# v0.13: the grid keeps its place while its batched layout runs again (a quiet refresh, 加载更多)
ANCHOR_POLL_MS = 5               # how often a held grid checks whether its layout is done
ANCHOR_WAIT_S = 10.0             # hold it at most this long (50 000 tiles take about 2 s)
GRID_RELAYOUT_S = 0.15           # a new width: QListView starts its layout 100 ms later

UI_STATE_FILE = "ui_state.ini"   # same ini as the main window (QSettings, group "library/")
VIEW_LIST, VIEW_GRID = "list", "grid"
DEFAULT_VIEW = VIEW_LIST         # used when the ini has no choice yet

TILE = 160                       # thumbnail area of a grid cell (logical px, square)
TILE_PAD = 6
PIXMAP_CACHE = 400               # display-ready pixmaps kept in memory (LRU)
ROLE_ROW = Qt.UserRole           # the row dict
ROLE_STATE = Qt.UserRole + 1     # "ok" | "pending" | "failed" | "none"


def rebuild_summary(result: dict) -> str:
    """The line 重建索引 ends with (``Library.scan``'s result)."""
    text = (f"索引完成：检查 {result['files']} 个文件，新增 {result['added']} 个文件 / {result['items']} 条作品，"
            f"移除 {result['removed']} 条失效记录")
    if result.get("kept"):
        text += "；" + KEPT_NOTE.format(n=result["kept"])
    return text


def _launch_explorer(path: str) -> None:
    """``explorer /select,"<path>"`` (tests replace this; the path cannot contain a quote on Windows)."""
    exe = os.path.join(os.environ.get("SystemRoot") or r"C:\Windows", "explorer.exe")
    subprocess.Popen(f'"{exe}" /select,"{path}"')


def reveal_in_explorer(path: str) -> bool:
    """「打开文件夹」: Explorer with ``path`` selected (Windows), else its folder.  False when neither exists."""
    p = os.path.normpath(str(path or ""))
    if sys.platform == "win32" and p and os.path.isfile(p):
        try:
            _launch_explorer(p)
            return True
        except OSError:
            pass
    folder = p if os.path.isdir(p) else os.path.dirname(p)
    if folder and os.path.isdir(folder):
        QDesktopServices.openUrl(QUrl.fromLocalFile(folder))
        return True
    return False


# ---------------------------------------------------------------------- the 「新」 pill (list, grid, 订阅 window)
def badge_font(font: QFont) -> QFont:
    f = QFont(font)
    if font.pointSizeF() > 0:
        f.setPointSizeF(max(8.0, font.pointSizeF() * 0.95))
    f.setBold(True)
    return f


def badge_size(font: QFont, text: str = NEW_MARK) -> QSize:
    """Size of the pill ``paint_badge`` draws for ``text`` in (a bold variant of) ``font``."""
    fm = QFontMetrics(badge_font(font))
    return QSize(fm.horizontalAdvance(text) + 12, fm.height() + 1)


def paint_badge(painter: QPainter, rect: QRect, font: QFont, text: str = NEW_MARK) -> None:
    """A red pill with white text filling ``rect`` (see :func:`badge_size`).  The red is the light theme's error
    colour in *both* themes: white on it reads 5.7:1, on a light or dark table and on any thumbnail."""
    painter.save()
    painter.setRenderHint(QPainter.Antialiasing, True)
    painter.setFont(badge_font(font))
    painter.setPen(Qt.NoPen)
    painter.setBrush(ui_color("error", dark=False))
    painter.drawRoundedRect(QRectF(rect), rect.height() / 2, rect.height() / 2)
    painter.setPen(QColor("white"))
    painter.drawText(rect, Qt.AlignCenter, text)
    painter.restore()


def _tooltip(row: dict) -> str:
    head = " · ".join(x for x in (_label_platform(row["platform"]), author_label(row), _fmt_date(row["date"])) if x)
    parts = [("★ " if row.get("favorite") else "") + head]
    if row.get("is_new"):
        parts.append(NEW_TIP)
    if tag_list(row):
        parts.append("标签：" + "、".join(tag_list(row)))
    if row["caption"]:
        parts.append(row["caption"][:600] + ("…" if len(row["caption"]) > 600 else ""))
    parts.append(f"{row['n_files']} 个文件 · {fmt_bytes(row['size'])}" + ("，含视频" if has_video(row) else ""))
    if content_types(row):
        parts.append("类型：" + content_types(row))
    if row["url"]:
        parts.append(row["url"])
    return "\n".join(parts)


class _Paged:
    """Mixin for the two result models: ``canFetchMore`` / ``fetchMore`` ask the dialog for the next page
    when the view scrolled to its last row (Qt calls them on scroll-to-bottom; the dialog also checks
    after each page whether the viewport still has room)."""

    _has_more: Callable[[], bool] = staticmethod(lambda: False)
    _fetch: Callable[[], None] = staticmethod(lambda: None)

    def set_pager(self, has_more: Callable[[], bool], fetch: Callable[[], None]) -> None:
        self._has_more, self._fetch = has_more, fetch

    def canFetchMore(self, parent=QModelIndex()) -> bool:  # noqa: B008, N802 - Qt's own signature
        return not parent.isValid() and bool(self._has_more())

    def fetchMore(self, parent=QModelIndex()) -> None:  # noqa: B008, N802
        if not parent.isValid():
            self._fetch()


# ====================================================================== list view
class _TableModel(_Paged, QAbstractTableModel):
    """The result rows for the 列表 view.  A model over the row dicts (nothing per cell is allocated
    until a cell is painted), so 50 000 loaded rows cost the dicts and nothing else."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.rows: list[dict] = []

    def set_rows(self, rows: list[dict]) -> None:
        self.beginResetModel()
        self.rows = list(rows)
        self.endResetModel()

    def append_rows(self, rows: list[dict]) -> None:
        if not rows:
            return
        n = len(self.rows)
        self.beginInsertRows(QModelIndex(), n, n + len(rows) - 1)
        self.rows.extend(rows)
        self.endInsertRows()

    def rowCount(self, parent=QModelIndex()):  # noqa: B008, N802
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()):  # noqa: B008, N802
        return 0 if parent.isValid() else len(COLUMNS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):  # noqa: N802
        if orientation == Qt.Horizontal and role == Qt.DisplayRole and 0 <= section < len(COLUMNS):
            return COLUMNS[section]
        return None

    def rows_changed(self, positions: list[int]) -> None:
        """Repaint these rows (favorite / tags edited in place): one ``dataChanged`` per contiguous run."""
        for a, b in _runs(positions):
            self.dataChanged.emit(self.index(a, 0), self.index(b, len(COLUMNS) - 1))

    @staticmethod
    def cell(row: dict, col: int) -> str:
        if col == COL_FAV:
            return STAR_ON if row.get("favorite") else STAR_OFF
        if col == COL_NEW:
            return NEW_MARK if row.get("is_new") else ""
        if col == COL_TAGS:
            return _fmt_tags(row)
        if col == COL_DATE:
            return _fmt_date(row["date"])
        if col == COL_PLATFORM:
            return _label_platform(row["platform"])
        if col == COL_AUTHOR:
            return author_label(row)
        if col == COL_ID:
            return row["work_id"]
        if col == COL_CAPTION:
            return _summary(row["caption"])
        if col == COL_N:
            return str(row["n_files"])
        if col == COL_SIZE:
            return fmt_bytes(row["size"])
        if col == COL_FILE:
            return os.path.basename(row.get("first_file") or "")
        if col == COL_ADDED:
            return _fmt_time(row.get("added_at"))
        return ""

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid() or not (0 <= index.row() < len(self.rows)):
            return None
        row, col = self.rows[index.row()], index.column()
        if role == Qt.DisplayRole:
            return self.cell(row, col)
        if role == Qt.ToolTipRole:
            if col == COL_CAPTION:
                return row["caption"][:2000] + ("\n\n" + row["url"] if row["url"] else "")
            if col == COL_FILE:
                return row.get("first_file") or ""
            if col == COL_FAV:
                return "点击取消收藏（F）" if row.get("favorite") else "点击收藏（F）"
            if col == COL_NEW:
                return NEW_TIP if row.get("is_new") else None
            if col == COL_TAGS:
                return _fmt_tags(row) or None
            return None
        if role == Qt.TextAlignmentRole and col in (COL_N, COL_SIZE):
            return int(Qt.AlignRight | Qt.AlignVCenter)
        if role == Qt.TextAlignmentRole and col in (COL_FAV, COL_NEW):
            return int(Qt.AlignCenter)
        if role == Qt.ForegroundRole and col == COL_FAV:
            return ui_color("warn") if row.get("favorite") else QGuiApplication.palette().color(QPalette.PlaceholderText)
        if role == ROLE_ROW:
            return row
        return None


def _runs(positions: list[int]) -> list[tuple[int, int]]:
    """``[3, 4, 5, 9]`` -> ``[(3, 5), (9, 9)]``."""
    out: list[tuple[int, int]] = []
    for p in sorted(set(positions)):
        if out and p == out[-1][1] + 1:
            out[-1] = (out[-1][0], p)
        else:
            out.append((p, p))
    return out


class _NewBadgeDelegate(QStyledItemDelegate):
    """The list's 新 column: the usual cell background (selection, alternate rows) and, for a new post, the red
    「新」 pill instead of plain text."""

    def paint(self, painter: QPainter, option, index) -> None:
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        text, opt.text = opt.text, ""
        style = opt.widget.style() if opt.widget is not None else QApplication.style()
        style.drawControl(QStyle.CE_ItemViewItem, opt, painter, opt.widget)
        if text:
            r = QRect(QPoint(0, 0), badge_size(opt.font, text))
            r.moveCenter(opt.rect.center())
            paint_badge(painter, r, opt.font, text)


class _ScanThread(QThread):
    progress = Signal(int, str)
    done = Signal(object)

    def __init__(self, lib: Library, root: str, parent=None, skip=()):
        super().__init__(parent)
        self.lib, self.root = lib, root
        self.skip = list(skip or ())                 # v0.14: the BT folders (Settings.bt_skip_dirs)
        self._cancel = False

    def cancel(self) -> None:
        self._cancel = True

    def run(self) -> None:
        try:
            more = {"skip": self.skip} if self.skip else {}         # (only when there is one: the old call)
            result = self.lib.scan(self.root, progress_cb=lambda n, p: self.progress.emit(n, p),
                                   stop=lambda: self._cancel, **more)
        except Exception as e:  # noqa: BLE001
            result = {"error": f"{type(e).__name__}: {e}"}
        self.done.emit(result)


# ====================================================================== grid view
class _GridModel(LibraryPreviewMixin, _Paged, QAbstractListModel):
    """The result rows as a flat list for the icon view.  ``DecorationRole`` returns the display-ready
    pixmap when it is in memory and otherwise *requests* it from the :class:`ThumbLoader` - the view
    only asks for the tiles it paints, so nothing is generated for rows that never scroll into view."""

    def __init__(self, loader: ThumbLoader, parent=None):
        super().__init__(parent)
        self.rows: list[dict] = []
        self._by_path: dict[str, list[int]] = {}
        self._preview_init(loader, tile=TILE, pixmap_limit=PIXMAP_CACHE, role_state=ROLE_STATE)

    # ---- rows
    def set_rows(self, rows: list[dict], preview_versions=None) -> None:
        self.beginResetModel()
        self.rows = list(rows)
        self._by_path = {}
        self._asked = set()
        self.requested = 0
        self._index_paths(0)
        self.endResetModel()
        self._preview_refresh(self.rows, preview_versions)

    def append_rows(self, rows: list[dict], preview_versions=None) -> None:
        if not rows:
            return
        n = len(self.rows)
        self.beginInsertRows(QModelIndex(), n, n + len(rows) - 1)
        self.rows.extend(rows)
        self._index_paths(n)
        self.endInsertRows()
        self._preview_append(rows, preview_versions)

    def update_rows(self, rows: list[dict], preview_versions=None) -> None:
        """v0.13: the same posts in the same order (a quiet refresh that changed nothing visible): take the new row
        dicts and repaint the tiles that differ - no reset, so no new layout and no jump."""
        old, self.rows = self.rows, list(rows)
        changed = [i for i, (a, b) in enumerate(zip(old, self.rows, strict=True)) if a != b]
        if any(thumb_source(old[i]) != thumb_source(self.rows[i]) for i in changed):
            self._by_path = {}
            self._index_paths(0)
        self._preview_refresh(self.rows, preview_versions)
        self.rows_changed(changed)

    def _index_paths(self, start: int) -> None:
        for i in range(start, len(self.rows)):
            p = thumb_source(self.rows[i])
            if p:
                self._by_path.setdefault(p, []).append(i)

    def rowCount(self, parent=QModelIndex()):  # noqa: B008, N802 - Qt's own signature
        return 0 if parent.isValid() else len(self.rows)

    def rows_changed(self, positions: list[int]) -> None:
        for a, b in _runs(positions):
            self.dataChanged.emit(self.index(a, 0), self.index(b, 0))

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid() or not (0 <= index.row() < len(self.rows)):
            return None
        row = self.rows[index.row()]
        if role == Qt.DisplayRole:
            return author_label(row) or row["work_id"]
        if role == Qt.DecorationRole:
            return self.pixmap_for(row)
        if role == Qt.ToolTipRole:
            return _tooltip(row)
        if role == ROLE_ROW:
            return row
        if role == ROLE_STATE:
            return self.state_of(row)
        return None


class _ThumbDelegate(QStyledItemDelegate):
    """Paints one grid tile: thumbnail (or placeholder), file-count badge, ▶ mark for posts with a video,
    author line, and the ★ of a favorite in the top-left corner (an outline ☆ on hover: a click on that
    corner toggles the star through ``on_star(row)``, see :meth:`editorEvent`).  All colours come from the
    palette / theme table (dark mode safe).  ``sizeHint`` is constant and never touches the model (so
    laying out 500 tiles requests no thumbnails).  v0.9: a new post gets the red 「新」 pill in the top-right
    corner (the 「N 张」 badge moves to its left)."""

    STAR = 22                                    # the clickable star plate (logical px)

    def __init__(self, parent=None, on_star: Callable[[int], None] | None = None):
        super().__init__(parent)
        self.on_star = on_star

    @classmethod
    def star_rect(cls, cell: QRect) -> QRect:
        """Where the star plate sits inside a grid cell (``option.rect`` / ``visualRect``)."""
        return QRect(cell.x() + TILE_PAD + 4, cell.y() + TILE_PAD + 4, cls.STAR, cls.STAR)

    def editorEvent(self, event, model, option, index) -> bool:  # noqa: N802 - Qt override
        """A left click (release) on the star corner toggles the favorite and is consumed (no selection
        change, no double-click open); every other event goes to the view as usual."""
        et = event.type()
        if self.on_star is not None and et in (QEvent.MouseButtonPress, QEvent.MouseButtonRelease,
                                                 QEvent.MouseButtonDblClick):
            if event.button() == Qt.LeftButton and self.star_rect(option.rect).contains(event.position().toPoint()):
                if et == QEvent.MouseButtonRelease:
                    self.on_star(index.row())
                return True
        return super().editorEvent(event, model, option, index)

    def sizeHint(self, option, index) -> QSize:  # noqa: N802
        fm = option.fontMetrics
        return QSize(TILE + 2 * TILE_PAD, TILE + 2 * TILE_PAD + fm.height() + 4)

    def paint(self, painter: QPainter, option, index) -> None:
        row = index.data(ROLE_ROW) or {}
        pix = index.data(Qt.DecorationRole)
        state = index.data(ROLE_STATE) or "none"
        pal: QPalette = option.palette
        r: QRect = option.rect
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
        selected = bool(option.state & QStyle.State_Selected)
        hover = bool(option.state & QStyle.State_MouseOver)
        if selected or hover:
            bg = QColor(pal.color(QPalette.Highlight))
            bg.setAlpha(70 if selected else 28)
            painter.setPen(QPen(pal.color(QPalette.Highlight), 1.5) if selected else Qt.NoPen)
            painter.setBrush(bg)
            painter.drawRoundedRect(r.adjusted(1, 1, -2, -2), 6, 6)
        tile = QRect(r.x() + TILE_PAD, r.y() + TILE_PAD, TILE, TILE)
        if isinstance(pix, QPixmap) and not pix.isNull():
            sz = pix.deviceIndependentSize().toSize()
            target = QRect(0, 0, sz.width(), sz.height())
            target.moveCenter(tile.center())
            painter.drawPixmap(target, pix)
            painter.setPen(QPen(pal.color(QPalette.Mid), 1))
            painter.setBrush(Qt.NoBrush)
            painter.drawRect(target.adjusted(0, 0, -1, -1))
        else:
            painter.setPen(Qt.NoPen)
            painter.setBrush(ui_color("thumb_bg"))
            painter.drawRoundedRect(tile, 8, 8)
            typed = placeholder_label(row) if state == "none" else ""
            glyph = typed or {"pending": "…", "failed": "✕", "none": "∅"}.get(state, "…")
            if state in ("pending", "failed"):
                glyph = "▶" if has_video(row) and not row.get("first_image") else glyph
                if state == "failed":
                    glyph = "✕"
            f = QFont(option.font)
            f.setPointSizeF(max(10.0, option.font.pointSizeF() * (1.4 if typed else 2.4)))
            painter.setFont(f)
            painter.setPen(ui_color("thumb_fg"))
            painter.drawText(tile, Qt.AlignCenter, glyph)
        right = tile.right() - 4                     # where the top-right badges end
        if row.get("is_new"):
            nb = QRect(QPoint(0, 0), badge_size(option.font))
            nb.moveTopRight(QPoint(right, tile.top() + 4))
            paint_badge(painter, nb, option.font)
            right = nb.left() - 4
        n = int(row.get("n_files") or 0)
        if n > 1:
            # file count: a small rounded *rectangle* reading "N 张" on a neutral translucent plate (not an
            # accent-coloured bubble that looks like an unread-notification badge)
            f = QFont(option.font)
            f.setPointSizeF(max(7.5, option.font.pointSizeF() * 0.85))
            painter.setFont(f)
            unit = "张" if row_kinds(row) == ("image",) else "个"
            text = f"{n} {unit}" if n < 100 else f"99+ {unit}"
            fm = painter.fontMetrics()
            w = fm.horizontalAdvance(text) + 10
            badge = QRect(right - w, tile.top() + 4, w, fm.height() + 2)
            plate = ui_color("badge_bg")
            plate.setAlpha(175)
            painter.setPen(Qt.NoPen)
            painter.setBrush(plate)
            painter.drawRoundedRect(badge, 3, 3)
            painter.setPen(ui_color("badge_fg"))
            painter.drawText(badge, Qt.AlignCenter, text)
        typed = type_badge(row)
        if typed:
            f = QFont(option.font)
            f.setPointSizeF(max(7.5, option.font.pointSizeF() * 0.85))
            painter.setFont(f)
            fm = painter.fontMetrics()
            text = fm.elidedText(typed, Qt.ElideRight, TILE - 16)
            badge = QRect(tile.right() - fm.horizontalAdvance(text) - 14,
                          tile.bottom() - fm.height() - 6, fm.horizontalAdvance(text) + 10, fm.height() + 2)
            plate = ui_color("badge_bg")
            plate.setAlpha(190)
            painter.setPen(Qt.NoPen)
            painter.setBrush(plate)
            painter.drawRoundedRect(badge, 3, 3)
            painter.setPen(ui_color("badge_fg"))
            painter.drawText(badge, Qt.AlignCenter, text)
        if has_video(row) and isinstance(pix, QPixmap) and not pix.isNull():
            # ▶ on a translucent dark disc with a thin light ring: the disc separates the glyph from bright
            # frames, the ring keeps the mark visible on dark ones
            d = 24
            disc = QRect(tile.left() + 6, tile.bottom() - d - 5, d, d)
            mark = ui_color("video_mark")
            mark.setAlpha(165)
            painter.setPen(QPen(QColor(255, 255, 255, 210), 1.2))
            painter.setBrush(mark)
            painter.drawEllipse(QRectF(disc).adjusted(0.6, 0.6, -0.6, -0.6))
            f = QFont(option.font)
            f.setPointSizeF(max(7.0, option.font.pointSizeF() * 0.95))
            painter.setFont(f)
            painter.setPen(QColor("white"))
            painter.drawText(disc.adjusted(2, 0, 0, 0), Qt.AlignCenter, "▶")
        fav = bool(row.get("favorite"))
        if fav or hover or selected:
            # ★ (favorite) / ☆ (hover: click to star) on the same neutral plate as the file-count badge;
            # the bright amber of the dark theme reads on that dark plate in both themes
            plate_r = self.star_rect(r)
            plate = ui_color("badge_bg")
            plate.setAlpha(175 if fav else 120)
            painter.setPen(Qt.NoPen)
            painter.setBrush(plate)
            painter.drawRoundedRect(plate_r, 4, 4)
            f = QFont(option.font)
            f.setPointSizeF(max(8.0, option.font.pointSizeF() * 1.05))
            painter.setFont(f)
            painter.setPen(ui_color("warn", dark=True) if fav else QColor(255, 255, 255, 220))
            painter.drawText(plate_r, Qt.AlignCenter, STAR_ON if fav else STAR_OFF)
        # caption line
        painter.setFont(option.font)
        fm = option.fontMetrics
        text_rect = QRect(r.x() + TILE_PAD, tile.bottom() + 3, TILE, fm.height() + 2)
        label = index.data(Qt.DisplayRole) or ""
        painter.setPen(pal.color(QPalette.Text if not selected else QPalette.WindowText))
        painter.drawText(text_rect, Qt.AlignHCenter | Qt.AlignVCenter, fm.elidedText(label, Qt.ElideRight, TILE))
        painter.restore()


# ====================================================================== small modal helpers
class _TagDialog(QDialog):
    """「编辑标签」: one line of comma-separated tags (prefilled with the tags all chosen posts share) and the
    most used tags as a hint."""

    def __init__(self, n_posts: int, common: list[str], popular: list[str], parent=None):
        super().__init__(parent)
        self.setWindowTitle("编辑标签")
        lay = QVBoxLayout(self)
        polish_studio_dialog(
            self,
            lay,
            "编辑标签",
            f"为所选 {n_posts} 条作品批量调整标签" if n_posts > 1 else "编辑当前作品标签（逗号分隔）",
            margins=(18, 16, 18, 16),
            spacing=10,
        )
        head = (f"{n_posts} 条作品共有的标签（改动会应用到每一条；只删掉这里列出的标签）："
                if n_posts > 1 else "这条作品的标签：")
        lab = QLabel(head)
        lab.setTextFormat(Qt.PlainText)
        lab.setWordWrap(True)
        lay.addWidget(lab)
        self.edit = QLineEdit(", ".join(common))
        self.edit.setPlaceholderText("多个标签用逗号分隔")
        self.edit.setAccessibleName("作品标签")
        self.edit.setMinimumWidth(380)
        lay.addWidget(self.edit)
        if popular:
            hint = QLabel("常用标签：" + "、".join(popular[:12]))
            hint.setTextFormat(Qt.PlainText)
            hint.setWordWrap(True)
            hint.setProperty("role", "muted")
            hint.setForegroundRole(QPalette.PlaceholderText)
            lay.addWidget(hint)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.button(QDialogButtonBox.Ok).setText("保存")
        bb.button(QDialogButtonBox.Cancel).setText("取消")
        style_dialog_buttons(
            primary=(bb.button(QDialogButtonBox.Ok),),
            pill=(bb.button(QDialogButtonBox.Cancel),),
        )
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)


class _ExportDialog(QDialog):
    """「导出到文件夹」: target folder + 「保留 平台 / 作者 子文件夹」."""

    def __init__(self, summary: str, folder: str, keep_tree: bool, parent=None):
        super().__init__(parent)
        self.setWindowTitle("导出到文件夹")
        lay = QVBoxLayout(self)
        polish_studio_dialog(
            self,
            lay,
            "导出到文件夹",
            "复制文件与文案 .txt 到指定文件夹，跳过同内容重复项，绝不覆盖源文件",
            margins=(18, 16, 18, 16),
            spacing=10,
        )
        summary_lbl = QLabel(summary)
        summary_lbl.setTextFormat(Qt.PlainText)
        summary_lbl.setWordWrap(True)
        lay.addWidget(summary_lbl)
        row = QHBoxLayout()
        self.folder = QLineEdit(folder)
        self.folder.setAccessibleName("导出文件夹")
        self.folder.setMinimumWidth(360)
        browse = QPushButton("浏览…")
        browse.clicked.connect(self._browse)
        row.addWidget(self.folder, 1)
        row.addWidget(browse)
        lay.addLayout(row)
        self.cb_tree = QCheckBox("保留「平台 / 作者」子文件夹（不勾选：所有文件放在同一个文件夹）")
        self.cb_tree.setChecked(keep_tree)
        lay.addWidget(self.cb_tree)
        note = QLabel("一并复制文案 .txt。跳过相同文件；同名异内容另存为「名称 (2)」，不覆盖。")
        note.setTextFormat(Qt.PlainText)
        note.setWordWrap(True)
        note.setProperty("role", "muted")
        note.setForegroundRole(QPalette.PlaceholderText)
        lay.addWidget(note)
        self.bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.bb.button(QDialogButtonBox.Ok).setText("导出")
        self.bb.button(QDialogButtonBox.Cancel).setText("取消")
        style_dialog_buttons(
            primary=(self.bb.button(QDialogButtonBox.Ok),),
            pill=(browse, self.bb.button(QDialogButtonBox.Cancel)),
        )
        self.bb.accepted.connect(self.accept)
        self.bb.rejected.connect(self.reject)
        lay.addWidget(self.bb)
        self.folder.textChanged.connect(self._sync)
        self._sync()

    def _sync(self, *_) -> None:
        self.bb.button(QDialogButtonBox.Ok).setEnabled(bool(self.folder.text().strip()))

    def _browse(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "导出到文件夹", self.folder.text().strip())
        if d:
            self.folder.setText(os.path.normpath(d))


LIST_FROM = 8      # 「重复作品」 lists a folder once it holds this many of the paths it checks (fewer: a stat each)


def _on_disk(groups: list[list[dict]]) -> None:
    """(v0.13 final review) 「重复作品」 judges the copies by their files on disk, not by the index: a copy whose files
    were deleted in Explorer (no 重建索引 since) counts only what is still there (``n_files``, ``names``; ``gone``: how
    many are not) - it is never kept by default over the copy that has them, and an in-use copy that lost files starts
    its group unchecked.  ``present``: the paths found (what the click checks again, ``_kept_on_disk``).  v0.13
    regression check: a folder is listed once (one ``os.scandir``) only when it holds ``LIST_FROM`` of the paths or
    more (a renamed author: all his works); a path of a folder holding fewer is looked at on its own - a listing reads
    every file of the author's folder (2000 copy folders: about 0.5 s on the GUI thread)."""
    want: dict[str, int] = {}
    for g in groups:
        for c in g:
            for p in c.get("paths") or ():
                d = os.path.dirname(p)
                want[d] = want.get(d, 0) + 1
    listing: dict[str, set[str]] = {}
    for d, n in want.items():
        if n >= LIST_FROM:
            try:
                with os.scandir(d) as it:
                    listing[d] = {e.name.casefold() for e in it}
            except OSError:
                listing[d] = set()
    for g in groups:
        for c in g:
            paths = c.pop("paths", None)
            if not paths:
                continue
            have, present = set(), []
            for p in paths:
                d, name = os.path.dirname(p), os.path.basename(p).casefold()
                if (name in listing[d]) if d in listing else os.path.isfile(p):
                    have.add(name)
                    present.append(p)
            c["present"] = present
            gone = len(paths) - len(have)
            if gone > 0:
                c["names"], c["n_files"], c["gone"] = have, len(have), gone


def _kept_on_disk(lib, ids: list[int], pairs: list[tuple[int, int]],
                  present: dict | None = None) -> tuple[list[int], int]:
    """(v0.13 final review) Right before 「重复作品」 moves the extra copies: a group whose kept copy lost a file on
    disk since the window was opened is left alone.  v0.13 regression check: ``present`` (kept copy id -> the paths the
    window found on disk, ``_on_disk``) is what is looked at again - a file deleted before the window opened was never
    counted for that copy; without it (``pairs`` given by the caller), every file of the kept copy in the index.
    Returns (the ids to move, how many groups were left)."""
    kept = sorted({k for _x, k in pairs})
    if not kept:
        return ids, 0
    present = present or {}
    rest = [k for k in kept if k not in present]
    files = lib.files_of_items(rest) if rest else {}
    paths = {k: (list(present[k]) if k in present else [f["path"] for f in files.get(k) or ()]) for k in kept}
    lost = {k for k in kept if not paths[k] or not all(os.path.isfile(p) for p in paths[k])}
    if not lost:
        return ids, 0
    skip = {x for x, k in pairs if k in lost}
    return [i for i in ids if i not in skip], len(lost)


class _DuplicatesDialog(QDialog):
    """「重复作品」 (v0.11): the same work (platform + work id) in more than one folder - an author renamed, another
    download folder, a manual copy.  Every group keeps one copy (default: the most files, then under the current
    download folder, then the newest download; 「保留选中的这一份」 picks another); 「把勾选组的多余副本移到
    回收站…」 hands the other copies of the checked groups to the library dialog (``trash_requested``: its
    confirmation and background recycle-bin operation).  Nothing is deleted here.
    v0.13 ``in_use`` (folder -> how sure it is the one in use, ``LibraryDialog._in_use_folders``): the copy in the
    folder the account or a subscription uses now is kept by default - only when it has every file name of the other
    copies; otherwise the group starts unchecked with 「在用的文件夹缺 N 个文件」 (updates do not fetch an old post's
    missing file again, so nothing is trashed for the user).  No copy known to be in use: the v0.11 rule."""

    COLUMNS = ["作品 / 所在文件夹", "文件数", "大小", "下载时间", "处理"]
    trash_requested = Signal(list)

    def __init__(self, groups: list[list[dict]], out_dir: str = "", parent=None, in_use: dict | None = None):
        super().__init__(parent)
        self.setWindowTitle("重复作品")
        self.setModal(False)
        self.resize(900, 540)
        self.groups = groups
        self.in_use = {os.path.normcase(os.path.normpath(str(k))): int(v) for k, v in (in_use or {}).items()}
        choices = [self.default_choice(g, out_dir, [self._tier(c) for c in g]) for g in groups]
        self.keep = [c[0] for c in choices]
        self.checked = [c[1] for c in choices]      # the group starts checked
        self.missing = [c[2] for c in choices]      # files of the other copies the kept (in-use) one lacks
        # (v0.13 final review) a group whose kept copy lacks files moves nothing until the user picked one to keep
        self.picked = [not m for m in self.missing]
        lay = QVBoxLayout(self)
        polish_studio_dialog(
            self,
            lay,
            "重复作品检测",
            "每组保留一份完整副本，多余副本移入回收站且更新时不再重复下载",
        )
        note = QLabel("每组保留一份作品，其余可移到回收站，订阅更新不会重下这些副本。"
                      "默认保留「在用」文件夹中的副本；如其缺文件，需手动选定保留项。")
        note.setTextFormat(Qt.PlainText)
        note.setProperty("role", "muted")
        note.setWordWrap(True)
        lay.addWidget(note)
        self.tree = QTreeWidget()
        self.tree.setColumnCount(len(self.COLUMNS))
        self.tree.setHeaderLabels(self.COLUMNS)
        self.tree.setAlternatingRowColors(True)
        self.tree.setUniformRowHeights(True)
        h = self.tree.header()
        h.setSectionResizeMode(0, QHeaderView.Stretch)
        h.setStretchLastSection(False)
        pick = self.fontMetrics().horizontalAdvance(PICK_FIRST) + 24     # (the widest text of 处理)
        for c, w in ((1, 60), (2, 80), (3, 120), (4, max(90, pick))):
            h.resizeSection(c, w)
        self.tree.currentItemChanged.connect(lambda *_: self._sync_buttons())
        self.tree.itemChanged.connect(lambda *_: self._update_summary())
        self.tree.itemDoubleClicked.connect(lambda *_: self.keep_selected())
        lay.addWidget(self.tree, 1)
        self.summary = QLabel("")
        self.summary.setForegroundRole(QPalette.PlaceholderText)
        lay.addWidget(self.summary)
        self.btn_keep = QPushButton("保留选中的这一份")
        self.btn_keep.setToolTip("保留所选副本（也可双击）")
        self.btn_keep.clicked.connect(self.keep_selected)
        self.btn_open = QPushButton("打开所在文件夹")
        self.btn_open.clicked.connect(self._open_selected)
        self.btn_trash = QPushButton("把勾选组的多余副本移到回收站…")
        self.btn_trash.clicked.connect(self._request_trash)
        close = QPushButton("关闭")
        close.clicked.connect(self.close)
        row = QHBoxLayout()
        row.addWidget(self.btn_keep)
        row.addWidget(self.btn_open)
        row.addStretch(1)
        row.addWidget(self.btn_trash)
        row.addWidget(close)
        lay.addLayout(row)
        style_dialog_buttons(
            primary=(self.btn_keep,),
            danger=(self.btn_trash,),
            pill=(self.btn_open, close),
        )
        self._fill()

    @staticmethod
    def default_keep(copies: list[dict], out_dir: str = "") -> int:
        """The copy kept by default: the one with the most files (a partial manual copy never wins over the
        original), then one under the current download folder, then the newest download."""
        def score(k: int):
            c = copies[k]
            return (int(c.get("n_files") or 0), bool(out_dir) and inside(c["folder"], out_dir),
                    float(c.get("added_at") or 0), -k)
        return max(range(len(copies)), key=score)

    @staticmethod
    def default_choice(copies: list[dict], out_dir: str = "", tiers: list[int] | None = None) -> tuple[int, bool, int]:
        """v0.13: ``(copy kept by default, group checked, files the kept copy lacks)``.  ``tiers``: per copy, how sure
        it is the folder in use (0 = not known).  The best copy among those in use (``default_keep``'s order) is kept
        when its file names cover every other copy's; else the group starts unchecked.  None in use: v0.11's rule."""
        tiers = list(tiers or [0] * len(copies))
        top = max(tiers, default=0)
        if top <= 0:
            return _DuplicatesDialog.default_keep(copies, out_dir), True, 0
        used = [k for k, t in enumerate(tiers) if t == top]
        keep = used[_DuplicatesDialog.default_keep([copies[k] for k in used], out_dir)]
        mine = set(copies[keep].get("names") or ())
        others = set().union(*(set(c.get("names") or ()) for k, c in enumerate(copies) if k != keep))
        missing = len(others - mine)
        return keep, missing == 0, missing

    def _tier(self, c: dict) -> int:
        return self.in_use.get(os.path.normcase(os.path.normpath(str(c.get("folder") or ""))), 0)

    def in_use_copies(self, gi: int) -> list[int]:
        """The copies of group ``gi`` taken as in use (the surest kind found in the group), [] when none is known."""
        tiers = [self._tier(c) for c in self.groups[gi]]
        top = max(tiers, default=0)
        return [k for k, t in enumerate(tiers) if top > 0 and t == top]

    def _fill(self) -> None:
        self.tree.blockSignals(True)
        self.tree.clear()
        for gi, g in enumerate(self.groups):
            head = f"{_label_platform(g[0]['platform'])} · 作品 {g[0]['work_id']} · {len(g)} 份"
            if self.missing[gi]:
                head += " · " + IN_USE_MISSING.format(n=self.missing[gi])
            top = QTreeWidgetItem([head, "", "", "", ""])
            top.setFlags(top.flags() | Qt.ItemIsUserCheckable)
            top.setCheckState(0, Qt.Checked if self.checked[gi] else Qt.Unchecked)
            if self.missing[gi]:
                top.setToolTip(0, IN_USE_MISSING_TIP)
            top.setData(0, Qt.UserRole, (gi, -1))
            used = set(self.in_use_copies(gi))
            for k, c in enumerate(g):
                # (the mark goes first: a long folder path is elided at its end)
                child = QTreeWidgetItem([(IN_USE_MARK if k in used else "") + c["folder"], str(c["n_files"]),
                                         fmt_bytes(c["size"]), _fmt_time(c.get("added_at")), ""])
                tip = c.get("first_file") or c["folder"]
                tip = f"{tip}\n{IN_USE_TIP}" if k in used else tip
                if c.get("gone"):
                    tip += "\n" + GONE_TIP.format(n=c["gone"])
                    child.setToolTip(1, GONE_TIP.format(n=c["gone"]))
                child.setToolTip(0, tip)
                child.setData(0, Qt.UserRole, (gi, k))
                child.setTextAlignment(1, Qt.AlignRight | Qt.AlignVCenter)
                child.setTextAlignment(2, Qt.AlignRight | Qt.AlignVCenter)
                top.addChild(child)
            self.tree.addTopLevelItem(top)
            self._mark_group(gi)
        self.tree.expandAll()
        self.tree.blockSignals(False)
        if not self.groups:
            self.summary.setText("没有发现重复作品：每个作品都只在一个文件夹里")
        self._update_summary()
        self._sync_buttons()

    def _mark_group(self, gi: int) -> None:
        top = self.tree.topLevelItem(gi)
        for k in range(top.childCount()):
            child = top.child(k)
            kept = k == self.keep[gi] and self.picked[gi]
            f = child.font(0)
            f.setBold(kept)
            for c in range(len(self.COLUMNS)):
                child.setFont(c, f)
            child.setText(4, PICK_FIRST if not self.picked[gi] else ("保留" if kept else "移到回收站"))

    def _selected(self) -> tuple[int, int] | None:
        it = self.tree.currentItem()
        d = it.data(0, Qt.UserRole) if it is not None else None
        return tuple(d) if d else None

    def _sync_buttons(self) -> None:
        sel = self._selected()
        is_copy = bool(sel) and sel[1] >= 0
        self.btn_keep.setEnabled(is_copy and (self.keep[sel[0]] != sel[1] or not self.picked[sel[0]]))
        self.btn_open.setEnabled(is_copy)
        self.btn_trash.setEnabled(bool(self.extra_ids()))

    def keep_selected(self) -> bool:
        sel = self._selected()
        if not sel or sel[1] < 0:
            return False
        return self.set_keep(*sel)

    def set_keep(self, gi: int, k: int) -> bool:
        """Keep copy ``k`` of group ``gi`` (the user's pick: also the copy kept by default of a group that waits for
        one, ``picked``)."""
        if not (0 <= gi < len(self.groups) and 0 <= k < len(self.groups[gi])) or (
                self.keep[gi] == k and self.picked[gi]):
            return False
        self.keep[gi], self.picked[gi] = k, True
        self.tree.blockSignals(True)
        self._mark_group(gi)
        self.tree.blockSignals(False)
        self._update_summary()
        self._sync_buttons()
        return True

    def set_checked(self, gi: int, on: bool) -> None:
        self.tree.topLevelItem(gi).setCheckState(0, Qt.Checked if on else Qt.Unchecked)

    def _ticked(self, gi: int) -> bool:
        top = self.tree.topLevelItem(gi)
        return top is not None and top.checkState(0) == Qt.Checked

    def extra_copies(self) -> list[dict]:
        """The copies that would go: every copy but the kept one, of every checked group (one whose kept copy lacks
        files only once the user picked the copy to keep)."""
        out = []
        for gi, g in enumerate(self.groups):
            if self._ticked(gi) and self.picked[gi]:
                out += [c for k, c in enumerate(g) if k != self.keep[gi]]
        return out

    def extra_ids(self) -> list[int]:
        return [int(c["id"]) for c in self.extra_copies()]

    def extra_pairs(self) -> list[tuple[int, int]]:
        """(v0.13 final review) ``(extra copy, kept copy)`` of every copy that would go: the kept copy takes over its
        ★ / 标签 / 「新」 (``Library.hand_over``)."""
        out = []
        for gi, g in enumerate(self.groups):
            if self._ticked(gi) and self.picked[gi]:
                kid = int(g[self.keep[gi]]["id"])
                out += [(int(c["id"]), kid) for k, c in enumerate(g) if k != self.keep[gi]]
        return out

    def _update_summary(self) -> None:
        if not self.groups:
            return
        extra = self.extra_copies()
        waiting = sum(1 for gi in range(len(self.groups)) if self._ticked(gi) and not self.picked[gi])
        self.summary.setText(f"{len(self.groups)} 组重复作品；勾选的组共有 {len(extra)} 份多余副本"
                             f"（{fmt_bytes(sum(int(c['size'] or 0) for c in extra))}）"
                             + (PICK_FIRST_SUMMARY.format(n=waiting) if waiting else ""))
        self.btn_trash.setEnabled(bool(extra))

    def _open_selected(self) -> None:
        sel = self._selected()
        if sel and sel[1] >= 0:
            c = self.groups[sel[0]][sel[1]]
            reveal_in_explorer(c.get("first_file") or c["folder"])

    def _request_trash(self) -> None:
        ids = self.extra_ids()
        if ids:
            self.trash_requested.emit(ids)


class _DeletedModel(QAbstractTableModel):
    """v0.13: the rows of 「已删除的作品」 - the records that match the search box (``shown``: record positions).  The
    texts and the lower-case search text of every record are made once per refresh, so a keystroke at 30 000 works
    is a substring test per record and one reset (the QTableWidget built 150 000 items and hid rows one by one)."""

    def __init__(self, columns: list[str], parent=None):
        super().__init__(parent)
        self.columns = list(columns)
        self.records: list[dict] = []
        self.texts: list[list[str]] = []
        self._hay: list[str] = []
        self.shown: list[int] = []

    def set_records(self, records: list[dict], root: str = "") -> None:
        """``root``: the download dir (v0.17: it tells a folder inside 其他网站 / Bluesky from an author's)."""
        self.beginResetModel()
        self.records = list(records)
        self.texts = [_DeletedDialog._row_text(r, root) for r in self.records]
        self._hay = [" ".join(t + r["names"] + [r["folder"]]).lower()
                     for t, r in zip(self.texts, self.records, strict=True)]
        self.shown = list(range(len(self.records)))
        self.endResetModel()

    def set_filter(self, needle: str) -> None:
        self.beginResetModel()
        self.shown = [i for i, h in enumerate(self._hay) if needle in h] if needle else list(range(len(self.records)))
        self.endResetModel()

    def record(self, row: int) -> dict | None:
        return self.records[self.shown[row]] if 0 <= row < len(self.shown) else None

    def rowCount(self, parent=QModelIndex()):  # noqa: B008, N802 - Qt's own signature
        return 0 if parent.isValid() else len(self.shown)

    def columnCount(self, parent=QModelIndex()):  # noqa: B008, N802
        return 0 if parent.isValid() else len(self.columns)

    def headerData(self, section, orientation, role=Qt.DisplayRole):  # noqa: N802
        if orientation == Qt.Horizontal and role == Qt.DisplayRole and 0 <= section < len(self.columns):
            return self.columns[section]
        return None

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid() or not (0 <= index.row() < len(self.shown)):
            return None
        i, c = self.shown[index.row()], index.column()
        if role == Qt.DisplayRole:
            return self.texts[i][c]
        if role == Qt.ToolTipRole:
            if c == 3:
                return "\n".join(self.records[i]["names"][:40])
            if c == 1:
                return self.records[i]["folder"]
        return None


class _DeletedTable(QTableView):
    """The table of 「已删除的作品」; ``rowCount()`` = the rows shown (the records matching the search box)."""

    def rowCount(self) -> int:  # noqa: N802
        return self.model().rowCount() if self.model() is not None else 0


class _DeletedDialog(QDialog):
    """「已删除的作品」 (v0.11): what went to the recycle bin from 已下载内容 and is therefore skipped by updates
    (the ``.og_deleted.txt`` of each author folder).  「允许重新下载」 takes the selected works off the list: the next
    update (or a download of that profile) fetches them again if the platform still has them.
    v0.13: a table over :class:`_DeletedModel`; the search box filters once typing pauses (``SEARCH_DELAY_MS``).
    Table rows are the records shown (``model.shown``)."""

    COLUMNS = ["平台", "作者文件夹", "作品", "文件", "删除时间"]

    def __init__(self, load: Callable[[], list[dict]], parent=None):
        super().__init__(parent)
        self.setWindowTitle("已删除的作品（不再下载）")
        self.setModal(False)
        self.resize(880, 520)
        self._load = load
        self.records: list[dict] = []
        lay = QVBoxLayout(self)
        polish_studio_dialog(
            self,
            lay,
            "已删除的作品（不再下载）",
            "移入回收站的作品会在增量更新时跳过，选中后可恢复重新下载",
        )
        note = QLabel("这些作品已移到回收站，订阅更新不会重下。"
                      "点「允许重新下载」后，下次更新会重下平台仍有的作品。")
        note.setTextFormat(Qt.PlainText)
        note.setProperty("role", "muted")
        note.setWordWrap(True)
        lay.addWidget(note)
        top = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setAccessibleName("按平台、作者或作品 ID 搜索已删除作品")
        self.search.addAction(icons.icon("search", role="muted"), QLineEdit.LeadingPosition)
        self.search.setClearButtonEnabled(True)
        self._filter_timer = QTimer(self, interval=SEARCH_DELAY_MS, singleShot=True, timeout=self._apply_filter)
        self.search.textChanged.connect(lambda *_: self._filter_timer.start())
        top.addWidget(self.search, 1)
        self.btn_refresh = QPushButton("刷新")
        self.btn_refresh.clicked.connect(self.refresh)
        top.addWidget(self.btn_refresh)
        lay.addLayout(top)
        self.model = _DeletedModel(self.COLUMNS, self)
        self.table = _DeletedTable()
        self.table.setModel(self.model)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setAlternatingRowColors(True)
        self.table.setWordWrap(False)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(max(22, self.fontMetrics().height() + 8))
        h = self.table.horizontalHeader()
        for c, w in enumerate((80, 160, 220, 50)):
            h.resizeSection(c, w)
        h.setSectionResizeMode(len(self.COLUMNS) - 1, QHeaderView.Stretch)
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._context_menu)
        self.table.selectionModel().selectionChanged.connect(lambda *_: self._sync_buttons())
        lay.addWidget(self.table, 1)
        self.status = QLabel("")
        self.status.setForegroundRole(QPalette.PlaceholderText)
        self.status.setWordWrap(True)
        lay.addWidget(self.status)
        self.btn_allow = QPushButton("允许重新下载")
        self.btn_allow.setToolTip("选中作品可在下次更新时重下")
        self.btn_allow.clicked.connect(lambda: self.allow())
        self.btn_open = QPushButton("打开所在文件夹")
        self.btn_open.clicked.connect(self._open_selected)
        close = QPushButton("关闭")
        close.clicked.connect(self.close)
        row = QHBoxLayout()
        row.addWidget(self.btn_allow)
        row.addWidget(self.btn_open)
        row.addStretch(1)
        row.addWidget(close)
        lay.addLayout(row)
        style_dialog_buttons(
            primary=(self.btn_allow,),
            pill=(self.btn_refresh, self.btn_open, close),
        )
        self.refresh()

    @staticmethod
    def _row_text(r: dict, root: str = "") -> list[str]:
        folder = r["folder"]
        ups = os.path.normpath(folder).split(os.sep)[:-1]        # (a deeper layout: bilibili\up主\合集)
        # (v0.17: with the download dir, <root>\sites\<site>\<author> is 其他网站's, whatever the author is called)
        plat = platform_folder_of(ups, root or None) or (ups[-1] if ups else "")
        names = r["names"]
        work = names[0]
        if trash_key_is_work(r):                       # the work id as the files spell it (<date>_<id>_...)
            parts = os.path.splitext(names[0])[0].split("_")
            work = parts[1] if len(parts) > 1 else names[0]
        return [_label_platform(plat.lower()), os.path.basename(folder), work, str(len(names)), r.get("time") or ""]

    def refresh(self) -> None:
        try:
            self.records = list(self._load())
        except Exception as e:  # noqa: BLE001 - a broken disk must not break the window
            self.records = []
            self.status.setText(f"读取失败：{e}")
        self.model.set_records(self.records, self._root())
        self._apply_filter()

    def _root(self) -> str:
        """v0.17: the download dir as the 已下载内容 window that opened this one knows it ('' when there is none)."""
        out = getattr(self.parent(), "_out_dir", None)
        try:
            return str(out() or "") if callable(out) else ""
        except Exception:  # noqa: BLE001 - without it the rows read as in v0.16
            return ""

    def _apply_filter(self, *_) -> None:
        self._filter_timer.stop()
        needle = self.search.text().strip().lower()
        keep = {self.model.shown[r] for r in self._selected_rows()}
        self.model.set_filter(needle)
        if keep:                                       # the works still shown stay selected
            sm = self.table.selectionModel()
            for r, i in enumerate(self.model.shown):
                if i in keep:
                    sm.select(self.model.index(r, 0), QItemSelectionModel.Select | QItemSelectionModel.Rows)
        shown, total = len(self.model.shown), len(self.records)
        if not total:
            self.status.setText("没有已删除的作品")
        else:
            self.status.setText(f"显示 {shown} / {total} 个作品" if needle else f"共 {total} 个作品不再下载")
        self._sync_buttons()

    def visible_rows(self) -> list[int]:
        return list(range(self.model.rowCount()))

    def _selected_rows(self) -> list[int]:
        return sorted({i.row() for i in self.table.selectionModel().selectedRows()})

    def _sync_buttons(self) -> None:
        sel = self._selected_rows()
        self.btn_allow.setEnabled(bool(sel))
        self.btn_open.setEnabled(len(sel) == 1)

    def allow(self, rows: list[int] | None = None) -> int:
        """「允许重新下载」 for the given table rows (default: the selection).  Returns works taken off the list."""
        rows = self._selected_rows() if rows is None else rows
        by_folder: dict[str, list[dict]] = {}          # one rewrite per folder (not per work: 按作者删除 undone)
        for r in dict.fromkeys(rows):
            rec = self.model.record(r)
            if rec is not None:
                by_folder.setdefault(rec["folder"], []).append(rec)
        n = 0
        for folder, recs in by_folder.items():
            if trash.forget_deleted(folder, names=[x for rec in recs for x in rec["names"]],
                                    keys=[rec["key"] for rec in recs]):
                n += len(recs)
                # an allowed work may lie far below where 「只补新内容」 stops: the next run of this author scans
                # everything once (not in forget_deleted: a re-downloaded work leaves the record that way too)
                try:
                    from ..engines.common import mark_allowed

                    mark_allowed(folder)
                except Exception:  # noqa: BLE001 - the record is gone either way; a full scan by hand still works
                    pass
        self.refresh()
        if n:
            self.status.setText(f"已允许重新下载 {n} 个作品：下次更新订阅（或重新下载这个主页）时会重新下载")
        return n

    def _open_selected(self) -> None:
        rows = self._selected_rows()
        rec = self.model.record(rows[0]) if len(rows) == 1 else None
        if rec is not None:
            reveal_in_explorer(rec["folder"])

    def _context_menu(self, pos) -> None:
        r = self.table.rowAt(pos.y())
        if r < 0:
            return
        if r not in self._selected_rows():
            self.table.selectRow(r)
        m = QMenu(self)
        m.addAction("允许重新下载", lambda: self.allow())
        a = m.addAction("打开所在文件夹", self._open_selected)
        a.setEnabled(len(self._selected_rows()) == 1)
        m.exec(self.table.viewport().mapToGlobal(pos))
        m.deleteLater()


# (v0.14: models.LIBRARY_PLATFORMS - youtube too, never bt - not the enum; _row_text uses platform_folder_of)
_PLATFORM_NAMES = frozenset(LIBRARY_PLATFORMS)


def trash_key_is_work(rec: dict) -> bool:
    """Whether a ``trash.deleted_records`` row is a whole work (an engine-named file) rather than one odd name."""
    return any(rec["key"] != n.casefold() for n in rec["names"])


def _takes_memo(fn) -> bool:
    """Whether the ``owners`` callback accepts ``memo`` (the main window's ``_folder_owners`` does, v0.13)."""
    if fn is None:
        return False
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return "memo" in params or any(p.kind == p.VAR_KEYWORD for p in params.values())


# ====================================================================== dialog
class LibraryDialog(QDialog):
    new_changed = Signal()                         # posts were marked seen here (the 订阅 window's counts follow)

    def __init__(self, lib: Library, out_dir: Callable[[], str] | str, parent=None,
                 running: Callable[[], list] | None = None,
                 owners: Callable[[str, str], tuple] | None = None,
                 indexer: Callable[[], object] | None = None,
                 bt_dirs: Callable[[], list] | None = None,
                 prepare_result_move: Callable[[str, str], Callable] | None = None):
        super().__init__(parent)
        self.setObjectName("v3Library")   # v0.54: lets the V01+ gray QSS scope to this dialog (classic unaffected)
        self.lib = lib
        self._out_dir = out_dir if callable(out_dir) else (lambda: out_dir)
        # v0.14: the folders holding BT downloads besides <下载目录>t (Settings.bt_skip_dirs): 重建索引 skips them
        self._bt_dirs = bt_dirs
        # v0.12 「文件夹改名…」: (platform, folder) of the running tasks (core.relocate.running_tasks); for a folder
        # without an account record, ``owners(platform, folder) -> (keys, follow)`` of the subscriptions that live in it
        # (``SubscriptionsMixin._folder_owners``)
        self._running = running
        self._owners = owners
        self._prepare_result_move = prepare_result_move
        # v0.13 「导入…」: the main window's background indexer (``AsyncIndexer``; paused while an import writes)
        self._indexer = indexer
        self._paused_indexer = None
        self.rows: list[dict] = []                 # loaded rows (page 1 .. n), newest first
        self.total = 0                             # rows matching the current query (count(); = len(rows) when all loaded)
        self.n_new = 0                             # 「新」 posts in the whole library (the 新内容 filter's label)
        self._extra_authors: set[str] = set()      # chosen via set_filter but beyond the combo's top N
        self._scan: _ScanThread | None = None
        self._seen_rev = -1
        self._seq = 0                              # id of the latest query; older results are dropped
        self._queries: list[_QueryThread] = []     # running query threads (kept alive until finished)
        self._op: OpWorker | None = None           # running export / delete (one at a time)
        self._op_kind = ""                         # "export" | "delete"
        self.last_op: tuple[str, dict | None, str | None] | None = None   # (kind, result, error) of the last one
        self._viewer: ViewerDialog | None = None   # 大图浏览 (one at a time)
        self._dups: _DuplicatesDialog | None = None    # 整理 → 重复作品 (one at a time)
        self._deleted_dlg: _DeletedDialog | None = None  # 整理 → 已删除的作品
        self._organize_dlg: LibraryOrganizeDialog | None = None
        self._extra_srcs: set[str] = set()         # 来自订阅 entries chosen via show_new(src) but not in the list
        # v0.13: the grid's place while it is laid out again (see _hold_grid)
        self._anchor: dict | None = None
        self._anchor_timer = QTimer(self, interval=ANCHOR_POLL_MS, timeout=self._restore_grid)
        self.setWindowTitle("作品库")
        self.resize(1020, 620)
        self.setModal(False)

        # ---- filter row 1: text + platform + author + kind + view toggle
        self.search = QLineEdit()
        self.search.setAccessibleName("搜索作品，多个关键词用空格分隔")
        self.search.addAction(icons.icon("search", role="muted"), QLineEdit.LeadingPosition)
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._schedule_search)
        self.platform = QComboBox()
        self.platform.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.platform.setMinimumContentsLength(12)
        self.platform.addItem("全部平台", None)
        self.platform.currentIndexChanged.connect(self._platform_changed)
        self.author = QComboBox()
        self.author.setEditable(True)
        self.author.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.author.setMinimumContentsLength(14)
        self.author.setInsertPolicy(QComboBox.NoInsert)
        self.author.completer().setCompletionMode(QCompleter.PopupCompletion)
        self.author.completer().setFilterMode(Qt.MatchContains)
        self.author.completer().setCaseSensitivity(Qt.CaseInsensitive)
        self.author.setMinimumWidth(160)
        self.author.setMaxVisibleItems(25)
        self.author.addItem("全部作者", None)
        self.author.currentIndexChanged.connect(self._schedule_search)
        self.author.editTextChanged.connect(self._schedule_search)
        self.kind = QComboBox()
        self.kind.setAccessibleName("内容类型")
        self.kind.setToolTip("按文件类型筛选")
        for label, k in KINDS:
            self.kind.addItem(label, k)
        self.kind.currentIndexChanged.connect(self._schedule_search)
        self.tag = QComboBox()
        self.tag.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.tag.setMinimumContentsLength(9)
        self.tag.setMaxVisibleItems(25)
        self.tag.addItem("全部标签", None)
        self.tag.setToolTip("按标签筛选，也可搜索 #标签")
        self.tag.currentIndexChanged.connect(self._schedule_search)
        self.cb_fav = QCheckBox("只看收藏")
        self.cb_fav.setToolTip("仅显示收藏，按 F 切换收藏")
        self.cb_fav.toggled.connect(self._schedule_search)
        self.cb_new = QCheckBox(NEW_FILTER.format(n=0))
        self.cb_new.setToolTip(NEW_FILTER_TIP)
        self.cb_new.toggled.connect(self._schedule_search)
        self.btn_seen_all = QPushButton(SEEN_ALL)
        self.btn_seen_all.setToolTip(SEEN_ALL_TIP)
        self.btn_seen_all.setEnabled(False)
        self.btn_seen_all.clicked.connect(lambda: self.mark_all_seen())
        self.btn_list = QToolButton()
        self.btn_list.setText("☰ 列表")
        self.btn_list.setToolTip("按列表显示作品")
        self.btn_grid = QToolButton()
        self.btn_grid.setText("▦ 网格")
        self.btn_grid.setToolTip("按缩略图显示作品")
        for b in (self.btn_list, self.btn_grid):
            b.setCheckable(True)
            b.setAutoRaise(True)
        self._view_group = QButtonGroup(self)
        self._view_group.setExclusive(True)
        self._view_group.addButton(self.btn_list)
        self._view_group.addButton(self.btn_grid)
        self.btn_list.clicked.connect(lambda: self.set_view(VIEW_LIST))
        self.btn_grid.clicked.connect(lambda: self.set_view(VIEW_GRID))
        f1 = QHBoxLayout()
        f1.addWidget(self.search, 1)
        f1.addWidget(self.platform)
        f1.addWidget(self.author)
        f1.addWidget(self.kind)
        f1.addWidget(self.tag)
        f1.addWidget(self.cb_fav)
        f1.addWidget(self.cb_new)
        f1.addSpacing(8)
        f1.addWidget(self.btn_list)
        f1.addWidget(self.btn_grid)

        # ---- filter row 2: date range
        self.cb_date = QCheckBox("按日期筛选")
        today = QDate.currentDate()
        self.date_from = QDateEdit(today.addMonths(-1))
        self.date_to = QDateEdit(today)
        for de in (self.date_from, self.date_to):
            de.setCalendarPopup(True)
            de.setDisplayFormat("yyyy-MM-dd")
            de.setEnabled(False)
            de.dateChanged.connect(self._schedule_search)
        self.cb_date.toggled.connect(self._date_toggled)
        # v0.11: 最近下载 (by the time a post was indexed) and 来自订阅 (new_src)
        self.recent = QComboBox()
        for label, k in RECENT_CHOICES:
            self.recent.addItem(label, k)
        self.recent.setToolTip(RECENT_TIP)
        self.recent.currentIndexChanged.connect(self._schedule_search)
        self.source = QComboBox()
        self.source.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.source.setMinimumContentsLength(10)
        self.source.setMaxVisibleItems(25)
        self.source.addItem(SRC_ALL, None)
        self.source.setToolTip(SRC_TIP)
        self.source.currentIndexChanged.connect(self._schedule_search)
        self.btn_clear = QPushButton("清除筛选")
        self.btn_clear.clicked.connect(self.clear_filters)
        self.count_label = QLabel("")
        self.count_label.setForegroundRole(QPalette.PlaceholderText)
        self.btn_more = QPushButton("加载更多")
        self.btn_more.setToolTip(f"每次加载 {PAGE} 条")
        self.btn_more.clicked.connect(self.load_more)
        self.btn_more.setVisible(False)
        f2 = QHBoxLayout()
        f2.addWidget(self.cb_date)
        f2.addWidget(QLabel("起"))
        f2.addWidget(self.date_from)
        f2.addWidget(QLabel("止"))
        f2.addWidget(self.date_to)
        f2.addSpacing(12)
        f2.addWidget(self.recent)
        f2.addWidget(self.source)
        f2.addSpacing(12)
        f2.addWidget(self.btn_clear)
        f2.addWidget(self.btn_seen_all)
        f2.addStretch(1)

        # ---- results header (v0.11): sort order, match count, 加载更多, 整理
        self.sort = QComboBox()
        for label, k in SORT_CHOICES:
            self.sort.addItem(label, k)
        self.sort.setToolTip(SORT_TIP)
        self.sort.currentIndexChanged.connect(self._sort_changed)
        self.btn_tools = QPushButton("整理")
        self.btn_tools.setToolTip(TOOLS_TIP)
        self.tools_menu = QMenu(self)
        self.tools_menu.setToolTipsVisible(True)
        scope_menu = self.tools_menu.addMenu("整理范围与核对文件…")
        scope_menu.addAction("选中的作品…", lambda: self.open_organize("selected"))
        scope_menu.addAction("当前已加载的作品…", lambda: self.open_organize("loaded"))
        scope_menu.addAction("当前筛选的全部匹配作品…", lambda: self.open_organize("matches"))
        self.tools_menu.addSeparator()
        self.tools_menu.addAction("重复作品…", self.open_duplicates).setToolTip(
            "查看重复作品并回收多余副本")
        self.tools_menu.addAction("已删除的作品…", self.open_deleted).setToolTip(
            "查看已删除作品或允许重下")
        self.tools_menu.addSeparator()                 # v0.13 收藏不怕丢
        self.tools_menu.addAction(UD_EXPORT, lambda: self.export_userdata()).setToolTip(UD_EXPORT_TIP)
        self.tools_menu.addAction(UD_IMPORT, lambda: self.import_userdata()).setToolTip(UD_IMPORT_TIP)
        self.btn_tools.setMenu(self.tools_menu)
        f3 = QHBoxLayout()
        f3.addWidget(self.sort)
        f3.addWidget(self.count_label, 1)
        f3.addWidget(self.btn_more)
        f3.addWidget(self.btn_tools)

        # ---- results: table (a view over the row dicts; rows are appended page by page)
        self.table_model = _TableModel(self)
        self.table_model.set_pager(lambda: self._view_can_fetch(VIEW_LIST), self.load_more)
        self.table = QTableView()
        self.table.setModel(self.table_model)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(max(22, self.fontMetrics().height() + 8))
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.setWordWrap(False)
        self.table.setSortingEnabled(False)
        h = self.table.horizontalHeader()
        for c, w in enumerate(COLUMN_WIDTHS):
            h.resizeSection(c, w)
        h.resizeSection(COL_ADDED, ADDED_WIDTH)
        h.setSectionResizeMode(COL_CAPTION, QHeaderView.Stretch)
        self.table.setColumnHidden(COL_ADDED, True)       # shown instead of 首个文件 while sorting by 下载时间
        self.table.setItemDelegateForColumn(COL_NEW, _NewBadgeDelegate(self.table))
        self.table.selectionModel().selectionChanged.connect(self._update_buttons)
        self.table.clicked.connect(self._table_clicked)
        # v0.9: double-click = 大图浏览 (the ★ column keeps toggling the star; 用系统程序打开 is in the menu)
        self.table.doubleClicked.connect(lambda idx: idx.column() != COL_FAV and self.open_viewer(idx.row()))
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(lambda pos: self._context_menu(self.table, pos))

        # ---- results: thumbnail grid
        screen = QGuiApplication.primaryScreen()
        dpr = max(1.0, float(screen.devicePixelRatio())) if screen is not None else 1.0
        self.loader = ThumbLoader(self, long_side=int(TILE * dpr))
        self.grid_model = _GridModel(self.loader, self)
        self.grid_model.set_pager(lambda: self._view_can_fetch(VIEW_GRID), self.load_more)
        self.grid = QListView()
        self.grid.setViewMode(QListView.IconMode)
        self.grid.setResizeMode(QListView.Adjust)
        self.grid.setMovement(QListView.Static)
        self.grid.setUniformItemSizes(True)
        self.grid.setLayoutMode(QListView.Batched)
        self.grid.setBatchSize(60)
        self.grid.setSpacing(4)
        self.grid.setWordWrap(False)
        self.grid.setMouseTracking(True)
        self.grid.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.grid.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.grid.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.grid.setItemDelegate(_ThumbDelegate(self.grid, on_star=self._star_clicked))
        self.grid.setModel(self.grid_model)
        self.grid.selectionModel().selectionChanged.connect(self._update_buttons)
        self.grid.doubleClicked.connect(lambda idx: self.open_viewer(idx.row()))
        self.grid.setContextMenuPolicy(Qt.CustomContextMenu)
        self.grid.customContextMenuRequested.connect(lambda pos: self._context_menu(self.grid, pos))
        self.grid.installEventFilter(self)            # v0.13: a new width keeps the grid's place (eventFilter)

        self.stack = QStackedWidget()
        self.stack.addWidget(self.table)
        self.stack.addWidget(self.grid)

        # ---- buttons / status
        self.btn_view = QPushButton("大图浏览")
        self.btn_view.setToolTip("双击或按 Enter 查看作品")
        self.btn_view.clicked.connect(lambda: self.open_viewer())
        self.btn_folder = QPushButton("打开文件夹")
        self.btn_folder.setToolTip("在资源管理器中选中作品文件")
        self.btn_folder.clicked.connect(lambda: self._open_folders(self.selected()))
        self.btn_file = QPushButton("用系统程序打开")
        self.btn_file.setToolTip("用系统程序打开首个文件")
        self.btn_file.clicked.connect(lambda: self._open_files(self.selected()))
        self.btn_copy = QPushButton("复制原链接")
        self.btn_copy.clicked.connect(self._copy_urls)
        self.btn_export = QPushButton("导出…")
        self.btn_export.setToolTip("复制作品文件和文案 .txt")
        self.btn_export.clicked.connect(lambda: self.export_selected())
        self.btn_delete = QPushButton("删除到回收站…")
        self.btn_delete.setToolTip("移到回收站，含文案（Del）")
        self.btn_delete.clicked.connect(lambda: self.delete_selected())
        self.btn_rebuild = QPushButton("重建索引（扫描下载目录）")
        self.btn_rebuild.setToolTip(REBUILD_TIP)
        self.btn_rebuild.clicked.connect(self.rebuild)
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.setTextVisible(False)
        self.progress.setFixedWidth(140)
        self.progress.setVisible(False)
        self.op_progress = QProgressBar()             # export / delete: determinate, with 「取消」
        self.op_progress.setRange(0, OP_STEPS)
        self.op_progress.setTextVisible(False)
        self.op_progress.setFixedWidth(140)
        self.op_progress.setVisible(False)
        self.btn_cancel_op = QPushButton("取消")
        self.btn_cancel_op.clicked.connect(self.cancel_op)
        self.btn_cancel_op.setVisible(False)
        close = QPushButton("关闭")
        close.clicked.connect(self.close)
        btns = QHBoxLayout()
        btns.addWidget(self.btn_view)
        btns.addWidget(self.btn_folder)
        btns.addWidget(self.btn_file)
        btns.addWidget(self.btn_copy)
        btns.addWidget(self.btn_export)
        btns.addWidget(self.btn_delete)
        btns.addSpacing(12)
        btns.addWidget(self.btn_rebuild)
        btns.addStretch(1)
        btns.addWidget(close)
        self.status = QLabel("")
        self.status.setForegroundRole(QPalette.PlaceholderText)
        self.hint = ElidedLabel("")           # (v0.12: a long rename result never widens the window)
        self.hint.setVisible(False)
        self._apply_colors()
        srow = QHBoxLayout()
        # (the count keeps its own width, the hint takes the rest: capped at 2/3 of the row it cut texts the window
        # showed in full before, final review regr2 ui-1)
        srow.addWidget(self.status, 0)
        srow.addWidget(self.hint, 1)
        # v0.13: the progress bars and 「取消」 share the hint's row (in the button row they widened a 1020 px window
        # by 42 px whenever a delete / export started, and the grid jumped with the new width)
        srow.addWidget(self.progress)
        srow.addWidget(self.op_progress)
        srow.addWidget(self.btn_cancel_op)

        lay = QVBoxLayout(self)
        import os
        if os.environ.get("OG_UI_V3", "") == "1":
            lay.setContentsMargins(16, 14, 16, 12)
            lay.setSpacing(12)
        lay.addLayout(f1)
        lay.addLayout(f2)
        lay.addLayout(f3)
        lay.addWidget(self.stack, 1)
        lay.addLayout(srow)
        lay.addLayout(btns)

        # keyboard: F = 收藏 / 取消收藏, Del = 删除到回收站, Enter = 大图浏览 (only while one of the two views has
        # the focus, so typing an "f" in the search box stays an "f"; Enter must not reach the dialog's default
        # button either)
        self._shortcuts = []
        for v in (self.table, self.grid):
            for key, slot in ((QKeySequence(Qt.Key_F), lambda: self.toggle_favorite()),
                              (QKeySequence(QKeySequence.Delete), lambda: self.delete_selected()),
                              (QKeySequence(Qt.Key_Return), lambda: self.open_viewer()),
                              (QKeySequence(Qt.Key_Enter), lambda: self.open_viewer())):
                sc = QShortcut(key, v)
                sc.setContext(Qt.WidgetShortcut)
                sc.activated.connect(slot)
                self._shortcuts.append(sc)

        self._search_timer = QTimer(self, interval=SEARCH_DELAY_MS, singleShot=True, timeout=self.refresh)
        self._keep_at = 0.0                 # (the poll's last quiet refresh of a list longer than KEEP_MAX)
        self._poll = QTimer(self, interval=POLL_MS, timeout=self._poll_changes)
        self._poll.start()
        self._shut = False                        # shutdown() ran (reset when the window is shown again)
        self._query_queue = QueryCoordinator(self, thread_factory=self._make_query,
                                              on_result=self._apply_results, on_change=self._sync_queries)
        self._restore_ui_state()
        # v0.16: Enter in the search box searches at once (it used to press 「清除筛选」, the first button), no button
        # is a default button; Esc first clears a search (see keyPressEvent)
        self.search.returnPressed.connect(self._search_now)
        settle_default(self, None)
        # the first query also delivers the platform / author lists (``_sync_combos``): no synchronous
        # DISTINCT queries on the GUI thread before the window is painted
        self.refresh()

    def _search_now(self) -> None:
        """Enter in the search box: search now (no wait for the typing pause) and go on in the results (↓ / Enter)."""
        if self._shut:
            return
        self._search_timer.stop()
        self.refresh()
        self._active_view().setFocus()

    def keyPressEvent(self, e) -> None:  # noqa: N802 - Qt override
        """Esc clears a search first; only Esc with an empty search box closes the window."""
        if e.key() == Qt.Key_Escape and e.modifiers() == Qt.NoModifier and self.search.text():
            self.search.clear()
            self.search.setFocus()
            e.accept()
            return
        super().keyPressEvent(e)

    # ------------------------------------------------------------------ theme
    def _apply_colors(self) -> None:
        """Hard-coded colours resolved from the theme table (re-run on palette changes)."""
        self.hint.setStyleSheet(f"color: {ui_hex('warn')}")

    def changeEvent(self, e) -> None:  # noqa: N802
        super().changeEvent(e)
        if e.type() in (QEvent.PaletteChange, QEvent.ApplicationPaletteChange, QEvent.StyleChange):
            self._apply_colors()
            self.grid.viewport().update()

    # ------------------------------------------------------------------ view (list / grid) + ui state
    @staticmethod
    def _ui_settings() -> QSettings:
        from ..core.settings import app_dir

        return QSettings(str(app_dir() / UI_STATE_FILE), QSettings.IniFormat)

    def _restore_ui_state(self) -> None:
        view = DEFAULT_VIEW
        try:
            st = self._ui_settings()
            v = st.value("library/view")
            if v in (VIEW_LIST, VIEW_GRID):
                view = v
            geo = st.value("library/geometry")
            if geo is not None:
                self.restoreGeometry(geo)
            i = self.sort.findData(st.value("library/sort") or None)
            if i > 0:
                self.sort.blockSignals(True)
                self.sort.setCurrentIndex(i)
                self.sort.blockSignals(False)
            saved = st.value("library/author", "") or ""
            if saved:
                if st.value("library/author_contains", False, type=bool):
                    self.author.setEditText(saved)
                else:
                    self._extra_authors.add(saved)
                    self._fill_authors(saved, [])
        except Exception:  # noqa: BLE001 - remembering the layout must never break the window
            pass
        self._apply_sort_columns()
        self.set_view(view, persist=False)

    def _save_ui_state(self) -> None:
        try:
            st = self._ui_settings()
            st.setValue("library/view", self.view)
            st.setValue("library/geometry", self.saveGeometry())
            st.setValue("library/sort", self.sort.currentData() or "")
            st.setValue("library/author", self._author_filter() or "")
            st.setValue("library/author_contains", self._author_is_partial())
            st.sync()
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------ 排序 (v0.11)
    def _apply_sort_columns(self) -> None:
        """The list shows 下载时间 instead of 首个文件 while it is sorted by 下载时间."""
        by_added = self.sort.currentData() == "added"
        self.table.setColumnHidden(COL_ADDED, not by_added)
        self.table.setColumnHidden(COL_FILE, by_added)

    def _sort_changed(self, *_) -> None:
        self._apply_sort_columns()
        self._save_ui_state()
        self._schedule_search()

    def set_sort(self, sort: str | None) -> None:
        """Programmatic 排序 (tests): one of ``SORT_CHOICES``' keys; the query follows like a combo change."""
        i = self.sort.findData(sort)
        self.sort.setCurrentIndex(max(0, i))

    @property
    def view(self) -> str:
        """``"list"`` or ``"grid"`` - which view is showing."""
        return VIEW_GRID if self.stack.currentWidget() is self.grid else VIEW_LIST

    def _active_view(self) -> QAbstractItemView:
        return self.grid if self.view == VIEW_GRID else self.table

    def set_view(self, view: str, persist: bool = True) -> None:
        """Switch between 列表 and 网格; the selection carries over.  Thumbnails are only requested by the
        grid when it is visible, so the list view never costs a thumbnail."""
        view = VIEW_GRID if view == VIEW_GRID else VIEW_LIST
        selected_rows = sorted({i.row() for i in self._active_view().selectedIndexes()})
        if view != VIEW_GRID:
            self._release_grid(place=False)
        self.stack.setCurrentWidget(self.grid if view == VIEW_GRID else self.table)
        (self.btn_grid if view == VIEW_GRID else self.btn_list).setChecked(True)
        self._select_rows(selected_rows)
        if persist:
            self._save_ui_state()
        self._update_buttons()

    def toggle_view(self) -> None:
        self.set_view(VIEW_LIST if self.view == VIEW_GRID else VIEW_GRID)

    def _select_rows(self, rows: list[int]) -> None:
        v = self._active_view()
        sm = v.selectionModel()
        sm.clearSelection()
        model = v.model()
        flags = QItemSelectionModel.Select | (QItemSelectionModel.Rows if v is self.table else QItemSelectionModel.NoUpdate)
        for r in rows:
            if 0 <= r < model.rowCount():
                sm.select(model.index(r, 0), flags)

    # ------------------------------------------------------------------ filters
    def reload_filters(self) -> None:
        """Refill the platform / author combos from the index (keeps the current choice when possible)."""
        self._sync_combos(self.lib.platform_options(),
                          self.lib.author_options(self.platform.currentData(), AUTHORS_MAX))

    def _author_is_partial(self) -> bool:
        return self.author.currentText() != self.author.itemText(self.author.currentIndex())

    def _author_filter(self) -> str | None:
        return self.author.currentText().strip() if self._author_is_partial() else self.author.currentData()

    def _fill_authors(self, keep: str | None = None, authors: list | None = None) -> None:
        typed = self._author_is_partial() and keep == self._author_filter()
        self.author.blockSignals(True)
        self.author.clear()
        self.author.addItem("全部作者", None)
        if authors is None:
            authors = self.lib.author_options(self.platform.currentData(), limit=AUTHORS_MAX)
        for a in authors:
            self.author.addItem(f"{a['label']}（{a['count']}）", a['key'])
        if keep and self.author.findData(keep) < 0 and keep in self._extra_authors:
            site, _, name = keep.partition("\x1f")
            label = f"{name}（{site}）" if name else keep
            n = self.lib.count(platform=self.platform.currentData(), author=keep)
            self.author.addItem(f"{label}（{n}）", keep)
        i = self.author.findData(keep) if keep else 0
        self.author.setCurrentIndex(max(0, i))
        if typed and keep and i < 0:
            self.author.setEditText(keep)
        self.author.setToolTip(f"显示作品最多的 {AUTHORS_MAX} 位作者")
        self.author.blockSignals(False)

    def _platform_changed(self, *_) -> None:
        self._fill_authors(self._author_filter())
        self._schedule_search()

    def _date_toggled(self, on: bool) -> None:
        self.date_from.setEnabled(on)
        self.date_to.setEnabled(on)
        self._schedule_search()

    def _schedule_search(self, *_) -> None:
        self._search_timer.start()

    def clear_filters(self) -> None:
        self.search.blockSignals(True)
        self.search.clear()
        self.search.blockSignals(False)
        self.platform.blockSignals(True)
        self.platform.setCurrentIndex(0)
        self.platform.blockSignals(False)
        self._extra_authors.clear()
        self._fill_authors(None)
        self.kind.blockSignals(True)
        self.kind.setCurrentIndex(0)
        self.kind.blockSignals(False)
        self.tag.blockSignals(True)
        self.tag.setCurrentIndex(0)
        self.tag.blockSignals(False)
        self.cb_fav.blockSignals(True)
        self.cb_fav.setChecked(False)
        self.cb_fav.blockSignals(False)
        self.cb_new.blockSignals(True)
        self.cb_new.setChecked(False)
        self.cb_new.blockSignals(False)
        self.recent.blockSignals(True)
        self.recent.setCurrentIndex(0)
        self.recent.blockSignals(False)
        self.source.blockSignals(True)
        self.source.setCurrentIndex(0)
        self.source.blockSignals(False)
        self.cb_date.setChecked(False)
        self.refresh()

    def set_filter(self, platform: str | None = None, author: str | None = None, text: str = "") -> None:
        """Programmatic filter (main window: 「在已下载内容中查看该用户」, grid/list context menu: 只看该作者).
        An author folder that exists but is not among the combo's top ``AUTHORS_MAX`` is added to the
        combo; a name the index does not know falls back to a text search."""
        if author and platform and platform.startswith('sites:') and '\x1f' not in author:
            author = platform[6:] + '\x1f' + author
        self.clear_filters()
        if platform:
            i = self.platform.findData(platform)
            if i < 0:
                self.platform.addItem(_label_platform(platform), platform)
                i = self.platform.count() - 1
            self.platform.blockSignals(True)
            self.platform.setCurrentIndex(i)
            self.platform.blockSignals(False)
            self._fill_authors(author)
        if author and self.author.currentData() != author and self.lib.has_author(author, platform):
            self._extra_authors.add(author)
            self.author.blockSignals(True)
            site, _, name = author.partition('\x1f')
            label = f"{name}（{site}）" if name else author
            self.author.addItem(f"{label}（{self.lib.count(platform=platform, author=author)}）", author)
            self.author.setCurrentIndex(self.author.count() - 1)
            self.author.blockSignals(False)
        if author and self.author.currentData() != author:
            text = (text + " " + author).strip() if author not in text else text
        self.search.blockSignals(True)
        self.search.setText(text)
        self.search.blockSignals(False)
        self.refresh()

    def query(self) -> dict:
        d0 = d1 = None
        if self.cb_date.isChecked():
            a, b = self.date_from.date(), self.date_to.date()
            if a > b:
                a, b = b, a
            d0, d1 = a.toString("yyyyMMdd"), b.toString("yyyyMMdd")
        q = dict(text=self.search.text().strip(), platform=self.platform.currentData(),
                    author=self._author_filter(), date_from=d0, date_to=d1, kind=self.kind.currentData(),
                    favorite=True if self.cb_fav.isChecked() else None, tag=self.tag.currentData(),
                    new=True if self.cb_new.isChecked() else None, src=self.source.currentData(),
                    added_since=recent_since(self.recent.currentData()), sort=self.sort.currentData())
        if self._author_is_partial():
            q['author_contains'] = True
        return q

    # ------------------------------------------------------------------ results
    def refresh(self, keep: bool = False) -> None:
        """Run the query in a worker thread; the views are rebuilt in :meth:`_apply_results` when the
        (latest) result arrives, so typing / background indexing never stalls the GUI thread.
        ``keep``: re-read as many rows as are loaded now (quiet refresh after the background indexer
        added something - the user's scroll position survives) instead of going back to page 1."""
        if self._shut:
            return
        self._search_timer.stop()
        self._seq += 1
        limit = max(PAGE, len(self.rows)) if keep else PAGE
        self._start_query(QueryRequest(self._seq, self.query(), limit=limit, keep=keep))

    def _make_query(self, request: QueryRequest):
        # Resolve the constructor only when admitted; a pending intent allocates no QThread.
        return _QueryThread(self.lib, dict(request.query), request.seq, limit=request.limit,
                            after=request.after, keep=request.keep, preview_capture=capture_preview_versions,
                            authors_max=AUTHORS_MAX, tags_max=TAGS_MAX)

    def _sync_queries(self):
        self._queries = self._query_queue.threads

    def _start_query(self, request: QueryRequest) -> None:
        self._query_queue.request(request)

    @property
    def has_more(self) -> bool:
        """More rows match the current query than are loaded."""
        return self.total > len(self.rows)

    def _can_load_more(self) -> bool:
        return self.has_more and not self.busy

    def _view_can_fetch(self, view: str) -> bool:
        """``canFetchMore`` for one of the two views: only the view that is showing in a visible window
        pulls pages (Qt also probes the hidden one on every insert; it must never chain-load everything).
        v0.13: never while the grid is held (its layout runs again and Qt sees the clamped scroll bar at the end)."""
        if view == VIEW_GRID and self._anchor is not None:
            return False
        return self.isVisible() and self.view == view and self._can_load_more()

    def load_more(self) -> None:
        """Append the next page (keyset: after the last loaded row).  No-op while a query runs."""
        if not self._can_load_more() or not self.rows:
            return
        q = self.query()
        self._seq += 1
        self._start_query(QueryRequest(self._seq, q, limit=PAGE,
                                       after=page_after(self.rows[-1], q.get("sort"))))

    def _maybe_autofetch(self) -> None:
        """A page that does not fill the viewport (big window, few rows per page) would never trigger Qt's
        scroll-to-bottom ``fetchMore``: load the next page ourselves.  (v0.13: not while the grid is held; the hold
        asks again once the grid is laid out.)"""
        if self._shut or self._anchor is not None:
            return
        v = self._active_view()
        if self.isVisible() and self._can_load_more() and v.verticalScrollBar().maximum() == 0:
            self.load_more()

    @property
    def busy(self) -> bool:
        """A query is running (results not applied yet)."""
        return self._query_queue.busy

    def wait_idle(self, timeout: float = 10.0) -> bool:
        """Process events until no query is pending (tests / programmatic callers). True when idle."""
        import time
        from PySide6.QtWidgets import QApplication

        t0 = time.monotonic()
        while self.busy and time.monotonic() - t0 < timeout:
            QApplication.processEvents()
            time.sleep(0.005)
        return not self.busy

    def _apply_results(self, seq: int, res: dict) -> None:
        if seq != self._seq or self._shut:
            return                                  # superseded by a newer query / window closed meanwhile
        if "error" in res:
            from ..core import userdata

            damaged = userdata.damage_error(res["error"])
            if damaged:
                userdata.request_check()               # (v0.13: the next start checks it and offers 一键恢复)
            self.status.setText(f"读取索引失败：{res['error']}" + (RESTORE_LATER_HINT if damaged else ""))
            return
        self._seen_rev = res["rev"]
        if res.get("append"):
            rows = res["rows"]
            anchor = self._grid_anchor() if rows else None
            self.rows.extend(rows)
            self.table_model.append_rows(rows)
            self.grid_model.append_rows(rows, preview_versions=res.get("preview_versions"))
            if anchor is not None:
                self._hold_grid(anchor)                 # (the grid lays out every tile again after an insert)
            if not rows:
                self.total = len(self.rows)         # the index shrank meanwhile: nothing more to load
        else:
            # v0.13: the posts selected now and the grid's place, read before the rows change
            selected = {r["id"] for r in self.selected()}
            keep = bool(res.get("keep"))
            ci = self._active_view().currentIndex()         # (v0.16: and the keyboard cursor's post)
            cur_id = self.rows[ci.row()]["id"] if keep and ci.isValid() and ci.row() < len(self.rows) else None
            if not keep:
                self._release_grid(place=False)        # (a new query: an earlier place is no longer the one to keep)
            anchor = self._grid_anchor() if keep else None
            same = keep and [r["id"] for r in self.rows] == [r["id"] for r in res["rows"]]
            self.rows, self.total, st = list(res["rows"]), res["total"], res["stats"]
            self._sync_combos(res.get("platforms"), res.get("authors"))
            self._sync_tags(res.get("tags"))
            self._sync_sources(res.get("sources"))
            if res.get("n_new") is not None:
                self._set_new_count(res["n_new"])
            self.table_model.set_rows(self.rows)
            if same:
                self.grid_model.update_rows(self.rows, preview_versions=res.get("preview_versions"))
            else:
                self.grid_model.set_rows(self.rows, preview_versions=res.get("preview_versions"))
                if anchor is not None:
                    self._hold_grid(anchor)
            self._select_rows([i for i, row in enumerate(self.rows) if row["id"] in selected])
            # v0.16: a quiet refresh while files download keeps the cursor (the next ↓ went back to the top)
            cur = next((i for i, row in enumerate(self.rows) if row["id"] == cur_id), None) if cur_id else None
            if cur is not None:
                for view, model in ((self.table, self.table_model), (self.grid, self.grid_model)):
                    view.selectionModel().setCurrentIndex(model.index(cur, 0), QItemSelectionModel.NoUpdate)
            gb = st["size"] / 1024 ** 3
            size = f"{gb:.2f} GB" if gb >= 0.1 else fmt_bytes(st["size"])
            extra = " · ".join(f"{label} {int(st.get(key) or 0)}"
                               for key, label in (("audios", "音频"), ("subtitles", "字幕"),
                                                  ("documents", "文档"), ("other", "其他"))
                               if st.get(key))
            summary = f"共 {st['items']} 条 · {st['files']} 个文件 · {size}"
            self.status.setText(summary + (" · " + extra if extra else ""))
            self._update_hint(st)
        self._update_count_label()
        self._update_buttons()
        QTimer.singleShot(0, self, self._maybe_autofetch)

    def _update_count_label(self) -> None:
        n, total = len(self.rows), self.total
        filtered = any(v for k, v in self.query().items() if k != "sort")      # an order is not a filter
        if total > n:
            head = f"匹配 {total} 条" if filtered else f"共 {total} 条"
            self.count_label.setText(f"{head}，已显示 {n} 条 · {MORE_HINT}")
        else:
            self.count_label.setText(f"显示 {n} 条" if filtered else "")
        self.btn_more.setVisible(total > n)

    def _sync_combos(self, platforms, authors) -> None:
        """Refill the platform / author combos from a query result when the index gained or lost
        entries (no extra DISTINCT queries on the GUI thread; the current choice is kept)."""
        if platforms is not None:
            want = [(p, f"  {p[6:]}（{n}）" if p.startswith('sites:') else f"{_label_platform(p)}（{n}）")
                    for p, n in platforms]
            have = [(self.platform.itemData(i), self.platform.itemText(i)) for i in range(1, self.platform.count())]
            if want != have:
                cur = self.platform.currentData()
                self.platform.blockSignals(True)
                self.platform.clear()
                self.platform.addItem("全部平台", None)
                for p, label in want:
                    self.platform.addItem(label, p)
                if cur and self.platform.findData(cur) < 0:
                    self.platform.addItem(_label_platform(cur), cur)
                self.platform.setCurrentIndex(max(0, self.platform.findData(cur) if cur else 0))
                self.platform.blockSignals(False)
        if authors is not None:
            if authors != getattr(self, '_author_options', None):
                self._fill_authors(self._author_filter(), authors)
                self._author_options = authors

    def _sync_tags(self, tags) -> None:
        """Refill the 标签 combo (``[(tag, n), ...]`` from the query result) when the tags changed; the
        current choice is kept even when no post carries it any more (the filter then shows nothing)."""
        if tags is None:
            return
        want = [(t, n) for t, n in tags]
        have = [(self.tag.itemData(i), self.tag.itemText(i)) for i in range(1, self.tag.count())]
        if have == [(t, f"{t}（{n}）") for t, n in want]:
            return
        cur = self.tag.currentData()
        self.tag.blockSignals(True)
        self.tag.clear()
        self.tag.addItem("全部标签", None)
        for t, n in want:
            self.tag.addItem(f"{t}（{n}）", t)
        if cur and self.tag.findData(cur) < 0:
            self.tag.addItem(cur, cur)
        self.tag.setCurrentIndex(max(0, self.tag.findData(cur)) if cur else 0)
        self.tag.blockSignals(False)

    def _sync_sources(self, sources) -> None:
        """Refill 来自订阅 (``[{"src", "posts", "author", "platform", ...}]`` from the query result) when it changed;
        the current choice stays (a subscription chosen through ``show_new`` before its posts arrived too)."""
        if sources is None:
            return
        want = [(s["src"], src_label(s["src"], s)) for s in sources]
        have = [(self.source.itemData(i), self.source.itemText(i)) for i in range(1, self.source.count())
                if self.source.itemData(i) not in self._extra_srcs]
        if have == want:
            return
        cur = self.source.currentData()
        self.source.blockSignals(True)
        self.source.clear()
        self.source.addItem(SRC_ALL, None)
        for src, label in want:
            self.source.addItem(label, src)
        self._extra_srcs = set()                   # (an extra entry that is now listed must not stay "extra")
        if cur and self.source.findData(cur) < 0:
            self._extra_srcs.add(cur)
            self.source.addItem(src_label(cur), cur)
        self.source.setCurrentIndex(max(0, self.source.findData(cur)) if cur else 0)
        self.source.blockSignals(False)

    def set_source(self, src: str | None) -> None:
        """Choose a 来自订阅 entry without a query (``show_new``); an unknown key gets an entry of its own."""
        self.source.blockSignals(True)
        if src and self.source.findData(src) < 0:
            self._extra_srcs.add(src)
            self.source.addItem(src_label(src), src)
        self.source.setCurrentIndex(max(0, self.source.findData(src)) if src else 0)
        self.source.blockSignals(False)

    def _update_hint(self, st: dict) -> None:
        if st["items"] == 0 and self._scan is None and root_has_files(self._out_dir()):
            self.hint.setText(NO_INDEX_HINT)
            self.hint.setVisible(True)
        elif self.hint.text() == NO_INDEX_HINT:
            self.hint.setVisible(False)
            self.hint.setText("")

    def _poll_changes(self) -> None:
        """The background indexer added something while the window is open: refresh quietly.
        Only when ``lib.revision`` moved since the last applied result, never while a query is
        still running, and never while hidden (the combos are refilled from the same query)."""
        if self.isVisible() and self._scan is None and not self.busy and self.lib.revision != self._seen_rev:
            now = time.monotonic()
            if len(self.rows) > KEEP_MAX and now - self._keep_at < KEEP_SLOW_S:
                return                      # (a long list: every loaded row is read again, not on every poll)
            self._keep_at = now
            self.refresh(keep=True)

    # ------------------------------------------------------------------ v0.13: the grid keeps its place
    def _grid_anchor(self) -> dict | None:
        """Where the user is in the grid before its rows change: the post in the middle of the view and how far its tile
        is from the top of the view.  None in the list view, while hidden and at the very top (the grid stays there)."""
        if self._anchor is not None:
            return self._anchor                    # still held: that place is the one to go back to
        g = self.grid
        if self.view != VIEW_GRID or not self.isVisible() or not self.rows or g.verticalScrollBar().value() <= 0:
            return None
        idx = self._middle_tile()
        if not idx.isValid() or not (0 <= idx.row() < len(self.rows)):
            return None
        return {"ids": [r["id"] for r in self.rows], "k": idx.row(), "top": g.visualRect(idx).top()}

    def _middle_tile(self) -> QModelIndex:
        g = self.grid
        vp = g.viewport().rect()
        c = vp.center()
        for dy in (0, -40, 40, -90, 90):            # (the middle may fall between two tiles)
            for x in (c.x(), *range(8, vp.width(), 40)):
                idx = g.indexAt(QPoint(x, c.y() + dy))
                if idx.isValid():
                    return idx
        return QModelIndex()

    def _hold_grid(self, anchor: dict, freeze: bool = True, settle: float = 0.0) -> None:
        """The grid is laid out again: Qt's batched layout starts over and clamps the scroll bar to its first batch
        (row 52 or so).  ``freeze`` (new rows): its picture is frozen until the layout is done - nothing is painted
        (and no thumbnail asked for) at the clamped place meanwhile; then the anchor goes back where it was
        (``_restore_grid``).  A new width (``_grid_resized``) only follows: Qt starts that layout ``settle`` s later."""
        now = time.monotonic()
        if self._anchor is not None:                # held already: wait for this layout as well
            self._anchor["settle"] = max(self._anchor.get("settle", now), now + settle)
            self._anchor["t0"] = now
            if freeze and not self._anchor.get("frozen"):
                self._freeze_grid(self._anchor)
            return
        self._anchor = dict(anchor, t0=now, settle=now + settle, frozen=False)
        if freeze:
            self._freeze_grid(self._anchor)
        self._anchor_timer.start()

    def _freeze_grid(self, a: dict) -> None:
        a["frozen"] = True
        self.grid.viewport().setUpdatesEnabled(False)
        self.grid.verticalScrollBar().setUpdatesEnabled(False)

    def _grid_resized(self) -> None:
        """The grid got another width (the window resized or maximized): Qt lays every tile out again 100 ms later."""
        a = self._grid_anchor()
        if a is not None:
            self._hold_grid(a, freeze=False, settle=GRID_RELAYOUT_S)

    def eventFilter(self, obj, e) -> bool:  # noqa: N802 - Qt override
        if obj is self.grid and e.type() == QEvent.Resize and e.oldSize().width() > 0 \
                and e.size().width() != e.oldSize().width():
            self._grid_resized()
        return super().eventFilter(obj, e)

    def _restore_grid(self) -> None:
        a = self._anchor
        if a is None:
            self._anchor_timer.stop()
            return
        now = time.monotonic()
        m = self.grid_model
        n = m.rowCount()
        laid = n == 0 or self.grid.visualRect(m.index(n - 1, 0)).isValid()
        if (laid and now >= a["settle"]) or now - a["t0"] > ANCHOR_WAIT_S:
            self._release_grid(place=True)

    def _release_grid(self, place: bool = True) -> None:
        a, self._anchor = self._anchor, None
        self._anchor_timer.stop()
        if a is None:
            return
        g = self.grid
        sb = g.verticalScrollBar()
        if place and not sb.isSliderDown():
            self._place_grid(a)
        if a.get("frozen"):
            g.viewport().setUpdatesEnabled(True)
            sb.setUpdatesEnabled(True)
            g.viewport().update()
            sb.update()
        if place:
            QTimer.singleShot(0, self, self._maybe_autofetch)

    def _place_grid(self, a: dict) -> None:
        """Scroll so that the anchor post (or, when it left the list, the next one still listed, else the one before)
        is at the height it had."""
        pos = {r["id"]: i for i, r in enumerate(self.rows)}
        ids, k = a["ids"], int(a["k"])
        target = next((pos[ids[j]] for j in chain(range(k, len(ids)), range(k - 1, -1, -1)) if ids[j] in pos), None)
        if target is None:
            return
        r = self.grid.visualRect(self.grid_model.index(target, 0))
        if not r.isValid():
            return
        sb = self.grid.verticalScrollBar()
        sb.setValue(max(sb.minimum(), min(sb.maximum(), sb.value() + r.top() - int(a["top"]))))

    def row_at(self, r: int) -> dict | None:
        return self.rows[r] if 0 <= r < len(self.rows) else None

    def selected(self) -> list[dict]:
        rows = sorted({i.row() for i in self._active_view().selectedIndexes()})
        return [x for x in (self.row_at(r) for r in rows) if x]

    def _update_buttons(self, *_) -> None:
        sel = self.selected()
        details = bool(sel) and not thumb_source(sel[0]) and bool(type_badge(sel[0]))
        self.btn_view.setText("内容详情" if details else "大图浏览")
        self.btn_view.setToolTip("仅查看类型、大小及作品信息"
                                if details else "双击或按 Enter 查看作品")
        self.btn_view.setEnabled(bool(sel))
        self.btn_folder.setEnabled(bool(sel))
        self.btn_file.setEnabled(bool(sel))
        self.btn_copy.setEnabled(any(r["url"] for r in sel))
        self.btn_export.setEnabled(bool(sel) and self._op is None)
        self.btn_delete.setEnabled(bool(sel) and self._op is None)

    # ------------------------------------------------------------------ actions
    def _open_folders(self, rows: list[dict], select: str | None = None) -> int:
        """「打开文件夹」: Explorer on each post's folder (at most 5 folders) with a file selected - ``select`` when
        it is in that folder, else the post's first file.  Returns how many were opened."""
        by_folder: dict[str, str] = {}
        for r in rows:
            if r:
                by_folder.setdefault(r["folder"], r.get("first_file") or "")
        n = 0
        for folder, first in list(by_folder.items())[:5]:
            pick = select if select and os.path.normcase(os.path.dirname(select)) == os.path.normcase(folder) \
                else first
            target = pick if pick and os.path.isfile(pick) else folder
            if os.path.isdir(folder) and reveal_in_explorer(target):
                n += 1
        return n

    def open_folders(self, rows: list[dict], select: str | None = None) -> int:
        """「打开文件夹」 (also the viewer's 「打开所在文件夹」, which passes the file it shows as ``select``)."""
        return self._open_folders(rows, select)

    def _open_files(self, rows: list[dict]) -> None:
        """「用系统程序打开」: the first file of (at most 5 of) the posts; a post opened this way is seen (「新」)."""
        opened = []
        for r in [r for r in rows if r][:5]:
            f = r.get("first_file") or ""
            if f and os.path.isfile(f):
                QDesktopServices.openUrl(QUrl.fromLocalFile(f))
                opened.append(r)
            elif os.path.isdir(r["folder"]):
                QDesktopServices.openUrl(QUrl.fromLocalFile(r["folder"]))
        if opened:
            self.mark_seen(opened)

    def _open_urls(self, rows: list[dict]) -> None:
        for u in [r["url"] for r in rows if r and r["url"]][:5]:
            QDesktopServices.openUrl(QUrl(u))

    def _copy_urls(self) -> None:
        urls = [r["url"] for r in self.selected() if r["url"]]
        if urls:
            QGuiApplication.clipboard().setText("\n".join(urls))
            self.hint.setText(f"已复制 {len(urls)} 个链接")
            self.hint.setVisible(True)
            QTimer.singleShot(3000, self._restore_hint)

    def build_menu(self, sel: list[dict]) -> QMenu:
        """The right-click menu for ``sel`` (same entries in list and grid view).  Not shown here."""
        m = QMenu(self)
        first_row = sel[0] if sel else None
        details = bool(first_row) and not thumb_source(first_row) and bool(type_badge(first_row))
        a = m.addAction("内容详情" if details else "大图浏览", lambda: self.open_viewer(row=first_row))
        a.setShortcut(QKeySequence(Qt.Key_Enter))
        a.setEnabled(bool(sel))
        a = m.addAction("用系统程序打开", lambda: self._open_files(sel))
        a.setEnabled(bool(sel))
        a = m.addAction("打开文件夹", lambda: self._open_folders(sel))
        a.setEnabled(bool(sel))
        has_url = any(r["url"] for r in sel)
        a = m.addAction("复制原链接", self._copy_urls)
        a.setEnabled(has_url)
        a = m.addAction("在浏览器打开链接", lambda: self._open_urls(sel))
        a.setEnabled(has_url)
        m.addSeparator()
        all_fav = bool(sel) and all(r.get("favorite") for r in sel)
        a = m.addAction("取消收藏" if all_fav else "收藏", lambda: self.set_favorite(sel, not all_fav))
        a.setShortcut(QKeySequence(Qt.Key_F))
        a.setEnabled(bool(sel))
        a = m.addAction("编辑标签…", lambda: self.edit_tags(sel))
        a.setEnabled(bool(sel))
        a = m.addAction("整理所选范围与核对文件…", lambda: self.open_organize("selected", rows=sel))
        a.setEnabled(bool(sel))
        if any(r.get("is_new") for r in sel):
            m.addAction("标为已看", lambda: self.mark_seen(sel))
        m.addSeparator()
        first = sel[0] if sel else None
        idle = self._op is None
        if first and first["author"]:
            domain = site_domain(first.get('folder', '')) if first['platform'] == 'sites' else ''
            p = 'sites:' + domain if domain else first['platform']
            m.addAction(f"只看该作者：{author_label(first)}",
                        lambda p=p, au=first["author"]: self.set_filter(platform=p, author=au))
        if first and first.get("folder"):
            a = m.addAction("文件夹改名…", lambda r=first: self.rename_folder_of(r))
            a.setToolTip(RENAME_TIP)
            a.setEnabled(idle and self._scan is None)          # (not while 重建索引 walks the folders)
        m.addSeparator()
        a = m.addAction("导出到文件夹…", lambda: self.export_selected(sel))
        a.setEnabled(bool(sel) and idle)
        a = m.addAction("删除到回收站…", lambda: self.delete_selected(sel))
        a.setShortcut(QKeySequence(QKeySequence.Delete))
        a.setEnabled(bool(sel) and idle)
        if first and first["author"]:
            a = m.addAction(f"按作者删除：{first['author']}…",
                            lambda p=first["platform"], au=first["author"]: self.delete_author(p, au))
            a.setEnabled(idle)
        m.addSeparator()
        m.addAction("切换为列表视图" if self.view == VIEW_GRID else "切换为网格视图", self.toggle_view)
        m.setToolTipsVisible(True)
        return m

    # ------------------------------------------------------------------ 收藏 / 标签 (v0.8)
    def _flash(self, text: str, ms: int = 4000, tip: str = "") -> None:
        """A short message in the hint area (the no-index hint comes back afterwards)."""
        self.hint.setText(text)
        self.hint.setToolTip(tip)
        self.hint.setVisible(True)
        if ms > 0:
            # the dialog as context object: the timer dies with the window
            QTimer.singleShot(ms, self, lambda t=text: self.hint.text() == t and self._restore_hint())

    def _positions(self, ids: set[int]) -> list[int]:
        return [i for i, r in enumerate(self.rows) if r["id"] in ids]

    def _rows_changed(self, ids: set[int]) -> None:
        pos = self._positions(ids)
        self.table_model.rows_changed(pos)
        self.grid_model.rows_changed(pos)

    def _absorb_own_write(self, rev_before: int, writes: int) -> None:
        """This window's own write is already shown (rows edited in place): keep the poll from re-querying
        for it - but only when nothing else (the background indexer) wrote meanwhile."""
        if self._seen_rev == rev_before and self.lib.revision == rev_before + writes:
            self._seen_rev = self.lib.revision

    def _table_clicked(self, idx) -> None:
        if idx.isValid() and idx.column() == COL_FAV:
            row = self.row_at(idx.row())
            if row:
                self.set_favorite([row], not row.get("favorite"))

    def _star_clicked(self, r: int) -> None:
        row = self.row_at(r)
        if row:
            self.set_favorite([row], not row.get("favorite"))

    def toggle_favorite(self, rows: list[dict] | None = None) -> None:
        """``F``: star the selection - or unstar it when every selected post is starred already."""
        rows = [r for r in (self.selected() if rows is None else rows) if r]
        if rows:
            self.set_favorite(rows, not all(r.get("favorite") for r in rows))

    def set_favorite(self, rows: list[dict], on: bool) -> int:
        rows = [r for r in rows if r]
        if not rows:
            return 0
        ids = {int(r["id"]) for r in rows}
        before = self.lib.revision
        try:
            n = self.lib.set_favorite(ids, on)
        except Exception as e:  # noqa: BLE001 - e.g. the database is locked right now
            self._flash(f"收藏失败：{e}")
            return 0
        val = 1 if on else 0
        for r in self.rows:
            if r["id"] in ids:
                r["favorite"] = val
        for r in rows:
            r["favorite"] = val
        self._rows_changed(ids)
        if self.cb_fav.isChecked():
            self.refresh(keep=True)                 # a post that lost its star leaves the 只看收藏 list
        else:
            self._absorb_own_write(before, 1 if n else 0)
        self._flash(f"已收藏 {len(ids)} 条作品" if on else f"已取消收藏 {len(ids)} 条作品", 3000)
        return n

    def open_organize(self, mode: str = "matches", rows: list[dict] | None = None):
        """Capture this click's query/row identities; subsequent filtering cannot enlarge it."""
        if self._shut:
            return None
        current = self._organize_dlg
        if current is not None:
            current.show()
            current.raise_()
            current.activateWindow()
            return current
        labels = {"selected": "选中的作品", "loaded": "当前已加载的作品", "matches": "当前筛选的全部匹配作品"}
        if mode not in labels:
            raise ValueError("unknown library scope")
        captured = None
        if mode != "matches":
            captured = list((self.selected() if rows is None else rows) if mode == "selected" else self.rows)
            if not captured:
                self._flash("本次范围没有作品，请先选择或加载作品。")
                return None
        dialog = LibraryOrganizeDialog(self.lib, query=self.query(), rows=captured,
                                       label=labels[mode], parent=self)
        self._organize_dlg = dialog
        dialog.applied.connect(lambda receipt, dialog=dialog: self._organized(dialog, receipt))
        dialog.retry_previews.connect(lambda paths, dialog=dialog: self._retry_organized_previews(dialog, paths))
        dialog.finished.connect(lambda _result, dialog=dialog: self._forget_organize(dialog))
        dialog.destroyed.connect(lambda _object=None, dialog=dialog: self._forget_organize(dialog))
        dialog.show()
        return dialog

    def _forget_organize(self, dialog):
        if self._organize_dlg is dialog:
            self._organize_dlg = None

    def _organized(self, dialog, receipt):
        if not self._shut and self._organize_dlg is dialog and dialog.lib is self.lib and receipt.committed:
            self.refresh(keep=True)

    def _retry_organized_previews(self, dialog, paths):
        if not self._shut and self._organize_dlg is dialog and dialog.lib is self.lib:
            started = self.grid_model.retry_sources(paths)
            dialog.report_preview_retry(started, len(paths))

    def edit_tags(self, rows: list[dict] | None = None, text: str | None = None) -> bool:
        """「编辑标签…」.  ``text`` (tests / programmatic): the new comma-separated tag line instead of asking.
        For several posts the line starts with the tags they all share: tags typed in are added to every
        post, shared tags deleted from the line are removed from every post, other tags stay untouched."""
        rows = [r for r in (self.selected() if rows is None else rows) if r]
        if not rows:
            return False
        sets = [{t.casefold(): t for t in tag_list(r)} for r in rows]
        common_cf = set(sets[0]).intersection(*sets[1:]) if sets else set()
        common = sorted((sets[0][k] for k in common_cf), key=str.casefold)
        if text is None:
            text = self._ask_tags(len(rows), common)
            if text is None:
                return False
        new = normalize_tags(text)
        new_cf = {t.casefold() for t in new}
        add = [t for t in new if t.casefold() not in common_cf]
        remove = [t for t in common if t.casefold() not in new_cf]
        ids = [int(r["id"]) for r in rows]
        try:
            scope = self.lib.capture_scope(rows=rows)
            self.lib.organize_scope(scope, add_tags=add, remove_tags=remove)
        except Exception as e:  # noqa: BLE001
            self._flash(f"保存标签失败：{e}")
            return False
        for r in rows:
            r["tags"] = ",".join(self.lib.tags_of(int(r["id"]))) or None
        self._rows_changed(set(ids))
        if add or remove:
            self.refresh(keep=True)                 # the 标签 combo (counts) and a tag filter follow
            self._flash(f"已更新 {len(ids)} 条作品的标签", 3000)
        return True

    def _ask_tags(self, n_posts: int, common: list[str]) -> str | None:
        try:
            popular = [t for t, _n in self.lib.all_tags(limit=12)]
        except Exception:  # noqa: BLE001
            popular = []
        d = _TagDialog(n_posts, common, popular, self._front())
        try:
            return d.edit.text() if d.exec() == QDialog.Accepted else None
        finally:
            d.deleteLater()

    def _front(self) -> QDialog:
        """Parent for a question box: the 大图浏览 window while it is open (the box shows over it), else this one."""
        v = self._viewer
        return v if v is not None and v.isVisible() else self

    # ------------------------------------------------------------------ 新内容 (v0.9)
    def _set_new_count(self, n: int) -> None:
        self.n_new = max(0, int(n or 0))
        self.cb_new.setText(NEW_FILTER.format(n=self.n_new))
        self.btn_seen_all.setEnabled(self.n_new > 0)

    def _sync_new_count(self) -> None:
        try:
            self._set_new_count(self.lib.count_new())
        except Exception:  # noqa: BLE001 - e.g. the database is locked right now
            pass

    def mark_seen(self, rows: list[dict]) -> int:
        """These posts were opened (大图浏览 / 用系统程序打开 / 「标为已看」): they stop being 「新」.  The rows are
        edited in place - in the 新内容 list they stay (without the pill) until the next query."""
        rows = [r for r in rows if r and r.get("is_new")]
        if not rows:
            return 0
        ids = {int(r["id"]) for r in rows}
        before = self.lib.revision
        try:
            n = self.lib.mark_seen(ids)
        except Exception as e:  # noqa: BLE001
            self._flash(f"标为已看失败：{e}")
            return 0
        for r in self.rows:
            if r["id"] in ids:
                r["is_new"] = 0
        for r in rows:
            r["is_new"] = 0
        self._rows_changed(ids)
        self._absorb_own_write(before, 1 if n else 0)
        self._sync_new_count()
        if n:
            self.new_changed.emit()
        return n

    def mark_all_seen(self) -> int:
        """「全部标为已看」: no post of the library is new any more (files are not touched)."""
        before = self.lib.revision
        try:
            n = self.lib.mark_all_seen()
        except Exception as e:  # noqa: BLE001
            self._flash(f"标为已看失败：{e}")
            return 0
        changed = [i for i, r in enumerate(self.rows) if r.get("is_new")]
        for i in changed:
            self.rows[i]["is_new"] = 0
        self.table_model.rows_changed(changed)
        self.grid_model.rows_changed(changed)
        self._set_new_count(0)
        if self.cb_new.isChecked():
            self.refresh()                          # an explicit "all seen": the 新内容 list empties now
        else:
            self._absorb_own_write(before, 1 if n else 0)
        self._flash(f"已把 {n} 条作品标为已看" if n else "没有新内容", 3000)
        if n:
            self.new_changed.emit()
        return n

    def show_new(self, src: str | None = None) -> None:
        """The 新内容 view (a click on the 「N 条新作品」 tray balloon): every other filter cleared.  ``src`` (v0.11, a
        subscription's ``sub_key`` = the library's ``new_src``; the 订阅 window's 「新 N」): only that subscription's
        new works (the 来自订阅 filter)."""
        self.clear_filters()
        self.cb_new.blockSignals(True)
        self.cb_new.setChecked(True)
        self.cb_new.blockSignals(False)
        if src:
            self.set_source(src)
        self.refresh()

    # ------------------------------------------------------------------ 大图浏览 (v0.9)
    @property
    def viewer(self) -> ViewerDialog | None:
        return self._viewer

    def open_viewer(self, index: int | None = None, row: dict | None = None) -> ViewerDialog | None:
        """Open 大图浏览 on row ``index`` (default: the first selected / the current row, or the row dict
        ``row``), walking the loaded rows in this dialog's order and filter."""
        if self._shut or not self.rows:
            return None
        if row is not None:
            index = next((i for i, r in enumerate(self.rows) if r["id"] == row["id"]), None)
        if index is None:
            sel = sorted({i.row() for i in self._active_view().selectedIndexes()})
            cur = self._active_view().currentIndex()
            index = sel[0] if sel else (cur.row() if cur.isValid() else None)
        if index is None or not (0 <= index < len(self.rows)):
            return None
        old = self._viewer
        if old is not None:
            self._viewer = None
            old.shutdown()
            old.close()
            old.deleteLater()
        v = ViewerDialog(self, self.rows, index, self.query(), self.total, parent=self)
        v.finished.connect(lambda _r, v=v: self._viewer_closed(v))
        self._viewer = v
        v.show()
        v.raise_()
        v.activateWindow()
        return v

    def _viewer_closed(self, v: ViewerDialog) -> None:
        """Back from 大图浏览: select the post it showed last (if this list still has it), dispose of it."""
        row = v.row
        if self._viewer is v:
            self._viewer = None
        if row is not None and not self._shut:
            pos = self._positions({row["id"]})
            if pos:
                self._select_rows(pos[:1])
                view = self._active_view()
                view.scrollTo(view.model().index(pos[0], 0))
        v.deleteLater()

    # ------------------------------------------------------------------ 删除到回收站 / 导出 (v0.8)
    def _confirm(self, title: str, text: str) -> bool:
        """Yes / No question (tests replace this method).  Over 大图浏览 when the delete comes from there."""
        r = QMessageBox.question(self._front(), title, text, QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        return r == QMessageBox.Yes

    def delete_selected(self, rows: list[dict] | None = None, confirm: bool = True) -> bool:
        """「删除到回收站…」 for the chosen posts.  Counts and size cover every file of the posts (not only
        the kind the filter shows).  Returns True when the background operation started."""
        rows = [r for r in (self.selected() if rows is None else rows) if r]
        if not rows or self._op is not None or self._shut:
            return False
        if not trash.available():
            self._flash(trash.NO_BIN, 6000)
            return False
        ids = [int(r["id"]) for r in rows]
        u = self.lib.items_usage(ids)
        what = (f"「{rows[0]['author'] or rows[0]['work_id']}」的这条作品" if len(rows) == 1
                else f"选中的 {len(rows)} 条作品")
        text = (f"把{what}（{u['files']} 个文件，共 {fmt_bytes(u['bytes'])}）移到回收站？\n\n"
                "文案 .txt 一并移走，作品会从作品库移除，可在回收站还原。\n"
                + DELETE_NOTE)
        if confirm and not self._confirm("删除到回收站", text):
            return False
        lib = self.lib
        self._release_viewer_media(ids)
        return self._start_op("delete", lambda stop, report: trash.trash_posts(lib, ids, stop, report),
                              f"正在移到回收站（{len(ids)} 条作品）…")

    def delete_author(self, platform: str, author: str, confirm: bool = True) -> bool:
        """「按作者删除…」: every post of this author folder (also those not loaded / not matching the filter)."""
        if not author or self._op is not None or self._shut:
            return False
        if not trash.available():
            self._flash(trash.NO_BIN, 6000)
            return False
        rows = self.lib.usage("author", platform=platform, author=author, limit=1)
        if not rows or not rows[0]["posts"]:
            self._flash(f"索引里没有作者「{author}」的作品")
            return False
        u = rows[0]
        text = (f"把作者「{author}」（{_label_platform(platform)}）的全部 {u['posts']} 条作品"
                f"（{u['files']} 个文件，共 {fmt_bytes(u['bytes'])}）移到回收站？\n\n"
                "文案 .txt 一并移走，作品会从作品库移除，可在回收站还原。\n"
                + DELETE_NOTE)
        if confirm and not self._confirm("按作者删除", text):
            return False
        lib = self.lib
        self._release_viewer_media(lib.item_ids(platform, author))
        return self._start_op(
            "delete", lambda stop, report: trash.trash_posts(lib, lib.item_ids(platform, author), stop, report),
            f"正在移到回收站（作者「{author}」）…")

    def _release_viewer_media(self, ids) -> None:
        """大图浏览 may be playing one of these posts: a playing file is locked, so it lets go first."""
        v = self._viewer
        if v is not None:
            try:
                v.release_media(ids)
            except Exception:  # noqa: BLE001 - never block a delete over the viewer
                pass

    # ------------------------------------------------------------------ 文件夹改名 (v0.12)
    def _ask_folder_name(self, current: str, note: str = "") -> str | None:
        """The new folder name (None = cancelled; tests replace this method)."""
        text = RENAME_ASK.format(name=current) + (f"\n\n{note}" if note else "")
        name, ok = QInputDialog.getText(self._front(), "文件夹改名", text, QLineEdit.Normal, current)
        return name if ok else None

    def _unmarked(self, platform: str, folder: str) -> bool:
        """An 抖音 / B站 / 微博 / 小红书 author folder (or a list folder in one) that records no account yet
        (``.og_account``: a v0.11 folder no v0.12 update used since) - after a rename the next update would not find
        it.  The engines' shared fallback folders (未知UP主 …) never get one."""
        if platform not in accounts.ID_PLATFORMS:
            return False
        up = os.path.dirname(folder)
        author = up if os.path.basename(up).lower() != platform else folder
        if os.path.basename(os.path.dirname(author)).lower() != platform \
                or accounts._fallback_name(os.path.basename(author), platform):
            return False
        try:
            return accounts.folder_keys(folder) == frozenset()
        except OSError:
            return False

    def rename_folder_of(self, row: dict, name: str | None = None) -> bool:
        """「文件夹改名…」: rename the folder ``row`` lives in (its author folder, or its 合集 folder) on the same
        drive; the library, ``.og_deleted.txt`` / ``.og_incomplete`` / ``.og_account`` and the cached thumbnails
        follow (``core.relocate.rename_folder``, refused while a task may write there).  ``name`` = the new name
        (None: ask).  Returns True when the folder was renamed.
        v0.12: a folder without an account record (``_unmarked``) gets the accounts of the subscriptions that live in
        it (``owners``) once it is renamed, and their automatic names follow the new name - else the question says that
        the next download of it may start anew."""
        old = str((row or {}).get("folder") or "").rstrip("\\/")
        if not old or self._op is not None or self._scan is not None or self._shut:
            return False
        current = os.path.basename(old)
        platform = str(row.get("platform") or "")
        note = ""
        keys: list = []
        follow = None
        if platform in relocate.HANDLE_PLATFORMS and os.path.basename(os.path.dirname(old)).lower() == platform:
            note = (f"{_label_platform(platform)} 按账号名找作者文件夹：只改大小写不受影响，改成别的名字后\n"
                    f"{relocate.HANDLE_NOTE}。\n账号真的改了名，请在订阅窗口用「修改链接…」。")
        elif self._unmarked(platform, old):
            try:
                keys, follow = self._owners(platform, old) if self._owners is not None else ([], None)
            except Exception:  # noqa: BLE001 - nothing known: the question says what happens
                keys, follow = [], None
            keys = [k for k in keys or () if k]
            if not keys and follow is None:
                note = UNMARKED_NOTE
        if name is None:
            name = self._ask_folder_name(current, note)
        new_name = safe_name(name or "", 100) if (name or "").strip() else ""
        if not new_name or new_name == current:
            return False
        new = os.path.join(os.path.dirname(old), new_name)
        try:
            commit_results = self._prepare_result_move(old, new) if self._prepare_result_move else None
        except Exception:  # noqa: BLE001 - do not move while the original result scope cannot be captured
            self._flash('未能固定任务结果位置，没有改名；请稍后重试。', 10000)
            return False
        try:
            self._release_viewer_media(self.lib.items_in(old))     # a playing video locks its folder
        except Exception:  # noqa: BLE001
            pass

        written: list = []

        def record(folder: str) -> None:      # (the renamed folder, once the rename is done: a failed one writes none)
            written.extend(k for k in keys if accounts.add_key(folder, k, current))
        # (v0.17: with the download dir, so <下载目录>\sites and \bluesky count as platform folders)
        ok, msg = relocate.rename_folder(self.lib, old, new, self._running, prepare=record if keys else None,
                                         root=str(self._out_dir() or "") or None)
        if not ok:
            self._flash(msg, 10000)
            return False
        if commit_results is not None:
            try:
                commit_results()
            except Exception:  # noqa: BLE001 - the folder/index commit already succeeded
                msg += '；任务结果位置未能同步，请从已下载内容定位'
        if len(written) < len(keys):
            # the folder is renamed, its account record could not be written (a full drive, no write permission ...):
            # the next download may not find it - said as for a folder nobody is known to live in (final review regr2
            # folders-5: it said 「…跟着改好了」 and nothing else)
            note = UNMARKED_NOTE
        try:
            rename_cached((old + p[len(new):], p) for p in self.lib.paths_under(new))
        except Exception:  # noqa: BLE001 - thumbnails are made again when they are missing
            pass
        if follow is not None:
            try:
                follow(new)                   # the subscriptions' automatic names (their next folder_hint)
            except Exception:  # noqa: BLE001 - the rename itself is done
                pass
        # (only the case changed - nasa -> NASA: the same folder for Windows, nothing starts anew)
        if note and os.path.normcase(current) != os.path.normcase(new_name):
            msg += UNMARKED_TAIL if note == UNMARKED_NOTE else f"；{relocate.HANDLE_NOTE}"
        self._flash(msg, 8000)
        if self.author.currentData() == current:
            # (v0.13) the author filter follows the new name; the other filters and the loaded rows stay.  (final
            # integration) The new name stays selectable also when it sorts out of the combo's top N (it fell back to
            # 全部作者 at the boundary)
            self._extra_authors.add(new_name)
            self.author.blockSignals(True)
            if self.author.findData(new_name) < 0:
                self.author.addItem(new_name, new_name)
            self.author.setCurrentIndex(self.author.findData(new_name))
            self.author.blockSignals(False)
        self.refresh(keep=True)
        return True

    # ------------------------------------------------------------------ 整理: 重复作品 / 已删除的作品 (v0.11)
    def open_duplicates(self) -> _DuplicatesDialog | None:
        """「整理 → 重复作品…」 (non-modal, one at a time; re-opening re-reads the index)."""
        if self._shut:
            return None
        try:
            groups = self.lib.duplicate_groups(names=True)
        except Exception as e:  # noqa: BLE001 - e.g. the database is locked right now
            self._flash(f"读取索引失败：{e}")
            return None
        _on_disk(groups)
        old, self._dups = self._dups, None
        if old is not None:
            old.close()
            old.deleteLater()
        d = _DuplicatesDialog(groups, self._out_dir(), self, in_use=self._in_use_folders(groups))
        d.trash_requested.connect(self._trash_duplicates)
        self._dups = d
        d.show()
        d.raise_()
        d.activateWindow()
        return d

    def _in_use_folders(self, groups: list[list[dict]]) -> dict[str, int]:
        """v0.13 「重复作品」: for every folder of a copy, how sure it is that it is the one in use now - read only:
        3 = its ``.og_account`` lists an account that claims it (``accounts.find_folder``, as the next update looks),
        2 = a subscription's automatic name names it, 1 = a subscription lives in it (its 「新」 posts are there, the
        folder of its id; both through ``owners``), 0 = not known.  Only a folder inside the current download folder
        can be in use: every update downloads there (a copy left in an earlier download folder never is)."""
        out: dict[str, int] = {}
        claims: dict[str, dict] = {}               # platform folder -> {folder name: keys}, read once per window
        # (integration) an ``owners`` that takes ``memo`` reads the library once for every folder, not once per folder
        memo: dict | None = {} if _takes_memo(self._owners) else None
        root = str(self._out_dir() or "")
        for g in groups:
            for c in g:
                folder = str(c.get("folder") or "")
                key = os.path.normcase(os.path.normpath(folder))
                if folder and key not in out:
                    if root and not inside(folder, root):
                        out[key] = 0
                        continue
                    try:
                        out[key] = self._use_tier(str(c.get("platform") or ""), folder, claims, memo)
                    except Exception:  # noqa: BLE001 - not known: v0.11's rule for its group
                        out[key] = 0
        return out

    def _use_tier(self, platform: str, folder: str, claims: dict, memo: dict | None = None) -> int:
        try:
            keys = accounts.folder_keys(folder)
        except OSError:
            keys = None
        if keys and self._claimed(folder, keys, claims):
            return 3
        if self._owners is None:
            return 0
        owner_keys, follow = (self._owners(platform, folder) if memo is None
                              else self._owners(platform, folder, memo=memo))
        return 2 if follow is not None else (1 if any(owner_keys or ()) else 0)

    @staticmethod
    def _claimed(folder: str, keys, claims: dict) -> bool:
        """An account recorded in ``folder/.og_account`` claims it: of the folders next to it that list the key, it is
        the most recently written one - ``accounts.find_folder``'s answer, from one read-only scan of the parent folder
        per window (``find_folder`` scans it again for every key: 0.25 s at 2000 author folders)."""
        parent = os.path.dirname(os.path.normpath(folder))
        here = os.path.normcase(os.path.normpath(folder))
        if parent not in claims:
            claims[parent] = accounts.scan_platform(parent, write=False)

        def mtime(p: str) -> int:
            try:
                return os.stat(p).st_mtime_ns
            except OSError:
                return 0
        for k in sorted(keys):
            names = [n for n, ks in claims[parent].items() if k in ks]
            if not names:
                continue
            best = max((os.path.join(parent, n) for n in names), key=mtime)
            try:
                if os.path.normcase(os.path.normpath(best)) == here and k in (accounts.folder_keys(best) or ()):
                    return True
            except OSError:
                continue
        return False

    def _trash_duplicates(self, ids: list) -> None:
        d = self._dups
        if self._op is not None:                   # another export / delete runs: say so where the user clicked
            if d is not None:
                d.summary.setText(BUSY_OP)
            return
        if self.delete_duplicates(ids) and d is not None:
            d.close()

    def delete_duplicates(self, ids, confirm: bool = True, pairs=None) -> bool:
        """Move the chosen extra copies (post ids) to the recycle bin through the usual background operation.  v0.13
        final review: first the copy each group keeps takes over the ★ / 标签 / 「新」 of the copies that go
        (``pairs``: ``(extra, kept)``, default the 重复作品 window's - ``Library.hand_over``), and a group whose kept
        copy lost a file on disk meanwhile is left alone (``_kept_on_disk``)."""
        ids = [int(i) for i in ids]
        if not ids or self._op is not None or self._shut:
            return False
        if not trash.available():
            self._flash(trash.NO_BIN, 6000)
            return False
        present = None
        if pairs is None and self._dups is not None:
            want = set(ids)
            pairs = [(x, k) for x, k in self._dups.extra_pairs() if x in want]
            # (v0.13 regression check) the kept copies' files the window found on disk: checked again at the move
            present = {int(c["id"]): list(c["present"]) for g in self._dups.groups for c in g if "present" in c}
        give = [(int(x), int(k)) for x, k in (pairs or ())]
        u = self.lib.items_usage(ids)
        text = (f"把 {u['posts']} 份多余的副本（{u['files']} 个文件，共 {fmt_bytes(u['bytes'])}）移到回收站？\n\n"
                "保留的副本会接收移走副本的收藏、标签和「新」。"
                "文案 .txt 一并移走，可在回收站还原。\n" + DELETE_NOTE)
        if confirm and not self._confirm("移走重复作品", text):
            return False
        lib = self.lib
        self._release_viewer_media(ids)

        def op(stop, report):
            go, lost = _kept_on_disk(lib, ids, give, present)
            if give:
                going = set(go)
                lib.hand_over([(x, k) for x, k in give if x in going])
            res = trash.trash_posts(lib, go, stop, report)
            res["kept_lost"] = lost
            return res
        return self._start_op("delete", op, f"正在把 {len(ids)} 份多余副本移到回收站…")

    def deleted_records(self) -> list[dict]:
        """The works the library deleted and updates skip (``core.trash.deleted_records`` over the download
        folder's author folders and every folder of the index)."""
        try:
            extra = self.lib.folders()
        except Exception:  # noqa: BLE001
            extra = []
        return trash.deleted_records(trash.deleted_folders(self._out_dir(), extra))

    def open_deleted(self) -> _DeletedDialog | None:
        """「整理 → 已删除的作品…」 (non-modal, one at a time)."""
        if self._shut:
            return None
        d = self._deleted_dlg
        if d is None:
            d = _DeletedDialog(self.deleted_records, self)
            self._deleted_dlg = d
        else:
            d.refresh()
        d.show()
        d.raise_()
        d.activateWindow()
        return d

    def _export_state(self) -> tuple[str, bool]:
        try:
            st = self._ui_settings()
            folder = st.value("library/export_dir") or ""
            tree = st.value("library/export_tree")
            return str(folder), tree not in ("false", False, "0", 0)
        except Exception:  # noqa: BLE001
            return "", True

    def _ask_export(self, rows: list[dict]) -> tuple[str, bool] | None:
        u = self.lib.items_usage([r["id"] for r in rows])
        folder, tree = self._export_state()
        d = _ExportDialog(f"导出 {len(rows)} 条作品（{u['files']} 个文件，共 {fmt_bytes(u['bytes'])}）", folder, tree, self)
        try:
            if d.exec() != QDialog.Accepted:
                return None
            return d.folder.text().strip(), d.cb_tree.isChecked()
        finally:
            d.deleteLater()

    def export_selected(self, rows: list[dict] | None = None, dest: str | None = None,
                        keep_tree: bool | None = None) -> bool:
        """「导出到文件夹…」.  ``dest`` / ``keep_tree`` given (tests / programmatic): no dialog."""
        rows = [r for r in (self.selected() if rows is None else rows) if r]
        if not rows or self._op is not None or self._shut:
            return False
        if dest is None:
            ans = self._ask_export(rows)
            if ans is None:
                return False
            dest, keep_tree = ans
        keep_tree = True if keep_tree is None else bool(keep_tree)
        dest = os.path.normpath(os.path.abspath(dest))
        out = self._out_dir()
        if out and inside(dest, out):
            self._flash("导出目录不能放在下载目录里面（会被当成新下载重复索引），请换一个文件夹", 8000)
            return False
        try:
            st = self._ui_settings()
            st.setValue("library/export_dir", dest)
            st.setValue("library/export_tree", bool(keep_tree))
            st.sync()
        except Exception:  # noqa: BLE001
            pass
        ids = [int(r["id"]) for r in rows]
        lib = self.lib
        return self._start_op("export", lambda stop, report: export_posts(lib, ids, dest, keep_tree, stop, report),
                              f"正在导出 {len(ids)} 条作品…")

    # ------------------------------------------------------------------ 收藏不怕丢 (v0.13): 导出 / 导入
    def _ask_userdata_path(self, save: bool) -> str | None:
        """The file to export to / import from (None = cancelled; tests replace this method)."""
        from ..core import userdata

        try:
            folder = str(self._ui_settings().value("library/userdata_dir") or "")
        except Exception:  # noqa: BLE001
            folder = ""
        if save:
            name = f"收藏与标签-{time.strftime('%Y%m%d')}.json"
            path, _f = QFileDialog.getSaveFileName(self, "导出收藏与标签",
                                                   os.path.join(folder or os.path.expanduser("~"), name), UD_FILTER)
        else:
            snaps = userdata.snapshot_dir()
            start = folder or (str(snaps) if snaps.is_dir() else os.path.expanduser("~"))
            path, _f = QFileDialog.getOpenFileName(self, "导入收藏与标签（可以选每天的快照）", start, UD_FILTER)
        return os.path.normpath(path) if path else None

    def _remember_userdata_dir(self, path: str) -> None:
        try:
            st = self._ui_settings()
            st.setValue("library/userdata_dir", os.path.dirname(path))
            st.sync()
        except Exception:  # noqa: BLE001
            pass

    def export_userdata(self, path: str | None = None) -> bool:
        """整理 →「导出收藏与标签…」: ★ / 标签 / 「新」 / 下载时间 of every post that has one, to a file
        (``core.userdata``).  ``path`` (tests): no question."""
        from ..core import userdata

        if self._shut:
            return False
        if path is None:
            path = self._ask_userdata_path(save=True)
            if not path:
                return False
        try:
            c = userdata.export(self.lib, path, root=self._out_dir())
        except Exception as e:  # noqa: BLE001 - a full drive, a locked database ...
            self._flash(f"导出失败：{e}", 8000)
            return False
        if not c["posts"]:
            self._flash(UD_NOTHING, 5000)              # (nothing was written)
            return False
        self._remember_userdata_dir(path)
        self._flash(f"已导出 {c['posts']} 个作品的收藏 / 标签 / 新（★ {c['favorites']}，有标签 {c['tagged']}，"
                    f"新 {c['new']}）到 {path}", 10000, tip=path)
        return True

    def import_userdata(self, path: str | None = None, confirm: bool = True) -> bool:
        """整理 →「导入…」: put back what an export / a daily snapshot holds - only adds (★ on, tags added, 「新」 on,
        the earlier 下载时间).  The background indexer is paused meanwhile.  Returns True when the import started."""
        from ..core import userdata

        if self._shut or self._op is not None:
            if self._op is not None:
                self._flash(BUSY_OP)
            return False
        if path is None:
            path = self._ask_userdata_path(save=False)
            if not path:
                return False
        try:
            data = userdata.load(path)
        except userdata.UserDataError as e:
            self._flash(f"导入失败：{e}", 8000)
            return False
        n = userdata.counts(data)["posts"]
        name = os.path.basename(path)
        if confirm and not self._confirm("导入收藏与标签", UD_ASK.format(name=name, n=n)):
            return False
        self._remember_userdata_dir(path)
        idx = self._indexer() if callable(self._indexer) else None
        if idx is not None and not idx.paused:
            idx.pause()
            self._paused_indexer = idx
        lib = self.lib
        self._ud_source = f"「{name}」"
        return self._start_op("ud_import", lambda stop, report: userdata.apply(lib, data),
                              f"正在导入 {n} 个作品的收藏 / 标签 / 新…")

    def _resume_indexer(self) -> None:
        idx, self._paused_indexer = self._paused_indexer, None
        if idx is not None:
            try:
                idx.resume()
            except Exception:  # noqa: BLE001
                pass

    def _start_op(self, kind: str, fn, text: str) -> bool:
        """Run ``fn(stop, report)`` in a parentless :class:`OpWorker` (released in ``_op_done`` / ``shutdown``)."""
        lib = self.lib

        def run(stop, report):
            try:
                return fn(stop, report)
            finally:
                lib.close()                          # this worker thread's own sqlite connection

        w = OpWorker(run)
        self._op, self._op_kind = w, kind
        w.progress.connect(self._op_progress)
        w.done.connect(self._op_done)
        steps = 0 if kind == "ud_import" else OP_STEPS     # (an import is one transaction: no steps, no 「取消」)
        self.op_progress.setRange(0, steps)
        self.op_progress.setValue(0)
        self.op_progress.setVisible(True)
        self.btn_cancel_op.setEnabled(bool(steps))
        self.btn_cancel_op.setVisible(bool(steps))
        self.hint.setToolTip("")
        self.hint.setText(text)
        self.hint.setVisible(True)
        self._update_buttons()
        w.start()
        return True

    @property
    def op_running(self) -> bool:
        return self._op is not None

    def wait_op(self, timeout: float = 30.0) -> bool:
        """Process events until the export / delete finished (tests).  True when none is running."""
        import time
        from PySide6.QtWidgets import QApplication

        t0 = time.monotonic()
        while self._op is not None and time.monotonic() - t0 < timeout:
            QApplication.processEvents()
            time.sleep(0.005)
        return self._op is None

    def cancel_op(self) -> None:
        if self._op is not None:
            self._op.cancel()
            self.btn_cancel_op.setEnabled(False)
            self.hint.setText("正在取消…")

    def _op_progress(self, done: int, total: int, name: str) -> None:
        if self._shut or self._op is None or self.sender() is not self._op:
            return
        total = max(1, total)
        self.op_progress.setValue(int(OP_STEPS * min(done, total) / total))
        if self._op_kind == "export":
            text = f"正在导出… {fmt_bytes(done)} / {fmt_bytes(total)}"
        else:
            text = f"正在移到回收站… {min(done, total)} / {total} 个文件"
        self.hint.setText(text + (f"：{name}" if name else ""))

    def _reset_op_ui(self) -> None:
        self.op_progress.setVisible(False)
        self.btn_cancel_op.setVisible(False)
        self._update_buttons()

    def _op_done(self, result, error) -> None:
        t, kind = self._op, self._op_kind
        self._op = None
        if t is not None:
            release(t)                               # ``done`` is its last statement: deleted once finished
        self.last_op = (kind, result, error)
        if kind == "ud_import":
            self._resume_indexer()                   # (also when the window closed meanwhile)
        if self._shut:
            return
        self._reset_op_ui()
        if kind == "ud_import":
            from ..core import userdata

            self._flash(f"导入失败：{error}" if error else userdata.summary(result, getattr(self, "_ud_source", "")), 0)
            self._sync_new_count()
            self.new_changed.emit()                  # (the 订阅 window's 「新」 counts follow)
        elif error:
            self._flash(("导出失败：" if kind == "export" else "删除失败：") + str(error), 0)
        elif kind == "export":
            self._flash(*self._export_message(result))
        else:
            self._flash(*self._delete_message(result))
        self.refresh(keep=True)

    @staticmethod
    def _failures_tip(failed: list) -> str:
        lines = [f"{os.path.basename(p) or p} — {why}" for p, why in failed[:30]]
        if len(failed) > 30:
            lines.append(f"…另有 {len(failed) - 30} 个")
        return "\n".join(lines)

    def _delete_message(self, r: dict) -> tuple[str, int, str]:
        head = "已取消。" if r.get("cancelled") else ""
        text = f"{head}已移到回收站：{r['posts']} 条作品 · {r['files']} 个文件（{fmt_bytes(r['bytes'])}）"
        if r.get("captions"):
            text += f" · {r['captions']} 个文案"
        failed = r.get("failed") or []
        if failed:
            text += f"；{len(failed)} 个文件未能移到回收站，仍在原处（悬停查看原因）"
        if r.get("kept_lost"):
            text += KEPT_LOST.format(n=r["kept_lost"])
        return text, 0, self._failures_tip(failed)

    def _export_message(self, r: dict) -> tuple[str, int, str]:
        head = "导出已取消：" if r.get("cancelled") else "导出完成："
        text = f"{head}复制 {r['copied']} 个文件（{fmt_bytes(r['bytes'])}）到 {r['dest']}"
        if r.get("skipped"):
            text += f"，跳过 {r['skipped']} 个已存在的相同文件"
        failed = r.get("failed") or []
        if failed:
            text += f"；{len(failed)} 个失败（悬停查看原因）"
        return text, 0, self._failures_tip(failed)

    def _context_menu(self, view: QAbstractItemView, pos) -> None:
        idx = view.indexAt(pos)
        if idx.isValid() and not view.selectionModel().isSelected(idx) and view is self.grid:
            view.setCurrentIndex(idx)
        elif idx.isValid() and view is self.table and not view.selectionModel().isRowSelected(idx.row(), QModelIndex()):
            self.table.selectRow(idx.row())
        m = self.build_menu(self.selected())
        m.exec(view.viewport().mapToGlobal(pos))
        m.deleteLater()

    def _restore_hint(self) -> None:
        self.hint.setVisible(False)
        self.hint.setText("")
        try:
            self._update_hint(self.lib.stats())
        except Exception:  # noqa: BLE001
            pass

    def rebuild(self) -> None:
        """重建索引: scan the download directory in a worker thread."""
        if self._scan is not None:
            return
        root = self._out_dir()
        if not os.path.isdir(root):
            self.hint.setText(f"下载目录不存在：{root}")
            self.hint.setVisible(True)
            return
        self.btn_rebuild.setEnabled(False)
        self.progress.setVisible(True)
        self.hint.setText("正在扫描下载目录…")
        self.hint.setVisible(True)
        self._scan = _ScanThread(self.lib, root, skip=_called(self._bt_dirs))    # no Qt parent: never waited for
        self._scan.progress.connect(self._scan_progress)
        self._scan.done.connect(self._scan_done)
        self._scan.start()

    def _scan_progress(self, n: int, path: str) -> None:
        self.hint.setText(f"正在扫描… 已检查 {n} 个文件" + (f"：{os.path.basename(path)}" if path else ""))

    def _scan_done(self, result: dict) -> None:
        t = self._scan
        self._scan = None
        if t is not None:
            release(t)                              # ``done`` is its last statement: deleted once finished
        if self._shut:
            return
        self.progress.setVisible(False)
        self.btn_rebuild.setEnabled(True)
        if "error" in result:
            self.hint.setText(f"扫描失败：{result['error']}")
        else:
            self.hint.setText(rebuild_summary(result))
        self.hint.setVisible(True)
        self.refresh()                  # its result also refills the platform / author combos
        self.hint.setVisible(True)      # refresh() may hide the no-index hint; keep the result line visible

    # ------------------------------------------------------------------ lifetime
    def shutdown(self) -> None:
        """Stop everything that runs for this window - idempotent, never blocks, safe before ``deleteLater``.

        Every close path ends here (``closeEvent`` for × / 「关闭」 / the application quitting, ``done`` for
        Esc / ``reject`` / ``accept``), and the main window may call it directly.  Threads are not waited
        for: the thumbnail worker is stopped (a running ffmpeg is killed), the scan is cancelled, the query
        threads are disconnected, and each is handed to :func:`qthreads.release` to be deleted once it has
        finished - so a thread that is still busy can never be destroyed with the dialog (v0.7.0 aborted
        the process with "QThread: Destroyed while thread is still running")."""
        if self._shut:
            return
        self._shut = True
        self._poll.stop()
        self._search_timer.stop()
        self._release_grid(place=False)
        self._save_ui_state()
        v, self._viewer = self._viewer, None        # 大图浏览 goes with its library window
        if v is not None:
            v.shutdown()
            v.close()
            v.deleteLater()
        for name in ("_dups", "_deleted_dlg", "_organize_dlg"):
            d = getattr(self, name)
            setattr(self, name, None)
            if d is not None:
                d.close()
                d.deleteLater()
        self.grid_model.cancel_previews()
        self.loader.shutdown()
        t, self._scan = self._scan, None
        if t is not None:
            t.cancel()
            disconnect_all(t.progress, t.done)
            release(t)
        self._query_queue.close()
        op, self._op = self._op, None               # export / delete: cancelled, never waited for
        if op is not None:
            op.cancel()
            disconnect_all(op.progress, op.done)
            idx, self._paused_indexer = self._paused_indexer, None
            if idx is not None:
                # (an import runs to its end in one transaction: the indexer goes on once it has)
                op.finished.connect(lambda idx=idx: idx.resume())
                try:
                    if not op.isRunning():
                        idx.resume()
                except RuntimeError:
                    idx.resume()
            release(op)

    def done(self, r: int) -> None:  # noqa: N802 - QDialog override (reject / accept / Esc end here)
        self.shutdown()
        super().done(r)

    def closeEvent(self, e) -> None:  # noqa: N802
        self.shutdown()
        super().closeEvent(e)

    def showEvent(self, e) -> None:  # noqa: N802
        super().showEvent(e)
        if self._shut:                              # shown again after a close: resume polling / thumbnails
            self._shut = False
            self._query_queue.reopen()
            self._reset_op_ui()
            self._poll.start()
            self.refresh()


# ====================================================================== 一键恢复 (v0.13)
