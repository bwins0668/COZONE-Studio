"""「一键恢复」: rebuild a damaged ``library.db`` index (v0.13).

Extracted verbatim from ``library_dialog`` (v0.43 cold-cluster split): ``RestoreDialog`` plus the
``damaged_library`` / ``offer_library_restore`` / ``open_library_restore`` helpers, the ``_called`` scan-skip
helper and the ``RESTORE_*`` strings.  ``library_dialog`` re-exports every name so ``LD.RestoreDialog`` /
``LD.RESTORE_*`` and the ``main_window`` / ``mw_dialogs`` imports keep resolving.  The cluster only duck-types
the main window (``win.notify`` / ``win.s`` / ``win._adopt_library``); it never imports ``LibraryDialog``.
"""
from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable

from PySide6.QtWidgets import (QApplication, QDialog, QHBoxLayout, QLabel, QProgressBar,
                               QPushButton, QVBoxLayout)

from .library_export import OpWorker
from .qthreads import disconnect_all, release


# v0.13 一键恢复 (library.db cannot be opened / quick_check finds damage)
RESTORE_TITLE = "恢复作品库索引"
RESTORE_KEY = "library:damaged"
RESTORE_ACTION = "恢复索引"
RESTORE_ANYWAY = "仍然恢复"           # (the download folder has no file at all: restore all the same)
RESTORE_NOTICE = ("作品库索引损坏，暂时无法使用（{why}）。点「恢复索引」保留坏文件、重建索引，并从快照恢复收藏、标签和「新」。")
RESTORE_LATER_HINT = "（重启后可恢复索引）"


