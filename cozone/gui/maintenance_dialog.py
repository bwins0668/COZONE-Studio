"""维护: 存储占用 / 清理 / 诊断 in one non-modal dialog.

* 存储占用 - ``Library.usage("platform")`` (falls back to walking the download root when the library has no
  ``usage``), a share bar per platform drawn with the theme's platform colours, click a platform row to see
  its authors, 「打开文件夹」 per row.
* 清理 - ``core.cleanup.scan`` as a checkbox list with sizes, 总可释放, 「清理所选」 runs ``core.cleanup.apply``.
* 诊断 - 「生成诊断包」 runs ``core.diagnostics.build_bundle``; shows the path and what is NOT included.

Every scan / apply / bundle runs in a :class:`_Worker` QThread (``qthreads.FnWorker``); the UI thread
only renders results.  ``wait_idle()`` lets tests pump events until all workers finished.

Lifetime (v0.7.1): the workers have no Qt parent; every close path (×, 「关闭」, Esc, the application
quitting) runs :meth:`MaintenanceDialog.shutdown`, which cancels them and hands them to
``qthreads.release`` instead of waiting - a slow ``os.walk`` over a big download tree can never be
destroyed together with the dialog (that aborted the whole process in v0.7.0).

v0.14: 清理 shows 「BT 未完成的数据」 below the categories once there is any (``engines.bt_storage.list_partials``
over every BT folder): size, the task it belongs to or 「没有对应的任务」; 「打开文件夹」, and 「移到回收站」 for
data no task owns or whose task finished (what a finished torrent leaves in .incomplete is the part of the files that
were deselected after they had started; expanded into files, core/trash; what the bin refused is listed; the empty
.incomplete folder goes as well).  :func:`trash_bt_data` is also the task list's 「删除任务和已下载的数据」.  存储占用
without the library index skips the download dir's ``bt`` folder, as the index does.
"""
from __future__ import annotations

import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Iterable, Optional

from PySide6.QtCore import QObject, QRectF, QTimer, QUrl, Qt, SIGNAL
from PySide6.QtGui import QColor, QDesktopServices, QGuiApplication, QPainter, QPalette
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QDialog, QGroupBox, QHBoxLayout, QHeaderView, QLabel,
                               QMessageBox, QPushButton, QScrollArea, QTableWidget, QTableWidgetItem, QTabWidget,
                               QVBoxLayout, QWidget)

from ..core import cleanup as C
from ..core import diagnostics as D
from ..core import trash
from ..core.health import platform_label
from ..core.library import is_indexable, kind_of, parse_stem
from ..core.models import BT_FOLDER, LONG_PLATFORMS
from .app import ui_color
from .guards import settle_default
from .qthreads import FnWorker, disconnect_all, release

USAGE_COLUMNS = ["名称", "文件数", "作品数", "大小", "占比", "最近下载", ""]
COL_NAME, COL_FILES, COL_POSTS, COL_BYTES, COL_SHARE, COL_LAST, COL_OPEN = range(7)
NOT_INCLUDED = "诊断包不包含：Cookie 值、代理账号密码、完整下载路径和 Windows 用户名；任务链接只保留到作品 / 用户 id。"
# v0.14 BT 未完成的数据
BT_COLUMNS = ["文件夹", "大小", "所属任务", "状态"]
BT_TITLE = "BT 未完成的数据"
BT_HINT = "没下完的 BT 数据在 .incomplete 里，上面的清理不会动它；没有任务或任务已完成的可以在这里移到回收站。"
BT_ORPHAN = "没有对应的任务"
BT_OWNED = "有任务"
BT_OWNED_TIP = "这个任务还在任务列表里：请在任务列表里右键「删除任务和已下载的数据（移到回收站）」"
BT_DONE_TIP = "任务已完成：这里是没选的文件已经下载的部分，可以移到回收站（下载完成的文件不受影响）"
BT_NONE = "没有未完成的 BT 数据"
BT_TRASH_ASK = "把选中的 {n} 份 BT 未完成的数据（{size}）移到回收站吗？下载完成的文件不受影响。"
BT_TRASHED = "已把 {files} 个文件移到回收站"
BT_REFUSED = "；{k} 个文件没能移到回收站（还在原来的位置）"
BT_TABLE_ROWS = 4                       # rows the list shows before it scrolls
BT_HEIGHT = 720                         # the dialog's height while there is BT data (grown for a longer list: _fit_bt)
CLEAN_HEIGHT = 560                      # the dialog's height for the 清理 rows alone (without the BT list)
BT_FRAME = 48                           # px kept free on the screen for the title bar and the frame


# ====================================================================== BT data: safe paths, files, the Recycle Bin
def _norm(p) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(str(p))))


def _inside(path: str, root: str) -> bool:
    """``path`` is strictly below ``root``."""
    a, r = _norm(path), _norm(root)
    try:
        return a != r and os.path.commonpath([a, r]) == r
    except ValueError:                       # another drive
        return False


def _holds(path: str, inner: str) -> bool:
    """``path`` is ``inner`` or one of its parent folders."""
    a, b = _norm(path), _norm(inner)
    try:
        return os.path.commonpath([a, b]) == a
    except ValueError:
        return False


def _is_link(path: str) -> bool:
    try:
        return os.path.islink(path) or bool(getattr(os.path, "isjunction", lambda _p: False)(path))
    except OSError:
        return True


