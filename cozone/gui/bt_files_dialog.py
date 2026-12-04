"""选择要下载的文件 (v0.14): the file list of a torrent as a tri-state tree.

* shown before a multi-file .torrent is added (``Settings.bt_pick_files``; 「以后直接全部下载」 turns it off),
  and from a BT task's 「选择文件…」 once its metadata is known (the choice goes through ``Scheduler.restart``);
* names as the files will be written (``torrent_meta.safe_layout``; pad files and links are never created, so they are
  not listed), sizes, and - when the task has a resume file - how much of each file is there already;
* a filter box; 全选 / 全不选 / 只要视频 / 反选 act on the files the filter shows;
* the footer: 「已选 5 / 12 个文件，23.4 GB · 下载目录所在磁盘剩余 120 GB（保留 2 GB）」, in the warning colour
  when the rest does not fit (保留空间 + 1 GB, as the engine checks).

The selection is ``TaskOptions.bt['files']``: indices into ``TorrentInfo.files``, None = every file.

Helpers for the other BT windows: :func:`stored_torrent_path` (no folder is created), :func:`torrent_info_of` (the
stored .torrent, else the info dict of the resume file), :func:`file_progress` (from a libtorrent resume file).
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from PySide6.QtCore import QAbstractItemModel, QEvent, QModelIndex, QObject, QSortFilterProxyModel, Qt
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QDialog, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
                               QPushButton, QTreeView, QVBoxLayout)

from ..core import torrent_meta as TM
from ..core.task_state import GB, free_space, size_text
from . import icons
from .app import ui_color
from .guards import settle_default
from .studio.widgets import polish_studio_dialog, style_dialog_buttons

COLUMNS = ("名称", "大小", "进度")
VIDEO_EXTS = frozenset({".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".webm", ".m4v", ".ts", ".m2ts", ".mts",
                        ".mpg", ".mpeg", ".rmvb", ".rm", ".3gp", ".vob", ".ogv", ".f4v", ".divx"})
DISK_MARGIN = GB                         # the engine wants 保留空间 + 1 GB free on top of what is left to write
MAX_RESUME_BYTES = 8 * 1024 * 1024
TITLE = "选择要下载的文件"
OK_ADD, OK_SAVE = "开始下载", "保存选择"
ALL_NEXT_TIME = "以后直接全部下载（不再弹出这个窗口，可在「设置 → BT 下载」里改回来）"
BULK_TIP = "有筛选时只作用于筛选出来的文件"
NOTHING = "还没有选文件"
NO_ROOM = "：放不下（还要写 {need}，含 1 GB 余量），请少选一些文件或腾出空间"
# characters a name must never show raw (direction overrides could disguise an .exe, control and zero-width
# characters; ZWNJ / ZWJ stay: emoji and many scripts need them)
_HIDDEN_CHARS = re.compile("[\u0000-\u001f\u007f-\u009f\u061c\u200b\u200e\u200f\u202a-\u202e\u2060-\u2069\ufeff]")


def display_name(name: str) -> str:
    """A file / folder name as it may be shown: direction overrides, control and zero-width characters as '�'."""
    return _HIDDEN_CHARS.sub("�", str(name or ""))


# ====================================================================== torrents on disk
def stored_torrent_path(ident: str) -> Optional[Path]:
    """``%APPDATA%\\COZONE\\bt\\torrents\\<ident>.torrent`` (``torrent_meta.torrent_path`` without creating
    the folder); None for a bad ident."""
    from ..core.settings import app_dir

    if not TM.is_ident(ident):
        return None
    return app_dir() / TM.BT_APP_DIR / TM.TORRENTS_DIR / f"{ident}.torrent"


def resume_file(ident: str) -> Optional[Path]:
    from ..core.settings import app_dir

    if not TM.is_ident(ident):
        return None
    return app_dir() / TM.BT_APP_DIR / TM.RESUME_DIR / f"{ident}.fastresume"


_INFO_CACHE: dict = {}


def load_torrent(path) -> TM.TorrentInfo:
    """``torrent_meta.read_torrent`` of a file, remembered while the file is unchanged (the preview asks often)."""
    p = Path(path)
    st = p.stat()
    key = (os.path.normcase(str(p)), st.st_mtime_ns, st.st_size)
    hit = _INFO_CACHE.get(key)
    if hit is None:
        hit = TM.read_torrent(p)
        if len(_INFO_CACHE) >= 16:          # (a big torrent's file list takes a few MB)
            _INFO_CACHE.clear()
        _INFO_CACHE[key] = hit
    return hit


def torrent_info_of(ident: str, torrent: str = "") -> Optional[TM.TorrentInfo]:
    """The metadata of the torrent ``ident``: the .torrent the task names (``torrent``), the stored one, else the info
    dict a resume file keeps; None when none is known (a magnet before its metadata arrived) or readable."""
    for cand in (torrent, stored_torrent_path(ident)):
        try:
            if cand and Path(cand).is_file():
                info = load_torrent(cand)
                if not ident or info.ident == ident:
                    return info
        except (OSError, TM.TorrentError, ValueError):
            continue
    res = resume_file(ident)
    try:
        if res is None or not res.is_file() or res.stat().st_size > MAX_RESUME_BYTES:
            return None
        d = TM.bdecode(res.read_bytes())
        raw = d.get(b"info") if isinstance(d, dict) else None
        if not isinstance(raw, dict):
            return None
        info = TM.read_torrent(TM.bencode({b"info": raw}))
        return info if info.ident == ident else None
    except (OSError, ValueError, TypeError):
        return None


def file_progress(info: TM.TorrentInfo, resume) -> Optional[list]:
    """Per file of ``info`` the share already downloaded (0..1), from the ``pieces`` flags of a libtorrent resume file
    (bit 0 = have the piece); None when there is none or it does not match the torrent."""
    try:
        p = Path(resume)
        if not p.is_file() or p.stat().st_size > MAX_RESUME_BYTES:
            return None
        d = TM.bdecode(p.read_bytes())
    except (OSError, ValueError, TypeError):
        return None
    pieces = d.get(b"pieces") if isinstance(d, dict) else None
    plen = int(info.piece_length or 0)
    if not isinstance(pieces, bytes) or plen <= 0:
        return None
    v2_only = not info.btih
    spans, off = [], 0
    for f in info.files:
        start = -(-off // plen) * plen if v2_only else off       # (v2: every file starts at a piece)
        spans.append((start, int(f.size)))
        off = start + int(f.size)
    if len(pieces) != max(1, -(-off // plen)):
        return None
    prefix = [0]
    for b in pieces:
        prefix.append(prefix[-1] + (b & 1))
    out = []
    for start, size in spans:
        if size <= 0:
            out.append(1.0)
            continue
        a, b = start // plen, (start + size - 1) // plen
        out.append((prefix[b + 1] - prefix[a]) / (b - a + 1))
    return out


def _ext(name: str) -> str:
    return os.path.splitext(name)[1].lower()


# ====================================================================== the tree model
class _Node:
    __slots__ = ("name", "parent", "children", "row", "index", "size", "checked", "done", "nfiles", "nchecked",
                 "sel", "left", "known", "kids", "path")

    def __init__(self, name: str, parent=None, index: int = -1, size: int = 0):
        self.name = name
        self.parent = parent
        self.children: list = []
        self.row = 0
        self.index = index                   # TorrentInfo.files index; -1 = a folder
        self.size = int(size)
        self.checked = True
        self.done: Optional[float] = None    # share downloaded (a file), or bytes known done (a folder)
        self.nfiles = self.nchecked = 0
        self.sel = self.left = self.known = 0
        self.kids: Optional[dict] = None if index >= 0 else {}
        self.path = ""                       # lower-case "a/b/c" of a file (the filter)

    @property
    def is_file(self) -> bool:
        return self.index >= 0


class FileTreeModel(QAbstractItemModel):
    """The files of a torrent below their folders: check boxes (folders tri-state, from their files), sizes and the
    share downloaded.  Checking a folder checks every file below it."""

    def __init__(self, info: TM.TorrentInfo, names: list, selected=None, progress=None, parent=None):
        super().__init__(parent)
        self.root = _Node("")
        self.files: list[_Node] = []
        chosen = None if selected is None else {int(i) for i in selected}
        for i, f in enumerate(info.files):
            parts = names[i] if i < len(names) else None
            if not parts:
                continue                     # a pad file / link: never created, never listed
            node = self.root
            for comp in parts[:-1]:
                sub = node.kids.get(comp)
                if sub is None:
                    sub = _Node(comp, node)
                    sub.row = len(node.children)
                    node.children.append(sub)
                    node.kids[comp] = sub
                node = sub
            leaf = _Node(parts[-1], node, i, f.size)
            leaf.row = len(node.children)
            leaf.checked = chosen is None or i in chosen
            leaf.path = "/".join(parts).lower()
            if progress is not None and i < len(progress) and progress[i] is not None:
                leaf.done = max(0.0, min(1.0, float(progress[i])))
            node.children.append(leaf)
            self.files.append(leaf)
        self._refresh_all()

    # ---------------------------------------------------------------- aggregates
    @staticmethod
    def _sum(node: _Node) -> None:
        if node.is_file:
            return
        node.nfiles = node.nchecked = node.size = node.sel = node.left = node.known = 0
        done = 0.0
        for c in node.children:
            if c.is_file:
                node.nfiles += 1
                node.size += c.size
                if c.done is not None:
                    node.known += c.size
                    done += c.size * c.done
                if c.checked:
                    node.nchecked += 1
                    node.sel += c.size
                    node.left += c.size * (1.0 - (c.done or 0.0))
            else:
                node.nfiles += c.nfiles
                node.nchecked += c.nchecked
                node.size += c.size
                node.sel += c.sel
                node.left += c.left
                node.known += c.known
                done += c.done or 0.0
        node.done = done

    def _refresh_all(self) -> None:
        order: list = []
        stack = [self.root]
        while stack:
            n = stack.pop()
            if not n.is_file:
                order.append(n)
                stack.extend(c for c in n.children if not c.is_file)
        for n in reversed(order):            # children before their parents
            self._sum(n)

    def _ancestors(self, node: _Node):
        p = node.parent
        while p is not None:
            yield p
            p = p.parent

    def _folders(self, node: _Node) -> list:
        out, stack = [], [node]
        while stack:
            n = stack.pop()
            if not n.is_file:
                out.append(n)
                stack.extend(c for c in n.children if not c.is_file)
        return out

    def _emit_children(self, folders) -> None:
        last = len(COLUMNS) - 1
        for f in folders:
            if f.children:
                parent = QModelIndex() if f is self.root else self.createIndex(f.row, 0, f)
                self.dataChanged.emit(self.index(0, 0, parent), self.index(len(f.children) - 1, last, parent))

    def _emit_node(self, node: _Node) -> None:
        if node is self.root:
            return
        self.dataChanged.emit(self.createIndex(node.row, 0, node), self.createIndex(node.row, len(COLUMNS) - 1, node))

    # ---------------------------------------------------------------- Qt API
    def _node(self, index: QModelIndex) -> _Node:
        return index.internalPointer() if index.isValid() else self.root

    def index(self, row, column, parent=QModelIndex()):  # noqa: B008 - Qt's own signature
        node = self._node(parent)
        if node.is_file or not (0 <= row < len(node.children)) or not (0 <= column < len(COLUMNS)):
            return QModelIndex()
        return self.createIndex(row, column, node.children[row])

    def parent(self, index=QModelIndex()):  # noqa: B008
        if not index.isValid():
            return QModelIndex()
        p = index.internalPointer().parent
        if p is None or p is self.root:
            return QModelIndex()
        return self.createIndex(p.row, 0, p)

    def rowCount(self, parent=QModelIndex()):  # noqa: B008, N802
        if parent.isValid() and parent.column() > 0:
            return 0
        node = self._node(parent)
        return 0 if node.is_file else len(node.children)

    def columnCount(self, parent=QModelIndex()):  # noqa: B008, N802
        return len(COLUMNS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):  # noqa: N802
        if orientation == Qt.Horizontal and role == Qt.DisplayRole and 0 <= section < len(COLUMNS):
            return COLUMNS[section]
        return None

    def flags(self, index):
        if not index.isValid():
            return Qt.NoItemFlags
        f = Qt.ItemIsEnabled | Qt.ItemIsSelectable
        if index.column() == 0:
            f |= Qt.ItemIsUserCheckable
            if not index.internalPointer().is_file:
                f |= Qt.ItemIsAutoTristate
        return f

    def check_state(self, node: _Node):
        if node.is_file:
            return Qt.Checked if node.checked else Qt.Unchecked
        if node.nchecked <= 0:
            return Qt.Unchecked
        return Qt.Checked if node.nchecked >= node.nfiles else Qt.PartiallyChecked

    def _progress(self, node: _Node) -> str:
        if node.is_file:
            return "" if node.done is None else f"{int(node.done * 100)}%"
        if not node.known:
            return ""
        return f"{int(100 * (node.done or 0.0) / node.known)}%"

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        node: _Node = index.internalPointer()
        c = index.column()
        if role == Qt.DisplayRole:
            if c == 0:
                return display_name(node.name)
            if c == 1:
                return size_text(node.size)
            return self._progress(node)
        if role == Qt.CheckStateRole and c == 0:
            return self.check_state(node)
        if role == Qt.ToolTipRole and c == 0:
            if node.is_file:
                return display_name("\\".join(self.parts_of(node)))
            return f"{display_name(node.name)}：{node.nchecked} / {node.nfiles} 个文件"
        if role == Qt.TextAlignmentRole and c > 0:
            return int(Qt.AlignRight | Qt.AlignVCenter)
        return None

    def parts_of(self, node: _Node) -> list:
        out = []
        while node is not None and node is not self.root:
            out.append(node.name)
            node = node.parent
        return out[::-1]

    def setData(self, index, value, role=Qt.EditRole):  # noqa: N802
        if role != Qt.CheckStateRole or not index.isValid() or index.column() != 0:
            return False
        try:
            on = Qt.CheckState(value) == Qt.Checked
        except (TypeError, ValueError):
            on = bool(value)
        self.set_checked(index.internalPointer(), on)
        return True

    # ---------------------------------------------------------------- checking
    def set_checked(self, node: _Node, on: bool) -> None:
        """Check / uncheck a file, or every file below a folder."""
        if node.is_file:
            if node.checked == on:
                return
            node.checked = on
            changed_folders = []
        else:
            changed_folders = self._folders(node)
            for f in changed_folders:
                for c in f.children:
                    if c.is_file:
                        c.checked = on
            for f in reversed(changed_folders):
                self._sum(f)
        for a in self._ancestors(node):
            self._sum(a)
        self._emit_node(node)
        self._emit_children(changed_folders)
        for a in self._ancestors(node):
            self._emit_node(a)

    def apply(self, fn: Callable[[_Node], Optional[bool]]) -> None:
        """``fn(file)`` -> True / False (checked or not) / None (leave it), for every file; then one refresh."""
        changed = False
        for f in self.files:
            v = fn(f)
            if v is not None and bool(v) != f.checked:
                f.checked = bool(v)
                changed = True
        if changed:
            self._refresh_all()
            self._emit_children(self._folders(self.root))

    def selection(self) -> Optional[list]:
        """Indices of the checked files (sorted); None when every listed file is checked."""
        if all(f.checked for f in self.files):
            return None
        return sorted(f.index for f in self.files if f.checked)

    @property
    def totals(self) -> tuple[int, int, int, float]:
        """(checked files, listed files, checked bytes, checked bytes still to download)."""
        r = self.root
        return r.nchecked, r.nfiles, r.sel, r.left


class _Filter(QSortFilterProxyModel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setRecursiveFilteringEnabled(True)
        if hasattr(self, "setAutoAcceptChildRows"):
            self.setAutoAcceptChildRows(True)        # (a folder that matches shows all it holds)
        self.setFilterCaseSensitivity(Qt.CaseInsensitive)
        self.setFilterKeyColumn(0)
        self.setDynamicSortFilter(False)             # (the names never change; check states do, often)


def layout_names(info: TM.TorrentInfo, root: str, ident: str) -> tuple[list, str]:
    """``(names, problem)``: per file the path components it is written to (None: never created), from
    ``torrent_meta.safe_layout``; ``problem`` when the torrent is refused."""
    try:
        inc = TM.incomplete_dir(root, ident) if TM.is_ident(ident) else os.path.join(root, TM.INCOMPLETE_DIR)
        lay = TM.safe_layout(info, root, inc)
    except Exception as e:  # noqa: BLE001 - shown as the torrent's names then
        return ([list(f.path) if not f.pad else None for f in info.files],
                f"无法确定文件的保存位置（{type(e).__name__}）")
    problem = str(lay.problem or "")
    names = []
    for i, f in enumerate(info.files):
        p = lay.paths[i] if i < len(lay.paths) else None
        if p:
            names.append([c for c in re.split(r"[\\/]", p) if c])
        elif problem and not f.pad and "l" not in (f.attr or ""):
            names.append([str(c) for c in f.path] or ["_"])   # (a refused torrent is listed as it names its files)
        else:
            names.append(None)
    return names, problem


def _same_drive(a: str, b: str) -> bool:
    try:
        return os.path.splitdrive(os.path.abspath(a))[0].lower() == os.path.splitdrive(os.path.abspath(b))[0].lower()
    except (TypeError, ValueError):
        return False


@dataclass
class Pick:
    files: Optional[list]                    # TaskOptions.bt['files']: indices, None = every file
    all_next_time: bool = False              # 「以后直接全部下载」 was ticked


class _ReturnToTree(QObject):
    """v0.16: Enter in the filter box moves the focus to the file list - it never reaches 「开始下载」 (the user was
    typing a filter, not deciding).  Esc in a box with text empties it first (as 已下载内容's search): only Esc in an
    empty box closes the window (a dropped .torrent is then not added)."""

    def __init__(self, box: QLineEdit, tree: QTreeView):
        super().__init__(box)                   # (the box is the Qt parent: no Python reference back to it)
        self._tree = tree

    def eventFilter(self, obj, ev):  # noqa: N802 - Qt override
        if (ev.type() == QEvent.KeyPress and ev.key() == Qt.Key_Escape and ev.modifiers() == Qt.NoModifier
                and isinstance(obj, QLineEdit) and obj.text()):
            obj.clear()
            return True
        if ev.type() == QEvent.KeyPress and ev.key() in (Qt.Key_Return, Qt.Key_Enter):
            tree = self._tree
            tree.setFocus()
            if not tree.currentIndex().isValid() and tree.model() is not None and tree.model().rowCount() > 0:
                tree.setCurrentIndex(tree.model().index(0, 0))
            return True
        return False


class BtFilesDialog(QDialog):
    """The file tree of one torrent (module docstring).  ``free_space_fn(path) -> (free, total) | None`` and
    ``reserve`` (bytes) give the footer; ``ask_all`` shows 「以后直接全部下载」."""

    def __init__(self, info: TM.TorrentInfo, root: str, *, out_dir: str = "", selected=None, progress=None,
                 reserve: float = 0.0, ask_all: bool = False, ok_text: str = OK_ADD,
                 free_space_fn: Callable = free_space, parent=None):
        super().__init__(parent)
        self.info = info
        self.root = str(root or "")
        self.out_dir = str(out_dir or "")
        self.reserve = max(0.0, float(reserve or 0))
        try:
            self.room = free_space_fn(self.root)          # (once: the footer changes with every click)
        except Exception:  # noqa: BLE001 - an unknown drive is no reason to stop
            self.room = None
        names, self.problem = layout_names(info, self.root, info.ident)
        self.setWindowTitle(f"{TITLE} — {display_name(info.name)}")
        self.resize(760, 560)
        self.model = FileTreeModel(info, names, selected=selected, progress=progress, parent=self)
        self.proxy = _Filter(self)
        self.proxy.setSourceModel(self.model)

        n_files, size = self.model.root.nfiles, self.model.root.size
        self.head = QLabel(f"勾选要下载的文件（共 {n_files} 个，{size_text(size)}）。"
                           "没选的文件不下载；已经下了一部分的会保留续传点。")
        self.head.setTextFormat(Qt.PlainText)
        self.head.setProperty("role", "muted")
        self.head.setWordWrap(True)
        self.filter = QLineEdit()
        self.filter.setAccessibleName("筛选文件名")
        self.filter.addAction(icons.icon("search", role="muted"), QLineEdit.LeadingPosition)
        self.filter.setClearButtonEnabled(True)
        self.filter.textChanged.connect(self.set_filter)
        self.btn_all = QPushButton("全选")
        self.btn_none = QPushButton("全不选")
        self.btn_video = QPushButton("只要视频")
        self.btn_invert = QPushButton("反选")
        for b, fn in ((self.btn_all, self.select_all), (self.btn_none, self.select_none),
                      (self.btn_video, self.select_videos), (self.btn_invert, self.invert)):
            b.setToolTip(BULK_TIP)
            b.clicked.connect(lambda _=False, f=fn: f())
        bar = QHBoxLayout()
        bar.addWidget(self.filter, 1)
        for b in (self.btn_all, self.btn_none, self.btn_video, self.btn_invert):
            bar.addWidget(b)

        self.tree = QTreeView()
        self.tree.setModel(self.proxy)
        self.tree.setUniformRowHeights(True)                 # (50 000 rows)
        self.tree.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.tree.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tree.setTextElideMode(Qt.ElideMiddle)
        h = self.tree.header()
        h.setStretchLastSection(False)
        h.setSectionResizeMode(0, QHeaderView.Stretch)
        h.resizeSection(1, 96)
        h.resizeSection(2, 64)
        if self.model.root.children:
            self.tree.expand(self.proxy.index(0, 0))

        self.footer = QLabel("")
        self.footer.setWordWrap(True)
        self.cb_all = QCheckBox(ALL_NEXT_TIME)
        self.ask_all = bool(ask_all)
        self.cb_all.setVisible(self.ask_all)
        self.ok = QPushButton(ok_text)
        self.ok.setObjectName("primary")
        self.ok.clicked.connect(self.accept)
        cancel = QPushButton("取消")
        cancel.clicked.connect(self.reject)
        btns = QHBoxLayout()
        # (v0.14 review ux_docs-4: the stretch is the row's own - a hidden check box took it along, and the two buttons
        # shared the whole row)
        btns.addWidget(self.cb_all)
        btns.addStretch(1)
        btns.addWidget(self.ok)
        btns.addWidget(cancel)

        lay = QVBoxLayout(self)
        polish_studio_dialog(self, lay, "选择要下载的种子文件", display_name(info.name))
        lay.addWidget(self.head)
        lay.addLayout(bar)
        lay.addWidget(self.tree, 1)
        lay.addWidget(self.footer)
        lay.addLayout(btns)
        style_dialog_buttons(
            primary=(self.ok,),
            pill=(self.btn_all, self.btn_none, self.btn_video, self.btn_invert, cancel),
        )
        self.model.dataChanged.connect(lambda *_: self.update_footer())
        self.update_footer()
        # v0.16: Enter = 「开始下载」 (the one default button), never 「全选」; in the filter box it moves to the list
        settle_default(self, self.ok)
        self._filter_keys = _ReturnToTree(self.filter, self.tree)
        self.filter.installEventFilter(self._filter_keys)

    # ---------------------------------------------------------------- filter / bulk
    def set_filter(self, text: str) -> None:
        self.proxy.setFilterFixedString(str(text or "").strip())
        if self.model.root.children:
            self.tree.expand(self.proxy.index(0, 0))

    def _shown(self, f: _Node) -> bool:
        needle = self.filter.text().strip().lower()
        return not needle or any(needle in p.lower() for p in self.model.parts_of(f))

    def select_all(self) -> None:
        self.model.apply(lambda f: True if self._shown(f) else None)

    def select_none(self) -> None:
        self.model.apply(lambda f: False if self._shown(f) else None)

    def select_videos(self) -> None:
        self.model.apply(lambda f: (_ext(f.name) in VIDEO_EXTS) if self._shown(f) else None)

    def invert(self) -> None:
        self.model.apply(lambda f: (not f.checked) if self._shown(f) else None)

    # ---------------------------------------------------------------- footer
    def update_footer(self) -> None:
        k, n, sel, left = self.model.totals
        text = f"已选 {k} / {n} 个文件，{size_text(sel)}"
        warn = False
        if k <= 0:
            text = f"{NOTHING}（共 {n} 个文件）"
        else:
            same = not self.out_dir or _same_drive(self.root, self.out_dir)
            where = "下载目录所在磁盘" if same else "保存位置所在磁盘"
            room = self.room
            if room is None:
                text += f" · {where}剩余空间未知"
            else:
                free = float(room[0])
                text += f" · {where}剩余 {size_text(free)}" + (f"（保留 {size_text(self.reserve)}）"
                                                             if self.reserve > 0 else "")
                need = left + DISK_MARGIN
                if need + self.reserve > free:
                    warn = True
                    text += NO_ROOM.format(need=size_text(need))
        if self.problem:
            warn = True
            text += f"\n这个种子不能下载：{self.problem}"
        self.footer.setText(text)
        self.footer.setForegroundRole(QPalette.WindowText)
        pal = self.footer.palette()
        pal.setColor(QPalette.WindowText, ui_color("warn") if warn else self.palette().color(QPalette.WindowText))
        self.footer.setPalette(pal)
        self.warning = warn
        self.ok.setEnabled(k > 0 and not self.problem)

    # ---------------------------------------------------------------- result
    def selection(self) -> Optional[list]:
        return self.model.selection()

    def result_pick(self) -> Pick:
        return Pick(self.selection(), self.ask_all and self.cb_all.isChecked())


def pick_files(parent, info: TM.TorrentInfo, root: str, *, out_dir: str = "", selected=None, progress=None,
               reserve: float = 0.0, ask_all: bool = False, ok_text: str = OK_ADD,
               free_space_fn: Callable = free_space) -> Optional[Pick]:
    """Show :class:`BtFilesDialog`; the choice, None when it was cancelled."""
    dlg = BtFilesDialog(info, root, out_dir=out_dir, selected=selected, progress=progress, reserve=reserve,
                        ask_all=ask_all, ok_text=ok_text, free_space_fn=free_space_fn, parent=parent)
    try:
        ok = dlg.exec() == QDialog.Accepted
        return dlg.result_pick() if ok else None
    finally:
        dlg.deleteLater()


def listed_files(info: TM.TorrentInfo) -> int:
    """Files a torrent writes (no pad files / links)."""
    return sum(1 for f in info.files if not f.pad and "l" not in (f.attr or ""))


__all__ = ["BtFilesDialog", "FileTreeModel", "Pick", "pick_files", "stored_torrent_path", "torrent_info_of",
           "file_progress", "load_torrent", "layout_names", "listed_files", "display_name", "VIDEO_EXTS"]
