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
    detect_running_variant,
    download_and_stage_release,
)
from ..guards import settle_default
from .theme import DARK_THEMES, studio_theme
from .widgets import StatusBadge, StudioCard, polish_studio_dialog, style_dialog_buttons

CLOSE_WHILE_APPLYING = "正在下载或校验新版本，请等待完成后再关闭（或先取消更新）。"

# Running check/apply threads detached when the dialog closes: kept alive until finished
# so Qt never aborts on destroying a running QThread.
_ORPHANS: set[QThread] = set()


def _fmt_size(size_bytes: int) -> str:
    n = int(size_bytes or 0)
    if n <= 0:
        return ""
    if n >= 1024 * 1024:
        return f"{n / (1024 * 1024):.1f} MB"
    if n >= 1024:
        return f"{n / 1024:.0f} KB"
    return f"{n} B"


def _variant_label(variant: str) -> str:
    return "完整版 (Full)" if str(variant or "").lower() == "full" else "精简版 (Lite)"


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
        variant: str,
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
    """COZONE client self-update dialog (monochrome Pearl UI)."""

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
        self.setWindowTitle("检查应用更新")
        self.setMinimumWidth(560)
        self.resize(620, 500)

        self._host = host_obj
        self._request_app_quit = request_app_quit
        self._info: AppReleaseInfo | None = preloaded_info
        self._worker: QThread | None = None
        self._worker_mode: str = ""
        self._cancel_event = threading.Event()
        self._current_variant = (
            preloaded_info.current_variant if preloaded_info is not None else detect_running_variant()
        )
        self._current_version = (
            preloaded_info.current_version if preloaded_info is not None else _APP_VERSION
        )

        root = QVBoxLayout(self)
        polish_studio_dialog(
            self,
            root,
            "检查应用更新",
            "校验安装包通过后自动重启",
        )

        # Summary card: current version/variant + latest version badge + variant selector
        summary_card = StudioCard(self, padding=(14, 12, 14, 12), spacing=10)
        sc_lay = summary_card.body_layout()

        top_row = QHBoxLayout()
        top_row.setSpacing(10)

        ver_col = QVBoxLayout()
        ver_col.setSpacing(2)
        self.current_label = QLabel(
            f"当前版本：v{self._current_version} · {_variant_label(self._current_variant)}",
            summary_card,
        )
        self.current_label.setTextFormat(Qt.PlainText)
        vf = QFont(self.current_label.font())
        vf.setWeight(QFont.Weight.DemiBold)
        self.current_label.setFont(vf)
        ver_col.addWidget(self.current_label)

        self.published_label = QLabel("发布渠道：GitHub Releases", summary_card)
        self.published_label.setTextFormat(Qt.PlainText)
        self.published_label.setProperty("role", "muted")
        ver_col.addWidget(self.published_label)
        top_row.addLayout(ver_col, 1)

        self.latest_badge = StatusBadge("检查中…", role="muted", parent=summary_card)
        top_row.addWidget(self.latest_badge, 0, Qt.AlignVCenter)
        sc_lay.addLayout(top_row)

        self.variant_row_widget = QWidget(summary_card)
        variant_row = QHBoxLayout(self.variant_row_widget)
        variant_row.setContentsMargins(0, 0, 0, 0)
        variant_row.setSpacing(10)
        var_lbl = QLabel("安装包版本：", self.variant_row_widget)
        var_lbl.setProperty("role", "muted")
        variant_row.addWidget(var_lbl)

        self.variant_combo = QComboBox(self.variant_row_widget)
        self.variant_combo.addItem("完整版（内置浏览器）", "full")
        self.variant_combo.addItem("精简版", "lite")
        default_idx = 0 if self._current_variant == "full" else 1
        self.variant_combo.setCurrentIndex(default_idx)
        self.variant_combo.currentIndexChanged.connect(self._sync_install_button)
        variant_row.addWidget(self.variant_combo, 1)
        sc_lay.addWidget(self.variant_row_widget)

        root.addWidget(summary_card)

        # Release notes
        notes_title = QLabel("更新说明", self)
        notes_title.setProperty("role", "muted")
        root.addWidget(notes_title)

        self.notes_view = QTextBrowser(self)
        self.notes_view.setOpenExternalLinks(True)
        self.notes_view.setReadOnly(True)
        self.notes_edit = self.notes_view  # alias for test compatibility
        self._apply_notes_style()
        root.addWidget(self.notes_view, 1)

        # Progress & status
        self.progress_bar = QProgressBar(self)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setTextVisible(True)
        root.addWidget(self.progress_bar)

        self.status_label = QLabel("准备就绪", self)
        self.status_label.setTextFormat(Qt.PlainText)
        self.status_label.setWordWrap(True)
        self.status_label.setProperty("role", "muted")
        root.addWidget(self.status_label)

        # Action buttons
        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        self.btn_check = QPushButton("重新检查", self)
        self.btn_install = QPushButton("下载并自动安装", self)
        self.btn_install.setEnabled(False)
        self.btn_github = QPushButton("前往 GitHub", self)
        self.btn_close = QPushButton("关闭", self)

        style_dialog_buttons(
            primary=(self.btn_install,),
            pill=(self.btn_check, self.btn_github, self.btn_close),
        )
        btn_row.addWidget(self.btn_check)
        btn_row.addWidget(self.btn_install)
        btn_row.addWidget(self.btn_github)
        btn_row.addStretch(1)
        btn_row.addWidget(self.btn_close)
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
        val = str(getattr(settings, "proxy", "") or "").strip()
        return val or None

    def _running(self) -> bool:
        return self._worker is not None

    def _checking(self) -> bool:
        return self._worker is not None and self._worker_mode == "check"

    def _applying(self) -> bool:
        return self._worker is not None and self._worker_mode == "apply"

    def selected_variant(self) -> str:
        data = self.variant_combo.currentData()
        return "lite" if str(data or "").lower() == "lite" else "full"

    def _has_selected_asset(self) -> bool:
        if self._info is None:
            return False
        if self.selected_variant() == "lite":
            return bool(self._info.lite_asset_url)
        return bool(self._info.full_asset_url)

    def _apply_notes_style(self) -> None:
        is_dark = studio_theme.name in DARK_THEMES
        toks = getattr(studio_theme, "tokens", {}) or {}
        bg = toks.get("input") or ("#0d0d10" if is_dark else "#f8f8fa")
        border = toks.get("border") or ("#24242b" if is_dark else "#e4e4e7")
        text = "#f4f4f6" if is_dark else "#18181b"
        muted = "#d4d4d8" if is_dark else "#3f3f46"
        code_bg = "#18181d" if is_dark else "#ededf0"
        self.notes_view.setStyleSheet(
            f"QTextBrowser {{"
            f" background-color: {bg};"
            f" color: {muted};"
            f" border: 1px solid {border};"
            f" border-radius: 8px;"
            f" padding: 10px 12px;"
            f"}}"
        )
        self.notes_view.document().setDefaultStyleSheet(
            f"body {{ color: {muted}; font-size: 13px; line-height: 1.55; }}"
            f"h1, h2, h3, h4 {{ color: {text}; font-weight: 600; margin-top: 10px; margin-bottom: 4px; }}"
            f"strong, b {{ color: {text}; }}"
            f"p {{ margin-top: 4px; margin-bottom: 6px; }}"
            f"ul, ol {{ margin-top: 4px; margin-bottom: 6px; }}"
            f"li {{ color: {muted}; margin-bottom: 3px; }}"
            f"a {{ color: {text}; text-decoration: underline; }}"
            f"code, pre {{ background-color: {code_bg}; color: {text}; font-family: Consolas, monospace; }}"
            f"hr {{ border: none; border-top: 1px solid {border}; }}"
        )

    def _sync_install_button(self) -> None:
        has_update = bool(self._info is not None and self._info.update_available)
        show_install_ui = has_update or self._applying()
        self.btn_install.setVisible(show_install_ui)
        self.variant_row_widget.setVisible(show_install_ui)
        self.progress_bar.setVisible(self._checking() or self._applying())
        can_install = not self._running() and has_update and self._has_selected_asset()
        self.btn_install.setEnabled(can_install)

    def _set_busy(self, busy: bool, *, mode: str = "") -> None:
        self.btn_check.setEnabled(not busy)
        self.variant_combo.setEnabled(not busy)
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
        for sig_name in ("checked", "failed", "progress", "staged", "finished"):
            sig = getattr(worker, sig_name, None)
            if sig is not None:
                try:
                    sig.disconnect()
                except (RuntimeError, TypeError):
                    pass
        try:
            worker.setParent(None)
        except RuntimeError:
            pass
        try:
            running = worker.isRunning()
        except RuntimeError:
            return
        if not running:
            worker.deleteLater()
            return
        _ORPHANS.add(worker)

        def _cleanup(w: QThread = worker) -> None:
            _ORPHANS.discard(w)
            try:
                w.deleteLater()
            except RuntimeError:
                pass

        worker.finished.connect(_cleanup)
        if not worker.isRunning():
            _cleanup()

    def _apply_release_info(self, info: AppReleaseInfo) -> None:
        self._info = info
        self.current_label.setText(
            f"当前版本：v{info.current_version} · {_variant_label(info.current_variant)}"
        )
        if info.published_at:
            self.published_label.setText(f"发布时间：{info.published_at}")

        full_sz = _fmt_size(info.full_asset_size)
        lite_sz = _fmt_size(info.lite_asset_size)
        self.variant_combo.setItemText(
            0,
            f"完整版（内置浏览器）{' · ' + full_sz if full_sz else ''}",
        )
        self.variant_combo.setItemText(
            1,
            f"精简版{' · ' + lite_sz if lite_sz else ''}",
        )

        if info.update_available:
            self.latest_badge.set_badge(f"发现新版本 v{info.version}", "accent")
            self.status_label.setText(f"可更新至 v{info.version}，点击「下载并自动安装」即可升级。")
        else:
            self.latest_badge.set_badge(f"已是最新 v{info.version}", "ok")
            self.status_label.setText(f"当前已是最新版本 v{info.current_version}。")

        notes = info.body.strip() or f"### COZONE {info.tag_name or 'v' + info.version}\n\n（该版本未填写更新说明）"
        self._apply_notes_style()
        self.notes_view.setMarkdown(notes)
        self._sync_install_button()
        self.release_checked.emit(info)

    # ------------------------------------------------------------------ actions
    def check(self) -> None:
        if self._running():
            return
        self.latest_badge.set_badge("检查中…", "muted")
        self.status_label.setText("正在检查 GitHub Releases 最新版本…")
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
            variant=self.selected_variant(),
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