class RestoreDialog(QDialog):
    """「一键恢复」: ``library.db`` cannot be opened or ``quick_check`` found damage.  It says what will happen, then
    (``start``) runs ``core.userdata.restore_library`` in a parentless :class:`OpWorker`: a new index is built from the
    download folder, the newest daily snapshot is put back, then the damaged file is renamed (never deleted) and the
    new index takes its place.  ``adopt(lib)`` hands the new index to the main window.  Closing the window while it
    runs only hides it (the main window keeps it): the restore goes on and the main window's notice tells its end, a
    failure (nothing changed) shows the window again.  It never refuses to close - that would veto the program's quit.
    When the program quits meanwhile the restore stops (nothing changed: the next start offers it again) and the exit
    waits for its thread (``qthreads.release``) - a running thread destroyed with the window ends the process
    abnormally."""

    def __init__(self, path, out_dir: Callable[[], str], problem: str, make_lib: Callable, adopt: Callable,
                 parent=None, bt_dirs: Callable[[], list] | None = None):
        from ..core import userdata

        super().__init__(parent)
        self.setWindowTitle(RESTORE_TITLE)
        self.setModal(False)
        self._path, self._out_dir, self._make_lib, self._adopt = str(path), out_dir, make_lib, adopt
        self._bt_dirs = bt_dirs                     # (v0.14: Settings.bt_skip_dirs: never scanned)
        self._worker: OpWorker | None = None
        self._quit_hooked = False
        self._allow_empty = False                   # (「仍然恢复」: a download folder without files is restored too)
        self._allow_root = ""                       # ... the folder that answer is for (normalized; v0.13 light check)
        self.result: dict | None = None             # restore_library's result once it is done
        self.error = ""
        snap = userdata.newest()
        if snap is not None:
            c = userdata.counts(snap[1])
            third = (f"3. 从 {snap[0]} 的快照接回 {c['posts']} 个作品的收藏 / 标签 / 新"
                     f"（★ {c['favorites']}，有标签 {c['tagged']}，新 {c['new']}）")
        else:
            third = "3. 没有找到每天的快照：作品会重新列出，但收藏 / 标签 / 新没法接回"
        lay = QVBoxLayout(self)
        why = " ".join(str(problem or "").split())
        head = QLabel(f"作品库索引损坏：\n{why[:300]}")
        head.setWordWrap(True)
        lay.addWidget(head)
        self.steps = QLabel("恢复步骤：\n"
                            "1. 将损坏索引改名为 library-damaged-<时间>.db 并保留\n"
                            "2. 扫描下载目录重建索引（可能需几分钟，下载不受影响）\n" + third + "\n"
                            "作品文件保持原样。关闭窗口后可继续恢复，完成时会通知。")
        self.steps.setWordWrap(True)
        lay.addWidget(self.steps)
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.setTextVisible(False)
        self.progress.setVisible(False)
        lay.addWidget(self.progress)
        self.status = QLabel("")
        self.status.setWordWrap(True)
        self.status.setVisible(False)
        lay.addWidget(self.status)
        lay.addStretch(1)
        self.btn_go = QPushButton(RESTORE_ACTION)
        self.btn_go.setObjectName("primary")
        self.btn_go.setDefault(True)
        self.btn_go.clicked.connect(lambda: self.start())
        self.btn_close = QPushButton("以后再说")
        self.btn_close.clicked.connect(self.close)
        row = QHBoxLayout()
        row.addStretch(1)
        row.addWidget(self.btn_go)
        row.addWidget(self.btn_close)
        lay.addLayout(row)
        self.resize(560, 300)

    @property
    def running(self) -> bool:
        return self._worker is not None

    def start(self) -> bool:
        """Run the restore (once).  False when it runs or ran already."""
        from ..core import userdata

        if self._worker is not None or self.result is not None:
            return False
        path, root, make_lib = self._path, str(self._out_dir() or ""), self._make_lib
        skip = _called(self._bt_dirs)
        if not root or not os.path.isdir(root):
            # (v0.13 final review) the download folder is not there - an external / network drive not connected: an
            # index built from nothing would drop every ★ / 标签.  Nothing changes; the button stays.
            self.error = userdata.NO_ROOT.format(root=root or "（未设置）")
            self.status.setText(self.error)
            self.status.setVisible(True)
            # (v0.13 regression check) the button says what the text says, and a folder there next time is asked
            # about again when it holds no file (「仍然恢复」 was for the folder that was there then)
            self._allow_empty = False
            self.btn_go.setText(RESTORE_ACTION)
            return False
        key = os.path.normcase(os.path.normpath(root))
        if self._allow_empty and key != self._allow_root:
            # (v0.13 light check) 「仍然恢复」 was said for another folder - 设置's 下载目录 changed since (what
            # NO_FILES asks to check): this one is asked about again when it holds no file
            self._allow_empty = False
            self.btn_go.setText(RESTORE_ACTION)
        allow = self._allow_empty

        def run(stop, report):
            try:
                res = userdata.restore_library(path, root, make_lib, progress=lambda n, p: report(n, 0, p), stop=stop,
                                               allow_empty=allow, skip=skip)
            except (userdata.RestoreRefused, userdata.RestoreEmpty) as e:
                return {"refused": str(e), "empty": isinstance(e, userdata.RestoreEmpty), "root": key}
            except OSError as e:
                logging.getLogger("cozone.gui").warning("索引恢复失败", exc_info=True)
                return {"failed": userdata.os_error_text(e)}
            res["lib"].close()                        # this worker thread's own sqlite connection
            return res

        w = OpWorker(run)
        self._worker = w
        w.progress.connect(self._progress)
        w.done.connect(self._done)
        app = QApplication.instance()
        if app is not None and not self._quit_hooked:
            app.aboutToQuit.connect(self._quit)        # (a no-op once no restore runs)
            self._quit_hooked = True
        self.error = ""
        self.btn_go.setEnabled(False)
        self.btn_close.setEnabled(False)
        self.progress.setVisible(True)
        self.status.setText("正在恢复：新建索引…")
        self.status.setVisible(True)
        w.start()
        return True

    def _quit(self) -> None:
        """The program quits while the restore runs: it stops (nothing changed) and the exit waits for its thread."""
        w, self._worker = self._worker, None
        if w is not None:
            w.cancel()
            disconnect_all(w.progress, w.done)
            release(w)

    def _progress(self, n: int, _total: int, path: str) -> None:
        if self.sender() is self._worker:
            name = f"：{os.path.basename(path)}" if path else ""
            self.status.setText(f"正在扫描下载目录… 已检查 {n} 个文件{name}")

    def _done(self, result, error) -> None:
        w, self._worker = self._worker, None
        if w is not None:
            release(w)
        self.progress.setVisible(False)
        self.btn_close.setEnabled(True)
        if result and result.get("refused"):
            # (v0.13 final review) the download folder is gone, or holds no file while the snapshot has posts:
            # nothing changed - 「仍然恢复」 when there really is nothing
            self.error = str(result["refused"])
            self.status.setText(self.error)
            # (v0.13 light check) the answer is for this run's folder only; the folder gone meanwhile (NO_ROOT from
            # restore_library itself) takes it back, as start() does
            self._allow_empty = bool(result.get("empty"))
            self._allow_root = str(result.get("root") or "") if self._allow_empty else ""
            self.btn_go.setText(RESTORE_ANYWAY if self._allow_empty else RESTORE_ACTION)
            self.btn_go.setEnabled(True)
            if not self.isVisible():
                self.show()
                self.raise_()
            return
        if error or not result or not result.get("lib"):
            self.error = str((result or {}).get("failed") or error or "未知原因")
            self.status.setText(f"恢复失败（{self.error}），数据未更改。关闭占用索引的程序后重启再试。")
            self.btn_go.setEnabled(True)
            if not self.isVisible():                 # (closed while it ran: say so where it can be seen)
                self.show()
                self.raise_()
            return
        self.result = result
        scan = result.get("scan") or {}
        self.status.setText(f"已恢复：重新建立了索引（{scan.get('files', 0)} 个文件，{scan.get('items', 0)} 条作品）；"
                            f"{result['text']}。坏文件留在 {os.path.basename(result['moved'])}")
        self.btn_go.setVisible(False)
        self.btn_close.setText("完成")
        try:
            self._adopt(result["lib"])
        except Exception as e:  # noqa: BLE001 - the new index is there; the next start opens it
            self.status.setText(f"索引已恢复，打开失败（{e}），重启后再试")

    def wait(self, timeout: float = 60.0) -> bool:
        """Process events until the restore ended (tests)."""
        t0 = time.monotonic()
        while self._worker is not None and time.monotonic() - t0 < timeout:
            QApplication.processEvents()
            time.sleep(0.005)
        return self._worker is None


