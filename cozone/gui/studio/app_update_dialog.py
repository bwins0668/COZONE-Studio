"""Studio dialog for checking, downloading, and installing COZONE app updates."""
from __future__ import annotations

import threading
from pathlib import Path
from typing import Callable

from PySide6.QtCore import Qt, QThread, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QFont
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from ... import __version__ as _APP_VERSION
from ...core.app_updater import (
    RELEASES_WEB_URL,
    AppReleaseInfo,
    apply_staged_update,
    check_latest_release,
    download_and_stage_release,
)
from ..guards import settle_default
from ..qthreads import disconnect_all, release
from .widgets import StatusBadge, StudioCard, polish_studio_dialog, style_dialog_buttons

CLOSE_WHILE_APPLYING = "正在下载或校验新版本，请等待完成后再关闭（或先取消更新）。"


def _fmt_size(size_bytes: int) -> str:
    n = int(size_bytes or 0)
    if n <= 0:
        return ""
    if n >= 1024 * 1024:
        return f"{n / (1024 * 1024):.1f} MB"
    if n >= 1024:
        return f"{n / 1024:.0f} KB"
    return f"{n} B"


class _CheckWorker(QThread):
    """Queries GitHub Releases off the GUI thread."""

    checked = Signal(object)
    failed = Signal(str)

    def __init__(self, *, proxy: str | None = None):
        super().__init__(None)
        self._proxy = proxy

    def run(self) -> None:
        try:
            info = check_latest_release(proxy=self._proxy)
            self.checked.emit(info)
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(str(exc))


class _ApplyWorker(QThread):
    """Downloads, verifies, extracts, and self-checks a release archive off the GUI thread."""

    progress = Signal(int, str, int, int)
    staged = Signal(object)
    failed = Signal(str)

    def __init__(
        self,
        info: AppReleaseInfo,
        *,
        variant: str = "full",
        proxy: str | None = None,
        cancel_event: threading.Event | None = None,
    ):
        super().__init__(None)
        self._info = info
        self._variant = variant
        self._proxy = proxy
        self._cancel_event = cancel_event or threading.Event()

    def run(self) -> None:
        try:
            staged_dir = download_and_stage_release(
                self._info,
                variant=self._variant,
                proxy=self._proxy,
                progress_cb=lambda pct, msg, done_b, total_b: self.progress.emit(pct, msg, done_b, total_b),
                cancel_check=self._cancel_event.is_set,
            )
            self.staged.emit(staged_dir)
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(str(exc))