def safe_bt_paths(paths: Iterable, roots: Iterable, keep: Iterable = ()) -> list[str]:
    """The ``paths`` that may be moved to the Recycle Bin as BT data: strictly inside one of the BT ``roots``, never a
    folder that holds one of ``keep`` (the download dir, the app dir), never a link; duplicates and paths inside
    another listed one dropped."""
    roots = [r for r in roots if r]
    keep = [k for k in keep if k]
    out: list[str] = []
    for p in paths or ():
        if not p:
            continue
        ap = os.path.normpath(os.path.abspath(str(p)))
        if not os.path.lexists(ap) or _is_link(ap):
            continue
        if not any(_inside(ap, r) for r in roots) or any(_holds(ap, k) for k in keep):
            continue
        out.append(ap)
    out.sort(key=lambda x: len(x))
    kept: list[str] = []
    for p in out:
        if not any(_norm(p) == _norm(k) or _inside(p, k) for k in kept):
            kept.append(p)
    return kept


def expand_files(paths: Iterable) -> tuple[list[str], list[str]]:
    """``(files, folders)`` below ``paths`` (a file is itself): links / junctions are neither followed nor listed;
    the folders deepest first (they are removed once empty)."""
    files: list[str] = []
    folders: list[str] = []
    for p in paths or ():
        if os.path.isfile(p) and not _is_link(p):
            files.append(p)
            continue
        if not os.path.isdir(p) or _is_link(p):
            continue
        for dirpath, dirnames, filenames in os.walk(p, topdown=True, followlinks=False):
            dirnames[:] = [d for d in dirnames if not _is_link(os.path.join(dirpath, d))]
            folders.append(dirpath)
            for n in filenames:
                f = os.path.join(dirpath, n)
                if not _is_link(f):
                    files.append(f)
    folders.sort(key=lambda d: d.count(os.sep), reverse=True)
    return files, folders


def trash_bt_data(paths: Iterable, stop: Optional[Callable[[], bool]] = None) -> dict:
    """Move the files below ``paths`` (already checked: :func:`safe_bt_paths`) to the Recycle Bin
    (``core.trash.trash_files`` - never a hard delete) and remove the folders that are empty afterwards.  Returns
    trash_files' dict plus ``"files"`` (how many were tried) and ``"folders"`` (empty folders removed)."""
    paths = list(paths or ())                   # (read twice below)
    files, folders = expand_files(paths)
    res = trash.trash_files(files, stop=stop) if files else {"trashed": [], "missing": [], "failed": [],
                                                            "cancelled": False}
    removed = 0
    from ..core.torrent_meta import INCOMPLETE_DIR

    # (and the .incomplete folder that held them once it is empty, as after a finished move)
    above = sorted({os.path.dirname(os.path.abspath(str(p))) for p in paths or ()
                    if os.path.basename(os.path.dirname(os.path.abspath(str(p)))) == INCOMPLETE_DIR})
    for d in folders + above:
        try:
            os.rmdir(d)                     # (only an empty folder: never a file)
            removed += 1
        except OSError:
            pass
    return {**res, "files": len(files), "folders": removed}


def show_refused(parent, failed: list, open_folder: Callable[[str], object]) -> None:
    """The files the Recycle Bin refused (they are where they were), with 「打开文件夹」."""
    lines = [f"{p}：{why}" for p, why in failed[:12]] + ([f"… 等 {len(failed)} 个"] if len(failed) > 12 else [])
    box = QMessageBox(QMessageBox.Warning, "有文件没能移到回收站",
                      f"下面 {len(failed)} 个文件还在原来的位置（没有删除）：\n" + "\n".join(lines),
                      QMessageBox.Close, parent)
    btn = box.addButton("打开文件夹", QMessageBox.ActionRole)
    box.exec()
    if box.clickedButton() is btn and failed:
        open_folder(os.path.dirname(failed[0][0]))


# ====================================================================== worker
_Worker = FnWorker          # ``fn(stop)`` off the GUI thread; ``done(result, error)``; ``cancel()`` flips ``stop()``


# ====================================================================== usage fallback (no Library.usage)
def usage_fallback(root: os.PathLike | str, group_by: str = "platform", platform: Optional[str] = None,
                   limit: int = 200, stop: Optional[Callable[[], bool]] = None) -> list[dict]:
    """``[{"name", "files", "bytes", "posts", "last"}]`` from the folder layout ``root/<platform>/<author>/``
    (same shape as ``Library.usage``).  ``posts`` counts distinct ``<date>_<id>`` stems of media files.
    ``stop()`` is polled per directory: when it returns True the walk ends and the partial result is returned
    (the dialog that asked has been closed)."""
    root = Path(root) if root else None
    if root is None or not root.is_dir():
        return []
    acc: dict[str, dict] = {}
    # (v0.14: <下载目录>\bt holds torrents, never a platform's works - the library index skips it too)
    plats = [p for p in sorted(root.iterdir()) if p.is_dir() and not p.name.startswith(".")
             and p.name.lower() != BT_FOLDER]
    if platform:
        plats = [p for p in plats if p.name == platform]
    for pdir in plats:
        for adir in sorted(pdir.iterdir()):
            if not adir.is_dir() or adir.name.startswith("."):
                continue
            key = pdir.name if group_by == "platform" else adir.name
            e = acc.setdefault(key, {"name": key, "files": 0, "bytes": 0, "posts": 0, "last": 0.0, "_ids": set()})
            for dirpath, dirnames, filenames in os.walk(adir):
                if stop is not None and stop():
                    dirnames[:] = []
                    break
                dirnames[:] = [d for d in dirnames if not d.startswith(".")]
                for n in filenames:
                    if not is_indexable(n) or C.is_part_file(n) or kind_of(n) == "other":
                        continue                    # media only: no DASH temps, no sidecars
                    try:
                        st = os.stat(os.path.join(dirpath, n))
                    except OSError:
                        continue
                    e["files"] += 1
                    e["bytes"] += st.st_size
                    e["last"] = max(e["last"], st.st_mtime)
                    e["_ids"].add((adir.name,) + parse_stem(os.path.splitext(n)[0]))
    out = []
    for e in acc.values():
        e["posts"] = len(e.pop("_ids"))
        out.append(e)
    out.sort(key=lambda d: (-d["bytes"], d["name"]))
    return out[:limit]