def damaged_library(path) -> str:
    """Why ``library.db`` is damaged ('' = it is not, or that cannot be told: a locked file is no damage)."""
    from ..core import userdata

    try:
        return userdata.problem(path)
    except Exception:  # noqa: BLE001 - when in doubt, the v0.12 behaviour (index unavailable, nothing offered)
        return ""


def _called(fn) -> list:
    """``fn()`` as a list ([] when it is None or fails): the BT folders a scan skips."""
    if fn is None:
        return []
    try:
        return [str(d) for d in fn() or () if d]
    except Exception:  # noqa: BLE001 - a scan without them still skips <下载目录>t
        return []


def offer_library_restore(win) -> None:
    """Start-up (the main window, once it is up): a notice with 「一键恢复」 when the index is damaged."""
    why = " ".join(str(getattr(win, "_lib_problem", "") or "").split())
    if not why or getattr(win, "library", None) is not None:
        return
    short = why if len(why) <= 80 else why[:79] + "…"
    win.notify(RESTORE_NOTICE.format(why=short), title="已下载内容", level="warn", tray=True, key=RESTORE_KEY,
               actions=[(RESTORE_ACTION, lambda: open_library_restore(win))])


def open_library_restore(win) -> RestoreDialog | None:
    """The restore window (one at a time); its result goes back through ``win._adopt_library``."""
    from ..core.library import Library, library_file

    why = str(getattr(win, "_lib_problem", "") or "")
    if not why or getattr(win, "library", None) is not None:
        return None
    d = getattr(win, "_restore_dlg", None)
    try:
        alive = d is not None and d.isVisible() is not None
    except RuntimeError:
        alive = False
    if not alive:

        def adopt(lib) -> None:
            win._adopt_library(lib)
            drop = getattr(getattr(win, "notices", None), "drop", None)
            if callable(drop):
                drop(RESTORE_KEY)
            win.notify(d.status.text(), title="已下载内容", timeout_ms=0)
        d = RestoreDialog(library_file(), lambda: win.s.out_dir, why, Library, adopt, win,
                          bt_dirs=lambda: win.s.bt_skip_dirs())
        win._restore_dlg = d
    d.show()
    d.raise_()
    d.activateWindow()
    return d
