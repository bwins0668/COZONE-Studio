"""平台状态: table of the daily platform health probes (core/health.py) + 「立即探测」.

The dialog never probes by itself: 「立即探测」 calls ``start_probe()`` (the main window), which runs a
:class:`HealthWorker` QThread so the UI stays responsive, and the main window calls :meth:`refresh`
when results arrive.  Non-modal, one instance (the main window keeps it like the subscriptions dialog).

v0.16: the table lists 「我使用的平台」 (「显示全部平台（N）」 shows the rest, greyed); 「立即探测」 probes the listed
platforms that are probed automatically (never Instagram: this network is rate-limited there); 「探测一次」 probes the
selected row only - also Instagram.  Enter presses no button (it used to start a probe of every platform).
"""
from __future__ import annotations

import inspect
import time
from collections.abc import Callable
from typing import Optional

from PySide6.QtCore import QSettings, QThread, QUrl, Qt, Signal
from PySide6.QtGui import QColor, QDesktopServices, QPalette
from PySide6.QtWidgets import (QAbstractItemView, QDialog, QHBoxLayout, QHeaderView, QLabel, QPushButton,
                               QTableWidget, QTableWidgetItem, QVBoxLayout)

from ..core import platforms as PF
from ..core.health import HealthProbe, HealthStore, ProbeResult, kind_text, platform_label
from ..core.probe_urls import PLATFORMS
from .app import ui_color
from .guards import settle_default
from .platform_rows import ShowAllButton, scope_of
from .qthreads import disconnect_all, release

COLUMNS = ["平台", "上次探测", "结果", "耗时", "最近错误"]
COL_PLATFORM, COL_AT, COL_RESULT, COL_ELAPSED, COL_ERROR = range(5)
DEFAULT_SIZE = (820, 410)                        # 8 platform rows without a scroll bar
TIP_TEXT = ("每天匿名解析一条公开链接检查「我使用的平台」，不下载，跳过 Instagram。"
            "若改版或限流导致失败，可更新内核或稍后重试。")
NO_AUTO = "不自动探测"
NO_AUTO_TIP = "{label} 容易限流，可手动匿名探测"
NOT_MINE_TIP = "未列入常用平台，不自动探测"
PROBE_ONE = "探测一次"
PROBE_ONE_TIP = "匿名探测选中的平台"
PROBE_ALL_TIP = "探测列表，跳过 Instagram"
NOTHING_TO_PROBE = "列表里没有自动探测的平台：选中一行点「探测一次」"


class HealthWorker(QThread):
    """Runs ``probe.run(platforms)`` off the GUI thread; ``results_ready(dict)`` carries the outcome."""

    results_ready = Signal(object)          # dict[platform, ProbeResult]
    progress = Signal(str, object)          # platform, ProbeResult | None (skipped)

    def __init__(self, probe: HealthProbe, platforms: Optional[list[str]] = None, parent=None):
        super().__init__(parent)
        self.probe = probe
        # (v0.16: None = the probe's default list - never Instagram; an empty list probes nothing)
        self.platforms = None if platforms is None else list(platforms)
        self.results: dict[str, ProbeResult] = {}

    def run(self) -> None:  # noqa: D401 - QThread entry point
        try:
            self.results = self.probe.run(self.platforms, progress=self.progress.emit)
        except Exception:  # noqa: BLE001 - a crashed probe run must not take the GUI down
            self.results = {}
        self.results_ready.emit(self.results)

    def cancel(self) -> None:
        self.probe.cancel()

    def detach(self) -> bool:
        """Let the thread end on its own after its owner gave up waiting (the main window's ``_shutdown``):
        the result / progress signals are disconnected, the thread is unparented and deleted when finished
        (``qthreads.release``), so the window can be destroyed while ``taskkill`` / ``busy_wait`` finish.
        Returns True when the thread had already finished."""
        disconnect_all(self.results_ready, self.progress, self.finished)
        return release(self)


def _fmt_time(ts: float) -> str:
    if not ts:
        return "从未"
    lt = time.localtime(ts)
    fmt = "%H:%M" if lt[:3] == time.localtime()[:3] else "%m-%d %H:%M"
    return time.strftime(fmt, lt)


