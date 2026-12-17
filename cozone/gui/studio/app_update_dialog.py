"""Studio dialog for checking, downloading, and installing COZONE app updates."""
from __future__ import annotations

import math
import sys
import threading
import time
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QSize, Qt, QThread, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QFont, QPalette
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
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
    inspect_partial_download,
    installer_ready,
    is_windows_setup,
    planned_update_target,
    prepare_gui_install,
    remove_partial_download,
    start_gui_installer,
    use_gui_installer,
)
from ..guards import settle_default
from ..qthreads import FnWorker, disconnect_all, release
from . import theme as _theme_mod
from .theme import mono_font, studio_theme
from .widgets import (
    StatusBadge,
    StudioCard,
    _bind_theme_changed,
    polish_studio_dialog,
    style_dialog_buttons,
)

_INSTALLER_READY_TICKS = 150  # x 200 ms: the installer window must appear within 30 s
_UPDATE_STAGES: tuple[tuple[str, str], ...] = (
    ("download", "下载安装包"),
    ("verify", "校验 SHA-256"),
    ("launch", "启动安装向导"),
)
_STAGE_INDEX: dict[str, int] = {key: idx for idx, (key, _label) in enumerate(_UPDATE_STAGES)}
_PROGRESS_INTERVAL_S = 0.1  # at most ~10 queued progress updates per second
CLOSE_WHILE_APPLYING = "正在下载或校验新版本，关闭窗口将立即取消并清理临时文件。"
_NON_RESUMABLE_ERR_TOKENS = (
    "SHA-256",
    "PE",
    "MZ",
    "校验",
    "篡改",
    "非法",
    "拒绝",
    "降级",
    "超出安全限制",
    "空文件",
)


def has_installable_asset(info: AppReleaseInfo | None) -> bool:
    """A release may appear while the publisher is still uploading its files."""
    if info is None or not info.full_asset_url or not info.sha256_url:
        return False
    return is_windows_setup(info) if sys.platform == "win32" else True


def _fmt_size(size_bytes: int) -> str:
    n = int(size_bytes or 0)
    if n <= 0:
        return ""
    if n >= 1024 * 1024:
        return f"{n / (1024 * 1024):.1f} MB"
    if n >= 1024:
        return f"{n / 1024:.0f} KB"
    return f"{n} B"


def _fmt_speed(bytes_per_sec: float) -> str:
    bps = float(bytes_per_sec or 0.0)
    if not math.isfinite(bps) or bps <= 0.0:
        return ""
    if bps >= 1024 * 1024:
        return f"{bps / (1024 * 1024):.1f} MB/s"
    if bps >= 1024:
        return f"{bps / 1024:.0f} KB/s"
    return f"{max(1, int(round(bps)))} B/s"


def _fmt_eta(seconds: float) -> str:
    val = float(seconds or 0.0)
    if not math.isfinite(val) or val <= 0.0:
        return ""
    sec = max(1, int(round(val)))
    if sec < 60:
        return f"约剩 {sec} 秒"
    if sec < 3600:
        mins, rem_s = divmod(sec, 60)
        return f"约剩 {mins} 分" if rem_s == 0 else f"约剩 {mins} 分 {rem_s} 秒"
    hours, rem = divmod(sec, 3600)
    mins = rem // 60
    return f"约剩 {hours} 小时" if mins == 0 else f"约剩 {hours} 小时 {mins} 分"


