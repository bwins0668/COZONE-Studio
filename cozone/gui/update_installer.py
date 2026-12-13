"""Visible update installer window (``COZONE.exe --apply-update <plan>``, run from the staged copy).

Shows what happens while the old version is replaced: waiting for it to exit, backing up, copying
with a progress bar, creating the desktop shortcut, then starts the new version by itself. On
failure the previous version is restored and the window offers to retry or open the old version.
"""
from __future__ import annotations

from pathlib import Path
import sys
import threading

from PySide6.QtCore import QObject, QThread, QTimer, Qt, Signal
from PySide6.QtGui import QFont, QIcon
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..core import update_install
from ..core.update_install import InstallError, InstallPlan

_FORCE_HINT_AFTER_MS = 15000
_LAUNCH_DELAY_MS = 1200


class _InstallWorker(QThread):
    progress = Signal(str, int, str)
    succeeded = Signal(object)
    failed = Signal(str)

    def __init__(self, plan: InstallPlan, *, run=None, log_path: Path | None = None, parent: QObject | None = None):
        super().__init__(parent)
        self._plan = plan
        self._run = run or update_install.run_install
        self._log_path = log_path
        self.stop_event = threading.Event()

    def run(self) -> None:  # noqa: D401 - QThread entry
        try:
            result = self._run(
                self._plan,
                lambda step, pct, msg: self.progress.emit(step, int(pct), str(msg)),
                launch=False,
                stop_event=self.stop_event,
                log_path=self._log_path,
            )
        except InstallError as exc:
            self.failed.emit(str(exc))
            return
        except Exception as exc:  # noqa: BLE001 - shown to the user, never a crash
            self.failed.emit(f"安装失败：{exc}")
            return
        self.succeeded.emit(result)