def status_colors(palette: QPalette) -> tuple[QColor, QColor, QColor]:
    """(ok, failed, muted) foreground colours that read on the current (light or dark) base colour.  In dark
    mode 失败 is the theme's ``error`` colour (the same red as a failed task / subscription) and the muted
    text is the theme's ``muted`` grey, which is a step brighter than the placeholder colour."""
    dark = palette.color(QPalette.Base).lightness() < 128
    ok = QColor("#2e8b57").lighter(150) if dark else QColor("#1e7b3c")
    bad = ui_color("error", dark=True) if dark else QColor("#c0392b")
    muted = ui_color("muted", dark=dark)
    if not muted.isValid():
        muted = palette.color(QPalette.PlaceholderText)
    return ok, bad, muted


class HealthDialog(QDialog):
    def __init__(self, store: HealthStore, start_probe: Callable[[], bool], is_running: Callable[[], bool],
                 parent=None):
        super().__init__(parent)
        self.store = store
        self.start_probe = start_probe
        self.is_running = is_running
        self.setWindowTitle("平台状态")
        self.resize(*DEFAULT_SIZE)
        self.setModal(False)

        tip = QLabel(TIP_TEXT)
        tip.setWordWrap(True)

        self.table = QTableWidget(len(PLATFORMS), len(COLUMNS))
        self.table.setHorizontalHeaderLabels(COLUMNS)
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.setWordWrap(False)
        h = self.table.horizontalHeader()
        for c, w in enumerate((110, 110, 150, 70)):
            h.resizeSection(c, w)
        # 结果 grows with its longest text ("失败（当前版本不支持）" is ~150 px) instead of eliding it
        h.setSectionResizeMode(COL_RESULT, QHeaderView.ResizeToContents)
        h.setSectionResizeMode(COL_ERROR, QHeaderView.Stretch)

        self.btn_probe = QPushButton("立即探测")
        self.btn_probe.setObjectName("primary")
        self.btn_probe.setToolTip(PROBE_ALL_TIP)
        self.btn_probe.clicked.connect(self._probe_now)
        self.btn_one = QPushButton(PROBE_ONE)
        self.btn_one.setToolTip(PROBE_ONE_TIP)
        self.btn_one.clicked.connect(self._probe_selected)
        self.btn_folder = QPushButton("打开记录文件夹")
        self.btn_folder.setToolTip("打开探测记录所在文件夹")
        self.btn_folder.clicked.connect(self._open_folder)
        close = QPushButton("关闭")
        close.clicked.connect(self.close)
        self.status = QLabel("")
        self.status.setForegroundRole(QPalette.PlaceholderText)
        # v0.16: 我使用的平台 (the other rows behind 「显示全部平台（N）」, greyed when shown)
        self.show_all_btn = ShowAllButton(self)
        self.show_all_btn.add_table(self.table, list(PLATFORMS))
        self.show_all_btn.set_visible_platforms(scope_of(self))
        self.show_all_btn.clicked.connect(self.refresh)
        btns = QHBoxLayout()
        btns.addWidget(self.btn_probe)
        btns.addWidget(self.btn_one)
        btns.addWidget(self.btn_folder)
        self.btn_matrix = QPushButton("平台总览…")
        self.btn_matrix.clicked.connect(self._open_matrix)
        btns.addWidget(self.btn_matrix)
        btns.addWidget(self.show_all_btn)
        btns.addWidget(self.status, 1)
        btns.addWidget(close)

        lay = QVBoxLayout(self)
        lay.addWidget(tip)
        lay.addWidget(self.table, 1)
        lay.addLayout(btns)
        self.table.itemSelectionChanged.connect(self._update_state)
        settle_default(self, None)
        self.refresh()
        try:
            geometry = self._geometry_store().value("platform/geometry")
            if geometry is not None:
                self.restoreGeometry(geometry)
        except (TypeError, ValueError):
            pass

    # ------------------------------------------------------------------ table
    @staticmethod
    def _geometry_store():
        from ..core.settings import app_dir

        return QSettings(str(app_dir() / "ui_state.ini"), QSettings.IniFormat)

    def done(self, result: int):
        saved = self._geometry_store()
        saved.setValue("platform/geometry", self.saveGeometry())
        saved.sync()
        super().done(result)

    def _open_matrix(self):
        from .platform_rows import window_hook

        open_tab = window_hook(self, "_open_settings_tab")
        if open_tab is not None:
            open_tab("platforms")

    def refresh(self) -> None:
        """Rebuild the table from the store (called by the main window when a probe run finishes)."""
        latest = self.store.latest()
        ok_c, bad_c, muted = status_colors(self.palette())
        self.show_all_btn.set_visible_platforms(scope_of(self))     # (我使用的平台 afresh after each run)
        for row, p in enumerate(PLATFORMS):
            r = latest.get(p)
            err = self.store.last_error(p)
            auto = not PF.is_known(p) or PF.info(p).auto_probe
            mine = p in self.show_all_btn.visible_platforms
            if r is None:
                values = [platform_label(p), "从未", "—" if auto else NO_AUTO, "—", err]
            else:
                res = "正常" if r.ok else f"失败（{kind_text(r.kind)}）"
                values = [platform_label(p), _fmt_time(r.at), res, f"{r.elapsed:.1f} 秒", err]
            for c, v in enumerate(values):
                it = QTableWidgetItem(v)
                it.setData(Qt.UserRole, p)
                if c == COL_PLATFORM and not (auto and mine):
                    it.setForeground(muted)                  # (v0.16: not probed automatically)
                    it.setToolTip((NO_AUTO_TIP if not auto else NOT_MINE_TIP).format(label=platform_label(p)))
                elif c == COL_RESULT and r is None and not auto:
                    it.setForeground(muted)
                    it.setToolTip(NO_AUTO_TIP.format(label=platform_label(p)))
                elif c == COL_RESULT and r is not None:
                    it.setForeground(ok_c if r.ok else bad_c)
                    it.setToolTip(v if (r.ok or not r.msg) else f"{v}\n{r.msg}")     # full result text + message
                elif c == COL_ERROR:
                    it.setToolTip(v)
                    if r is not None and r.ok:
                        it.setForeground(muted)          # an old error of a platform that is fine now
                elif r is None:
                    it.setForeground(muted)
                self.table.setItem(row, c, it)
        self._update_state()

    def _update_state(self) -> None:
        running = bool(self.is_running())
        self.btn_probe.setEnabled(not running)
        self.btn_probe.setText("探测中…" if running else "立即探测")
        self.btn_one.setEnabled(not running and bool(self.selected_platform()))
        last = self.store.last_run_at()
        if running:
            self.status.setText("正在探测，请稍候（每个平台最多 60 秒）…")
        else:
            self.status.setText(f"上次探测：{_fmt_time(last)}" if last else "还没有探测过")

    def set_running(self, running: bool) -> None:
        """Called by the main window when a probe starts / ends (the table is refreshed on results)."""
        self._update_state()
        if running:
            self.status.setText("正在探测，请稍候（每个平台最多 60 秒）…")

    def on_progress(self, platform: str, result) -> None:
        """One platform finished (from the worker thread via a queued signal)."""
        label = platform_label(platform)
        if result is None:
            self.status.setText(f"{label}：有任务正在下载，本轮跳过")
        else:
            self.status.setText(f"{label}：{'正常' if result.ok else '失败（' + kind_text(result.kind) + '）'}")

    # ------------------------------------------------------------------ actions
    def auto_platforms(self) -> list[str]:
        """What 「立即探测」 probes: the listed platforms that are probed automatically (never Instagram)."""
        return [p for row, p in enumerate(PLATFORMS) if not self.table.isRowHidden(row)
                and (not PF.is_known(p) or PF.info(p).auto_probe)]

    def selected_platform(self) -> str:
        """The platform of the selected row ('' when none)."""
        rows = {i.row() for i in self.table.selectedIndexes()}
        if len(rows) != 1:
            return ""
        it = self.table.item(rows.pop(), COL_PLATFORM)
        return str(it.data(Qt.UserRole) or "") if it is not None else ""

    def _start(self, platforms: list[str]) -> bool:
        # (a caller that only knows 「立即探测」 of every platform takes no list; a TypeError inside a probe that does
        # is that probe's own error, never a reason to probe something else)
        try:
            takes = bool(inspect.signature(self.start_probe).parameters)
        except (TypeError, ValueError):
            takes = True
        return bool(self.start_probe(platforms) if takes else self.start_probe())

    def _probe_now(self) -> None:
        if self.is_running():
            self._update_state()
            return
        plats = self.auto_platforms()
        if not plats:
            self.status.setText(NOTHING_TO_PROBE)
            return
        if self._start(plats):
            self.set_running(True)
        else:
            self.status.setText("无法开始探测（已有探测在进行，或已禁用）")

    def _probe_selected(self) -> None:
        """「探测一次」: the selected row's platform only (Instagram too: the user asked for it)."""
        p = self.selected_platform()
        if not p or self.is_running():
            self._update_state()
            return
        if self._start([p]):
            self.set_running(True)
        else:
            self.status.setText("无法开始探测（已有探测在进行，或已禁用）")

    def _open_folder(self) -> None:
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.store.path.parent)))