class AppUpdateDialog(QDialog):
    """Compact Full-only self-update dialog (monochrome Pearl UI)."""

    release_checked = Signal(object)

    def __init__(
        self,
        host_obj=None,
        parent=None,
        *,
        preloaded_info: AppReleaseInfo | None = None,
        request_app_quit: Callable[[], None] | None = None,
    ):
        super().__init__(parent)
        self.setWindowTitle("检查更新")
        self.setMinimumWidth(420)
        self.resize(440, 235)

        self._host = host_obj
        self._request_app_quit = request_app_quit
        self._info: AppReleaseInfo | None = preloaded_info
        self._worker: QThread | None = None
        self._worker_mode: str = ""
        self._cancel_event = threading.Event()
        self._current_version = (
            preloaded_info.current_version if preloaded_info is not None else _APP_VERSION
        )

        root = QVBoxLayout(self)
        polish_studio_dialog(
            self,
            root,
            "检查更新",
            "下载校验完成后自动重启",
        )

        # Compact summary card: prominent version headline + current version + status badge
        summary_card = StudioCard(self, padding=(14, 12, 14, 12), spacing=8)
        sc_lay = summary_card.body_layout()

        top_row = QHBoxLayout()
        top_row.setSpacing(10)

        ver_col = QVBoxLayout()
        ver_col.setSpacing(4)
        self.headline_label = QLabel("正在检查更新…", summary_card)
        self.headline_label.setTextFormat(Qt.PlainText)
        hf = QFont(self.headline_label.font())
        hf.setPointSize(14)
        hf.setWeight(QFont.Weight.DemiBold)
        self.headline_label.setFont(hf)
        ver_col.addWidget(self.headline_label)

        self.current_label = QLabel(f"当前版本：v{self._current_version}", summary_card)
        self.current_label.setTextFormat(Qt.PlainText)
        self.current_label.setProperty("role", "muted")
        ver_col.addWidget(self.current_label)
        top_row.addLayout(ver_col, 1)

        self.latest_badge = StatusBadge("检查中…", role="muted", parent=summary_card)
        top_row.addWidget(self.latest_badge, 0, Qt.AlignVCenter)
        sc_lay.addLayout(top_row)

        root.addWidget(summary_card)

        # Hidden legacy child widgets (Full-only & zero changelog clutter)
        self.variant_row_widget = QWidget(self)
        self.variant_combo = QComboBox(self.variant_row_widget)
        self.variant_combo.addItem("完整版", "full")
        self.variant_combo.setCurrentIndex(0)
        self.variant_row_widget.hide()

        self.notes_view = QTextBrowser(self)
        self.notes_view.setOpenExternalLinks(True)
        self.notes_view.setReadOnly(True)
        self.notes_view.hide()
        self.notes_edit = self.notes_view  # alias for test compatibility

        # Progress & status
        self.progress_bar = QProgressBar(self)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setTextVisible(True)
        self.progress_bar.hide()
        root.addWidget(self.progress_bar)

        self.status_label = QLabel("正在检查最新版本…", self)
        self.status_label.setTextFormat(Qt.PlainText)
        self.status_label.setWordWrap(True)
        self.status_label.setProperty("role", "muted")
        root.addWidget(self.status_label)

        root.addStretch(1)

        # Action buttons
        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        self.btn_check = QPushButton("重新检查", self)
        self.btn_github = QPushButton("前往 GitHub", self)
        self.btn_github.hide()
        self.btn_close = QPushButton("关闭", self)
        self.btn_install = QPushButton("一键更新", self)
        self.btn_install.setEnabled(False)

        style_dialog_buttons(
            primary=(self.btn_install,),
            pill=(self.btn_check, self.btn_github, self.btn_close),
        )
        btn_row.addWidget(self.btn_check)
        btn_row.addWidget(self.btn_github)
        btn_row.addStretch(1)
        btn_row.addWidget(self.btn_close)
        btn_row.addWidget(self.btn_install)
        root.addLayout(btn_row)

        self.btn_check.clicked.connect(self.check)
        self.btn_install.clicked.connect(self.start_install)
        self.btn_github.clicked.connect(self.open_github)
        self.btn_close.clicked.connect(self.close)
        settle_default(self, None)
        self._sync_install_button()

        if preloaded_info is not None:
            self._apply_release_info(preloaded_info)
        else:
            self.check()

    # ------------------------------------------------------------------ helpers
    def _proxy(self) -> str | None:
        settings = getattr(self._host, "s", None)
        if settings is None:
            return None
        val = ""
        proxy_for = getattr(settings, "proxy_for", None)
        if callable(proxy_for):
            try:
                val = str(proxy_for("sites") or "").strip()
            except Exception:
                val = ""
        if not val:
            val = str(getattr(settings, "proxy", "") or "").strip()
        return val or None

    def _running(self) -> bool:
        return self._worker is not None

    def _checking(self) -> bool:
        return self._worker is not None and self._worker_mode == "check"

    def _applying(self) -> bool:
        return self._worker is not None and self._worker_mode == "apply"

    def selected_variant(self) -> str:
        return "full"

    def _has_selected_asset(self) -> bool:
        return bool(self._info is not None and self._info.full_asset_url)

    def _sync_install_button(self) -> None:
        has_update = bool(self._info is not None and self._info.update_available)
        show_install_ui = has_update or self._applying()
        self.btn_install.setVisible(show_install_ui)
        self.btn_check.setVisible(not show_install_ui)
        self.btn_close.setText("稍后" if has_update else "关闭")
        self.variant_row_widget.hide()
        self.notes_view.hide()
        self.progress_bar.setVisible(self._checking() or self._applying())
        can_install = not self._running() and has_update and self._has_selected_asset()
        self.btn_install.setEnabled(can_install)

    def _set_busy(self, busy: bool, *, mode: str = "") -> None:
        self.btn_check.setEnabled(not busy)
        if busy:
            self.btn_install.setEnabled(False)
            if mode == "check":
                self.progress_bar.setRange(0, 0)
            else:
                self.progress_bar.setRange(0, 100)
        else:
            self.progress_bar.setRange(0, 100)
        self._sync_install_button()
        self.btn_close.setEnabled(not (busy and mode == "apply"))

    def _detach_worker(self) -> None:
        worker, self._worker, self._worker_mode = self._worker, None, ""
        if worker is None:
            return
        sigs = [getattr(worker, name, None) for name in ("checked", "failed", "progress", "staged", "finished")]
        disconnect_all(*(sig for sig in sigs if sig is not None))
        release(worker)

    def _apply_release_info(self, info: AppReleaseInfo) -> None:
        self._info = info
        self._current_version = info.current_version
        self.current_label.setText(f"当前版本：v{info.current_version}")

        if info.update_available:
            self.headline_label.setText(f"发布了 v{info.version}")
            self.latest_badge.set_badge("发现新版本", "accent")
            if info.full_asset_url:
                full_sz = _fmt_size(info.full_asset_size)
                if full_sz:
                    self.status_label.setText(f"安装包大小约 {full_sz}，下载校验完成后自动重启。")
                else:
                    self.status_label.setText("下载校验完成后将自动重启应用。")
            else:
                self.status_label.setText("该版本暂未提供完整安装包，请稍后再试。")
        else:
            self.headline_label.setText(f"当前已是最新版本 v{info.current_version}")
            self.latest_badge.set_badge("已是最新", "ok")
            self.status_label.setText("当前版本已是最新，无需更新。")

        self._sync_install_button()
        self.release_checked.emit(info)

    # ------------------------------------------------------------------ actions
    def check(self) -> None:
        if self._running():
            return
        self.headline_label.setText("正在检查更新…")
        self.latest_badge.set_badge("检查中…", "muted")
        self.status_label.setText("正在检查最新版本…")
        worker = _CheckWorker(proxy=self._proxy())
        self._worker = worker
        self._worker_mode = "check"
        worker.checked.connect(self._on_checked)
        worker.failed.connect(self._on_check_failed)
        worker.finished.connect(self._on_worker_finished)
        self._set_busy(True, mode="check")
        worker.start()

    def start_install(self) -> None:
        if (
            self._running()
            or self._info is None
            or not self._info.update_available
            or not self._has_selected_asset()
        ):
            return
        self._cancel_event.clear()
        self.progress_bar.setValue(0)
        self.status_label.setText(f"正在准备下载 v{self._info.version}…")
        worker = _ApplyWorker(
            self._info,
            variant="full",
            proxy=self._proxy(),
            cancel_event=self._cancel_event,
        )
        self._worker = worker
        self._worker_mode = "apply"
        worker.progress.connect(self._on_progress)
        worker.staged.connect(self._on_staged)
        worker.failed.connect(self._on_apply_failed)
        worker.finished.connect(self._on_worker_finished)
        self._set_busy(True, mode="apply")
        worker.start()

    def cancel_apply(self) -> None:
        """Request cancellation of an in-flight download/staging operation."""
        if self._applying():
            self._cancel_event.set()
            self.status_label.setText("正在取消更新…")

    def open_github(self) -> None:
        url = (self._info.html_url if self._info and self._info.html_url else RELEASES_WEB_URL)
        QDesktopServices.openUrl(QUrl(url))

    # ------------------------------------------------------------------ slots
    def _on_checked(self, info: AppReleaseInfo) -> None:
        self._apply_release_info(info)

    def _on_check_failed(self, msg: str) -> None:
        self.headline_label.setText("检查更新失败")
        self.latest_badge.set_badge("检查失败", "err")
        self.status_label.setText(f"检查更新失败：{msg}")

    def _on_progress(self, pct: int, msg: str, done_bytes: int, total_bytes: int) -> None:
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(max(0, min(100, int(pct))))
        if total_bytes > 0 and done_bytes > 0:
            self.status_label.setText(f"{msg} ({_fmt_size(done_bytes)} / {_fmt_size(total_bytes)})")
        elif msg:
            self.status_label.setText(msg)

    def _on_staged(self, staged_dir: Path) -> None:
        if self._info is None:
            return
        try:
            self.status_label.setText("新版本自检通过，正在启动更新助手并重启应用…")
            apply_staged_update(Path(staged_dir), version=self._info.version)
        except Exception as exc:  # noqa: BLE001
            self.latest_badge.set_badge("应用失败", "err")
            self.status_label.setText(f"启动更新助手失败：{exc}")
            return

        self._worker = None
        self._worker_mode = ""
        self.progress_bar.setValue(100)
        self.accept()
        if callable(self._request_app_quit):
            self._request_app_quit()
        else:
            app = QApplication.instance()
            if app is not None:
                app.quit()

    def _on_apply_failed(self, msg: str) -> None:
        self.latest_badge.set_badge("更新失败", "err")
        self.status_label.setText(f"更新失败：{msg}")

    def _on_worker_finished(self) -> None:
        worker = self._worker
        self._worker = None
        self._worker_mode = ""
        if worker is not None:
            try:
                worker.deleteLater()
            except RuntimeError:
                pass
        self._set_busy(False)

    # ------------------------------------------------------------------ close guards
    def done(self, result: int) -> None:  # noqa: N802
        if self._applying() and not self._cancel_event.is_set():
            self.status_label.setText(CLOSE_WHILE_APPLYING)
            return
        if self._running():
            self._detach_worker()
        super().done(result)

    def closeEvent(self, event) -> None:  # noqa: N802
        if self._applying() and not self._cancel_event.is_set():
            self.status_label.setText(CLOSE_WHILE_APPLYING)
            event.ignore()
            return
        super().closeEvent(event)