class InstallerWindow(QWidget):
    """Small always-on-top progress window for one install plan."""

    install_completed = Signal()

    def __init__(
        self,
        plan: InstallPlan,
        *,
        run=None,
        launcher=None,
        log_path: Path | None = None,
        end_process=None,
        auto_start: bool = True,
    ):
        super().__init__(None, Qt.Window | Qt.WindowStaysOnTopHint | Qt.WindowCloseButtonHint | Qt.WindowTitleHint)
        self.plan = plan
        self._run = run
        self._launcher = launcher or update_install.launch_program
        self._log_path = log_path
        self._end_process = end_process or update_install.end_process_tree
        self._worker: _InstallWorker | None = None
        self._state = "idle"
        self._result = None
        self.setWindowTitle("安装更新")
        self.setObjectName("updateInstaller")
        self.setMinimumWidth(500)

        root = QVBoxLayout(self)
        root.setContentsMargins(22, 20, 22, 18)
        root.setSpacing(10)

        self.headline = QLabel(f"正在安装新版本 v{plan.version}", self)
        hf = QFont(self.headline.font())
        hf.setPointSize(14)
        hf.setWeight(QFont.Weight.DemiBold)
        self.headline.setFont(hf)
        root.addWidget(self.headline)

        self.step_label = QLabel("准备中…", self)
        self.step_label.setWordWrap(True)
        root.addWidget(self.step_label)

        self.progress_bar = QProgressBar(self)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setTextVisible(True)
        self.progress_bar.setFormat("%p%")
        root.addWidget(self.progress_bar)

        self.location_label = QLabel(f"安装位置：{plan.target_dir}", self)
        self.location_label.setWordWrap(True)
        self.location_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.location_label.setProperty("role", "muted")
        root.addWidget(self.location_label)

        self.shortcut_check = QCheckBox("在桌面创建快捷方式", self)
        self.shortcut_check.setChecked(bool(plan.create_shortcut))
        self.shortcut_check.toggled.connect(self._on_shortcut_toggled)
        root.addWidget(self.shortcut_check)

        self.error_label = QLabel("", self)
        self.error_label.setWordWrap(True)
        self.error_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.error_label.setObjectName("updateInstallerError")
        self.error_label.hide()
        root.addWidget(self.error_label)

        btns = QHBoxLayout()
        btns.setSpacing(8)
        self.btn_force = QPushButton("结束旧进程", self)
        self.btn_force.setToolTip("旧版本未退出时使用")
        self.btn_force.hide()
        self.btn_open_old = QPushButton("打开原版本", self)
        self.btn_open_old.hide()
        self.btn_retry = QPushButton("重试", self)
        self.btn_retry.hide()
        self.btn_close = QPushButton("关闭", self)
        self.btn_close.hide()
        btns.addWidget(self.btn_force)
        btns.addStretch(1)
        btns.addWidget(self.btn_open_old)
        btns.addWidget(self.btn_retry)
        btns.addWidget(self.btn_close)
        root.addLayout(btns)

        self.btn_force.clicked.connect(self._force_end_old)
        self.btn_retry.clicked.connect(self.start)
        self.btn_close.clicked.connect(self.close)
        self.btn_open_old.clicked.connect(self._open_old)

        self._force_timer = QTimer(self)
        self._force_timer.setSingleShot(True)
        self._force_timer.timeout.connect(self._maybe_offer_force)
        self._apply_theme()
        if auto_start:
            QTimer.singleShot(0, self.start)

    # ------------------------------------------------------------------ appearance
    def _apply_theme(self) -> None:
        try:
            from .studio.theme import studio_theme

            card = studio_theme.token("card")
            text = studio_theme.token("text")
            muted = studio_theme.token("muted")
            err = studio_theme.token("err")
            err_bg = studio_theme.token("err_bg")
        except Exception:  # noqa: BLE001 - plain Qt look is fine
            return
        self.setStyleSheet(
            f"QWidget#updateInstaller {{ background: {card}; }}"
            f"QWidget#updateInstaller QLabel {{ color: {text}; background: transparent; }}"
            f"QWidget#updateInstaller QCheckBox {{ color: {text}; background: transparent; }}"
            f"QWidget#updateInstaller QLabel[role=\"muted\"] {{ color: {muted}; }}"
            f"QLabel#updateInstallerError {{ color: {err}; background: {err_bg}; border-radius: 8px; padding: 8px; }}"
        )

    # ------------------------------------------------------------------ flow
    @property
    def state(self) -> str:
        return self._state

    def _on_shortcut_toggled(self, checked: bool) -> None:
        self.plan.create_shortcut = bool(checked)

    def start(self) -> None:
        if self._worker is not None:
            return
        self._state = "running"
        self.error_label.hide()
        for b in (self.btn_retry, self.btn_close, self.btn_open_old, self.btn_force):
            b.hide()
        self.shortcut_check.setEnabled(True)
        self.headline.setText(f"正在安装新版本 v{self.plan.version}")
        self.progress_bar.setValue(0)
        worker = _InstallWorker(self.plan, run=self._run, log_path=self._log_path, parent=self)
        worker.progress.connect(self._on_progress)
        worker.succeeded.connect(self._on_succeeded)
        worker.failed.connect(self._on_failed)
        worker.finished.connect(self._on_worker_finished)
        self._worker = worker
        self._force_timer.start(_FORCE_HINT_AFTER_MS)
        worker.start()

    def _on_progress(self, step: str, pct: int, msg: str) -> None:
        self.progress_bar.setValue(max(self.progress_bar.value(), int(pct)))
        self.step_label.setText(msg)
        if step != "wait":
            self.btn_force.hide()
            self._force_timer.stop()
        if step in ("shortcut", "launch", "done"):
            self.shortcut_check.setEnabled(False)

    def _maybe_offer_force(self) -> None:
        if self._state == "running" and self.progress_bar.value() < 10:
            self.btn_force.show()

    def _force_end_old(self) -> None:
        self.btn_force.setEnabled(False)
        self.step_label.setText("正在结束旧进程…")
        self._end_process(int(self.plan.wait_pid))
        self.btn_force.setEnabled(True)

    def _on_succeeded(self, result) -> None:
        self._result = result
        self._state = "done"
        self.progress_bar.setValue(100)
        self.headline.setText(f"已安装 v{self.plan.version}")
        sc = getattr(result, "shortcut", None)
        if sc is not None and getattr(sc, "action", "") in ("create", "repair", "retarget", "keep"):
            self.step_label.setText("桌面快捷方式已就绪，正在启动新版本…")
        elif sc is not None and getattr(sc, "action", "") == "failed":
            self.step_label.setText("桌面快捷方式未能创建，正在启动新版本…")
        else:
            self.step_label.setText("正在启动新版本…")
        self.shortcut_check.setEnabled(False)
        QTimer.singleShot(_LAUNCH_DELAY_MS, self._launch_and_close)

    def _launch_and_close(self) -> None:
        if self._state != "done":
            return
        self._state = "launched"
        try:
            update_install.invoke_launcher(
                self._launcher,
                self.plan.target_exe,
                Path(self.plan.target_dir),
                update_install.plan_launch_args(self.plan),
            )
        except OSError as exc:
            self._state = "launch_failed"
            self.error_label.setText(f"新版本已安装，但未能自动启动：{exc}\n可从桌面快捷方式或安装位置打开。")
            self.error_label.show()
            self.btn_close.show()
            return
        self.install_completed.emit()
        self.close()

    def _on_failed(self, msg: str) -> None:
        self._state = "failed"
        self._force_timer.stop()
        self.headline.setText("安装未完成")
        self.step_label.setText("原版本保持不变。")
        self.error_label.setText(msg)
        self.error_label.show()
        self.btn_force.setVisible(update_install.process_alive(int(self.plan.wait_pid)))
        self.btn_retry.show()
        self.btn_open_old.setVisible(bool(self.plan.previous_exe) and Path(self.plan.previous_exe).is_file())
        self.btn_close.show()

    def _on_worker_finished(self) -> None:
        worker, self._worker = self._worker, None
        if worker is not None:
            worker.deleteLater()

    def _open_old(self) -> None:
        exe = Path(self.plan.previous_exe)
        try:
            update_install.invoke_launcher(
                self._launcher, exe, exe.parent, update_install.plan_launch_args(self.plan)
            )
        except OSError:
            return
        self.close()

    def closeEvent(self, event) -> None:  # noqa: N802
        if self._state == "done":
            # Closed during the short pause before the restart: still start the new version.
            self._state = "closing"
            try:
                update_install.invoke_launcher(
                    self._launcher,
                    self.plan.target_exe,
                    Path(self.plan.target_dir),
                    update_install.plan_launch_args(self.plan),
                )
            except OSError:
                pass
        if self._state == "running" and self._worker is not None:
            # Copying cannot be abandoned half-way: ask the worker to stop and restore the old version.
            self._worker.stop_event.set()
            self._worker.wait(30000)
        super().closeEvent(event)