def query_usage(lib, root: str, group_by: str, platform: Optional[str] = None,
                stop: Optional[Callable[[], bool]] = None) -> list[dict]:
    fn = getattr(lib, "usage", None) if lib is not None else None
    if callable(fn):
        rows = fn(group_by=group_by, platform=platform, limit=200)
        if rows:
            return [dict(r) for r in rows]
    return usage_fallback(root, group_by, platform, stop=stop)


def _running(w) -> bool:
    try:
        return w is not None and w.isRunning()
    except RuntimeError:                             # the QThread was deleted already
        return False


def _fmt_time(ts) -> str:
    """``Library.usage`` reports ``last`` as the newest post date ``YYYYMMDD`` (a string), the folder-walk
    fallback as a unix mtime; both come out as ``YYYY-MM-DD``."""
    s = str(ts or "").strip()
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:]}"
    try:
        t = float(s or 0)
    except (TypeError, ValueError):
        return ""
    return time.strftime("%Y-%m-%d", time.localtime(t)) if t > 0 else "—"


# ====================================================================== share bar
class ShareBar(QWidget):
    """One horizontal bar split into segments proportional to each entry's bytes."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._data: list[tuple[str, int, QColor]] = []
        self.setMinimumHeight(20)
        self.setMaximumHeight(20)

    def set_data(self, rows: list[tuple[str, int, QColor]]) -> None:
        self._data = [(n, max(0, int(b)), c) for n, b, c in rows]
        tip = "\n".join(f"{n}: {C.human_size(b)}" for n, b, _ in self._data)
        self.setToolTip(tip)
        self.update()

    def paintEvent(self, _ev) -> None:  # noqa: N802 - Qt override
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        p.setPen(self.palette().color(QPalette.Mid))
        p.setBrush(self.palette().color(QPalette.AlternateBase))
        p.drawRoundedRect(r, 4, 4)
        total = sum(b for _, b, _ in self._data)
        if total <= 0:
            p.end()
            return
        x = r.left()
        p.setPen(Qt.NoPen)
        for _n, b, color in self._data:
            w = r.width() * b / total
            if w < 0.5:
                continue
            p.setBrush(color)
            p.drawRect(QRectF(x, r.top(), w, r.height()))
            x += w
        p.end()


def color_for(name: str, index: int, palette: QPalette) -> QColor:
    """Platform brand colour when ``name`` is a platform, else a hue rotation of the highlight colour."""
    c = ui_color(name)
    if c.isValid():
        return c
    base = palette.color(QPalette.Highlight)
    h, s, v, a = base.getHsv()
    return QColor.fromHsv((h + index * 47) % 360, max(90, s), max(120, v), a)


# ====================================================================== dialog
class MaintenanceDialog(QDialog):
    def __init__(self, settings, lib=None, sched=None, parent=None):
        super().__init__(parent)
        self.s = settings
        self.lib = lib
        self.sched = sched
        self.setWindowTitle("维护")
        self.resize(780, CLEAN_HEIGHT)
        if self._bt_data_expected():     # (v0.14: and for the 「BT 未完成的数据」 list below them)
            self.resize(780, self._fit_height(BT_HEIGHT))
        self.setModal(False)
        self.bt_rows: list[dict] = []
        self._workers: list[_Worker] = []
        self._clean_worker: Optional[_Worker] = None    # the 清理 scan / apply that is running (C6)
        self._shut = False                              # shutdown() ran; late results are ignored
        self.plan: Optional[C.CleanupPlan] = None
        self.last_result: Optional[C.CleanupResult] = None
        self.bundle_path: Optional[Path] = None
        self._platform: Optional[str] = None            # None = platform view, else the author view of it
        self.usage_rows: list[dict] = []

        self.tabs = QTabWidget()
        self.tabs.addTab(self._build_storage(), "存储占用")
        self.tabs.addTab(self._build_cleanup(), "清理")
        self.tabs.addTab(self._build_diag(), "诊断")
        close = QPushButton("关闭")
        close.clicked.connect(self.close)
        btns = QHBoxLayout()
        btns.addStretch(1)
        btns.addWidget(close)
        lay = QVBoxLayout(self)
        lay.addWidget(self.tabs, 1)
        lay.addLayout(btns)
        self._clean_fit_timer = QTimer(self)
        self._clean_fit_timer.setSingleShot(True)
        self._clean_fit_timer.timeout.connect(self._fit_cleanup)
        self.tabs.currentChanged.connect(lambda _index: self._clean_fit_timer.start(0))
        settle_default(self, None)            # v0.16: Enter presses no button (it was 「← 返回平台」)
        self.refresh_storage()
        self.rescan()

    # ------------------------------------------------------------------ helpers
    def _run(self, fn: Callable[[Callable[[], bool]], object], on_done: Callable[[object, object], None],
             cleanup: bool = False) -> _Worker:
        """Run ``fn(stop)`` in a parentless worker; ``on_done(result, err)`` on the GUI thread unless the
        dialog was shut down meanwhile.  ``cleanup``: this is the 清理 scan / apply (``apply_selected`` only
        waits for those, not for a slow storage statistic)."""
        w = _Worker(fn)
        self._workers.append(w)
        if cleanup:
            self._clean_worker = w

        def finished(result, err, _w=w):
            try:
                if not self._shut:
                    on_done(result, err)
            finally:
                if _w in self._workers:
                    self._workers.remove(_w)
                if self._clean_worker is _w:
                    self._clean_worker = None
                release(_w)

        QObject.connect(w, SIGNAL("done(PyObject,PyObject)"), self, finished, Qt.QueuedConnection)
        w.start()
        return w

    def busy(self) -> bool:
        return any(_running(w) for w in self._workers)

    def cleanup_busy(self) -> bool:
        """A 清理 scan or apply is running (the storage statistic does not count)."""
        return _running(self._clean_worker)

    def wait_idle(self, timeout: float = 15.0) -> bool:
        """Pump events until every worker has finished and delivered its result (tests)."""
        from PySide6.QtWidgets import QApplication

        t0 = time.monotonic()
        while self._workers and time.monotonic() - t0 < timeout:
            QApplication.processEvents()
            time.sleep(0.01)
        QApplication.processEvents()
        return not self._workers

    def _out_dir(self) -> str:
        return str(getattr(self.s, "out_dir", "") or "")

    # ------------------------------------------------------------------ lifetime
    def shutdown(self) -> None:
        """Cancel the workers and let them go - idempotent, never blocks, safe before ``deleteLater``.  Every
        close path (``closeEvent``, ``done`` for Esc / reject / accept) ends here; the main window may call it
        directly.  Each worker is unparented and deleted when it has finished (``qthreads.release``); its
        result is ignored."""
        if self._shut:
            return
        self._shut = True
        workers, self._workers = list(self._workers), []
        self._clean_worker = None
        for w in workers:
            w.cancel()
            disconnect_all(w.done)
            release(w)

    def done(self, r: int) -> None:  # noqa: N802 - QDialog override (reject / accept / Esc end here)
        self.shutdown()
        super().done(r)

    def closeEvent(self, ev) -> None:  # noqa: N802 - Qt override
        self.shutdown()
        super().closeEvent(ev)

    def showEvent(self, ev) -> None:  # noqa: N802
        super().showEvent(ev)
        if self._shut:                               # shown again after a close: statistics anew
            self._shut = False
            self.refresh_storage()
            self.rescan()

    # ================================================================== 存储占用
    def _build_storage(self) -> QWidget:
        w = QWidget()
        self.usage_tip = QLabel("")
        self.usage_tip.setWordWrap(True)
        self.usage_tip.setForegroundRole(QPalette.PlaceholderText)
        self.bar = ShareBar()
        self.table = QTableWidget(0, len(USAGE_COLUMNS))
        self.table.setHorizontalHeaderLabels(USAGE_COLUMNS)
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.setWordWrap(False)
        h = self.table.horizontalHeader()
        h.setSectionResizeMode(COL_NAME, QHeaderView.Stretch)
        for c, width in ((COL_FILES, 70), (COL_POSTS, 70), (COL_BYTES, 90), (COL_SHARE, 60), (COL_LAST, 95),
                         (COL_OPEN, 104)):                  # 打开文件夹 button: 91 px sizeHint + cell margins
            h.resizeSection(c, width)
        self.table.cellDoubleClicked.connect(self._on_usage_double_click)
        self.btn_back = QPushButton("← 返回平台")
        self.btn_back.clicked.connect(self.show_platforms)
        self.btn_back.setVisible(False)
        self.btn_refresh_usage = QPushButton("刷新")
        self.btn_refresh_usage.clicked.connect(self.refresh_storage)
        self.total_label = QLabel("总计：—")
        row = QHBoxLayout()
        row.addWidget(self.btn_back)
        row.addWidget(self.btn_refresh_usage)
        row.addStretch(1)
        row.addWidget(self.total_label)
        lay = QVBoxLayout(w)
        lay.addWidget(self.usage_tip)
        lay.addWidget(self.bar)
        lay.addWidget(self.table, 1)
        lay.addLayout(row)
        return w

    def refresh_storage(self) -> None:
        platform = self._platform
        lib, root = self.lib, self._out_dir()
        group = "author" if platform else "platform"
        self.usage_tip.setText("正在统计…")
        self.btn_refresh_usage.setEnabled(False)
        self._run(lambda stop: query_usage(lib, root, group, platform, stop=stop),
                  lambda rows, err: self._on_usage(platform, rows, err))

    def _on_usage(self, platform: Optional[str], rows, err) -> None:
        self.btn_refresh_usage.setEnabled(True)
        if platform != self._platform:
            return                                   # the user navigated meanwhile
        if err:
            self.usage_tip.setText(f"统计失败：{err}")
            rows = []
        rows = list(rows or [])
        self.usage_rows = rows
        total = sum(int(r.get("bytes") or 0) for r in rows)
        if not err:
            src = "按本机索引统计" if (self.lib is not None and callable(getattr(self.lib, "usage", None))) \
                else "按下载目录扫描统计（重建索引后可按作品统计）"
            where = f"{platform_label(platform)} 的作者" if platform else "各平台"
            self.usage_tip.setText(f"{where}占用（{src}）。双击平台查看作者；「打开文件夹」直达对应目录。")
        pal = self.palette()
        bar_rows = []
        self.table.setRowCount(len(rows))
        for i, r in enumerate(rows):
            name = str(r.get("name") or "")
            b = int(r.get("bytes") or 0)
            color = color_for(name, i, pal)
            bar_rows.append((platform_label(name) if not platform else name, b, color))
            share = f"{100.0 * b / total:.0f}%" if total else "—"
            vals = [platform_label(name) if not platform else name, str(r.get("files") or 0),
                    str(r.get("posts") or 0), C.human_size(b), share, _fmt_time(r.get("last")), ""]
            for c, v in enumerate(vals):
                it = QTableWidgetItem(v)
                it.setData(Qt.UserRole, name)
                if c in (COL_FILES, COL_POSTS, COL_BYTES, COL_SHARE):
                    it.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                if c == COL_NAME:
                    from .theme import mark_icon, token

                    it.setForeground(token("text"))
                    if not platform:
                        it.setIcon(mark_icon(name))
                self.table.setItem(i, c, it)
            folder = self._folder_of(name)
            btn = QPushButton("打开文件夹")
            btn.setEnabled(bool(folder and os.path.isdir(folder)))
            btn.setToolTip(folder or "")
            btn.clicked.connect(lambda _=False, f=folder: self._open_folder(f))
            self.table.setCellWidget(i, COL_OPEN, btn)
        self.bar.set_data(bar_rows)
        count = f"{len(rows)} 个{'作者' if platform else '平台'}" if rows else "没有数据"
        self.total_label.setText(f"总计：{C.human_size(total)}（{sum(int(r.get('files') or 0) for r in rows)} 个文件，{count}）")
        self.btn_back.setVisible(platform is not None)

    def _folder_of(self, name: str) -> str:
        root = self._out_dir()
        if not root or not name:
            return ""
        return os.path.join(root, self._platform, name) if self._platform else os.path.join(root, name)

    def _on_usage_double_click(self, row: int, _col: int) -> None:
        if self._platform is not None:
            return
        it = self.table.item(row, COL_NAME)
        if it is not None:
            self.show_authors(str(it.data(Qt.UserRole) or ""))

    def show_authors(self, platform: str) -> None:
        if not platform:
            return
        self._platform = platform
        self.refresh_storage()

    def show_platforms(self) -> None:
        self._platform = None
        self.refresh_storage()

    def _open_folder(self, folder: str) -> None:
        if folder and os.path.isdir(folder):
            QDesktopServices.openUrl(QUrl.fromLocalFile(folder))

    # ================================================================== 清理
    def _build_cleanup(self) -> QWidget:
        w = QWidget()
        tip = QLabel("只清理程序自己产生的临时文件：缩略图会按需重新生成，断点续传文件只在 7 天没有变动后才列出。\n"
                     "已下载的图片 / 视频和文案 .txt 永远不会被清理。")
        tip.setWordWrap(True)
        self.checks: dict[str, QCheckBox] = {}
        self.check_labels: dict[str, QLabel] = {}
        box = QWidget()
        self.check_layout = QVBoxLayout(box)
        self.check_layout.setContentsMargins(4, 4, 4, 4)
        for key in C.ORDER:
            cb = QCheckBox(C.LABELS[key])
            cb.toggled.connect(self._update_total)
            sub = QLabel("")
            sub.setForegroundRole(QPalette.PlaceholderText)
            sub.setIndent(22)
            self.checks[key] = cb
            self.check_labels[key] = sub
            self.check_layout.addWidget(cb)
            self.check_layout.addWidget(sub)
        self.check_layout.addStretch(1)
        scroll = self.clean_scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(box)
        self.clean_total = QLabel("总可释放：—")
        self.btn_rescan = QPushButton("重新扫描")
        self.btn_rescan.clicked.connect(self.rescan)
        self.btn_apply = QPushButton("清理所选")
        self.btn_apply.setObjectName("primary")
        self.btn_apply.clicked.connect(self.apply_selected)
        self.btn_apply.setEnabled(False)
        self.clean_status = QLabel("")
        self.clean_status.setWordWrap(True)
        row = QHBoxLayout()
        row.addWidget(self.btn_rescan)
        row.addWidget(self.btn_apply)
        row.addWidget(self.clean_total, 1)
        lay = QVBoxLayout(w)
        lay.addWidget(tip)
        lay.addWidget(scroll, 1)
        lay.addLayout(row)
        lay.addWidget(self.clean_status)
        self.bt_box = self._build_bt_box()
        lay.addWidget(self.bt_box)
        return w

    # ------------------------------------------------------------------ v0.14 BT 未完成的数据
    def _build_bt_box(self) -> QGroupBox:
        box = QGroupBox(BT_TITLE)
        v = QVBoxLayout(box)
        v.setContentsMargins(8, 6, 8, 6)
        hint = QLabel(BT_HINT)
        hint.setWordWrap(True)
        hint.setForegroundRole(QPalette.PlaceholderText)
        v.addWidget(hint)
        t = self.bt_table = QTableWidget(0, len(BT_COLUMNS))
        t.setHorizontalHeaderLabels(BT_COLUMNS)
        t.verticalHeader().setVisible(False)
        t.setSelectionBehavior(QAbstractItemView.SelectRows)
        t.setSelectionMode(QAbstractItemView.ExtendedSelection)
        t.setEditTriggers(QAbstractItemView.NoEditTriggers)
        t.setAlternatingRowColors(True)
        t.setWordWrap(False)
        t.setTextElideMode(Qt.ElideMiddle)
        h = t.horizontalHeader()
        h.setSectionResizeMode(0, QHeaderView.Stretch)
        for c, width in ((1, 90), (2, 220), (3, 120)):
            h.resizeSection(c, width)
        t.itemSelectionChanged.connect(self._bt_buttons)
        t.cellDoubleClicked.connect(lambda r, _c: self._open_bt_rows([r]))
        v.addWidget(t)
        self.btn_bt_open = QPushButton("打开文件夹")
        self.btn_bt_open.clicked.connect(lambda: self._open_bt_rows(self._bt_selected_rows()))
        self.btn_bt_trash = QPushButton("移到回收站")
        self.btn_bt_trash.setToolTip("只移没有对应任务、或任务已完成的数据；还要接着下的，请在任务列表里右键删除")
        self.btn_bt_trash.clicked.connect(self.trash_bt_selected)
        self.bt_status = QLabel("")
        self.bt_status.setWordWrap(True)
        row = QHBoxLayout()
        row.addWidget(self.btn_bt_open)
        row.addWidget(self.btn_bt_trash)
        row.addWidget(self.bt_status, 1)
        v.addLayout(row)
        box.setVisible(False)                 # (shown once there is any)
        self._bt_buttons()
        return box

    def _bt_roots(self) -> list[str]:
        """Every BT folder: the current one and those torrents started in (``Settings.bt_root`` / ``bt_skip_dirs``)."""
        out, seen = [], set()
        for name in ("bt_root", "bt_skip_dirs"):
            fn = getattr(self.s, name, None)
            try:
                got = fn() if callable(fn) else None
            except Exception:  # noqa: BLE001 - a stand-in without the helper
                got = None
            for r in ([got] if isinstance(got, str) else list(got or [])):
                if r and _norm(r) not in seen:
                    seen.add(_norm(r))
                    out.append(str(r))
        return out

    def _fit_height(self, want: int) -> int:
        """``want`` px, but never taller than the screen the dialog opens on (its title bar included), never lower than
        the dialog without the BT list."""
        try:
            win = self.parentWidget()
            screen = (win.screen() if win is not None else None) or QGuiApplication.primaryScreen()
            avail = screen.availableGeometry().height() if screen is not None else 0
        except Exception:  # noqa: BLE001 - the size is a nicety
            avail = 0
        return max(560, min(int(want), avail - BT_FRAME)) if avail > 0 else int(want)

    def _bt_data_expected(self) -> bool:
        try:
            from ..core import torrent_meta as TM

            return any(os.path.isdir(os.path.join(r, TM.INCOMPLETE_DIR)) for r in self._bt_roots())
        except Exception:  # noqa: BLE001
            return False

    def _bt_live(self, busy: bool = False) -> dict:
        """``{ident: task id}`` of the BT tasks in the task list; ``busy``: only those whose data may still be needed
        (every one but the finished ones)."""
        from ..core import torrent_meta as TM
        from ..core.scheduler import DONE

        tasks = getattr(self.sched, "tasks", None) if self.sched is not None else None
        out = {}
        for st in list((tasks or {}).values()):
            try:
                if st.spec.platform in LONG_PLATFORMS and not (busy and st.status == DONE):
                    ident = TM.magnet_ident(st.spec.url)
                    if ident:
                        out[ident] = st.id
            except AttributeError:
                continue
        return out

    def _trashable(self, row: dict) -> bool:
        """The data of ``row`` may go to the Recycle Bin: no task owns it, or its task finished (a finished torrent's
        .incomplete folder holds only what was fetched of the files deselected later)."""
        from ..core.scheduler import DONE

        st = self._task_of(row.get("task_id"))
        return st is None or getattr(st, "status", "") == DONE

    def scan_bt(self) -> None:
        """「BT 未完成的数据」 afresh (``engines.bt_storage.list_partials``, in a worker)."""
        roots, live = self._bt_roots(), self._bt_live()

        def work(stop):
            from ..engines import bt_storage

            return bt_storage.list_partials(roots, live) if roots else []

        self._run(work, self._on_bt_partials)

    @staticmethod
    def _owned_now(row: dict, live: dict) -> bool:
        """A task of the list ``live`` ({ident: task id}) downloads into the folder of ``row``."""
        from ..core import torrent_meta as TM

        ident = str(row.get("hash") or "")
        folder = os.path.basename(str(row.get("path") or "")).lower()
        return ident in live or any(k[:TM.INCOMPLETE_HEX] == folder for k in live)

    def _task_of(self, task_id) -> object:
        tasks = getattr(self.sched, "tasks", None) if self.sched is not None else None
        return (tasks or {}).get(task_id) if task_id else None

    def _on_bt_partials(self, rows, err) -> None:
        from ..core import torrent_meta as TM
        from ..core.scheduler import STATUS_LABELS
        from .task_model import bt_name

        if err:
            self.bt_status.setText(f"扫描失败：{err}")
            rows = []
        self.bt_rows = [dict(r) for r in (rows or []) if isinstance(r, dict)]
        t = self.bt_table
        t.setRowCount(len(self.bt_rows))
        for i, r in enumerate(self.bt_rows):
            st = self._task_of(r.get("task_id"))
            if st is not None:
                owner = bt_name(st)
                state = f"{BT_OWNED}（{STATUS_LABELS.get(st.status, st.status)}）"
            else:
                from .bt_files_dialog import display_name

                ident = str(r.get("hash") or "")
                owner = display_name(TM.load_state(ident).get("name") if TM.is_ident(ident) else "") or "—"
                state = BT_ORPHAN
            path = str(r.get("path") or "")
            vals = [os.path.basename(path) or path, C.human_size(int(r.get("size") or 0)), owner, state]
            owned_tip = BT_DONE_TIP if self._trashable(r) else BT_OWNED_TIP
            for c, v in enumerate(vals):
                it = QTableWidgetItem(v)
                it.setToolTip(path if c == 0 else (owned_tip if st is not None and c == 3 else v))
                if c == 1:
                    it.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                if c == 3 and st is None:
                    it.setForeground(ui_color("warn"))
                t.setItem(i, c, it)
        n = len(self.bt_rows)
        row_h = t.verticalHeader().defaultSectionSize()
        t.setFixedHeight(t.horizontalHeader().sizeHint().height() + row_h * max(1, min(n, BT_TABLE_ROWS))
                         + 2 * t.frameWidth() + 2)
        orphans = sum(1 for r in self.bt_rows if self._task_of(r.get("task_id")) is None)
        total = sum(int(r.get("size") or 0) for r in self.bt_rows)
        if not err:
            self.bt_status.setText(f"{n} 份，共 {C.human_size(total)}" + (f"，其中 {orphans} 份没有对应的任务"
                                                                         if orphans else "") if n else BT_NONE)
        self.bt_box.setVisible(bool(n) or bool(err))
        self._bt_buttons()
        self._fit_bt()

    def _fit_bt(self) -> None:
        """v0.14 review ux_docs-7: the 清理 rows and the BT list both fit without scrolling - the dialog grows to the
        BT box's real height (never past the screen, never smaller; at 780×720 the 清理 list scrolled from 3 rows).
        ``isHidden``, not ``isVisibleTo``: the scan usually ends while another tab is shown (the box's page hidden)."""
        if self.bt_box.isHidden() or self.isMaximized():
            return
        want = self._fit_height(CLEAN_HEIGHT + self.bt_box.sizeHint().height())
        if self.height() < want:
            self.resize(self.width(), want)
        self._clean_fit_timer.start(0)

    def _fit_cleanup(self) -> None:
        """Fit the actual category/font metrics after the cleanup page has been laid out.

        The screen cap still takes precedence; a small screen keeps its scroll bar.
        """
        if self._shut or self.isMaximized() or not self.clean_scroll.isVisible():
            return
        extra = self.clean_scroll.widget().sizeHint().height() - self.clean_scroll.viewport().height()
        want = self._fit_height(self.height() + max(0, extra))
        if self.height() < want:
            self.resize(self.width(), want)

    def _bt_selected_rows(self) -> list[int]:
        return sorted({i.row() for i in self.bt_table.selectedIndexes()})

    def _bt_buttons(self) -> None:
        rows = self._bt_selected_rows() if hasattr(self, "bt_table") else []
        self.btn_bt_open.setEnabled(bool(rows))
        self.btn_bt_trash.setEnabled(any(self._trashable(self.bt_rows[r]) for r in rows if r < len(self.bt_rows)))

    def _open_bt_rows(self, rows: list[int]) -> None:
        for r in rows[:1]:
            if 0 <= r < len(self.bt_rows):
                self._open_folder(str(self.bt_rows[r].get("path") or ""))

    def _ask(self, title: str, text: str) -> bool:
        """A yes / no question (tests replace it)."""
        return QMessageBox.question(self, title, text, QMessageBox.Yes | QMessageBox.No,
                                    QMessageBox.No) == QMessageBox.Yes

    def trash_bt_selected(self) -> int:
        """「移到回收站」: the selected rows no task owns or whose task finished, expanded into files (core/trash, never
        a hard delete).  Returns how many folders were handed to the worker."""
        from ..core import settings as _settings

        rows = [self.bt_rows[r] for r in self._bt_selected_rows() if r < len(self.bt_rows)]
        # (looked at again now: a task for the same torrent may have been added, a finished one started again)
        live = self._bt_live(busy=True)
        orphans = [r for r in rows if self._trashable(r)]
        free = [r for r in orphans if not self._owned_now(r, live)]
        if len(free) < len(orphans):
            self.scan_bt()                      # (they are listed again, with their task)
        if not free:
            self.bt_status.setText(BT_OWNED_TIP)
            return 0
        size = C.human_size(sum(int(r.get("size") or 0) for r in free))
        if not self._ask(BT_TITLE, BT_TRASH_ASK.format(n=len(free), size=size)):
            return 0
        paths = safe_bt_paths([r.get("path") for r in free], self._bt_roots(),
                              keep=[self._out_dir(), str(_settings.app_dir())])
        if not paths:
            self.bt_status.setText("没有可以移到回收站的文件夹")
            return 0
        self.btn_bt_trash.setEnabled(False)
        self.bt_status.setText("正在移到回收站…")
        self._run(lambda stop: trash_bt_data(paths, stop=stop), self._on_bt_trashed)
        return len(paths)

    def _on_bt_trashed(self, res, err) -> None:
        if err or not isinstance(res, dict):
            self.bt_status.setText(f"没能移到回收站：{err}")
            self.scan_bt()
            return
        failed = list(res.get("failed") or [])
        self.bt_status.setText(BT_TRASHED.format(files=len(res.get("trashed") or []))
                               + (BT_REFUSED.format(k=len(failed)) if failed else ""))
        self.last_bt_trash = res
        if failed:
            self._show_refused(failed)
        self.scan_bt()

    def _show_refused(self, failed: list) -> None:
        show_refused(self, failed, self._open_folder)

    def rescan(self) -> None:
        from ..core import settings as _settings

        root = self._out_dir()
        app = str(_settings.app_dir())
        exclude = self._unfinished_folders()
        bt = getattr(self.s, "bt_skip_dirs", None)      # v0.14: the BT folders besides <下载目录>\bt
        try:
            bt_dirs = list(bt()) if callable(bt) else []
        except Exception:  # noqa: BLE001 - <下载目录>\bt is skipped all the same
            bt_dirs = []
        self.btn_rescan.setEnabled(False)
        self.btn_apply.setEnabled(False)
        self.clean_total.setText("正在扫描…")           # clean_status keeps the last result line
        self._run(lambda stop: C.scan(root, app, exclude_dirs=exclude, bt_dirs=bt_dirs), self._on_plan, cleanup=True)
        self.scan_bt()

    def _unfinished_folders(self) -> list[str]:
        """Folders of paused / queued / running tasks: their ``.part`` files are resume points, never 清理
        candidates however old (``cleanup.scan(exclude_dirs=...)``)."""
        tasks = getattr(self.sched, "tasks", None) if self.sched is not None else None
        if not tasks:
            return []
        out = []
        for st in list(tasks.values()):
            try:
                if st.unfinished and st.folder:
                    out.append(str(st.folder))
            except AttributeError:
                continue
        return out

    def _on_plan(self, plan, err) -> None:
        self.btn_rescan.setEnabled(True)
        if err or plan is None:
            self.clean_total.setText(f"扫描失败：{err}")
            return
        self.plan = plan
        for key, cb in self.checks.items():
            cat = plan.get(key)
            n = cat.files if cat else 0
            sub = self.check_labels[key]
            if cat is None or not cat.items:
                cb.setChecked(False)
                cb.setEnabled(False)
                sub.setText(cat.note if (cat and cat.note) else "无")
            else:
                cb.setEnabled(True)
                cb.setChecked(key != "old_extractors")        # keep the rollback copy unless asked
                sub.setText(f"{C.human_size(cat.bytes)}，{n} 个文件")
        self._update_total()
        self._clean_fit_timer.start(0)

    def selected_keys(self) -> list[str]:
        return [k for k, cb in self.checks.items() if cb.isEnabled() and cb.isChecked()]

    def _update_total(self, *_a) -> None:
        if self.plan is None:
            return
        total = sum(self.plan.get(k).bytes for k in self.selected_keys())
        self.clean_total.setText(f"总可释放：{C.human_size(total)}（共可清理 {C.human_size(self.plan.total_bytes)}）")
        self.btn_apply.setEnabled(total > 0 or any(self.plan.get(k).items for k in self.selected_keys()))

    def apply_selected(self) -> None:
        if self.plan is None or self.cleanup_busy():
            return                                   # a running storage statistic does not block 清理 (C6)
        keys = self.selected_keys()
        if not keys:
            return
        plan = self.plan
        self.btn_apply.setEnabled(False)
        self.btn_rescan.setEnabled(False)
        self.clean_status.setText("正在清理…")
        self._run(lambda stop: C.apply(plan, keys), self._on_applied, cleanup=True)

    def _on_applied(self, res, err) -> None:
        self.btn_rescan.setEnabled(True)
        if err or res is None:
            self.clean_status.setText(f"清理失败：{err}")
            return
        self.last_result = res
        text = f"已释放 {C.human_size(res.freed_bytes)}，删除 {res.removed} 个文件"
        if res.errors:
            text += f"；{len(res.errors)} 个未能删除（文件正在使用？）：" + "；".join(res.errors[:3])
            if len(res.errors) > 3:
                text += " …"
        self.clean_status.setText(text)
        self.rescan()

    # ================================================================== 诊断
    def _build_diag(self) -> QWidget:
        w = QWidget()
        tip = QLabel("遇到问题时生成一个诊断包（zip），连同问题描述一起发给开发者：里面有程序版本、脱敏后的设置、"
                     "平台探测记录、最近 3 天的任务日志和任务 / 订阅 / 索引的统计摘要。")
        tip.setWordWrap(True)
        self.not_included = QLabel(NOT_INCLUDED)
        self.not_included.setWordWrap(True)
        self.not_included.setForegroundRole(QPalette.PlaceholderText)
        self.btn_bundle = QPushButton("生成诊断包")
        self.btn_bundle.setObjectName("primary")
        self.btn_bundle.clicked.connect(self.make_bundle)
        self.btn_bundle_folder = QPushButton("打开所在文件夹")
        self.btn_bundle_folder.setEnabled(False)
        self.btn_bundle_folder.clicked.connect(self._open_bundle_folder)
        self.bundle_label = QLabel("")
        self.bundle_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.bundle_label.setWordWrap(True)
        row = QHBoxLayout()
        row.addWidget(self.btn_bundle)
        row.addWidget(self.btn_bundle_folder)
        row.addStretch(1)
        lay = QVBoxLayout(w)
        lay.addWidget(tip)
        lay.addWidget(self.not_included)
        lay.addLayout(row)
        lay.addWidget(self.bundle_label)
        lay.addStretch(1)
        return w

    def make_bundle(self) -> None:
        if not self.btn_bundle.isEnabled():
            return                                   # a bundle is being written already
        snapshot = None
        if self.sched is not None:
            try:
                snapshot = self.sched.snapshot()
            except Exception:  # noqa: BLE001
                snapshot = None
        lib = self.lib
        self.btn_bundle.setEnabled(False)
        self.bundle_label.setText("正在生成…")
        self._run(lambda stop: D.build_bundle(lib=lib, sched_summary=snapshot), self._on_bundle)

    def _on_bundle(self, path, err) -> None:
        self.btn_bundle.setEnabled(True)
        if err or path is None:
            self.bundle_label.setText(f"生成失败：{err}")
            return
        self.bundle_path = Path(path)
        try:
            size = C.human_size(self.bundle_path.stat().st_size)
        except OSError:
            size = "?"
        self.bundle_label.setText(f"已生成：{self.bundle_path}（{size}）")
        self.btn_bundle_folder.setEnabled(True)

    def _open_bundle_folder(self) -> None:
        if self.bundle_path is not None:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.bundle_path.parent)))


__all__ = ["MaintenanceDialog", "ShareBar", "usage_fallback", "query_usage", "color_for", "NOT_INCLUDED", "_Worker"]
