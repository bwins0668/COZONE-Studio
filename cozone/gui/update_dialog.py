"""Dialog for updating the bundled gallery-dl / yt-dlp from PyPI (see core/updater.py).

All network work runs in a QThread; results are delivered through signals so the UI stays
responsive.  Download tasks run in separate worker processes, so a *new* task picks the updated
version up immediately; tasks already running keep the version they started with.

v0.16: every way of closing (Esc, ✕, 关闭, reject / accept) goes through :meth:`UpdateDialog.done`: while an update is
being applied the window stays open and says why; a version check still running is detached first and ends on its
own (Esc used to destroy the dialog with its check thread running: the whole program ended with 0xC0000409).  Enter
presses no button.
"""
from __future__ import annotations

from PySide6.QtCore import QEvent, Qt, QThread, Signal
from PySide6.QtWidgets import (QDialog, QFrame, QGridLayout, QHBoxLayout, QLabel, QMessageBox, QPlainTextEdit,
                               QProgressBar, QPushButton, QVBoxLayout)

from ..core import updater
from ..core.updater import LABELS, PACKAGES
from .app import ui_hex
from .guards import settle_default
from .studio.widgets import polish_studio_dialog, style_dialog_buttons

CLOSE_WHILE_APPLYING = "更新进行中，完成后才能关闭（正在下载 / 安装新版本，中途关闭可能留下不完整的内核）"

# check() threads whose dialog was closed while they were still waiting on the network: they are
# kept alive here until they finish (a QThread must never be destroyed while running).
_ORPHANS: set = set()


class _Worker(QThread):
    """Runs updater.check() / updater.apply_updates() off the GUI thread."""

    progress = Signal(int, str)
    log = Signal(str)
    checked = Signal(dict)
    applied = Signal(dict)
    failed = Signal(str)

    def __init__(self, mode: str, info: dict | None = None, parent=None):
        super().__init__(parent)
        self.mode, self.info = mode, info

    def run(self):
        try:
            if self.mode == "check":
                self.log.emit("正在向 PyPI 查询最新版本（国内会自动尝试镜像）…")
                self.checked.emit(updater.check())
            else:
                res = updater.apply_updates(lambda p, m: self.progress.emit(p, m), self.info)
                self.applied.emit(res)
        except Exception as e:  # noqa: BLE001
            self.failed.emit(f"{type(e).__name__}: {e}")


class UpdateDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("更新下载引擎")
        self.setMinimumWidth(560)
        self.resize(600, 460)
        self._worker: _Worker | None = None
        self._info: dict | None = None
        self._changed = False          # an update was applied or the bundled version restored

        lay = QVBoxLayout(self)
        polish_studio_dialog(
            self,
            lay,
            "更新下载引擎",
        )

        intro = QLabel("平台改版后可更新下载引擎。两项引擎分别从 PyPI 下载，校验 SHA-256，"
                       "在独立进程中测试导入。测试失败会回滚。")
        intro.setTextFormat(Qt.PlainText)
        intro.setProperty("role", "muted")
        intro.setWordWrap(True)
        lay.addWidget(intro)

        grid = QGridLayout()
        grid.setHorizontalSpacing(18)
        grid.setVerticalSpacing(6)
        for col, text in enumerate(("组件", "当前使用", "最新版本", "状态")):
            h = QLabel(text)
            f = h.font()
            f.setBold(True)
            h.setFont(f)
            grid.addWidget(h, 0, col)
        self._rows: dict[str, dict[str, QLabel]] = {}
        for i, pkg in enumerate(PACKAGES, start=1):
            cells = {"name": QLabel(LABELS[pkg]), "current": QLabel("…"), "latest": QLabel("—"), "status": QLabel("")}
            for col, key in enumerate(("name", "current", "latest", "status")):
                grid.addWidget(cells[key], i, col)
            self._rows[pkg] = cells
        grid.setColumnStretch(3, 1)
        lay.addLayout(grid)

        line = QFrame()
        line.setFrameShape(QFrame.HLine)
        line.setFrameShadow(QFrame.Sunken)
        lay.addWidget(line)

        self.bar = QProgressBar()
        self.bar.setRange(0, 100)
        self.bar.setValue(0)
        self.bar.setTextVisible(True)
        lay.addWidget(self.bar)

        self.logbox = QPlainTextEdit()
        self.logbox.setReadOnly(True)
        self.logbox.setMaximumBlockCount(500)
        self.logbox.setAccessibleName("更新日志")
        lay.addWidget(self.logbox, 1)

        self.note = QLabel("")
        self.note.setWordWrap(True)
        self.note.setTextFormat(Qt.RichText)
        self._set_note()
        lay.addWidget(self.note)

        btns = QHBoxLayout()
        self.btn_check = QPushButton("检查")
        self.btn_update = QPushButton("更新全部")
        self.btn_update.setObjectName("primary")
        self.btn_update.setEnabled(False)
        self.btn_restore = QPushButton("恢复内置版本")
        self.btn_close = QPushButton("关闭")
        style_dialog_buttons(
            primary=(self.btn_update,),
            pill=(self.btn_check, self.btn_restore, self.btn_close),
        )
        btns.addWidget(self.btn_check)
        btns.addWidget(self.btn_update)
        btns.addWidget(self.btn_restore)
        btns.addStretch(1)
        btns.addWidget(self.btn_close)
        lay.addLayout(btns)

        self.btn_check.clicked.connect(self.check)
        self.btn_update.clicked.connect(self.update_all)
        self.btn_restore.clicked.connect(self.restore)
        self.btn_close.clicked.connect(self.close)
        settle_default(self, None)

        self._show_active()
        self.check()

    # ------------------------------------------------------------------ helpers
    def _set_note(self) -> None:
        """The explanatory note; its emphasis is the theme's ``warn`` colour (bold alone is barely visible
        in dark mode), so it is rebuilt on every palette change."""
        em = f'<span style="color: {ui_hex("warn")}; font-weight: 600;">新建的任务立即使用新版本</span>'
        self.note.setText(f"说明：每个下载任务都在新进程中运行，更新完成后{em}；"
                          "正在运行的任务会继续使用启动时的版本，等它们结束后重新添加即可。"
                          "无需重新安装或重启。")

    def changeEvent(self, e) -> None:  # noqa: N802 - Qt override
        super().changeEvent(e)
        if e.type() in (QEvent.PaletteChange, QEvent.ApplicationPaletteChange, QEvent.StyleChange):
            self._set_note()

    @property
    def changed(self) -> bool:
        """True if the active versions changed while the dialog was open."""
        return self._changed

    def _log(self, msg: str) -> None:
        self.logbox.appendPlainText(msg)

    def _busy(self, on: bool) -> None:
        for b in (self.btn_check, self.btn_restore):
            b.setEnabled(not on)
        self.btn_update.setEnabled(not on and self._has_update())
        # a version check may wait on several mirrors x timeout: the user can always close the
        # dialog during it (the thread finishes on its own); only an apply in flight blocks closing
        self.btn_close.setEnabled(not self._applying())
        if on:
            self.bar.setRange(0, 0)   # indeterminate until progress arrives
        else:
            self.bar.setRange(0, 100)

    def _has_update(self) -> bool:
        return bool(self._info) and any((self._info.get(p) or {}).get("update_available") for p in PACKAGES)

    def _show_active(self) -> None:
        try:
            active = updater.active_versions()
        except Exception:
            active = {}
        for pkg, cells in self._rows.items():
            v, kind = active.get(pkg, ("?", ""))
            cells["current"].setText(f"{v}（{kind}）" if kind else v)
        any_updated = any(k == updater.UPDATED for _, k in active.values())
        self.btn_restore.setEnabled(any_updated and not self._running())

    def _running(self) -> bool:
        # the worker reference is cleared by _on_finished / _detach_worker; QThread.isRunning()
        # alone is false for a moment right after start(), which would let a close slip through
        return self._worker is not None

    def _applying(self) -> bool:
        return self._worker is not None and self._worker.mode == "apply"

    def _detach_worker(self) -> None:
        """Let a running check() finish on its own, without this dialog: disconnect its signals,
        unparent it and keep a reference until it is done."""
        w, self._worker = self._worker, None
        if w is None:
            return
        for sig in (w.progress, w.log, w.checked, w.applied, w.failed, w.finished):
            try:
                sig.disconnect()
            except (RuntimeError, TypeError):
                pass
        try:
            w.setParent(None)
        except RuntimeError:
            pass
        _ORPHANS.add(w)
        w.finished.connect(lambda: _ORPHANS.discard(w))

    def _start(self, worker: _Worker) -> None:
        self._worker = worker
        worker.progress.connect(self._on_progress)
        worker.log.connect(self._log)
        worker.checked.connect(self._on_checked)
        worker.applied.connect(self._on_applied)
        worker.failed.connect(self._on_failed)
        worker.finished.connect(self._on_finished)
        self._busy(True)
        worker.start()

    # ------------------------------------------------------------------ actions
    def check(self) -> None:
        if self._running():
            return
        for cells in self._rows.values():
            cells["status"].setText("检查中…")
        self._start(_Worker("check", parent=self))

    def update_all(self) -> None:
        if self._running() or not self._has_update():
            return
        self._log("开始更新…")
        self.bar.setValue(0)
        self._start(_Worker("apply", self._info, parent=self))

    def restore(self) -> None:
        if self._running():
            return
        r = QMessageBox.question(self, "恢复内置版本",
                                 "将删除已下载的更新，新任务改用内置版本。继续？",
                                 QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if r != QMessageBox.Yes:
            return
        try:
            updater.restore_bundled()
            self._changed = True
            self._log("已恢复内置版本（新任务立即生效）。")
        except Exception as e:  # noqa: BLE001
            self._log(f"恢复失败：{e}")
        self._show_active()
        self.check()

    # ------------------------------------------------------------------ slots
    def _on_progress(self, pct: int, msg: str) -> None:
        if self.bar.maximum() == 0:
            self.bar.setRange(0, 100)
        self.bar.setValue(max(0, min(100, pct)))
        if msg:
            self.bar.setFormat(f"{pct}%  {msg}")
            key = msg.split("  ", 1)[0]          # "下载 x.whl  1.2/3.2 MB" -> log the step once, not every %
            if key != getattr(self, "_last_log_key", None):
                self._last_log_key = key
                self._log(msg)

    def _on_checked(self, info: dict) -> None:
        self._info = info
        for pkg, cells in self._rows.items():
            item = info.get(pkg) or {}
            latest = item.get("latest")
            cells["latest"].setText(latest or "获取失败")
            # v0.14: why this version is offered (e.g. the same one again, to bring its yt-dlp-ejs)
            note = str(item.get("note") or "").strip() if item.get("update_available") else ""
            cells["status"].setWordWrap(bool(note))
            cells["status"].setToolTip(note)
            if item.get("update_available"):
                cells["status"].setText(note or "有新版本")
                cells["status"].setStyleSheet(f"color: {ui_hex('warn')}; font-weight: 600;")
            elif latest:
                cells["status"].setText("已是最新")
                cells["status"].setStyleSheet(f"color: {ui_hex('ok')};")
            else:
                cells["status"].setText("无法检查")
                cells["status"].setStyleSheet("color: palette(mid);")
        if info.get("error"):
            self._log("检查出错：" + str(info["error"]))
        else:
            src = next((str((info.get(p) or {}).get("mirror")) for p in PACKAGES if (info.get(p) or {}).get("mirror")), "")
            self._log("检查完成" + (f"（数据源：{src}）" if src else "") + ("，有可用更新。" if self._has_update() else "，已是最新。"))
        for pkg in PACKAGES:
            item = info.get(pkg) or {}
            if item.get("update_available") and str(item.get("note") or "").strip():
                self._log(f"{LABELS.get(pkg, pkg)}：{str(item['note']).strip()}")

    def _on_applied(self, res: dict) -> None:
        if res.get("error") == updater.BUSY:
            # the scheduler's automatic update (or another dialog) holds the update lock
            self._log("另一个更新正在进行（可能是自动更新），请稍后再「检查」。")
            self._show_active()
            return
        for pkg, cells in self._rows.items():
            r = res.get(pkg) or {}
            st = r.get("status")
            if st == "updated":
                self._changed = True
                cells["status"].setText(f"已更新到 {r.get('version')}")
                cells["status"].setStyleSheet(f"color: {ui_hex('ok')}; font-weight: 600;")
                if r.get("message"):
                    self._log(f"{LABELS.get(pkg, pkg)}: {r['message']}")
            elif st == "failed":
                cells["status"].setText("更新失败")
                cells["status"].setStyleSheet(f"color: {ui_hex('error')};")
        if res.get("error"):
            self._log("部分更新失败：" + str(res["error"]))
            if self._changed:
                QMessageBox.warning(self, "更新部分完成", "部分组件更新失败，已回滚失败的组件：\n" + str(res["error"]))
            else:
                QMessageBox.warning(self, "更新失败", str(res["error"]))
        elif self._changed:
            self._log("全部更新完成。新任务将立即使用新版本。")
            QMessageBox.information(self, "更新完成",
                                    "下载引擎已更新。\n\n新添加的任务会立即使用新版本；正在运行的任务结束后，"
                                    "如需要可重新添加它们。无需重启。")
        self._show_active()
        if self._info:
            self._info = updater.refresh_cached(self._info)
            self._on_checked(self._info)

    def _on_failed(self, msg: str) -> None:
        self._log("出错：" + msg)
        for cells in self._rows.values():
            if cells["status"].text() == "检查中…":
                cells["status"].setText("无法检查")

    def _on_finished(self) -> None:
        # the worker reference goes first: _busy (关闭) and _show_active (恢复内置版本) ask _applying() / _running()
        self._worker = None
        self._told_busy = False
        self._busy(False)
        self.bar.setFormat("%p%")
        self._show_active()

    def done(self, r: int) -> None:  # noqa: N802 - QDialog override: Esc / reject / accept / ✕ / 关闭 end here
        if self._applying():
            # do not kill a download / unpack in flight: the window stays and says why
            if not getattr(self, "_told_busy", False):
                self._told_busy = True
                self._log(CLOSE_WHILE_APPLYING)
            return
        if self._running():
            self._detach_worker()    # a version check: let it finish in the background, without this window
        super().done(r)

    def closeEvent(self, ev) -> None:  # noqa: N802
        super().closeEvent(ev)       # (reject -> done: an update in flight keeps the window open)