def main(argv: list[str]) -> int:
    """``COZONE.exe --apply-update <plan.json>``: no settings, no profile, no single-instance lock."""
    if len(argv) != 1:
        return 2
    plan_path = Path(argv[0])
    QApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    app = QApplication.instance() or QApplication(sys.argv[:1])
    app.setApplicationName("COZONE")
    try:
        plan = update_install.load_plan(plan_path)
        if getattr(sys, "frozen", False):
            update_install.validate_plan(plan, installer_exe=Path(sys.executable))
    except InstallError as exc:
        from PySide6.QtWidgets import QMessageBox

        update_install.mark_ready(plan_path)
        QMessageBox.warning(None, "安装更新", f"无法开始安装：{exc}")
        return 1
    try:
        from .studio.theme import studio_theme

        studio_theme.bootstrap(app, plan.theme or "system")
    except Exception:  # noqa: BLE001 - the installer works with the plain style too
        pass
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[2]))
    icon = base / "assets" / "cozone.png"
    if icon.exists():
        app.setWindowIcon(QIcon(str(icon)))
    window = InstallerWindow(plan, log_path=plan_path.parent / update_install.LOG_NAME)
    window.show()
    window.raise_()
    window.activateWindow()
    QTimer.singleShot(0, lambda: update_install.mark_ready(plan_path))
    app.setQuitOnLastWindowClosed(True)
    return int(app.exec())