class _DownloadSpeedTracker:
    """EMA download throughput and human-readable ETA estimator."""

    def __init__(
        self,
        *,
        alpha: float = 0.25,
        min_sample_dt: float = 0.05,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._alpha = max(0.05, min(0.95, float(alpha)))
        self._min_sample_dt = max(0.001, float(min_sample_dt))
        self._clock = clock
        self._last_bytes = 0
        self._last_time: float | None = None
        self._ema_bps = 0.0

    @property
    def ema_bps(self) -> float:
        return self._ema_bps

    def reset(self, initial_bytes: int = 0, *, now: float | None = None) -> None:
        self._last_bytes = max(0, int(initial_bytes or 0))
        self._last_time = self._clock() if now is None else float(now)
        self._ema_bps = 0.0

    def update(
        self,
        done_bytes: int,
        total_bytes: int = 0,
        *,
        now: float | None = None,
    ) -> tuple[float, float | None]:
        done = max(0, int(done_bytes or 0))
        total = max(0, int(total_bytes or 0))
        ts = self._clock() if now is None else float(now)
        if self._last_time is None or done < self._last_bytes:
            self._last_bytes = done
            self._last_time = ts
            self._ema_bps = 0.0
            return 0.0, None
        delta_b = done - self._last_bytes
        delta_t = ts - self._last_time
        if delta_b > 0 and delta_t >= self._min_sample_dt:
            inst_bps = delta_b / delta_t
            if self._ema_bps <= 0.0:
                self._ema_bps = inst_bps
            else:
                self._ema_bps = self._alpha * inst_bps + (1.0 - self._alpha) * self._ema_bps
            self._last_bytes = done
            self._last_time = ts
        eta_s = (total - done) / self._ema_bps if (self._ema_bps > 0.0 and total > done) else None
        return self._ema_bps, eta_s

    def format_metrics(
        self,
        done_bytes: int,
        total_bytes: int = 0,
        *,
        now: float | None = None,
    ) -> str:
        bps, eta_s = self.update(done_bytes, total_bytes, now=now)
        speed_txt = _fmt_speed(bps)
        eta_txt = _fmt_eta(eta_s) if eta_s is not None else ""
        return " · ".join(part for part in (speed_txt, eta_txt) if part)


def _relative_luminance(color: QColor | str) -> float:
    helper = getattr(_theme_mod, "relative_luminance", None)
    if callable(helper):
        return float(helper(color))
    c = color if isinstance(color, QColor) else QColor(color)

    def _lin(ch: float) -> float:
        return ch / 12.92 if ch <= 0.03928 else ((ch + 0.055) / 1.055) ** 2.4

    return 0.2126 * _lin(c.redF()) + 0.7152 * _lin(c.greenF()) + 0.0722 * _lin(c.blueF())


def _contrast_ratio(fg_hex: str | QColor, bg_hex: str | QColor) -> float:
    helper = getattr(_theme_mod, "wcag_contrast_ratio", None)
    if callable(helper):
        return float(helper(fg_hex, bg_hex))
    l1 = _relative_luminance(fg_hex)
    l2 = _relative_luminance(bg_hex)
    hi, lo = (l1, l2) if l1 >= l2 else (l2, l1)
    return (hi + 0.05) / (lo + 0.05)


def _ensure_min_contrast(
    fg_hex: str,
    bg_hex: str,
    *,
    dark_bg: bool = False,
    minimum: float = 4.5,
) -> str:
    helper = getattr(_theme_mod, "ensure_wcag_contrast", None)
    if callable(helper):
        resolved = helper(
            fg_hex,
            bg_hex,
            min_ratio=minimum,
            fallback_hex=studio_theme.token("text"),
        )
        res_hex = resolved.name() if isinstance(resolved, QColor) else str(resolved)
        if _contrast_ratio(res_hex, bg_hex) >= minimum:
            return res_hex
    if _contrast_ratio(fg_hex, bg_hex) >= minimum:
        return fg_hex
    candidate = QColor(fg_hex)
    if candidate.isValid():
        for _ in range(10):
            candidate = candidate.lighter(115) if dark_bg else candidate.darker(112)
            cand_name = candidate.name()
            if _contrast_ratio(cand_name, bg_hex) >= minimum:
                return cand_name
    for role in ("text", "accent_fg", "surface", "bg"):
        tok = studio_theme.token(role)
        if _contrast_ratio(tok, bg_hex) >= minimum:
            return tok
    return studio_theme.token("text")


class _CheckWorker(QThread):
    """Queries GitHub Releases off the GUI thread with immediate cancellation support."""

    checked = Signal(object)
    failed = Signal(str)

    def __init__(
        self,
        *,
        proxy: str | None = None,
        cancel_event: threading.Event | None = None,
    ):
        super().__init__(None)
        self._proxy = proxy
        self._cancel_event = cancel_event or threading.Event()

    def _is_cancelled(self) -> bool:
        return self._cancel_event.is_set() or self.isInterruptionRequested()

    def run(self) -> None:
        if self._is_cancelled():
            return
        try:
            info = check_latest_release(proxy=self._proxy)
            if not self._is_cancelled():
                self.checked.emit(info)
        except Exception as exc:  # noqa: BLE001
            if not self._is_cancelled():
                self.failed.emit(str(exc))


class _ApplyWorker(QThread):
    """Downloads and verifies the platform installer outside the UI thread."""

    progress = Signal(int, str, "qint64", "qint64")  # installers may exceed 2 GiB
    resumed = Signal("qint64", "qint64")
    sha256_ready = Signal(str)
    staged = Signal(object)
    failed = Signal(str)

    def __init__(
        self,
        info: AppReleaseInfo,
        *,
        variant: str = "full",
        proxy: str | None = None,
        cancel_event: threading.Event | None = None,
        staging_root: Path | None = None,
    ):
        super().__init__(None)
        self._info = info
        self._variant = variant
        self._proxy = proxy
        self._cancel_event = cancel_event or threading.Event()
        self._staging_root = staging_root
        self._last_progress: tuple[float, str] | None = None

    def _is_cancelled(self) -> bool:
        return self._cancel_event.is_set() or self.isInterruptionRequested()

    def _emit_progress(self, pct: int, msg: str, done_b: int, total_b: int) -> None:
        """Coalesce per-chunk bursts: emit on a new message, on completion, or every interval."""
        if self._is_cancelled():
            return
        now = time.monotonic()
        last = self._last_progress
        complete = int(pct) >= 100 or (int(total_b) > 0 and int(done_b) >= int(total_b))
        if (
            last is None
            or msg != last[1]
            or complete
            or now - last[0] >= _PROGRESS_INTERVAL_S
        ):
            self._last_progress = (now, msg)
            self.progress.emit(pct, msg, done_b, total_b)

    def run(self) -> None:
        self._last_progress = None
        if self._is_cancelled():
            remove_partial_download(self._info, self._staging_root)
            return
        try:
            staged_dir = download_and_stage_release(
                self._info,
                variant=self._variant,
                proxy=self._proxy,
                progress_cb=self._emit_progress,
                cancel_check=self._is_cancelled,
                staging_root=self._staging_root,
                sha256_cb=lambda digest: (
                    None if self._is_cancelled() else self.sha256_ready.emit(digest)
                ),
                resume_cb=lambda offset_b, total_b: (
                    None if self._is_cancelled() else self.resumed.emit(offset_b, total_b)
                ),
            )
            if not self._is_cancelled():
                self.staged.emit(staged_dir)
        except Exception as exc:  # noqa: BLE001
            if self._is_cancelled():
                remove_partial_download(self._info, self._staging_root)
            else:
                self.failed.emit(str(exc))
        finally:
            if self._is_cancelled():
                remove_partial_download(self._info, self._staging_root)


class AppUpdateDialog(QDialog):
    """4-theme Full-only self-update dialog with SHA-256 display, error diagnostics, retry, and immediate cancel."""

    release_checked = Signal(object)

    def __init__(
        self,
        host_obj=None,
        parent=None,
        *,
        preloaded_info: AppReleaseInfo | None = None,
        request_app_quit: Callable[[], None] | None = None,
        staging_root: Path | None = None,
    ):
        super().__init__(parent)
        self.setWindowTitle("检查更新")
        self.setMinimumWidth(520)
        self.resize(560, 380)

        self._host = host_obj
        self._request_app_quit = request_app_quit
        self._staging_root = Path(staging_root) if staging_root is not None else None
        self._info: AppReleaseInfo | None = preloaded_info
        self._worker: QThread | None = None
        self._worker_mode: str = ""
        self._cancel_event = threading.Event()
        self._closed = False
        self._last_apply_failed = False
        self._last_error_text = ""
        self._verified_sha256 = str(getattr(preloaded_info, "expected_sha256", "") or "").strip()
        self._sha256_verified = False
        self._resumed_offset_bytes = 0
        self._speed_tracker = _DownloadSpeedTracker()
        self._current_stage = ""
        self._stage_failed = False
        self._applied_theme = studio_theme.name
        self._copy_reset_timer = QTimer(self)
        self._copy_reset_timer.setSingleShot(True)
        self._copy_reset_timer.setInterval(1600)
        self._copy_reset_timer.timeout.connect(self._reset_copy_sha256_button)
        self._current_version = (
            preloaded_info.current_version if preloaded_info is not None else _APP_VERSION
        )

        root = QVBoxLayout(self)
        polish_studio_dialog(
            self,
            root,
            "检查更新",
            "确认后下载并校验 SHA-256，安装完成后自动重启",
        )

        # Summary card: headline + current/target versions + status badge + SHA-256 digest
        self.summary_card = StudioCard(self, padding=(14, 12, 14, 12), spacing=10)
        sc_lay = self.summary_card.body_layout()

        top_row = QHBoxLayout()
        top_row.setSpacing(10)

        ver_col = QVBoxLayout()
        ver_col.setSpacing(4)
        self.headline_label = QLabel("正在检查更新…", self.summary_card)
        self.headline_label.setTextFormat(Qt.PlainText)
        hf = QFont(self.headline_label.font())
        hf.setPointSize(14)
        hf.setWeight(QFont.Weight.DemiBold)
        self.headline_label.setFont(hf)
        ver_col.addWidget(self.headline_label)

        ver_meta_row = QHBoxLayout()
        ver_meta_row.setContentsMargins(0, 0, 0, 0)
        ver_meta_row.setSpacing(14)

        self.current_label = QLabel(f"当前版本：v{self._current_version}", self.summary_card)
        self.current_label.setTextFormat(Qt.PlainText)
        self.current_label.setProperty("role", "muted")
        ver_meta_row.addWidget(self.current_label)

        self.target_label = QLabel("目标版本：检测中…", self.summary_card)
        self.target_label.setTextFormat(Qt.PlainText)
        self.target_label.setProperty("role", "muted")
        ver_meta_row.addWidget(self.target_label)
        ver_meta_row.addStretch(1)
        ver_col.addLayout(ver_meta_row)
        top_row.addLayout(ver_col, 1)

        self.latest_badge = StatusBadge("检查中…", role="muted", parent=self.summary_card)
        top_row.addWidget(self.latest_badge, 0, Qt.AlignVCenter)
        sc_lay.addLayout(top_row)

        # SHA-256 verification strip (badge header row + full-width single-line monospace digest)
        self.sha256_frame = QFrame(self.summary_card)
        self.sha256_frame.setObjectName("appUpdateShaStrip")
        sha_lay = QVBoxLayout(self.sha256_frame)
        sha_lay.setContentsMargins(10, 7, 10, 8)
        sha_lay.setSpacing(4)
        sha_head_row = QHBoxLayout()
        sha_head_row.setContentsMargins(0, 0, 0, 0)
        sha_head_row.setSpacing(8)
        self.sha256_title_label = QLabel("完整性摘要", self.sha256_frame)
        self.sha256_title_label.setTextFormat(Qt.PlainText)
        self.sha256_title_label.setProperty("role", "muted")
        sha_head_row.addWidget(self.sha256_title_label)
        sha_head_row.addStretch(1)
        self.sha256_badge = StatusBadge("待校验", role="muted", parent=self.sha256_frame)
        self.sha256_badge.setToolTip("安装包校验状态")
        self.sha256_badge.hide()
        sha_head_row.addWidget(self.sha256_badge, 0, Qt.AlignVCenter)

        self.btn_copy_sha256 = QPushButton("复制摘要", self.sha256_frame)
        self.btn_copy_sha256.setObjectName("appUpdateCopyShaBtn")
        self.btn_copy_sha256.setToolTip("复制 SHA-256 摘要")
        self.btn_copy_sha256.setCursor(Qt.PointingHandCursor)
        self.btn_copy_sha256.setAutoDefault(False)
        self.btn_copy_sha256.setDefault(False)
        self.btn_copy_sha256.hide()
        self.btn_copy_sha256.clicked.connect(self.copy_sha256)
        sha_head_row.addWidget(self.btn_copy_sha256, 0, Qt.AlignVCenter)
        sha_lay.addLayout(sha_head_row)

        self.sha256_label = QLabel("SHA-256：--", self.sha256_frame)
        self.sha256_label.setTextFormat(Qt.PlainText)
        self.sha256_label.setFont(mono_font(8))
        self.sha256_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.sha256_label.setWordWrap(False)
        self.sha256_label.setToolTip("安装包 SHA-256 摘要")
        sha_lay.addWidget(self.sha256_label)
        sc_lay.addWidget(self.sha256_frame)

        root.addWidget(self.summary_card)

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

        # Clear 3-stage update pipeline strip: 下载安装包 -> 校验 SHA-256 -> 启动安装向导
        self.stage_frame = QFrame(self)
        self.stage_frame.setObjectName("appUpdateStageStrip")
        stage_lay = QHBoxLayout(self.stage_frame)
        stage_lay.setContentsMargins(0, 2, 0, 2)
        stage_lay.setSpacing(6)
        self._stage_labels: dict[str, QLabel] = {}
        self._stage_separators: list[QLabel] = []
        for idx, (stage_key, stage_text) in enumerate(_UPDATE_STAGES):
            if idx > 0:
                sep = QLabel("→", self.stage_frame)
                sep.setTextFormat(Qt.PlainText)
                self._stage_separators.append(sep)
                stage_lay.addWidget(sep, 0, Qt.AlignVCenter)
            lbl = QLabel(stage_text, self.stage_frame)
            lbl.setTextFormat(Qt.PlainText)
            lbl.setObjectName(f"appUpdateStage_{stage_key}")
            self._stage_labels[stage_key] = lbl
            stage_lay.addWidget(lbl, 0, Qt.AlignVCenter)
        stage_lay.addStretch(1)
        self.stage_download_label = self._stage_labels["download"]
        self.stage_verify_label = self._stage_labels["verify"]
        self.stage_launch_label = self._stage_labels["launch"]
        self.stage_frame.hide()
        root.addWidget(self.stage_frame)

        # Progress & status
        self.progress_bar = QProgressBar(self)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setFixedHeight(8)
        self.progress_bar.hide()
        root.addWidget(self.progress_bar)

        self.status_label = QLabel("正在检查最新版本…", self)
        self.status_label.setTextFormat(Qt.PlainText)
        self.status_label.setWordWrap(True)
        self.status_label.setProperty("role", "muted")
        root.addWidget(self.status_label)

        # Where the updated program will live (testers could not find it after updating)
        self.location_label = QLabel("", self)
        self.location_label.setObjectName("appUpdateLocation")
        self.location_label.setTextFormat(Qt.PlainText)
        self.location_label.setWordWrap(True)
        self.location_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.location_label.setProperty("role", "muted")
        self.location_label.hide()
        root.addWidget(self.location_label)

        self.shortcut_check = QCheckBox("完成后在桌面创建快捷方式", self)
        self.shortcut_check.setChecked(True)
        self.shortcut_check.setToolTip("安装后保留桌面最新版快捷方式")
        self.shortcut_check.hide()
        root.addWidget(self.shortcut_check)

        # Error diagnostics panel (hidden until a check/download/verify/apply error occurs)
        self.error_panel = QFrame(self)
        self.error_panel.setObjectName("appUpdateErrorPanel")
        err_lay = QVBoxLayout(self.error_panel)
        err_lay.setContentsMargins(12, 8, 12, 8)
        err_lay.setSpacing(4)
        self.error_title_label = QLabel("错误诊断", self.error_panel)
        self.error_title_label.setTextFormat(Qt.PlainText)
        etf = QFont(self.error_title_label.font())
        etf.setPointSize(9)
        etf.setWeight(QFont.Weight.DemiBold)
        self.error_title_label.setFont(etf)
        err_lay.addWidget(self.error_title_label)

        self.error_label = QLabel("", self.error_panel)
        self.error_label.setTextFormat(Qt.PlainText)
        self.error_label.setWordWrap(True)
        self.error_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        err_lay.addWidget(self.error_label)
        self.error_panel.hide()
        root.addWidget(self.error_panel)

        root.addStretch(1)

        # Action buttons
        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        self.btn_check = QPushButton("重新检查", self)
        self.btn_check.setToolTip("重新检查最新版本")
        self.btn_github = QPushButton("前往 GitHub", self)
        self.btn_github.setToolTip("打开发布页面")
        self.btn_github.hide()
        self.btn_cancel = QPushButton("取消下载", self)
        self.btn_cancel.setToolTip("取消并清理临时文件")
        self.btn_cancel.hide()
        self.btn_retry = QPushButton("重试下载", self)
        self.btn_retry.setToolTip("重新下载并校验安装包")
        self.btn_retry.hide()
        self.btn_close = QPushButton("关闭", self)
        self.btn_install = QPushButton("一键更新", self)
        self.btn_install.setToolTip("下载校验后自动安装并重启")
        self.btn_install.setEnabled(False)

        style_dialog_buttons(
            primary=(self.btn_install, self.btn_retry),
            pill=(self.btn_check, self.btn_github, self.btn_cancel, self.btn_close),
        )
        btn_row.addWidget(self.btn_check)
        btn_row.addWidget(self.btn_github)
        btn_row.addWidget(self.btn_cancel)
        btn_row.addStretch(1)
        btn_row.addWidget(self.btn_close)
        btn_row.addWidget(self.btn_retry)
        btn_row.addWidget(self.btn_install)
        root.addLayout(btn_row)

        self.btn_check.clicked.connect(self.check)
        self.btn_install.clicked.connect(self.start_install)
        self.btn_retry.clicked.connect(self.retry_download)
        self.btn_cancel.clicked.connect(self.cancel_apply)
        self.btn_github.clicked.connect(self.open_github)
        self.btn_close.clicked.connect(self.close)

        _bind_theme_changed(self, "apply_theme")
        self.apply_theme()
        settle_default(self, None)
        self._sync_install_button()

        if preloaded_info is not None:
            self._apply_release_info(preloaded_info)
        else:
            self.check()

    # ------------------------------------------------------------------ theming
    def theme_palette_tokens(self) -> dict[str, str]:
        """Return resolved theme color tokens guaranteed to meet >= 4.5:1 WCAG contrast."""
        is_dark = studio_theme.is_dark
        bg = studio_theme.token("bg")
        card = studio_theme.token("card")
        card2 = studio_theme.token("card2")
        border = studio_theme.token("border")
        border_strong = studio_theme.token("border_strong")
        text = _ensure_min_contrast(studio_theme.token("text"), card, dark_bg=is_dark)
        muted = _ensure_min_contrast(studio_theme.token("muted"), card, dark_bg=is_dark)
        sha_bg = card2
        sha_fg = _ensure_min_contrast(text, sha_bg, dark_bg=is_dark)
        err_bg = studio_theme.token("err_bg")
        err_fg = _ensure_min_contrast(studio_theme.token("err"), err_bg, dark_bg=is_dark)
        ok_bg = studio_theme.token("ok_bg")
        ok_fg = _ensure_min_contrast(studio_theme.token("ok"), ok_bg, dark_bg=is_dark)
        accent_bg = studio_theme.token("accent_bg")
        accent = studio_theme.token("accent")
        stage_active_fg = _ensure_min_contrast(accent, accent_bg, dark_bg=is_dark)
        stage_muted_fg = _ensure_min_contrast(studio_theme.token("muted"), card2, dark_bg=is_dark)
        pri_fg = studio_theme.token("bg" if is_dark else "surface")
        track = studio_theme.token("track")
        return {
            "theme": studio_theme.name,
            "bg": bg,
            "card": card,
            "card2": card2,
            "border": border,
            "border_strong": border_strong,
            "text": text,
            "muted": muted,
            "sha_bg": sha_bg,
            "sha_fg": sha_fg,
            "err_bg": err_bg,
            "err_fg": err_fg,
            "ok_bg": ok_bg,
            "ok_fg": ok_fg,
            "accent_bg": accent_bg,
            "stage_active_fg": stage_active_fg,
            "stage_muted_fg": stage_muted_fg,
            "pri_fg": pri_fg,
            "accent": accent,
            "track": track,
        }

    def apply_theme(self, *_args) -> None:
        """Apply current ``studio_theme`` tokens across all 4 themes with >= 4.5:1 contrast."""
        self._applied_theme = studio_theme.name
        c = self.theme_palette_tokens()
        pal = self.palette()
        pal.setColor(QPalette.Window, QColor(c["bg"]))
        pal.setColor(QPalette.WindowText, QColor(c["text"]))
        pal.setColor(QPalette.Base, QColor(c["card"]))
        pal.setColor(QPalette.Text, QColor(c["text"]))
        self.setPalette(pal)
        self.setAutoFillBackground(True)

        self.headline_label.setStyleSheet(f"color: {c['text']}; background: transparent;")
        self.current_label.setStyleSheet(f"color: {c['muted']}; background: transparent;")
        self.target_label.setStyleSheet(f"color: {c['muted']}; background: transparent;")
        self.status_label.setStyleSheet(f"color: {c['muted']}; background: transparent;")
        self.location_label.setStyleSheet(f"color: {c['muted']}; background: transparent;")

        self.sha256_frame.setStyleSheet(
            f"QFrame#appUpdateShaStrip {{"
            f" background: {c['sha_bg']};"
            f" border: 1px solid {c['border']};"
            f" border-radius: 8px;"
            f"}}"
        )
        self.sha256_title_label.setStyleSheet(f"color: {c['muted']}; background: transparent;")
        self.sha256_label.setStyleSheet(f"color: {c['sha_fg']}; background: transparent;")
        self.btn_copy_sha256.setStyleSheet(
            f"QPushButton#appUpdateCopyShaBtn {{"
            f" color: {c['text']};"
            f" background: {c['card']};"
            f" border: 1px solid {c['border_strong']};"
            f" border-radius: 6px;"
            f" padding: 2px 8px;"
            f" font-size: 8.5pt;"
            f"}}"
            f"QPushButton#appUpdateCopyShaBtn:hover {{"
            f" border-color: {c['accent']};"
            f"}}"
        )
        self._refresh_stage_styles(c)

        self.error_panel.setStyleSheet(
            f"QFrame#appUpdateErrorPanel {{"
            f" background: {c['err_bg']};"
            f" border: 1px solid {c['err_fg']};"
            f" border-radius: 10px;"
            f"}}"
        )
        self.error_title_label.setStyleSheet(f"color: {c['err_fg']}; background: transparent;")
        self.error_label.setStyleSheet(f"color: {c['err_fg']}; background: transparent;")

        self.progress_bar.setStyleSheet(
            f"QProgressBar {{"
            f" background: {c['track']};"
            f" border: 1px solid {c['border']};"
            f" border-radius: 4px;"
            f"}}"
            f"QProgressBar::chunk {{"
            f" background: {c['accent']};"
            f" border-radius: 3px;"
            f"}}"
        )

        # Refresh crisp vector icons for buttons across dark/light themes via dynamic studio_theme tokens
        ico_sz = QSize(14, 14)
        pri_ico_role = "bg" if studio_theme.is_dark else "surface"
        self.btn_install.setIcon(studio_theme.icon("download", pri_ico_role, 14))
        self.btn_install.setIconSize(ico_sz)
        self.btn_retry.setIcon(studio_theme.icon("sync", pri_ico_role, 14))
        self.btn_retry.setIconSize(ico_sz)
        self.btn_check.setIcon(studio_theme.icon("sync", "text", 14))
        self.btn_check.setIconSize(ico_sz)
        self.btn_cancel.setIcon(studio_theme.icon("x", "text", 14))
        self.btn_cancel.setIconSize(ico_sz)
        self._sync_copy_button_icon(copied=self._copy_reset_timer.isActive())

        self.latest_badge._apply()
        self.sha256_badge._apply()
        style = self.style()
        if style is not None:
            style.unpolish(self)
            style.polish(self)
        self.update()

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
        return has_installable_asset(self._info)

    def _sync_copy_button_icon(self, *, copied: bool = False) -> None:
        icon_name = "check" if copied else "copy"
        icon_role = "ok" if copied else "text"
        self.btn_copy_sha256.setIcon(studio_theme.icon(icon_name, icon_role, 12))
        self.btn_copy_sha256.setIconSize(QSize(12, 12))

    def _reset_copy_sha256_button(self) -> None:
        self.btn_copy_sha256.setText("复制摘要")
        self._sync_copy_button_icon(copied=False)

    def copy_sha256(self) -> bool:
        """Copy the verified SHA-256 digest to the system clipboard with brief feedback."""
        digest = self._verified_sha256.strip()
        if not digest:
            return False
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(digest)
        self.btn_copy_sha256.setText("已复制")
        self._sync_copy_button_icon(copied=True)
        if not self._closed:
            self._copy_reset_timer.start()
        return True

    def current_stage(self) -> str:
        return self._current_stage

    def set_update_stage(self, stage: str, *, failed: bool = False) -> None:
        """Update the 3-step pipeline indicator (download -> verify -> launch -> done)."""
        clean = str(stage or "").strip().lower()
        if clean not in ("", "download", "verify", "launch", "done"):
            clean = ""
        self._current_stage = clean
        self._stage_failed = bool(failed)
        self._refresh_stage_styles()

    def _refresh_stage_styles(self, tokens: dict[str, str] | None = None) -> None:
        c = tokens if tokens is not None else self.theme_palette_tokens()
        cur = self._current_stage
        cur_idx = len(_UPDATE_STAGES) if cur == "done" else _STAGE_INDEX.get(cur, -1)
        for sep in self._stage_separators:
            sep.setStyleSheet(f"color: {c['muted']}; background: transparent; font-size: 8.5pt;")
        for idx, (stage_key, stage_text) in enumerate(_UPDATE_STAGES):
            lbl = self._stage_labels[stage_key]
            if cur_idx >= 0 and idx < cur_idx:
                lbl.setText(f"✓ {stage_text}")
                fg, bg, bd, weight = c["ok_fg"], c["ok_bg"], c["border"], "600"
            elif cur_idx == idx:
                lbl.setText(stage_text)
                if self._stage_failed:
                    fg, bg, bd, weight = c["err_fg"], c["err_bg"], c["err_fg"], "600"
                else:
                    fg, bg, bd, weight = c["stage_active_fg"], c["accent_bg"], c["accent"], "600"
            else:
                lbl.setText(stage_text)
                fg, bg, bd, weight = c["stage_muted_fg"], c["card2"], c["border"], "500"
            lbl.setStyleSheet(
                f"color: {fg}; background: {bg}; border: 1px solid {bd};"
                f" border-radius: 6px; padding: 2px 8px; font-size: 8.5pt; font-weight: {weight};"
            )

    def _sync_sha256_badge(self) -> None:
        if self._sha256_verified:
            self.sha256_badge.set_badge("SHA-256 校验通过", "ok")
            self.sha256_badge.setVisible(True)
        elif self._applying():
            self.sha256_badge.set_badge("下载校验中", "accent")
            self.sha256_badge.setVisible(True)
        elif self._info is not None and not self._info.sha256_url and self._info.update_available:
            self.sha256_badge.set_badge("缺少清单", "warn")
            self.sha256_badge.setVisible(True)
        elif self._info is not None and self._info.sha256_url:
            self.sha256_badge.set_badge("待校验", "muted")
            self.sha256_badge.setVisible(True)
        else:
            self.sha256_badge.set_badge("待校验", "muted")
            self.sha256_badge.setVisible(False)
        can_copy = bool(self._sha256_verified and self._verified_sha256.strip())
        if not can_copy and self._copy_reset_timer.isActive():
            self._copy_reset_timer.stop()
            self._reset_copy_sha256_button()
        self.btn_copy_sha256.setVisible(can_copy)
        self.btn_copy_sha256.setEnabled(can_copy)

    def _update_sha256_display(self) -> None:
        digest = self._verified_sha256.strip()
        if digest:
            self.sha256_label.setText(f"SHA-256：{digest}")
        elif self._info is not None and self._info.sha256_url:
            self.sha256_label.setText("SHA-256：下载时强制校验（SHA256SUMS）")
        elif self._info is not None and self._info.update_available:
            self.sha256_label.setText("SHA-256：缺少校验清单（将拒绝安装）")
        else:
            self.sha256_label.setText("SHA-256：--")
        self._sync_sha256_badge()

    def _set_error_diagnostics(self, title: str, detail: str) -> None:
        self._last_error_text = str(detail or "").strip()
        self.error_title_label.setText(title or "错误诊断")
        self.error_label.setText(self._last_error_text)
        self.error_panel.setVisible(bool(self._last_error_text))

    def _clear_error_diagnostics(self) -> None:
        self._last_error_text = ""
        self.error_label.setText("")
        self.error_panel.hide()

    def _sync_install_button(self) -> None:
        has_update = bool(self._info is not None and self._info.update_available)
        handoff = self._worker_mode == "handoff"
        show_retry = (
            not self._running()
            and has_update
            and self._has_selected_asset()
            and self._last_apply_failed
        )
        show_install = has_update and self._has_selected_asset() and not show_retry
        self.btn_retry.setVisible(show_retry)
        self.btn_retry.setEnabled(show_retry)
        self.btn_install.setVisible(show_install)
        self.btn_check.setVisible(not (self._applying() or handoff))
        self.btn_cancel.setVisible(self._applying())
        self.btn_cancel.setEnabled(self._applying())
        self.btn_close.setText("稍后" if (has_update and not self._applying()) else "关闭")
        self.btn_close.setEnabled(not handoff)
        self.shortcut_check.setEnabled(not self._running())
        self.variant_row_widget.hide()
        self.notes_view.hide()
        show_stages = bool((has_update and self._has_selected_asset()) or self._applying() or handoff)
        self.stage_frame.setVisible(show_stages)
        self.progress_bar.setVisible(self._checking() or self._applying() or handoff)
        can_install = not self._running() and has_update and self._has_selected_asset()
        self.btn_install.setEnabled(can_install)

    def _set_busy(self, busy: bool, *, mode: str = "") -> None:
        self.btn_check.setEnabled(not busy)
        if busy:
            self.btn_install.setEnabled(False)
            self.btn_retry.setEnabled(False)
            if mode in ("check", "handoff"):
                self.progress_bar.setRange(0, 0)
            else:
                self.progress_bar.setRange(0, 100)
        else:
            self.progress_bar.setRange(0, 100)
        self._sync_install_button()

    def _detach_worker(self) -> None:
        cur_worker, self._worker, self._worker_mode = self._worker, None, ""
        if cur_worker is None:
            return
        try:
            cur_worker.requestInterruption()
        except RuntimeError:
            pass
        sigs = [
            getattr(cur_worker, name, None)
            for name in ("checked", "failed", "progress", "resumed", "sha256_ready", "staged", "done", "finished")
        ]
        disconnect_all(*(sig for sig in sigs if sig is not None))
        release(cur_worker)

    def _apply_release_info(self, info: AppReleaseInfo) -> None:
        self._info = info
        self._current_version = info.current_version
        self._last_apply_failed = False
        self._sha256_verified = False
        self._resumed_offset_bytes = 0
        self._speed_tracker.reset(0)
        self.set_update_stage("")
        self._verified_sha256 = str(getattr(info, "expected_sha256", "") or "").strip()
        self._clear_error_diagnostics()

        self.current_label.setText(f"当前版本：v{info.current_version}")
        self.target_label.setText(f"目标版本：v{info.version}")
        self._update_sha256_display()

        self._update_location_hint(info)
        if info.update_available:
            self.headline_label.setText(f"发布了 v{info.version}")
            self.latest_badge.set_badge("发现新版本", "accent")
            if not self._has_selected_asset():
                self.latest_badge.set_badge("暂不可安装", "warn")
                if info.full_asset_url and not info.sha256_url:
                    self.status_label.setText("尚无 SHA-256 校验清单，无法安全安装。请稍后重新检查。")
                else:
                    self.status_label.setText("该版本暂未提供适用的安装包，请稍后重新检查。")
            elif is_windows_setup(info):
                size = _fmt_size(info.full_asset_size)
                label = f"Windows 安装程序（{size}）" if size else "Windows 安装程序"
                self.status_label.setText(f"{label}。请先保存工作，确认更新后将自动下载校验，安装向导会显示进度并在完成后自动重启。")
            else:
                full_sz = _fmt_size(info.full_asset_size)
                if full_sz:
                    self.status_label.setText(f"安装包大小约 {full_sz}，下载校验完成后自动重启。")
                else:
                    self.status_label.setText("下载校验完成后将自动重启应用。")
        else:
            self.headline_label.setText(f"当前已是最新版本 v{info.current_version}")
            self.latest_badge.set_badge("已是最新", "ok")
            self.status_label.setText("当前版本已是最新，无需更新。")

        self._sync_install_button()
        self.release_checked.emit(info)

    def install_location_text(self, info: AppReleaseInfo | None = None) -> str:
        """Plain-language install location shown before the update starts."""
        info = info if info is not None else self._info
        if info is None or not info.update_available:
            return ""
        try:
            plan = planned_update_target(info.version, setup=True) if is_windows_setup(info) else planned_update_target(info.version)
        except Exception:  # noqa: BLE001 - a hint must never block the update dialog
            return ""
        target = str(plan.get("target_dir") or "").strip()
        if not target:
            return ""
        if plan.get("mode") == "macos":
            return f"更新后位置：{target}"
        if is_windows_setup(info):
            return f"更新后位置：{target}\n校验通过后会退出当前程序，安装窗口将显示更新进度，完成后自动重启。"
        return f"更新后位置：{target}\n下载校验完成后会打开安装窗口显示进度，装好后自动重启。"

    def _update_location_hint(self, info: AppReleaseInfo | None) -> None:
        installable = bool(info is not None and info.update_available and has_installable_asset(info))
        text = self.install_location_text(info) if installable else ""
        self.location_label.setText(text)
        self.location_label.setVisible(bool(text))
        self.shortcut_check.setVisible(installable and sys.platform == "win32")

    # ------------------------------------------------------------------ actions
    def check(self) -> None:
        if self._closed or self._running():
            return
        self._cancel_event = threading.Event()
        self._info = None
        self._verified_sha256 = ""
        self._sha256_verified = False
        self._resumed_offset_bytes = 0
        self._speed_tracker.reset(0)
        self.set_update_stage("")
        self._update_sha256_display()
        self._update_location_hint(None)
        self._last_apply_failed = False
        self._clear_error_diagnostics()
        self.headline_label.setText("正在检查更新…")
        self.target_label.setText("目标版本：检测中…")
        self.latest_badge.set_badge("检查中…", "muted")
        self.status_label.setText("正在检查最新版本…")
        chk_worker = _CheckWorker(proxy=self._proxy(), cancel_event=self._cancel_event)
        self._worker = chk_worker
        self._worker_mode = "check"
        chk_worker.checked.connect(self._on_checked)
        chk_worker.failed.connect(self._on_check_failed)
        chk_worker.finished.connect(self._on_worker_finished)
        self._set_busy(True, mode="check")
        chk_worker.start()

    def start_install(self) -> None:
        if (
            self._closed
            or self._running()
            or self._info is None
            or not self._info.update_available
            or not self._has_selected_asset()
        ):
            return
        self._cancel_event = threading.Event()
        self._last_apply_failed = False
        self._sha256_verified = False
        partial_bytes = inspect_partial_download(self._info, self._staging_root)
        self._resumed_offset_bytes = partial_bytes
        self._speed_tracker.reset(partial_bytes)
        self.set_update_stage("download")
        self._clear_error_diagnostics()
        total_bytes = int(self._info.full_asset_size or 0)
        if partial_bytes > 0 and total_bytes > 0:
            init_pct = max(0, min(99, int(partial_bytes * 100 / total_bytes)))
            self.progress_bar.setValue(init_pct)
            self.latest_badge.set_badge("断点续传", "accent")
            self.status_label.setText(
                f"正在准备续传 v{self._info.version}（已完成 {_fmt_size(partial_bytes)} / 总计 {_fmt_size(total_bytes)}）…"
            )
        else:
            self.progress_bar.setValue(0)
            self.latest_badge.set_badge("下载中", "accent")
            self.status_label.setText(f"正在准备下载 v{self._info.version}…")
        dl_worker = _ApplyWorker(
            self._info,
            variant="full",
            proxy=self._proxy(),
            cancel_event=self._cancel_event,
            staging_root=self._staging_root,
        )
        self._worker = dl_worker
        self._worker_mode = "apply"
        self._sync_sha256_badge()
        dl_worker.progress.connect(self._on_progress)
        dl_worker.resumed.connect(self._on_resumed)
        dl_worker.sha256_ready.connect(self._on_sha256_ready)
        dl_worker.staged.connect(self._on_download_ready)
        dl_worker.failed.connect(self._on_apply_failed)
        dl_worker.finished.connect(self._on_worker_finished)
        self._set_busy(True, mode="apply")
        dl_worker.start()

    def retry_download(self) -> None:
        """Retry downloading and verifying the update installer after failure or cancellation."""
        if self._running():
            return
        if self._info is not None and self._info.update_available and self._has_selected_asset():
            self.start_install()
        else:
            self.check()

    def cancel_apply(self) -> None:
        """Immediately cancel any in-flight check/download worker and clean up ``.part`` files."""
        if self._worker_mode == "handoff":
            return
        was_applying = self._applying()
        was_running = self._running()
        self._cancel_event.set()
        if was_running:
            self._detach_worker()
        if was_applying:
            remove_partial_download(self._info, self._staging_root)
        self._resumed_offset_bytes = 0
        self._speed_tracker.reset(0)
        self._sha256_verified = False
        if was_applying and not self._closed:
            self._last_apply_failed = True
            self.set_update_stage("")
            self.latest_badge.set_badge("已取消", "warn")
            self._sync_sha256_badge()
            self.status_label.setText("已取消更新，临时下载文件已清理。")
            self._set_busy(False)
        elif was_running and not self._closed:
            self.latest_badge.set_badge("已取消", "muted")
            self.status_label.setText("已取消检查更新。")
            self._set_busy(False)

    def open_github(self) -> None:
        url = self._info.html_url if self._info and self._info.html_url else RELEASES_WEB_URL
        QDesktopServices.openUrl(QUrl(url))

    # ------------------------------------------------------------------ slots
    def _on_checked(self, info: AppReleaseInfo) -> None:
        if self._closed or self._cancel_event.is_set():
            return
        self._apply_release_info(info)

    def _on_check_failed(self, msg: str) -> None:
        if self._closed or self._cancel_event.is_set():
            return
        self.headline_label.setText("检查更新失败")
        self.target_label.setText("目标版本：--")
        self.latest_badge.set_badge("检查失败", "err")
        self.status_label.setText("检查更新未完成，请查看下方诊断信息。")
        self._set_error_diagnostics("检查失败诊断", msg)

    def _is_stale_signal(self) -> bool:
        """A queued signal from a detached/previous worker must not touch the current attempt."""
        if self._closed or self._cancel_event.is_set():
            return True
        sender = self.sender()
        return sender is not None and sender is not self._worker

    def _on_sha256_ready(self, digest: str) -> None:
        if self._is_stale_signal():
            return
        clean = str(digest or "").strip()
        if clean:
            self._verified_sha256 = clean
            self._update_sha256_display()

    def _on_resumed(self, offset_bytes: int, total_bytes: int) -> None:
        if self._is_stale_signal():
            return
        self._resumed_offset_bytes = max(0, int(offset_bytes or 0))
        self._speed_tracker.reset(self._resumed_offset_bytes)
        self.set_update_stage("download")
        if self._resumed_offset_bytes > 0:
            self.latest_badge.set_badge("断点续传", "accent")
            if total_bytes > 0:
                pct = max(0, min(100, int(self._resumed_offset_bytes * 100 / total_bytes)))
                self.status_label.setText(
                    f"已续传 {_fmt_size(self._resumed_offset_bytes)} / 总计 {_fmt_size(total_bytes)} ({pct}%)"
                )
            else:
                self.status_label.setText(f"已续传 {_fmt_size(self._resumed_offset_bytes)}")

    def _on_progress(self, pct: int, msg: str, done_bytes: int, total_bytes: int) -> None:
        if self._is_stale_signal():
            return
        val = max(0, min(100, int(pct)))
        text_msg = str(msg or "")
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(val)
        is_verifying = "校验" in text_msg and "SHA256SUMS" not in text_msg
        is_launching = ("启动" in text_msg or "就绪" in text_msg) and val >= 95
        if is_launching:
            self.set_update_stage("launch")
        elif is_verifying:
            self.set_update_stage("verify")
        else:
            self.set_update_stage("download")
        metrics = ""
        if not is_verifying and not is_launching and done_bytes > 0:
            metrics = self._speed_tracker.format_metrics(done_bytes, total_bytes)
        suffix = f" · {metrics}" if metrics else ""
        # The core labels every chunk with the actual mode, so a server that ignored the Range
        # request ("正在下载" after a resume) means the download restarted from zero.
        is_resuming = "续传" in text_msg
        if not is_verifying and not is_launching and done_bytes > 0 and not is_resuming:
            if self._resumed_offset_bytes > 0:
                self._resumed_offset_bytes = 0
                self.latest_badge.set_badge("下载中", "accent")
        byte_pct = max(0, min(100, int(done_bytes * 100 / total_bytes))) if total_bytes > 0 else val
        if is_verifying or is_launching:
            self.status_label.setText(f"{text_msg} ({val}%)")
        elif is_resuming and total_bytes > 0 and done_bytes > 0:
            self.latest_badge.set_badge("断点续传", "accent")
            self.status_label.setText(
                f"已续传 {_fmt_size(done_bytes)} / 总计 {_fmt_size(total_bytes)} ({byte_pct}%){suffix}"
            )
        elif total_bytes > 0 and done_bytes > 0:
            self.status_label.setText(
                f"{text_msg} {byte_pct}% ({_fmt_size(done_bytes)} / {_fmt_size(total_bytes)}){suffix}"
            )
        elif text_msg:
            self.status_label.setText(f"{text_msg} ({val}%)")

    def _on_download_ready(self, staged_dir: Path) -> None:
        # Disconnecting a cancelled worker cannot retract an already queued signal.
        if self._worker is not None and self.sender() is self._worker:
            self._on_staged(staged_dir)

    def _on_staged(self, staged_dir: Path) -> None:
        if self._closed or self._cancel_event.is_set() or self._info is None:
            return
        self._sha256_verified = True
        self.latest_badge.set_badge("已校验", "ok")
        self._sync_sha256_badge()
        self.set_update_stage("launch")
        if is_windows_setup(self._info):
            self._start_setup(Path(staged_dir))
            return
        if use_gui_installer() and self._start_gui_installer(Path(staged_dir)):
            return
        self._apply_with_helper_script(Path(staged_dir))

    def _start_setup(self, installer: Path) -> None:
        """The core rechecks the file immediately before launching Inno Setup."""
        if self._info is None or not self._has_selected_asset() or self._worker_mode == "handoff":
            return
        version = self._info.version
        shortcut = self.shortcut_check.isChecked()

        def handoff(_stop):
            return apply_staged_update(installer, version=version, create_shortcut=shortcut)

        self._detach_worker()
        self.set_update_stage("launch")
        self.status_label.setText("正在复核安装包并启动安装程序，请稍候…")
        handoff_worker = FnWorker(handoff)
        self._worker = handoff_worker
        self._worker_mode = "handoff"
        handoff_worker.done.connect(self._on_setup_started)
        self._set_busy(True, mode="handoff")
        handoff_worker.start()

    def _on_setup_started(self, result, error) -> None:
        if self._closed or self._worker is None or self.sender() is not self._worker:
            return
        self._detach_worker()
        if not error and isinstance(result, dict) and result.get("launched") is True:
            self._finish_and_quit()
            return
        self._last_apply_failed = True
        self.set_update_stage("launch", failed=True)
        self.latest_badge.set_badge("启动失败", "err")
        self.status_label.setText("安装程序未启动，当前版本仍可使用。请重新检查或重试下载。")
        self._set_error_diagnostics(
            "启动安装程序失败",
            str(error or "").strip() or "未收到安装程序的启动确认",
        )
        self._set_busy(False)

    def _start_gui_installer(self, staged_dir: Path) -> bool:
        """Open the visible installer from the staged copy; quit once its window is up."""
        if self._info is None:
            return False
        try:
            plan_path = prepare_gui_install(
                staged_dir,
                version=self._info.version,
                create_shortcut=self.shortcut_check.isChecked(),
                theme=studio_theme.name,
            )
            proc = start_gui_installer(plan_path)
        except Exception as exc:  # noqa: BLE001 - fall back to the silent helper script
            self._installer_fallback_reason = str(exc)
            return False
        self._installer_proc = proc
        self._installer_plan = plan_path
        self._installer_wait_ticks = 0
        self.status_label.setText("校验通过，正在打开安装窗口…")
        self.btn_cancel.setEnabled(False)
        timer = QTimer(self)
        timer.setInterval(200)
        timer.timeout.connect(self._poll_installer)
        self._installer_timer = timer
        timer.start()
        return True

    def _poll_installer(self) -> None:
        proc = getattr(self, "_installer_proc", None)
        plan = getattr(self, "_installer_plan", None)
        if proc is None or plan is None:
            return
        self._installer_wait_ticks += 1
        if installer_ready(plan):
            self._installer_timer.stop()
            self._finish_and_quit()
            return
        exited = proc.poll() is not None
        if exited or self._installer_wait_ticks >= _INSTALLER_READY_TICKS:
            self._installer_timer.stop()
            if not exited:
                try:
                    proc.kill()
                except OSError:
                    pass
            self._installer_proc = None
            self._installer_fallback_reason = "安装窗口未能打开"
            self._apply_with_helper_script(self._installer_staged_dir_from_plan(plan))

    @staticmethod
    def _installer_staged_dir_from_plan(plan_path: Path) -> Path:
        from ...core.update_install import load_plan

        return Path(load_plan(Path(plan_path)).staged_dir)

    def _finish_and_quit(self) -> None:
        self._installer_proc = None
        self._detach_worker()
        self.set_update_stage("done")
        self.progress_bar.setValue(100)
        self.accept()
        if callable(self._request_app_quit):
            self._request_app_quit()
        else:
            app = QApplication.instance()
            if app is not None:
                app.quit()

    def _apply_with_helper_script(self, staged_dir: Path) -> None:
        if self._info is None:
            return
        try:
            self.status_label.setText("校验与自检通过，正在启动更新助手并重启应用…")
            apply_staged_update(Path(staged_dir), version=self._info.version)
        except Exception as exc:  # noqa: BLE001
            self._last_apply_failed = True
            self.latest_badge.set_badge("应用失败", "err")
            self.status_label.setText("启动更新助手失败，请重试下载或稍后再试。")
            self._set_error_diagnostics("应用更新失败诊断", str(exc))
            self._sync_install_button()
            return
        self._finish_and_quit()

    def _on_apply_failed(self, msg: str) -> None:
        if self._is_stale_signal():
            return
        err_text = str(msg or "")
        is_integrity_err = any(tok in err_text for tok in _NON_RESUMABLE_ERR_TOKENS)
        if is_integrity_err:
            remove_partial_download(self._info, self._staging_root)
        part_bytes = 0 if is_integrity_err else inspect_partial_download(self._info, self._staging_root)
        self._last_apply_failed = True
        self._sha256_verified = False
        self.set_update_stage("verify" if is_integrity_err else "download", failed=True)
        self.latest_badge.set_badge("更新失败", "err")
        if is_integrity_err:
            self.sha256_badge.set_badge("校验未通过", "err")
            self.sha256_badge.setVisible(True)
        else:
            self._sync_sha256_badge()
            # The worker has not finished yet, but this attempt is over: no longer "下载校验中".
            self.sha256_badge.set_badge("待校验", "muted")
            self.sha256_badge.setVisible(True)
        if part_bytes > 0:
            total_b = int(getattr(self._info, "full_asset_size", 0) or 0)
            tot_txt = f" / 总计 {_fmt_size(total_b)}" if total_b > 0 else ""
            self.status_label.setText(
                f"下载中断（已保留 {_fmt_size(part_bytes)}{tot_txt}），可点击「重试下载」断点续传。"
            )
        else:
            if not is_integrity_err:
                remove_partial_download(self._info, self._staging_root)
            self._resumed_offset_bytes = 0
            self.status_label.setText("下载或校验失败，已清理临时文件，可点击「重试下载」。")
        self._set_error_diagnostics("下载 / 校验失败诊断", msg)
        self._sync_install_button()

    def _on_worker_finished(self) -> None:
        cur_worker = self._worker
        if self.sender() is not cur_worker:
            return
        self._worker = None
        self._worker_mode = ""
        if cur_worker is not None:
            try:
                cur_worker.deleteLater()
            except RuntimeError:
                pass
        if not self._closed:
            self._set_busy(False)

    # ------------------------------------------------------------------ close guards
    def _cancel_and_cleanup_for_close(self) -> None:
        self._closed = True
        if self._copy_reset_timer.isActive():
            self._copy_reset_timer.stop()
        timer = getattr(self, "_installer_timer", None)
        if timer is not None:
            timer.stop()
        proc = getattr(self, "_installer_proc", None)
        if proc is not None:
            # Closed before the installer window came up: the old version keeps running, so stop it.
            self._installer_proc = None
            try:
                proc.kill()
            except OSError:
                pass
        was_applying = self._applying()
        self._cancel_event.set()
        if self._running():
            self._detach_worker()
        if was_applying:
            # Cancelling a running download discards it; closing an idle dialog ("稍后") keeps
            # an interrupted download so it can resume next time.
            remove_partial_download(self._info, self._staging_root)

    def done(self, result: int) -> None:  # noqa: N802
        if self._worker_mode == "handoff":
            return
        self._cancel_and_cleanup_for_close()
        super().done(result)

    def hideEvent(self, event) -> None:  # noqa: N802
        if self._copy_reset_timer.isActive():
            self._copy_reset_timer.stop()
            self._reset_copy_sha256_button()
        super().hideEvent(event)

    def closeEvent(self, event) -> None:  # noqa: N802
        if self._worker_mode == "handoff":
            event.ignore()
            return
        self._cancel_and_cleanup_for_close()
        super().closeEvent(event)
