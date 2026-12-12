"""Automation Rule Manager & Archive Password Vault dialogs for Studio 8.0."""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ...core import durable, settings as _settings
from ...core.automation_rules import (
    AutomationRule,
    AutomationRuleEngine,
    AutomationRuleStore,
    PasswordVaultStore,
    TaskAutomationContext,
    VaultError,
    default_automation_presets,
    validate_destination_path,
)
from .accounts_overlay import _DirtyClosePromptDialog, _ensure_min_contrast
from .theme import _qss_svg_url, apply_windows_titlebar, studio_theme
from .widgets import StatusBadge, StudioCard, _bind_theme_changed, polish_studio_dialog, studio_prompt


class PasswordVaultDialog(QDialog):
    """Manage remembered archive unpack passwords safely (masked display by default)."""

    def __init__(self, parent: QWidget | None = None, *, base_dir: Path | None = None):
        super().__init__(parent)
        self._store = PasswordVaultStore(base_dir or _settings.app_dir())
        self._closed = False
        self._last_error = ""
        self.setObjectName("ogStudioModal")
        self.setWindowTitle("解压密码库")
        self.resize(620, 440)
        self.setMinimumSize(500, 360)

        root = QVBoxLayout(self)
        self._header = polish_studio_dialog(self, root, "解压密码库", "任务按资源或目录匹配密码")

        self._recovery_banner = QFrame(self)
        self._recovery_banner.setObjectName("vaultRecoveryBanner")
        rb_lay = QHBoxLayout(self._recovery_banner)
        rb_lay.setContentsMargins(12, 8, 12, 8)
        rb_lay.setSpacing(8)
        self._recovery_badge = StatusBadge("需处理", "warn", self._recovery_banner)
        rb_lay.addWidget(self._recovery_badge, 0, Qt.AlignTop)
        self._recovery_lbl = QLabel("", self._recovery_banner)
        self._recovery_lbl.setTextFormat(Qt.PlainText)
        self._recovery_lbl.setWordWrap(True)
        rb_lay.addWidget(self._recovery_lbl, 1)
        self._recovery_retry_btn = QPushButton("重新检测", self._recovery_banner)
        self._recovery_retry_btn.setProperty("pill", True)
        self._recovery_retry_btn.setCursor(Qt.PointingHandCursor)
        self._recovery_retry_btn.setToolTip("重新检测密码库")
        self._recovery_retry_btn.clicked.connect(self.refresh)
        rb_lay.addWidget(self._recovery_retry_btn)
        self._recovery_banner.hide()
        root.addWidget(self._recovery_banner)

        head = QLabel("自动记录成功解压的网盘压缩包密码，在同任务或同目录后续压缩包解压时优先自动匹配。", self)
        head.setTextFormat(Qt.PlainText)
        head.setWordWrap(True)
        head.setProperty("role", "muted")
        root.addWidget(head)

        self.list_widget = QListWidget(self)
        self.list_widget.setAlternatingRowColors(True)
        root.addWidget(self.list_widget, 1)

        btn_row = QHBoxLayout()
        self.add_btn = QPushButton("添加密码…", self)
        self.add_btn.setProperty("tier", "primary")
        self.add_btn.setCursor(Qt.PointingHandCursor)
        self.add_btn.clicked.connect(self._add_entry)
        self.del_btn = QPushButton("删除所选", self)
        self.del_btn.setProperty("tier", "danger")
        self.del_btn.setCursor(Qt.PointingHandCursor)
        self.del_btn.clicked.connect(self._remove_selected)
        btn_row.addWidget(self.add_btn)
        btn_row.addWidget(self.del_btn)
        btn_row.addStretch(1)
        root.addLayout(btn_row)

        close_box = QDialogButtonBox(QDialogButtonBox.Close, self)
        self._close_btn = close_box.button(QDialogButtonBox.Close)
        self._close_btn.setText("关闭")
        self._close_btn.setCursor(Qt.PointingHandCursor)
        close_box.rejected.connect(self.reject)
        root.addWidget(close_box)

        _bind_theme_changed(self, "apply_theme")
        self.refresh()
        self.apply_theme()

    def apply_theme(self, *_args) -> None:
        if self._closed:
            return
        apply_windows_titlebar(self)
        t = studio_theme.token
        bg, surf, card, txt, muted = t("bg"), t("surface"), t("card"), t("text"), t("muted")
        border, sel, hov = t("border"), t("sel"), t("hover")
        err_bg, warn_bg = t("err_bg"), t("warn_bg")
        err_fg = _ensure_min_contrast(t("err"), err_bg)
        banner_bg = err_bg if self._recovery_badge._role == "err" else warn_bg
        banner_border = _ensure_min_contrast(t("err" if self._recovery_badge._role == "err" else "warn"), bg)

        pal = self.palette()
        pal.setColor(QPalette.Window, QColor(bg))
        pal.setColor(QPalette.WindowText, QColor(txt))
        pal.setColor(QPalette.Base, QColor(card))
        pal.setColor(QPalette.Text, QColor(txt))
        self.setPalette(pal)

        self.setStyleSheet(
            f"""
            QDialog#ogStudioModal {{ background: {bg}; color: {txt}; }}
            QFrame#vaultRecoveryBanner {{
                background: {banner_bg};
                border: 1px solid {banner_border};
                border-radius: 10px;
            }}
            QFrame#vaultRecoveryBanner QLabel {{ color: {txt}; }}
            QListWidget {{
                background: {card};
                alternate-background-color: {surf};
                color: {txt};
                border: 1px solid {border};
                border-radius: 10px;
            }}
            QListWidget::item {{ color: {txt}; padding: 6px 8px; }}
            QListWidget::item:hover {{ background: {hov}; color: {txt}; }}
            QListWidget::item:selected {{ background: {sel}; color: {txt}; }}
            QLabel[role="muted"] {{ color: {muted}; }}
            QPushButton[tier="danger"] {{
                background: {err_bg};
                color: {err_fg};
                border: 1px solid {err_fg};
            }}
            """
        )
        style = self.style()
        if style is not None:
            style.unpolish(self)
            style.polish(self)
        for badge in self.findChildren(StatusBadge):
            badge._apply()
        self.update()

    def _sync_tab_order(self) -> None:
        order: list[QWidget] = []
        if not self._recovery_banner.isHidden():
            order.append(self._recovery_retry_btn)
        order.extend([self.list_widget, self.add_btn, self.del_btn, self._close_btn])
        for a, b in zip(order, order[1:]):
            QWidget.setTabOrder(a, b)

    def refresh(self) -> None:
        state, guidance = self._store.probe_health()
        lines: list[str] = []
        has_err = False
        if self._last_error:
            has_err = True
            lines.append(self._last_error)
        if state != "ok" and guidance:
            if state == "decrypt_failed":
                has_err = True
            lines.append(guidance)

        if lines:
            self._recovery_badge.set_badge("解密失败" if has_err else "只读状态", "err" if has_err else "warn")
            self._recovery_lbl.setText("\n".join(lines))
            self._recovery_banner.show()
        else:
            self._recovery_banner.hide()

        self.list_widget.clear()
        if state == "decrypt_failed":
            it = QListWidgetItem("密码库解密校验未通过，原文件已保留（请按上方提示恢复）")
            it.setFlags(Qt.NoItemFlags)
            self.list_widget.addItem(it)
            self._sync_tab_order()
            self.apply_theme()
            return

        rows = self._store.redacted_entries()
        if not rows:
            it = QListWidgetItem("暂无已保存的解压密码")
            it.setFlags(Qt.NoItemFlags)
            self.list_widget.addItem(it)
            self._sync_tab_order()
            self.apply_theme()
            return
        for row in rows:
            scope = row["label"] or row["folder"] or row["platform"] or "全局通用"
            it = QListWidgetItem(f"{row['masked_password']}  ·  {scope}  (匹配 {row['used_count']} 次)")
            it.setData(Qt.UserRole, row["id"])
            self.list_widget.addItem(it)
        self._sync_tab_order()
        self.apply_theme()

    def _add_entry(self) -> None:
        pwd, ok = studio_prompt(self, "添加解压密码", "输入常用或资源对应的解压密码：", password_mode=True)
        if not ok or not pwd.strip():
            return
        label, _ = studio_prompt(self, "可选备注", "资源名称或网盘平台（选填）")
        try:
            saved = self._store.remember(pwd.strip(), label=label.strip())
            if not saved:
                self._last_error = "无法写入密码库，请检查文件是否只读或被占用。"
            else:
                self._last_error = ""
        except (VaultError, OSError, ValueError) as exc:
            self._last_error = str(exc)
        self.refresh()

    def _remove_selected(self) -> None:
        cur = self.list_widget.currentItem()
        if cur is None:
            return
        eid = cur.data(Qt.UserRole)
        if not eid:
            return
        try:
            removed = self._store.remove(str(eid))
            if not removed:
                self._last_error = "未能删除所选密码，请检查密码库写入权限。"
            else:
                self._last_error = ""
        except (VaultError, OSError) as exc:
            self._last_error = str(exc)
        self.refresh()

    def closeEvent(self, event) -> None:  # noqa: N802
        self._closed = True
        super().closeEvent(event)


