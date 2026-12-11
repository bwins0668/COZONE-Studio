"""Cookie 状态 dialog: per platform the effective login source and whether it still looks usable.

Thin view over :mod:`cozone.core.cookies` (``cookie_status``): one row per platform with 来源 /
Cookie 数 / 域名 / 关键 Cookie 到期 / 状态 (coloured through :func:`ui_color`, so it stays readable in dark
mode) plus a 选择 cookies.txt… and a 退出登录 button per row; 刷新 / 打开文件夹 / 关闭 at the bottom.
Nothing here reads cookie values -- the table shows names, domains and expiry dates only.

The cookie files are parsed off the GUI thread (``qthreads.FnWorker``; a cookies.txt on a network share
must not freeze the window), the table is filled when the result arrives; ``wait_idle()`` pumps until
then (tests).  Closing the dialog while a read runs is safe: :meth:`shutdown` lets the worker go.

v0.16: only 「我使用的平台」 are listed (「显示全部平台（N）」 shows the rest), 「退出登录」 asks first, and Enter
presses no button.
"""
from __future__ import annotations

import time
from typing import Optional

from PySide6.QtCore import QObject, QUrl, Qt, SIGNAL
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (QAbstractItemView, QDialog, QFileDialog, QHBoxLayout, QHeaderView, QLabel, QMessageBox,
                               QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

from ..core.cookies import SESSION_COOKIES, CookieStatus, account_text, all_cookie_status
from ..core.models import PLATFORM_LABELS, Platform
from ..core.settings import LOGIN_PLATFORMS, Settings, cookies_dir
from .app import ui_color
from .guards import settle_default
from .login_dialog import _find_settings, before_first_login, confirm_logout, logout
from .platform_rows import ShowAllButton, scope_of
from .qthreads import FnWorker, disconnect_all, release
from .theme import set_tier

COLUMNS = ["平台", "来源", "Cookie 数", "域名", "关键 Cookie 到期", "状态", ""]
COL_PLATFORM, COL_SOURCE, COL_COUNT, COL_DOMAINS, COL_EXPIRY, COL_STATE, COL_ACTIONS = range(7)


class CookieStatusDialog(QDialog):
    """``CookieStatusDialog(parent, settings).exec()``; ``refresh()`` re-reads every file (in a worker)."""

    def __init__(self, parent=None, settings: Optional[Settings] = None):
        super().__init__(parent)
        self.s = _find_settings(parent, settings)
        self.setWindowTitle("Cookie 状态")
        self.resize(1000, 470)                   # 8 platform rows without a scroll bar
        self.statuses: dict[str, CookieStatus] = {}
        self._worker: Optional[FnWorker] = None
        self._seq = 0                        # id of the latest refresh; older results are dropped
        self._shut = False
        self._sized = False                  # the one-time width fit ran (after the first fill)

        tip = QLabel("每个平台下载时会带上的登录状态及其来源。只显示 Cookie 的名称、域名和到期时间，不显示内容。\n"
                     "「已过期 / 缺少关键 Cookie」时任务多半会提示“需要登录”：重新登录，或重新导出 cookies.txt 再选择。")
        tip.setWordWrap(True)

        self.table = QTableWidget(len(LOGIN_PLATFORMS), len(COLUMNS))
        self.table.setHorizontalHeaderLabels(COLUMNS)
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionMode(QAbstractItemView.NoSelection)
        self.table.setFocusPolicy(Qt.NoFocus)
        self.table.setWordWrap(False)
        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(COL_DOMAINS, QHeaderView.Interactive)  # long lists live in the tooltip
        hdr.setSectionResizeMode(COL_ACTIONS, QHeaderView.Fixed)        # width set from the button row below
        hdr.setStretchLastSection(False)
        self.table.setColumnWidth(COL_DOMAINS, 190)
        for i, p in enumerate(LOGIN_PLATFORMS):                                # names at once, the rest when read
            self._set(i, COL_PLATFORM, PLATFORM_LABELS[Platform(p)], color=ui_color(p))

        self.btn_refresh = QPushButton("刷新")
        self.btn_refresh.clicked.connect(self.refresh)
        self.btn_folder = QPushButton("打开文件夹")
        self.btn_folder.setToolTip(str(cookies_dir()))
        self.btn_folder.clicked.connect(self._open_folder)
        close = QPushButton("关闭")
        close.clicked.connect(self.accept)
        self.status = QLabel("正在读取 Cookie 文件…")
        # v0.16: 我使用的平台 (the other rows behind 「显示全部平台（N）」)
        self.show_all_btn = ShowAllButton(self)
        self.show_all_btn.add_table(self.table, LOGIN_PLATFORMS)
        self.show_all_btn.set_visible_platforms(scope_of(self))
        row = QHBoxLayout()
        row.addWidget(self.btn_refresh)
        row.addWidget(self.btn_folder)
        row.addWidget(self.show_all_btn)
        row.addWidget(self.status, 1)
        row.addWidget(close)

        lay = QVBoxLayout(self)
        lay.addWidget(tip)
        lay.addWidget(self.table, 1)
        lay.addLayout(row)
        self._pick_buttons: dict[str, QPushButton] = {}
        self._logout_buttons: dict[str, QPushButton] = {}
        settle_default(self, None)
        self.refresh()

    # ------------------------------------------------------------------ table
    @property
    def busy(self) -> bool:
        w = self._worker
        try:
            return w is not None and w.isRunning()
        except RuntimeError:
            return False

    def refresh(self) -> None:
        """Re-read every cookie source in a worker thread; the table is filled by :meth:`_apply`."""
        if self._shut:
            return
        self._seq += 1
        seq, s = self._seq, self.s
        self.status.setText("正在读取 Cookie 文件…")
        self.btn_refresh.setEnabled(False)
        old, self._worker = self._worker, None
        if old is not None:                                              # superseded: result ignored by seq
            release(old)
        w = FnWorker(lambda stop: all_cookie_status(s))                  # no Qt parent: see qthreads
        QObject.connect(
            w,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, seq=seq, w=w: self._apply(seq, w, res, err),
            Qt.QueuedConnection,
        )
        self._worker = w
        w.start()

    def wait_idle(self, timeout: float = 10.0) -> bool:
        """Process events until the pending read has been applied (tests / callers).  True when idle."""
        from PySide6.QtWidgets import QApplication

        t0 = time.monotonic()
        while self._worker is not None and time.monotonic() - t0 < timeout:
            QApplication.processEvents()
            time.sleep(0.005)
        QApplication.processEvents()
        return self._worker is None

    def _apply(self, seq: int, w: FnWorker, res, err) -> None:
        if w is self._worker:
            self._worker = None
            release(w)
        if seq != self._seq or self._shut:
            return                                                       # an older read, or window closed
        self.btn_refresh.setEnabled(True)
        if err or not isinstance(res, dict):
            self.status.setText(f"读取失败：{err or '无结果'}")
            return
        self.status.setText("")
        self.statuses = res
        self.show_all_btn.set_visible_platforms(scope_of(self))     # (我使用的平台 afresh, as the files are)
        for i, p in enumerate(LOGIN_PLATFORMS):
            st = self.statuses[p]
            self._set(i, COL_PLATFORM, PLATFORM_LABELS[Platform(p)], color=ui_color(p))
            acc = account_text(p) if st.source == "login" else ""        # v0.11: who the login window saw
            tip = [st.path or ""] + ([f"账号：{acc}"] if acc else [])
            self._set(i, COL_SOURCE, st.source_text, tip="\n".join(x for x in tip if x))
            shows_file = st.source in ("login", "file") and st.state not in ("no_file",)
            self._set(i, COL_COUNT, str(st.count) if shows_file else "", align=Qt.AlignCenter)
            self._set(i, COL_DOMAINS, ", ".join(st.domains) if shows_file else "", tip="\n".join(st.domains))
            self._set(i, COL_EXPIRY, st.expiry_text() if shows_file else "",
                      tip="关键 Cookie：" + ", ".join(SESSION_COOKIES.get(p, ())))
            self._set(i, COL_STATE, st.state_text, tip=st.detail(), color=ui_color(st.color) if st.color else None,
                      bold=st.state in ("expired", "missing_key", "no_file", "malformed"))
            wdg = self._actions(p, st)
            self.table.setCellWidget(i, COL_ACTIONS, wdg)
            if i == 0:                      # cell widgets are invisible to ResizeToContents: size the column by hand
                self.table.setColumnWidth(COL_ACTIONS, wdg.sizeHint().width() + 4)
        self.table.resizeRowsToContents()
        settle_default(self, None)          # (the row buttons are new: Enter presses none of them)
        if not self._sized:
            # wide enough for every column at once (fonts differ per machine): no horizontal scrollbar
            self._sized = True
            need = self.table.horizontalHeader().length() + self.table.verticalScrollBar().sizeHint().width() + 48
            if need > self.width():
                self.resize(need, self.height())

    def _set(self, row: int, col: int, text: str, tip: str = "", color=None, align=None, bold: bool = False) -> None:
        it = QTableWidgetItem(text)
        if col == COL_PLATFORM:
            from .theme import mark_icon, token

            it.setIcon(mark_icon(LOGIN_PLATFORMS[row]))
            color = token("text")
        if tip:
            it.setToolTip(tip)
        if color is not None and color.isValid():
            it.setForeground(color)
        if align is not None:
            it.setTextAlignment(align)
        if bold:
            f = it.font()
            f.setBold(True)
            it.setFont(f)
        self.table.setItem(row, col, it)

    def _actions(self, p: str, st: CookieStatus) -> QWidget:
        w = QWidget()
        h = QHBoxLayout(w)
        h.setContentsMargins(8, 2, 4, 2)          # (a gap after the 状态 text and between the rows, also at 150 %)
        h.setSpacing(6)
        pick = QPushButton("选择 cookies.txt…")
        pick.setToolTip("Netscape 格式的文件")
        pick.clicked.connect(lambda _=False, pp=p: self.pick_cookie_file(pp))
        out = QPushButton("退出登录")
        set_tier(out, "danger")                # (v0.16: 退出登录 is a danger button)
        out.setToolTip("删除登录助手保存的登录状态和内置浏览器里这个平台的会话（其它平台不受影响；"
                       "自己选择的 cookies.txt 不会被删除，只是不再使用）")
        out.setEnabled(st.source in ("login", "file"))
        out.clicked.connect(lambda _=False, pp=p: self._logout_clicked(pp))
        h.addWidget(pick)
        h.addWidget(out)
        self._pick_buttons[p], self._logout_buttons[p] = pick, out
        return w

    # ------------------------------------------------------------------ actions
    def apply_cookie_file(self, platform: str, path: str) -> bool:
        """Point ``platform`` at ``path`` (mode "file"), save and refresh -- the testable half of the picker.  v0.13:
        the main window's 小号 gate runs first (the window writes its live settings, which queued tasks read when they
        start, while it stays open); a choice that could not be saved is not kept and the gate is undone."""
        undo = before_first_login(self, platform, "file")
        old = self.s.cookies.get(platform)
        c = dict(old or {})
        c.setdefault("browser", "firefox")
        c.update(mode="file", file=path)
        self.s.cookies[platform] = c
        try:
            self.s.save()
        except OSError as e:
            if old is None:
                self.s.cookies.pop(platform, None)
            else:
                self.s.cookies[platform] = old
            if callable(undo):
                undo()
            QMessageBox.warning(self, "保存失败", f"无法保存 Cookie 设置：{e}")
            return False
        self.refresh()
        return True

    def pick_cookie_file(self, platform: str) -> None:
        f, _ = QFileDialog.getOpenFileName(self, f"选择 {PLATFORM_LABELS[Platform(platform)]} 的 cookies.txt", "",
                                           "Cookie 文件 (*.txt);;所有文件 (*)")
        if f:
            self.apply_cookie_file(platform, f)

    def _logout_clicked(self, platform: str) -> bool:
        """The row's 「退出登录」: asks first (「取消」 is the default).  True when logged out."""
        if not confirm_logout(self, platform):
            return False
        self.logout(platform)
        return True

    def logout(self, platform: str) -> None:
        logout(platform, self.s)
        self.refresh()

    def _open_folder(self) -> None:
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(cookies_dir())))

    # ------------------------------------------------------------------ lifetime
    def shutdown(self) -> None:
        """Let a running read go (idempotent, never blocks); every close path ends here."""
        if self._shut:
            return
        self._shut = True
        w, self._worker = self._worker, None
        if w is not None:
            w.cancel()
            disconnect_all(w.done)
            release(w)

    def done(self, r: int) -> None:  # noqa: N802 - QDialog override (accept / reject / Esc end here)
        self.shutdown()
        super().done(r)

    def closeEvent(self, ev) -> None:  # noqa: N802
        self.shutdown()
        super().closeEvent(ev)


__all__ = ["CookieStatusDialog", "COLUMNS"]