class AutomationRulesDialog(QDialog):
    """Configure download-complete automation rules, preset pipelines & safe Dry-Run simulator."""

    def __init__(self, parent: QWidget | None = None, *, base_dir: Path | None = None):
        super().__init__(parent)
        self._base = Path(base_dir) if base_dir is not None else _settings.app_dir()
        self._store = AutomationRuleStore(self._base)
        self._engine = AutomationRuleEngine(base_dir=self._base, rule_store=self._store)
        self._closed = False
        self._force_closing = False
        self._committed_rules: tuple[AutomationRule, ...] = ()
        self._draft_rules: list[AutomationRule] | None = None
        self._last_save_error: str = ""

        self.setObjectName("ogStudioModal")
        self.setWindowTitle("自动化规则引擎 (任务完成后自动执行)")
        self.resize(940, 620)
        self.setMinimumSize(720, 520)

        root = QVBoxLayout(self)
        self._header = polish_studio_dialog(
            self,
            root,
            "自动化规则引擎",
            "任务完成后按条件自动解压 / 封装 MP4 / 提取音轨 / 分类归档",
            margins=(20, 16, 20, 16),
            spacing=10,
        )

        # Storage health / recovery banner (read-only / locked / recovered from backup)
        self._recovery_banner = QFrame(self)
        self._recovery_banner.setObjectName("automationRecoveryBanner")
        rb_lay = QHBoxLayout(self._recovery_banner)
        rb_lay.setContentsMargins(12, 8, 12, 8)
        rb_lay.setSpacing(8)
        self._recovery_badge = StatusBadge("需处理", "warn", self._recovery_banner)
        rb_lay.addWidget(self._recovery_badge, 0, Qt.AlignTop)
        self._recovery_lbl = QLabel("", self._recovery_banner)
        self._recovery_lbl.setTextFormat(Qt.PlainText)
        self._recovery_lbl.setWordWrap(True)
        rb_lay.addWidget(self._recovery_lbl, 1)
        self._recovery_retry_btn = QPushButton("重新检测", self._recovery_banner)
        self._recovery_retry_btn.setProperty("pill", True)
        self._recovery_retry_btn.setCursor(Qt.PointingHandCursor)
        self._recovery_retry_btn.setToolTip("重新检测规则文件")
        self._recovery_retry_btn.clicked.connect(lambda: self.refresh(reload_from_store=True))
        rb_lay.addWidget(self._recovery_retry_btn)
        self._recovery_banner.hide()
        root.addWidget(self._recovery_banner)

        # Uncommitted draft bar
        self._dirty_bar = QFrame(self)
        self._dirty_bar.setObjectName("studioDirtyBar")
        db_lay = QHBoxLayout(self._dirty_bar)
        db_lay.setContentsMargins(12, 8, 12, 8)
        db_lay.setSpacing(8)
        self._dirty_lbl = QLabel("有未保存的规则草稿，保存前不会影响正在运行的自动化规则。", self._dirty_bar)
        self._dirty_lbl.setTextFormat(Qt.PlainText)
        self._dirty_lbl.setWordWrap(True)
        db_lay.addWidget(self._dirty_lbl, 1)
        self._discard_draft_btn = QPushButton("放弃更改", self._dirty_bar)
        self._discard_draft_btn.setProperty("tier", "danger")
        self._discard_draft_btn.setCursor(Qt.PointingHandCursor)
        self._discard_draft_btn.setToolTip("放弃未保存草稿")
        self._discard_draft_btn.clicked.connect(self.discard_changes)
        self._save_draft_btn = QPushButton("保存更改", self._dirty_bar)
        self._save_draft_btn.setProperty("tier", "primary")
        self._save_draft_btn.setCursor(Qt.PointingHandCursor)
        self._save_draft_btn.setToolTip("保存当前规则草稿")
        self._save_draft_btn.clicked.connect(self.save_changes)
        db_lay.addWidget(self._discard_draft_btn)
        db_lay.addWidget(self._save_draft_btn)
        self._dirty_bar.hide()
        root.addWidget(self._dirty_bar)

        bar = QHBoxLayout()
        bar.setSpacing(8)
        self.preset_btn = QPushButton("导入预设", self)
        self.preset_btn.setCursor(Qt.PointingHandCursor)
        self.preset_btn.clicked.connect(self._import_presets)
        self.dryrun_btn = QPushButton("试运行测试 (Dry-Run)", self)
        self.dryrun_btn.setCursor(Qt.PointingHandCursor)
        self.dryrun_btn.clicked.connect(self._run_dry_test)
        self.vault_btn = QPushButton("密码库管理…", self)
        self.vault_btn.setCursor(Qt.PointingHandCursor)
        self.vault_btn.clicked.connect(self._open_vault)
        bar.addWidget(self.preset_btn)
        bar.addWidget(self.dryrun_btn)
        bar.addStretch(1)
        bar.addWidget(self.vault_btn)
        root.addLayout(bar)

        # Quick rule builder
        builder = StudioCard(self, padding=(12, 10, 12, 10), spacing=8)
        bl = builder.body_layout()
        brow = QHBoxLayout()
        brow.setSpacing(8)
        name_lbl = QLabel("规则名称", builder)
        name_lbl.setProperty("role", "muted")
        self.name_edit = QLineEdit(builder)
        self.name_edit.setAccessibleName("规则名称")
        self.name_edit.textChanged.connect(self._on_builder_changed)
        self.kind_combo = QComboBox(builder)
        self.kind_combo.setAccessibleName("文件类型")
        for lbl, key in (("全部类型", ""), ("压缩包 (.zip/.7z/.rar)", "archive"), ("视频", "video"), ("音频", "audio")):
            self.kind_combo.addItem(lbl, key)
        self.action_combo = QComboBox(builder)
        self.action_combo.setAccessibleName("执行动作")
        for lbl, key in (
            ("自动安全解压", "auto_unpack"),
            ("无损封装 MP4", "remux_mp4"),
            ("提取 MP3 音轨", "extract_audio"),
            ("按分类移动子目录", "categorize_move"),
            ("仅桌面通知", "notify"),
        ):
            self.action_combo.addItem(lbl, key)
        brow.addWidget(name_lbl)
        brow.addWidget(self.name_edit, 2)
        brow.addWidget(self.kind_combo, 1)
        brow.addWidget(self.action_combo, 1)
        bl.addLayout(brow)

        target_row = QHBoxLayout()
        target_row.setSpacing(8)
        target_lbl = QLabel("目标目录", builder)
        target_lbl.setProperty("role", "muted")
        self.target_dir_edit = QLineEdit(builder)
        self.target_dir_edit.setAccessibleName("目标归档目录")
        self.target_dir_edit.textChanged.connect(self._on_builder_changed)
        self.browse_target_btn = QPushButton("浏览…", builder)
        self.browse_target_btn.setProperty("pill", True)
        self.browse_target_btn.setCursor(Qt.PointingHandCursor)
        self.browse_target_btn.setToolTip("选择归档目标目录")
        self.browse_target_btn.clicked.connect(self._browse_target_dir)
        self.add_btn = QPushButton("添加并启用", builder)
        self.add_btn.setProperty("tier", "primary")
        self.add_btn.setCursor(Qt.PointingHandCursor)
        self.add_btn.clicked.connect(self._add_rule)
        target_row.addWidget(target_lbl)
        target_row.addWidget(self.target_dir_edit, 1)
        target_row.addWidget(self.browse_target_btn)
        target_row.addWidget(self.add_btn)
        bl.addLayout(target_row)
        root.addWidget(builder)

        self.rule_list = QListWidget(self)
        self.rule_list.setAlternatingRowColors(True)
        self.rule_list.setMinimumHeight(200)
        self.rule_list.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.rule_list.itemChanged.connect(self._on_item_toggled)
        root.addWidget(self.rule_list, 1)

        foot = QHBoxLayout()
        foot.setSpacing(8)
        self.dryrun_lbl = QLabel("勾选即可启用对应规则，不会影响未开启规则的普通任务。", self)
        self.dryrun_lbl.setTextFormat(Qt.PlainText)
        self.dryrun_lbl.setProperty("role", "muted")
        self.dryrun_badge = StatusBadge("就绪", "ok", self)
        self.del_btn = QPushButton("删除所选规则", self)
        self.del_btn.setProperty("tier", "danger")
        self.del_btn.setCursor(Qt.PointingHandCursor)
        self.del_btn.clicked.connect(self._delete_selected)
        foot.addWidget(self.dryrun_badge)
        foot.addWidget(self.dryrun_lbl, 1)
        foot.addWidget(self.del_btn)
        root.addLayout(foot)

        btn_bar = QHBoxLayout()
        btn_bar.addStretch(1)
        self._close_btn = QPushButton("完成", self)
        self._close_btn.setProperty("tier", "primary")
        self._close_btn.setMinimumWidth(88)
        self._close_btn.setCursor(Qt.PointingHandCursor)
        self._close_btn.clicked.connect(self._on_done_clicked)
        btn_bar.addWidget(self._close_btn)
        root.addLayout(btn_bar)

        _bind_theme_changed(self, "apply_theme")
        self.refresh(reload_from_store=True)
        self.apply_theme()

    # ------------------------------------------------------------------ theme
    def apply_theme(self, *_args) -> None:
        if self._closed:
            return
        apply_windows_titlebar(self)
        t = studio_theme.token
        bg = t("bg")
        surf = t("surface")
        card = t("card")
        card2 = t("card2")
        inp = t("input")
        txt = t("text")
        muted = t("muted")
        border = t("border")
        border_strong = t("qss_border_strong")
        accent = t("accent")
        sel = t("sel")
        hov = t("hover")
        err_bg = t("err_bg")
        warn_bg = t("warn_bg")
        err_fg = _ensure_min_contrast(t("err"), err_bg)
        chk_fg = _ensure_min_contrast(t("accent_fg"), accent)
        chk_url = _qss_svg_url("check", chk_fg, stroke=2.8)
        chk_img_qss = f'image: url("{chk_url}");' if chk_url else ""
        banner_bg = err_bg if self._recovery_badge._role == "err" else warn_bg
        banner_border = _ensure_min_contrast(t("err" if self._recovery_badge._role == "err" else "warn"), bg)

        pal = self.palette()
        pal.setColor(QPalette.Window, QColor(bg))
        pal.setColor(QPalette.WindowText, QColor(txt))
        pal.setColor(QPalette.Base, QColor(card))
        pal.setColor(QPalette.Text, QColor(txt))
        self.setPalette(pal)

        self.setStyleSheet(
            f"""
            QDialog#ogStudioModal {{
                background: {bg};
                color: {txt};
            }}
            QFrame#automationRecoveryBanner {{
                background: {banner_bg};
                border: 1px solid {banner_border};
                border-radius: 10px;
            }}
            QFrame#automationRecoveryBanner QLabel {{
                color: {txt};
            }}
            QFrame#studioDirtyBar {{
                background: {card2};
                border: 1px solid {accent};
                border-radius: 10px;
            }}
            QFrame#studioDirtyBar QLabel {{
                color: {txt};
            }}
            QFrame#studioCard, QFrame[card="true"] {{
                background: {card};
                border: 1px solid {border};
                border-radius: 12px;
            }}
            QLineEdit, QComboBox {{
                background: {inp};
                color: {txt};
                border: 1px solid {border_strong};
            }}
            QListWidget {{
                background: {card};
                alternate-background-color: {surf};
                color: {txt};
                border: 1px solid {border};
                border-radius: 12px;
            }}
            QListWidget::item {{
                color: {txt};
                padding: 7px 10px;
            }}
            QListWidget::item:hover {{
                background: {hov};
                color: {txt};
            }}
            QListWidget::item:selected {{
                background: {sel};
                color: {txt};
            }}
            QListWidget::indicator {{
                width: 16px;
                height: 16px;
                border-radius: 4px;
            }}
            QListWidget::indicator:unchecked {{
                background: {inp};
                border: 1.5px solid {border_strong};
            }}
            QListWidget::indicator:checked {{
                background: {accent};
                border: 1.5px solid {accent};
                {chk_img_qss}
            }}
            QLabel[role="muted"] {{
                color: {muted};
            }}
            QPushButton[tier="danger"] {{
                background: {err_bg};
                color: {err_fg};
                border: 1px solid {err_fg};
            }}
            """
        )

        style = self.style()
        if style is not None:
            style.unpolish(self)
            style.polish(self)
        for badge in self.findChildren(StatusBadge):
            badge._apply()
        self.rule_list.viewport().update()
        self.update()

    # ------------------------------------------------------------------ state & dirty
    def is_dirty(self) -> bool:
        return bool(
            self._draft_rules is not None
            or self.name_edit.text().strip()
            or self.target_dir_edit.text().strip()
        )

    def _working_rules(self) -> list[AutomationRule]:
        if self._draft_rules is not None:
            return list(self._draft_rules)
        return list(self._committed_rules)

    def _sync_tab_order(self) -> None:
        order: list[QWidget] = [self.preset_btn, self.dryrun_btn, self.vault_btn]
        if not self._recovery_banner.isHidden():
            order.append(self._recovery_retry_btn)
        if not self._dirty_bar.isHidden():
            order.append(self._save_draft_btn)
            order.append(self._discard_draft_btn)
        order.extend(
            [
                self.name_edit,
                self.kind_combo,
                self.action_combo,
                self.target_dir_edit,
                self.browse_target_btn,
                self.add_btn,
                self.rule_list,
                self.del_btn,
                self._close_btn,
            ]
        )
        for a, b in zip(order, order[1:]):
            QWidget.setTabOrder(a, b)

    def _sync_dirty_bar(self) -> None:
        dirty = self.is_dirty()
        self._dirty_bar.setVisible(dirty)
        if dirty:
            if self._last_save_error:
                self._dirty_lbl.setText(self._last_save_error)
            else:
                self._dirty_lbl.setText("存在未保存的规则草稿；保存前不会影响当前运行中的规则。")
        self._sync_tab_order()

    def _sync_recovery_banner(self) -> None:
        state, msg = self._store.probe_health()
        lines: list[str] = []
        has_err = False
        if state != "ok" and msg:
            has_err = state == "error"
            lines.append(msg)
        if self._store.last_load_source == "locked":
            has_err = True
            lines.append("自动化规则文件当前被其他程序占用，本次仅读取上次可用内容，无法直接覆写。")
        elif self._store.last_load_source == "bak":
            lines.append("原自动化规则文件损坏，已自动从最近一次备份恢复并保留损坏文件。")
        if not lines:
            self._recovery_banner.hide()
            return
        self._recovery_badge.set_badge("文件异常" if has_err else "已恢复", "err" if has_err else "warn")
        self._recovery_lbl.setText("\n".join(lines))
        self._recovery_banner.show()
        self.apply_theme()

    def _on_builder_changed(self, *_args) -> None:
        self._sync_dirty_bar()

    def _commit_rules(
        self,
        candidate: list[AutomationRule],
        *,
        success_badge: tuple[str, str] | None = None,
        success_msg: str = "",
        clear_builder: bool = False,
    ) -> bool:
        try:
            self._store.save(candidate)
        except OSError as exc:
            # Keep draft strictly in UI without mutating committed runtime rules.
            self._draft_rules = list(candidate)
            reason = durable.describe(exc)
            self._last_save_error = f"保存失败（{reason}）；草稿已保留且未激活，请检查写入权限后重试或放弃。"
            self.dryrun_badge.set_badge("保存失败", "err")
            self.dryrun_lbl.setText(self._last_save_error)
            self.refresh(reload_from_store=False)
            return False

        self._committed_rules = tuple(candidate)
        self._draft_rules = None
        self._last_save_error = ""
        if clear_builder:
            self.name_edit.blockSignals(True)
            self.target_dir_edit.blockSignals(True)
            self.name_edit.clear()
            self.target_dir_edit.clear()
            self.name_edit.blockSignals(False)
            self.target_dir_edit.blockSignals(False)
        if success_badge is not None:
            self.dryrun_badge.set_badge(success_badge[0], success_badge[1])
        if success_msg:
            self.dryrun_lbl.setText(success_msg)
        self.refresh(reload_from_store=False)
        return True

    def save_changes(self) -> bool:
        if not self.is_dirty():
            return True
        name = self.name_edit.text().strip()
        raw_target = self.target_dir_edit.text().strip()
        if name:
            return self._add_rule()
        if raw_target and self._draft_rules is None:
            self.dryrun_badge.set_badge("缺少名称", "warn")
            self.dryrun_lbl.setText("已填写目标目录，请先填写规则名称或清空目标目录。")
            self.name_edit.setFocus()
            return False
        if self._draft_rules is not None:
            return self._commit_rules(
                list(self._draft_rules),
                success_badge=("已保存", "ok"),
                success_msg="已保存自动化规则更改",
                clear_builder=True,
            )
        return True

    def discard_changes(self) -> None:
        self._draft_rules = None
        self._last_save_error = ""
        self.name_edit.blockSignals(True)
        self.target_dir_edit.blockSignals(True)
        self.name_edit.clear()
        self.target_dir_edit.clear()
        self.name_edit.blockSignals(False)
        self.target_dir_edit.blockSignals(False)
        self.dryrun_badge.set_badge("已还原", "muted")
        self.dryrun_lbl.setText("已放弃未保存更改，规则已还原为最近保存版本。")
        self.refresh(reload_from_store=True)

    def _prompt_dirty_action(self) -> str:
        dlg = _DirtyClosePromptDialog(
            self,
            title="保存自动化规则更改？",
            message="当前存在尚未保存的规则草稿。请选择保存后关闭、放弃草稿，或留在此窗口继续编辑。",
        )
        try:
            dlg.exec()
            return dlg.choice
        finally:
            dlg.deleteLater()

    def _confirm_and_handle_dirty(self) -> bool:
        if not self.is_dirty():
            return True
        choice = self._prompt_dirty_action()
        if choice == "save":
            return self.save_changes()
        if choice == "discard":
            self.discard_changes()
            return True
        return False

    def _on_done_clicked(self) -> None:
        if self.is_dirty():
            if not self.save_changes():
                return
        self._force_closing = True
        try:
            self.accept()
        finally:
            self._force_closing = False

    def _request_close(self) -> None:
        if self.is_dirty():
            if not self._confirm_and_handle_dirty():
                return
        self._force_closing = True
        try:
            super().reject()
        finally:
            self._force_closing = False

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() == Qt.Key_Escape:
            event.accept()
            self._request_close()
            return
        super().keyPressEvent(event)

    def reject(self) -> None:  # noqa: N802
        if not self._force_closing and self.is_dirty():
            self._request_close()
            return
        super().reject()

    def closeEvent(self, event) -> None:  # noqa: N802
        if not self._force_closing and self.is_dirty():
            if not self._confirm_and_handle_dirty():
                event.ignore()
                return
        self._closed = True
        super().closeEvent(event)

    # ------------------------------------------------------------------ rule operations
    def refresh(self, *, reload_from_store: bool = True) -> None:
        if reload_from_store:
            self._committed_rules = self._store.load()
        rows = self._draft_rules if self._draft_rules is not None else list(self._committed_rules)
        committed_ids = {r.id for r in self._committed_rules}
        self.rule_list.blockSignals(True)
        self.rule_list.clear()
        for r in rows:
            acts = "+".join(r.actions)
            kinds = ",".join(r.file_kinds) or "全类型"
            suffix = "  [未保存]" if (self._draft_rules is not None and r.id not in committed_ids) else ""
            target_part = f"  → {r.target_dir}" if r.target_dir else ""
            it = QListWidgetItem(f"{r.name}  [{kinds} → {acts}]{target_part}{suffix}")
            it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
            it.setCheckState(Qt.Checked if r.enabled else Qt.Unchecked)
            it.setData(Qt.UserRole, r.id)
            self.rule_list.addItem(it)
        self.rule_list.blockSignals(False)
        self._sync_recovery_banner()
        self._sync_dirty_bar()
        self._sync_tab_order()

    def _browse_target_dir(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "选择归档目标目录", str(self._base))
        if chosen:
            self.target_dir_edit.setText(chosen)

    def _on_item_toggled(self, item: QListWidgetItem) -> None:
        rid = str(item.data(Qt.UserRole) or "")
        if not rid:
            return
        on = item.checkState() == Qt.Checked
        cur = [
            AutomationRule(
                id=r.id,
                name=r.name,
                enabled=on if r.id == rid else r.enabled,
                trigger=r.trigger,
                platforms=r.platforms,
                file_kinds=r.file_kinds,
                keyword_regex=r.keyword_regex,
                min_size_mb=r.min_size_mb,
                actions=r.actions,
                webhook_url=r.webhook_url,
                target_dir=r.target_dir,
                audio_format=r.audio_format,
            )
            for r in self._working_rules()
        ]
        self._commit_rules(cur)

    def _import_presets(self) -> None:
        cur = list(self._working_rules())
        existing = {r.id for r in cur}
        added = 0
        for p in default_automation_presets():
            if p.id not in existing:
                cur.append(p)
                added += 1
        self._commit_rules(
            cur,
            success_badge=("预设导入", "ok"),
            success_msg=f"已导入 {added} 条推荐自动化预设（默认关闭，可按需勾选开启）",
        )

    def _add_rule(self) -> bool:
        name = self.name_edit.text().strip()
        kind = str(self.kind_combo.currentData() or "")
        act = str(self.action_combo.currentData() or "notify")
        raw_target = self.target_dir_edit.text().strip()
        if not name:
            self.dryrun_badge.set_badge("缺少名称", "warn")
            self.dryrun_lbl.setText("请先输入规则名称")
            return False
        if raw_target:
            try:
                validate_destination_path(raw_target, anchor_dir=self._base)
            except ValueError as exc:
                self.dryrun_badge.set_badge("路径无效", "err")
                self.dryrun_lbl.setText(str(exc))
                return False
        rule = AutomationRule(
            id=f"ar_{abs(hash(name)) % 100000:05d}",
            name=name,
            enabled=True,
            file_kinds=(kind,) if kind else (),
            actions=(act,),
            target_dir=raw_target,
        )
        cur = [r for r in self._working_rules() if r.id != rule.id]
        cur.insert(0, rule)
        return self._commit_rules(
            cur,
            success_badge=("已添加", "ok"),
            success_msg=f"已添加并启用规则「{name}」",
            clear_builder=True,
        )

    def _delete_selected(self) -> None:
        cur = self.rule_list.currentItem()
        if cur is None:
            return
        rid = str(cur.data(Qt.UserRole) or "")
        if not rid:
            return
        rows = self._working_rules()
        nxt = [r for r in rows if r.id != rid]
        if len(nxt) == len(rows):
            return
        self._commit_rules(nxt, success_badge=("已删除", "muted"), success_msg="已删除所选自动化规则")

    def _run_dry_test(self) -> None:
        sample = TaskAutomationContext(
            task_id="dry_run_demo",
            platform="lanzou",
            title="StudioTool_v1.0.zip",
            url="https://wwm.lanzn.com/iDemo",
            file_path="StudioTool_v1.0.zip",
        )
        # Always evaluate committed rules, never failed-to-save uncommitted drafts.
        rep = self._engine.execute_task_done(sample, rules=self._committed_rules, dry_run=True)
        self.dryrun_badge.set_badge(f"命中 {len(rep.matched_rules)} 条", "accent" if rep.matched_rules else "muted")
        self.dryrun_lbl.setText(
            "；".join(r.detail for r in rep.results[:3]) if rep.results else "当前已启用规则未命中示例压缩包任务"
        )

    def _open_vault(self) -> None:
        dlg = PasswordVaultDialog(self, base_dir=self._base)
        dlg.exec()
        dlg.deleteLater()


AutomationDialog = AutomationRulesDialog

__all__ = ["AutomationDialog", "AutomationRulesDialog", "PasswordVaultDialog"]
